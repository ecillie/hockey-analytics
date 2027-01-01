"""SQLAlchemy Connection transaction ownership, outcomes and cleanup."""

import asyncio
from collections.abc import Generator
from dataclasses import dataclass
from typing import Self
from uuid import uuid4

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import connection as PgConnection
from psycopg2.errors import lookup
import pytest
from sqlalchemy import column, event, insert, table, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from app.db import database
from app.db.database import (
    open_database_connection_transaction,
    open_database_cursor,
    open_database_transaction,
)
from app.util.cleanup import retain_cleanup_failure
from app.util.config import AppEnvironment, DatabaseSettings
from app.util.observability.domain import DiagnosticContext, TransactionOutcome
from app.util.observability.util import is_expected_cancellation
from app.util.tests.resources import ResourceProbe


@dataclass(slots=True, kw_only=True, frozen=True)
class EngineProbe(ResourceProbe):
    """Stands in for the engine, its Connection and the pooled driver connection."""

    def connect(self) -> Self:
        self.record_operation("connect")
        return self

    def listen(self, target: object, identifier: str, listener: object) -> None:
        """Accept the engine listener, which a probe never fires."""

    def begin(self) -> None:
        self.record_operation("begin")

    @property
    def connection(self) -> Self:
        return self

    @property
    def dbapi_connection(self) -> Self:
        return self


@dataclass(slots=True, kw_only=True, frozen=True)
class OutcomeRecorder:
    outcomes: list[tuple[TransactionOutcome, BaseException | None]]

    def __call__(
        self,
        context: DiagnosticContext | None,
        outcome: TransactionOutcome,
        *,
        failure: BaseException | None = None,
    ) -> None:
        self.outcomes.append((outcome, failure))


@dataclass(slots=True, kw_only=True, frozen=True)
class ConnectionCase:
    block_failure: type[BaseException] | None = None
    stages: tuple[str, ...] = ()
    events: tuple[str, ...]
    outcome: TransactionOutcome | None


STARTED = ("connect", "begin")
RELEASED = ("close", "dispose")


class TestConnectionTransactionOutcomes:
    @pytest.fixture(
        params=[
            pytest.param(
                ConnectionCase(
                    events=(*STARTED, "commit", *RELEASED),
                    outcome=TransactionOutcome.COMMITTED,
                ),
                id="committed",
            ),
            *(
                pytest.param(
                    ConnectionCase(
                        block_failure=failure,
                        events=(*STARTED, "rollback", *RELEASED),
                        outcome=TransactionOutcome.ROLLED_BACK,
                    ),
                    id=f"{failure.__name__}-rolled-back",
                )
                for failure in (RuntimeError, asyncio.CancelledError, KeyboardInterrupt)
            ),
            pytest.param(
                ConnectionCase(
                    block_failure=RuntimeError,
                    stages=("rollback", "close", "dispose"),
                    events=(*STARTED, "rollback", *RELEASED),
                    outcome=TransactionOutcome.ROLLBACK_FAILED,
                ),
                id="rollback-failed",
            ),
            pytest.param(
                ConnectionCase(
                    stages=("commit",),
                    events=(*STARTED, "commit", "rollback", *RELEASED),
                    outcome=TransactionOutcome.ROLLED_BACK,
                ),
                id="commit-failed",
            ),
            pytest.param(
                ConnectionCase(
                    stages=("close",),
                    events=(*STARTED, "commit", *RELEASED),
                    outcome=TransactionOutcome.COMMITTED,
                ),
                id="close-failed",
            ),
            pytest.param(
                ConnectionCase(
                    stages=("connect",),
                    events=("connect", "dispose"),
                    outcome=None,
                ),
                id="connect-failed",
            ),
        ]
    )
    def case(self, request):
        return request.param

    @pytest.fixture
    def probe(self, case, monkeypatch):
        probe = EngineProbe(
            failures={stage: RuntimeError(f"{stage} failed") for stage in case.stages}
        )
        monkeypatch.setattr(database, "create_engine", probe.create_resource)
        monkeypatch.setattr(database, "event", probe)
        return probe

    @pytest.fixture
    def recorder(self, monkeypatch):
        recorder = OutcomeRecorder(outcomes=[])
        monkeypatch.setattr(database, "report_transaction_outcome", recorder)
        return recorder

    @pytest.fixture
    def primary(self, case):
        return None if case.block_failure is None else case.block_failure("failed")

    @pytest.fixture
    def observed(self, probe, recorder, primary):
        try:
            with open_database_connection_transaction():
                if primary is not None:
                    raise primary
        except BaseException as failure:
            return failure
        return None

    def test_outcome_failure_and_release(
        self, observed, probe, recorder, primary, case
    ):
        expected = primary
        if expected is None and case.stages:
            expected = probe.failures[case.stages[0]]
        assert observed is expected
        assert tuple(probe.events) == case.events
        reported = (
            [] if case.outcome is None else [TransactionOutcome.STARTED, case.outcome]
        )
        assert [outcome for outcome, _ in recorder.outcomes] == reported
        if case.outcome not in (None, TransactionOutcome.COMMITTED):
            assert recorder.outcomes[-1][1] is expected
        secondary = set(case.stages[1:] if primary is None else case.stages)
        notes = getattr(observed, "__notes__", [])
        assert len(notes) == len(secondary)
        assert all(any(stage in note for note in notes) for stage in secondary)


