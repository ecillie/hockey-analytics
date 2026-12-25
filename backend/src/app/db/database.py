"""Factories and scoped ownership for SQLAlchemy and DB-API resources."""

from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Protocol, cast, runtime_checkable

import psycopg2
from psycopg2.extensions import connection as PgConnection, cursor as PgCursor
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.engine import Connection, ExceptionContext
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool, PoolProxiedConnection

from app.util.cleanup import complete_cleanup, retain_cleanup_failure
from app.util.observability.domain import DiagnosticContext, TransactionOutcome
from app.util.observability.services import report_transaction_outcome
from app.util.errors import MissingDatabaseSchemaError
from app.util.config import DatabaseSettings
from app.util.environment import load_database_settings


@dataclass(slots=True, kw_only=True, frozen=True)
class DatabaseResources:
    engine: Engine
    sessions: sessionmaker[Session]


def create_database_resources(settings: DatabaseSettings) -> DatabaseResources:
    engine = create_engine(
        settings.database_url.get_secret_value(),
        pool_pre_ping=True,
        pool_size=settings.pool_size,
        max_overflow=settings.max_overflow,
        pool_recycle=settings.pool_recycle_seconds,
        pool_use_lifo=True,
        connect_args={"connect_timeout": settings.connect_timeout_seconds},
    )
    try:
        return DatabaseResources(
            engine=engine,
            sessions=sessionmaker(autocommit=False, autoflush=False, bind=engine),
        )
    except BaseException as failure:
        complete_cleanup((engine.dispose,), failure)
        raise


@contextmanager
def open_database_resources(settings: DatabaseSettings) -> Generator[DatabaseResources]:
    resources = create_database_resources(settings)
    primary: BaseException | None = None
    try:
        yield resources
    except BaseException as failure:
        primary = failure
        raise
    finally:
        complete_cleanup((resources.engine.dispose,), primary)


def init_db(settings: DatabaseSettings | None = None) -> None:
    selected = load_database_settings() if settings is None else settings
    with (
        open_database_resources(selected) as resources,
        resources.engine.connect() as connection,
    ):
        players_table = connection.execute(
            text("SELECT to_regclass('public.players')")
        ).scalar_one()
    if players_table is None:
        raise MissingDatabaseSchemaError(table="players")


def connect_database(settings: DatabaseSettings | None = None) -> PgConnection:
    selected = load_database_settings() if settings is None else settings
    return psycopg2.connect(
        selected.database_url.get_secret_value(),
        connect_timeout=selected.connect_timeout_seconds,
    )


@contextmanager
def open_database_cursor(connection: PgConnection) -> Generator[PgCursor]:
    cursor = connection.cursor()
    primary: BaseException | None = None
    try:
        yield cursor
    except BaseException as failure:
        primary = failure
        raise
    finally:
        complete_cleanup((cursor.close,), primary)


@contextmanager
def open_database_transaction(
    settings: DatabaseSettings | None = None,
    *,
    context: DiagnosticContext | None = None,
) -> Generator[PgConnection]:
    connection = connect_database(settings)
    primary: BaseException | None = None
    try:
        report_transaction_outcome(context, TransactionOutcome.STARTED)
        yield connection
        connection.commit()
        report_transaction_outcome(context, TransactionOutcome.COMMITTED)
    except BaseException as failure:
        primary = failure
        outcome = rollback_transaction(connection, primary)
        report_transaction_outcome(context, outcome, failure=primary)
        raise
    finally:
        complete_cleanup((connection.close,), primary)


@contextmanager
def raise_driver_errors() -> Generator[None]:
    """Raise the DB-API exception that a SQLAlchemy DBAPIError wraps."""
    try:
        yield
    except DBAPIError as failure:
        if failure.orig is None:
            raise
        carry_cleanup_annotations(failure, failure.orig)
        raise failure.orig from None


def carry_cleanup_annotations(source: BaseException, target: BaseException) -> None:
    """Move what cleanup recorded on a wrapper onto the error that replaces it."""
    for note in getattr(source, "__notes__", ()):
        target.add_note(note)
    for name, value in source.__dict__.items():
        if name.startswith("tradevalue_"):
            target.__dict__.setdefault(name, value)


def keep_connection_on_cancellation(context: ExceptionContext) -> None:
    """Keep the connection open for rollback after a non-Exception failure."""
    if not isinstance(context.original_exception, Exception):
        # SQLAlchemy documents this attribute as settable but types it slotless.
        context.is_disconnect = False  # ty: ignore[missing-slot]


@contextmanager
def open_database_connection_transaction(
    settings: DatabaseSettings | None = None,
    *,
    context: DiagnosticContext | None = None,
) -> Generator[Connection]:
    engine = create_engine(
        "postgresql+psycopg2://",
        creator=partial(connect_database, settings),
        poolclass=NullPool,
    )
    primary: BaseException | None = None
    try:
        event.listen(engine, "handle_error", keep_connection_on_cancellation)
        with raise_driver_errors():
            connection = engine.connect()
        try:
            driver = connection.connection
            with raise_driver_errors():
                # Without an explicit begin, commit() skips the driver when a
                # block runs raw SQL only.
                connection.begin()
                report_transaction_outcome(context, TransactionOutcome.STARTED)
                yield connection
                connection.commit()
                report_transaction_outcome(context, TransactionOutcome.COMMITTED)
        except BaseException as failure:
            primary = failure
            # After a failed commit, Connection.rollback() never reaches the driver.
            outcome = rollback_transaction(driver, primary)
            report_transaction_outcome(context, outcome, failure=primary)
            raise
        finally:
            complete_cleanup((connection.close,), primary)
    except BaseException as failure:
        primary = failure
        raise
    finally:
        complete_cleanup((engine.dispose,), primary)


@contextmanager
def open_driver_cursor(connection: Connection) -> Generator[PgCursor]:
    """Borrow a psycopg2 cursor inside the Connection's transaction."""
    # The pooled wrapper forwards cursor() to the connection connect_database built.
    with open_database_cursor(cast(PgConnection, connection.connection)) as cursor:
        yield cursor


def rollback_transaction(
    connection: PgConnection | PoolProxiedConnection, primary: BaseException
) -> TransactionOutcome:
    try:
        connection.rollback()
    except BaseException as cleanup:
        retain_cleanup_failure(primary, cleanup)
        return TransactionOutcome.ROLLBACK_FAILED
    return TransactionOutcome.ROLLED_BACK


@runtime_checkable
class ContextualTransaction(Protocol):
    def __call__(
        self, *, context: DiagnosticContext | None = None
    ) -> AbstractContextManager[PgConnection]: ...


@dataclass(slots=True, kw_only=True, frozen=True)
class DatabaseTransactionFactory:
    transaction: ContextualTransaction
    context: DiagnosticContext | None

    def __call__(self) -> AbstractContextManager[PgConnection]:
        return self.transaction(context=self.context)


@runtime_checkable
class ContextualConnectionTransaction(Protocol):
    def __call__(
        self, *, context: DiagnosticContext | None = None
    ) -> AbstractContextManager[Connection]: ...


@dataclass(slots=True, kw_only=True, frozen=True)
class DatabaseConnectionTransactionFactory:
    transaction: ContextualConnectionTransaction
    context: DiagnosticContext | None

    def __call__(self) -> AbstractContextManager[Connection]:
        return self.transaction(context=self.context)


database_resources = open_database_resources
database_transaction = open_database_transaction
