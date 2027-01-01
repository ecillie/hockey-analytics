"""Migrated-database and log-capture fixtures for ingestion tests."""

import logging
import pytest
from contextlib import contextmanager
from collections.abc import Generator
from io import StringIO
from pathlib import Path
from app.ingestor import ingestion
from sqlalchemy import text
from app.util.config import AppEnvironment, DatabaseSettings
from app.util.observability.domain import LogFormat, LoggingSettings
from app.util.observability.sinks import build_diagnostic_handler
from sqlalchemy.engine import Connection
from app.db.database import (
    open_database_connection_transaction,
    open_database_resources,
)


@pytest.fixture
def ingestor_json_log(monkeypatch, caplog) -> Generator[StringIO]:
    """What the whole ingestor logs, as the production JSON formatter puts it."""
    output = StringIO()
    handler = build_diagnostic_handler(LoggingSettings(format=LogFormat.JSON), output)
    target = logging.getLogger("app.ingestor")
    # caplog sets and restores the level with setLevel, which also clears the
    # levels every logger has cached. Without that, the progress a tracked run
    # reports at DEBUG stays switched off for the tests that run later.
    caplog.set_level(logging.DEBUG, logger=target.name)
    monkeypatch.setattr(target, "handlers", [handler])
    monkeypatch.setattr(target, "propagate", False)
    yield output
    handler.close()


@pytest.fixture()
def migrated_database(monkeypatch, tmp_path, disposable_database_url):
    settings = DatabaseSettings(
        environment=AppEnvironment.DEV, database_url=disposable_database_url
    )
    with open_database_resources(settings) as resources:
        engine = resources.engine
        with engine.begin() as connection:
            if (
                connection.execute(
                    text("SELECT to_regclass('public.players')")
                ).scalar_one()
                is None
            ):
                raise pytest.skip.Exception("the test database has not been migrated")
            connection.execute(
                text("TRUNCATE teams, players, ingestion_runs RESTART IDENTITY CASCADE")
            )

        @contextmanager
        def test_connection_transaction(*, context=None) -> Generator[Connection]:
            with open_database_connection_transaction(
                settings, context=context
            ) as connection:
                yield connection

        monkeypatch.setattr(
            ingestion,
            "open_database_connection_transaction",
            test_connection_transaction,
        )
        for folder, name, fixture_name in (
            ("skater advanced", "skaters_2008_to_2024.csv", "moneypuck_skaters.csv"),
            ("goalie_advanced", "goalies_2008_to_2024.csv", "moneypuck_goalies.csv"),
        ):
            destination = tmp_path.joinpath(folder, name)
            destination.parent.mkdir()
            destination.write_text(
                Path(__file__)
                .resolve()
                .parents[5]
                .joinpath("tests", "backend", "fixtures", "ingestion", fixture_name)
                .read_text()
            )
        monkeypatch.setenv("TRADEVALUE_DATA_DIR", str(tmp_path))
        # Sources land raw payloads through their own environment-built
        # database connection and store.
        for name in ("DATABASE_URL", "DEV_DATABASE_URL"):
            monkeypatch.setenv(name, disposable_database_url)
        monkeypatch.setenv("ENV", "dev")
        monkeypatch.delenv("TRADEVALUE_STORAGE_BACKEND", raising=False)
        monkeypatch.setenv("TRADEVALUE_STORAGE_ROOT", str(tmp_path))
        yield engine