def wrapped(orig: BaseException | None) -> DBAPIError:
    error = DBAPIError("SELECT 1", {}, Exception("replaced"))
    error.orig = orig
    return error


@dataclass(slots=True, kw_only=True, frozen=True)
class WrappedCase:
    stage: str | None
    orig: BaseException | None
    cleanup_stages: tuple[str, ...] = ()


class TestConnectionTransactionDriverErrors:
    @pytest.fixture(
        params=[
            pytest.param(
                WrappedCase(stage=stage, orig=psycopg2.OperationalError("lost")),
                id=f"{stage or 'block'}-unwrapped",
            )
            for stage in ("connect", "begin", None, "commit")
        ]
        + [
            pytest.param(
                WrappedCase(
                    stage="commit",
                    orig=psycopg2.OperationalError("lost"),
                    cleanup_stages=("rollback", "close"),
                ),
                id="cleanup-notes",
            ),
            pytest.param(WrappedCase(stage="commit", orig=None), id="no-orig"),
        ]
    )
    def case(self, request):
        return request.param

    @pytest.fixture
    def failure(self, case):
        return wrapped(case.orig)

    @pytest.fixture
    def observed(self, case, failure, monkeypatch):
        failures: dict[str, BaseException] = {
            stage: RuntimeError(f"{stage} failed") for stage in case.cleanup_stages
        }
        if case.stage is not None:
            failures[case.stage] = failure
        probe = EngineProbe(failures=failures)
        monkeypatch.setattr(database, "create_engine", probe.create_resource)
        monkeypatch.setattr(database, "event", probe)
        try:
            with open_database_connection_transaction():
                if case.stage is None:
                    raise failure
        except BaseException as error:
            return error
        return None

    def test_raises_driver_error(self, observed, failure, case):
        assert observed is (failure if case.orig is None else case.orig)
        notes = getattr(observed, "__notes__", [])
        assert len(notes) == len(case.cleanup_stages)
        assert all(
            any(stage in note for note in notes) for stage in case.cleanup_stages
        )


class TestConnectionTransactionWrapperAnnotations:
    @pytest.fixture
    def cleanup(self):
        return OSError("cursor close failed")

    @pytest.fixture
    def failure(self, cleanup):
        failure = wrapped(psycopg2.OperationalError("lost"))
        retain_cleanup_failure(failure, cleanup)
        return failure

    @pytest.fixture
    def observed(self, failure, monkeypatch):
        probe = EngineProbe(failures={})
        monkeypatch.setattr(database, "create_engine", probe.create_resource)
        monkeypatch.setattr(database, "event", probe)
        try:
            with open_database_connection_transaction():
                raise failure
        except BaseException as error:
            return error
        return None

    def test_unwrapped_error_keeps_the_cleanup_record(self, observed, failure, cleanup):
        assert observed is failure.orig
        assert observed.__notes__ == failure.__notes__
        assert observed.tradevalue_cleanup is cleanup
        assert observed.tradevalue_cleanup_failed is True


def driver_connection(connection: Connection) -> PgConnection:
    driver = connection.connection.dbapi_connection
    assert isinstance(driver, PgConnection)
    return driver


def interrupt_statement(*arguments: object) -> None:
    raise KeyboardInterrupt


@dataclass(slots=True, kw_only=True, frozen=True)
class CoreScenario:
    settings: DatabaseSettings
    table: str

    def insert_core(self, connection: Connection, value: int) -> None:
        connection.execute(text(f"INSERT INTO {self.table} VALUES ({value})"))

    def insert_raw(self, connection: Connection, value: int) -> None:
        with open_database_cursor(driver_connection(connection)) as cursor:
            cursor.execute(f"INSERT INTO {self.table} VALUES ({value})")

    def execute_committed(self, statement: str) -> None:
        with (
            open_database_transaction(self.settings) as connection,
            open_database_cursor(connection) as cursor,
        ):
            cursor.execute(sql.SQL(statement).format(table=sql.Identifier(self.table)))

    def values(self) -> list[int]:
        with (
            open_database_transaction(self.settings) as connection,
            open_database_cursor(connection) as cursor,
        ):
            cursor.execute(
                sql.SQL("SELECT value FROM {} ORDER BY value").format(
                    sql.Identifier(self.table)
                )
            )
            return [row[0] for row in cursor.fetchall()]


