"""Transaction-independent run records with scoped advisory-lock ownership."""

import hashlib
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol, cast, runtime_checkable

from app.util.cleanup import complete_cleanup as close_run_resources
from app.db.database import (
    connect_database,
    keep_connection_on_cancellation,
    raise_driver_errors,
)
from app.db.models import DataSource, IngestionRun as IngestionRunRecord
from app.ingestor.pipeline.tracking.errors import (
    ConcurrentIngestionError,
    IngestionBatchError,
    UnknownIngestionSourceError,
)
from psycopg2.extensions import connection as PgConnection
from sqlalchemy import create_engine, event, func, insert, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.pool import NullPool


def build_advisory_lock_key(job_name: str) -> int:
    raw = hashlib.sha256(f"tradevalue:{job_name}".encode()).digest()[:8]
    return int.from_bytes(raw, byteorder="big", signed=True)


def count_ingested_records(summary: Mapping[str, object]) -> int:
    dimensions = {"players", "teams", "cached", "profile_failures"}
    return sum(
        value
        for key, value in summary.items()
        if key not in dimensions and type(value) is int and value >= 0
    )


def count_summary_records(
    summary: Mapping[str, object], key: str, default: int = 0
) -> int:
    value = summary.get(key, default)
    return value if type(value) is int and value >= 0 else default


@runtime_checkable
class IngestionRun(Protocol):
    @property
    def run_id(self) -> int: ...

    def succeed(self, summary: Mapping[str, object]) -> None: ...

    def fail(self, failure: BaseException) -> None: ...


@dataclass(slots=True, kw_only=True, frozen=True)
class PostgresIngestionRun:
    connection: Connection
    driver: PgConnection
    run_id: int

    def succeed(self, summary: Mapping[str, object]) -> None:
        fallback = count_ingested_records(summary)
        self.finish(
            {
                IngestionRunRecord.status: "succeeded",
                IngestionRunRecord.records_read: count_summary_records(
                    summary, "records_read", fallback
                ),
                IngestionRunRecord.records_created: count_summary_records(
                    summary, "records_created"
                ),
                IngestionRunRecord.records_updated: count_summary_records(
                    summary, "records_updated", fallback
                ),
                IngestionRunRecord.records_skipped: count_summary_records(
                    summary, "records_skipped"
                ),
                IngestionRunRecord.run_metadata: dict(summary),
            }
        )

    def fail(self, failure: BaseException) -> None:
        with raise_driver_errors():
            # The driver goes first: after a failed commit Connection.rollback()
            # never reaches it, and after a disconnect it would let a new one open.
            self.driver.rollback()
            self.connection.rollback()
        values: dict[object, object] = {
            IngestionRunRecord.status: "failed",
            IngestionRunRecord.error_message: str(failure)[:4000],
        }
        if isinstance(failure, IngestionBatchError):
            progress = failure.committed_summary
            values |= {
                IngestionRunRecord.records_read: count_summary_records(
                    progress, "records_read"
                ),
                IngestionRunRecord.records_created: count_summary_records(
                    progress, "records_created"
                ),
                IngestionRunRecord.records_updated: count_summary_records(
                    progress, "records_updated"
                ),
                IngestionRunRecord.records_skipped: count_summary_records(
                    progress, "records_skipped"
                ),
                IngestionRunRecord.run_metadata: {
                    "failure_stage": failure.stage,
                    "committed_summary": dict(progress),
                },
            }
        self.finish(values)

    def finish(self, values: Mapping[object, object]) -> None:
        with raise_driver_errors():
            try:
                self.connection.execute(
                    update(IngestionRunRecord)
                    .where(IngestionRunRecord.id == self.run_id)
                    .values({IngestionRunRecord.finished_at: func.current_timestamp()})
                    .values(values)
                )
            except StatementError as failure:
                # A value that cannot be bound surfaces as its own error.
                if isinstance(failure, DBAPIError) or failure.orig is None:
                    raise
                raise failure.orig from None
            self.connection.commit()


def create_run(
    connection: Connection,
    *,
    driver: PgConnection,
    source_code: str,
    job_name: str,
    locked: bool,
) -> PostgresIngestionRun:
    with raise_driver_errors():
        source_id = connection.execute(
            select(DataSource.id).where(DataSource.code == source_code)
        ).scalar_one_or_none()
        if source_id is None:
            raise UnknownIngestionSourceError(source_code=source_code)
        run_id = connection.execute(
            insert(IngestionRunRecord)
            .values(
                {
                    IngestionRunRecord.source_id: source_id,
                    IngestionRunRecord.job_name: job_name,
                    IngestionRunRecord.status: "running" if locked else "cancelled",
                    IngestionRunRecord.run_metadata: {
                        "started_by": "schema-native-loader"
                    },
                    IngestionRunRecord.finished_at: None
                    if locked
                    else datetime.now(timezone.utc),
                    IngestionRunRecord.error_message: None
                    if locked
                    else "Another run already holds the ingestion lock",
                }
            )
            .returning(IngestionRunRecord.id)
        ).scalar_one()
        connection.commit()
    return PostgresIngestionRun(connection=connection, driver=driver, run_id=run_id)


@dataclass(slots=True, kw_only=True, frozen=True)
class RunUnlocker:
    connection: Connection
    driver: PgConnection
    job_name: str

    def __call__(self) -> None:
        with raise_driver_errors():
            self.driver.rollback()
            self.connection.rollback()
            self.connection.execute(
                select(func.pg_advisory_unlock(build_advisory_lock_key(self.job_name)))
            )
            self.connection.commit()


def connect_run_database() -> Connection:
    """Open a Connection that the run owns and commits for itself."""
    engine = create_engine(
        "postgresql+psycopg2://",
        creator=connect_database,
        poolclass=NullPool,
    )
    event.listen(engine, "handle_error", keep_connection_on_cancellation)
    with raise_driver_errors():
        return engine.connect()


@contextmanager
def open_ingestion_run(
    *,
    source_code: str,
    job_name: str,
    connection_factory: Callable[[], Connection] = connect_run_database,
) -> Generator[IngestionRun]:
    connection = connection_factory()
    driver: PgConnection | None = None
    locked = False
    primary: BaseException | None = None
    try:
        with raise_driver_errors():
            locked = bool(
                connection.execute(
                    select(func.pg_try_advisory_lock(build_advisory_lock_key(job_name)))
                ).scalar_one()
            )
            # Read now: once SQLAlchemy drops a dead connection, reading this
            # attribute opens another one.
            driver = cast(PgConnection, connection.connection.dbapi_connection)
        run = create_run(
            connection,
            driver=driver,
            source_code=source_code,
            job_name=job_name,
            locked=locked,
        )
        if not locked:
            raise ConcurrentIngestionError(job_name=job_name)
        yield run
    except BaseException as failure:
        primary = failure
        raise
    finally:
        operations: list[Callable[[], object]] = []
        if locked and driver is not None:
            operations.append(
                RunUnlocker(connection=connection, driver=driver, job_name=job_name)
            )
        operations.append(connection.close)
        close_run_resources(tuple(operations), primary)