@pytest.mark.integration
class TestConnectionTransactionDatabase:
    @pytest.fixture
    def scenario(self, disposable_database_url) -> Generator[CoreScenario]:
        scenario = CoreScenario(
            settings=DatabaseSettings(
                environment=AppEnvironment.DEV, database_url=disposable_database_url
            ),
            table=f"connection_probe_{uuid4().hex}",
        )
        scenario.execute_committed(
            "CREATE TABLE {table} (value integer UNIQUE DEFERRABLE INITIALLY DEFERRED)"
        )
        try:
            yield scenario
        finally:
            scenario.execute_committed("DROP TABLE IF EXISTS {table}")

    def test_success_commits_core_and_raw_statements(self, scenario):
        with open_database_connection_transaction(scenario.settings) as connection:
            scenario.insert_core(connection, 1)
            scenario.insert_raw(connection, 2)
            driver = driver_connection(connection)
        assert connection.closed
        assert driver.closed != 0
        assert scenario.values() == [1, 2]

    def test_failure_rolls_back_core_and_raw_statements(self, scenario):
        with pytest.raises(RuntimeError, match="transaction failed"):
            with open_database_connection_transaction(scenario.settings) as connection:
                scenario.insert_core(connection, 1)
                scenario.insert_raw(connection, 2)
                driver = driver_connection(connection)
                raise RuntimeError("transaction failed")
        assert connection.closed
        assert driver.closed != 0
        assert scenario.values() == []

    def test_interrupted_core_statement_rolls_back_cleanly(self, scenario, monkeypatch):
        recorder = OutcomeRecorder(outcomes=[])
        monkeypatch.setattr(database, "report_transaction_outcome", recorder)
        with pytest.raises(KeyboardInterrupt) as raised:
            with open_database_connection_transaction(scenario.settings) as connection:
                # Fires inside SQLAlchemy's execute, after the driver ran the insert.
                event.listen(connection, "after_cursor_execute", interrupt_statement)
                scenario.insert_core(connection, 6)
        assert not getattr(raised.value, "__notes__", [])
        assert is_expected_cancellation(raised.value)
        assert [outcome for outcome, _ in recorder.outcomes] == [
            TransactionOutcome.STARTED,
            TransactionOutcome.ROLLED_BACK,
        ]
        assert connection.closed
        assert scenario.values() == []

    def test_raw_only_block_commits(self, scenario):
        with open_database_connection_transaction(scenario.settings) as connection:
            scenario.insert_raw(connection, 3)
        assert scenario.values() == [3]

    def test_raw_only_block_rolls_back(self, scenario):
        with pytest.raises(RuntimeError, match="transaction failed"):
            with open_database_connection_transaction(scenario.settings) as connection:
                scenario.insert_raw(connection, 3)
                raise RuntimeError("transaction failed")
        assert scenario.values() == []

    def test_rejected_commit_writes_nothing(self, scenario):
        with pytest.raises(lookup("23505")) as raised:
            with open_database_connection_transaction(scenario.settings) as connection:
                scenario.insert_core(connection, 4)
                scenario.insert_core(connection, 4)
        assert "[SQL:" not in str(raised.value)
        assert connection.closed
        assert scenario.values() == []

    def test_rejected_core_statement_raises_driver_error(self, scenario):
        statement = insert(table(scenario.table, column("value")))
        with pytest.raises(lookup("23505")) as raised:
            with open_database_connection_transaction(scenario.settings) as connection:
                connection.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
                connection.execute(statement, {"value": 5})
                connection.execute(statement, {"value": 5})
        assert "[SQL:" not in str(raised.value)
        assert scenario.values() == []

    def test_dropped_connection_records_the_driver_rollback_error(self, scenario):
        with pytest.raises(psycopg2.OperationalError) as raised:
            with open_database_connection_transaction(scenario.settings) as connection:
                pid = driver_connection(connection).get_backend_pid()
                scenario.execute_committed(f"SELECT pg_terminate_backend({pid}, 5000)")
                connection.execute(text("SELECT 1"))
        cleanup = raised.value.__dict__["tradevalue_cleanup"]
        assert isinstance(cleanup, psycopg2.InterfaceError)
