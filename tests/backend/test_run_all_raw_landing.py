"""run_all lands raw payloads: --force, storage failures and the shared call."""

from collections.abc import Generator, Mapping
from functools import partial
import json
import logging
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from app.ingestor import ingestion, run_all
from app.ingestor.pipeline.landing import (
    RawLandingError,
    RawPayload,
    force_reload,
    force_reload_enabled,
    land_source,
)
from app.ingestor.pipeline.tracking.errors import IngestionBatchError
from app.ingestor.pipeline.tracking.ingestion_tracking import tracked_ingestion
from app.ingestor.sources.capspace import client as capspace_client
from app.util.cli import ExitCode
from app.util.tests.fakes import StageOutcome
from tests.backend.test_run_all_isolation import (
    LATER_STAGES,
    ROSTER_SYNC,
    STAGES_THROUGH_MONEYPUCK,
    install_roster_sync,
    install_stages,
    select_events,
)

PAGE = RawPayload(external_key="page", content=b"one", content_type="text/plain")
SOURCE_STAGES = (
    pytest.param("moneypuck", "moneypuck", id="moneypuck"),
    pytest.param("rosters", "nhl_rosters", id="rosters"),
    pytest.param("stats", "nhl_stats", id="stats"),
    pytest.param("current", "current_contracts", id="current-contracts"),
    pytest.param("historical", "historical_contracts", id="historical-contracts"),
    pytest.param("schedule", "schedule", id="schedule"),
)


@pytest.fixture
def command_environment(monkeypatch, tmp_path) -> None:
    """A command run with no env file, no telemetry and a storage root."""
    monkeypatch.setenv("TRADEVALUE_ENV_FILE", os.devnull)
    monkeypatch.delenv("TRADEVALUE_STORAGE_BACKEND", raising=False)
    monkeypatch.setenv("TRADEVALUE_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(run_all, "configure_telemetry", StageOutcome(result=None))


def build_results_without(failed: str) -> dict[str, Mapping[str, object]]:
    results = {
        "moneypuck": {"records_read": 7},
        "nhl_rosters": {"teams": 32},
        "nhl_stats": {"rows": 40},
        "current_contracts": {"players": 600},
        "historical_contracts": {"player_seasons": 100},
        "schedule": {"games": 10},
    }
    return {key: value for key, value in results.items() if key != failed}


@pytest.mark.unit
@pytest.mark.usefixtures("isolate_command_logging", "command_environment")
class TestForceFlag:
    def test_help_lists_it(self, capsys):
        with pytest.raises(SystemExit) as raised:
            run_all.main(["--help"])

        assert raised.value.code == 0
        assert "--force" in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("arguments", "forced"),
        [
            pytest.param([], False, id="default"),
            pytest.param(["--force"], True, id="force"),
        ],
    )
    def test_the_run_reloads_only_when_asked(self, arguments, forced, monkeypatch):
        seen: list[bool] = []

        def ingest(**options: object) -> dict[str, object]:
            seen.append(force_reload_enabled.get())
            return {}

        monkeypatch.setattr(run_all, "run_all", ingest)
        install_roster_sync(monkeypatch, [])

        assert run_all.main(arguments) == ExitCode.SUCCESS
        assert seen == [forced]
        assert force_reload_enabled.get() is False


@pytest.mark.unit
@pytest.mark.usefixtures("isolate_command_logging", "command_environment")
class TestStorageLocation:
    def test_a_run_without_a_storage_root_fails_before_fetching(
        self, monkeypatch, capsys
    ):
        monkeypatch.delenv("TRADEVALUE_STORAGE_ROOT")
        stages = install_stages(monkeypatch)
        install_roster_sync(monkeypatch, stages.events)

        assert run_all.main([]) == ExitCode.INCOMPLETE
        assert "TRADEVALUE_STORAGE_ROOT" in capsys.readouterr().err
        assert stages.events == []

    def test_an_unusable_store_is_a_landing_failure(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TRADEVALUE_STORAGE_ROOT", str(tmp_path / "missing"))

        with pytest.raises(RawLandingError) as raised:
            land_source("capspace", (PAGE,))

        assert raised.value.source == "capspace"


@pytest.mark.unit
@pytest.mark.usefixtures("isolate_command_logging")
class TestStorageFailureIsolation:
    @pytest.mark.parametrize("batched", (False, True), ids=("plain", "batch"))
    @pytest.mark.parametrize(("stage", "result_key"), SOURCE_STAGES)
    def test_one_source_fails_and_the_rest_run(
        self, stage, result_key, batched, monkeypatch, capsys, caplog
    ):
        caplog.set_level(logging.INFO, logger="app")
        failure = RawLandingError(source=stage)
        if batched:
            failure = IngestionBatchError(
                stage=stage, committed_summary={}, failure=failure
            )
        stages = install_stages(monkeypatch, failing_stage=stage, failure=failure)
        for name in (
            "load_current_contract_summary",
            "load_historical_contract_summary",
        ):
            monkeypatch.setattr(
                capspace_client,
                name,
                StageOutcome(result={}, name=name, events=stages.events),
            )
        install_roster_sync(monkeypatch, stages.events)

        assert run_all.run_ingestion() == ExitCode.INCOMPLETE

        assert stages.events == [
            *STAGES_THROUGH_MONEYPUCK,
            *LATER_STAGES,
            *ROSTER_SYNC,
        ]
        assert stages.session.closures == [True]
        assert json.loads(capsys.readouterr().out) == build_results_without(result_key)
        (warning,) = select_events(caplog, "ingestion.source_unavailable")
        assert warning.exc_info is not None
        assert warning.exc_info[1] is failure
        (finished,) = select_events(caplog, "command.finished")
        assert getattr(finished, "outcome") == "incomplete"

    def test_a_moneypuck_failure_outranks_a_storage_failure(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING, logger="app")
        stages = install_stages(
            monkeypatch,
            failing_stage="moneypuck",
            failure=RuntimeError("bad stats"),
        )
        monkeypatch.setattr(
            ingestion,
            "ingest_schedule",
            StageOutcome(result=None, failure=RawLandingError(source="nhl")),
        )
        install_roster_sync(monkeypatch, stages.events)

        assert run_all.run_ingestion() == ExitCode.FAILURE
        assert len(select_events(caplog, "ingestion.source_unavailable")) == 2


@pytest.mark.unit
@pytest.mark.usefixtures("isolate_command_logging")
def test_the_roster_status_step_runs_after_a_skipped_roster(monkeypatch, capsys):
    skipped = {"teams": 0, "active_players": 0, "records_skipped": 33}
    stages = install_stages(monkeypatch)
    monkeypatch.setattr(
        ingestion,
        "ingest_nhl_rosters",
        StageOutcome(result=skipped, name="rosters", events=stages.events),
    )
    install_roster_sync(monkeypatch, stages.events)

    assert run_all.run_ingestion() == ExitCode.SUCCESS

    assert stages.events == [*STAGES_THROUGH_MONEYPUCK, *LATER_STAGES, *ROSTER_SYNC]
    assert json.loads(capsys.readouterr().out)["nhl_rosters"] == skipped


@pytest.mark.unit
@pytest.mark.usefixtures("isolate_command_logging")
def test_the_roster_status_step_runs_after_a_skipped_schedule(monkeypatch, capsys):
    skipped = {"games": 0, "records_skipped": 30}
    stages = install_stages(monkeypatch)
    monkeypatch.setattr(
        ingestion,
        "ingest_schedule",
        StageOutcome(result=skipped, name="schedule", events=stages.events),
    )
    install_roster_sync(monkeypatch, stages.events)

    assert run_all.run_ingestion() == ExitCode.SUCCESS

    assert stages.events == [*STAGES_THROUGH_MONEYPUCK, *LATER_STAGES, *ROSTER_SYNC]
    assert json.loads(capsys.readouterr().out)["schedule"] == skipped


@pytest.fixture
def committed_source(monkeypatch, tmp_path, disposable_database_url) -> Generator[str]:
    """A data source of its own, removed with everything recorded under it."""
    for name in ("DATABASE_URL", "DEV_DATABASE_URL"):
        monkeypatch.setenv(name, disposable_database_url)
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("TRADEVALUE_ENV_FILE", os.devnull)
    monkeypatch.delenv("TRADEVALUE_STORAGE_BACKEND", raising=False)
    monkeypatch.setenv("TRADEVALUE_STORAGE_ROOT", str(tmp_path))
    source = f"land-{uuid4().hex[:20]}"
    engine = create_engine(disposable_database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO data_sources (code, display_name) "
                "VALUES (:source, 'Land source test')"
            ),
            {"source": source},
        )
    try:
        yield source
    finally:
        with engine.begin() as connection:
            for statement in (
                "DELETE FROM source_records WHERE source_id IN "
                "(SELECT id FROM data_sources WHERE code = :source)",
                "DELETE FROM ingestion_runs WHERE source_id IN "
                "(SELECT id FROM data_sources WHERE code = :source)",
                "DELETE FROM data_sources WHERE code = :source",
            ):
                connection.execute(text(statement), {"source": source})
        engine.dispose()


def load_pages(
    source: str, payloads: tuple[RawPayload, ...], *, batch: bool = False
) -> bool:
    """One tracked run that lands the payloads and reports whether it can skip."""
    skipped: list[bool] = []

    def load() -> dict[str, int]:
        skipped.append(land_source(source, payloads, batch=batch))
        return {}

    tracked_ingestion(source, f"load_{source}")(load)()
    return skipped[0]


def load_page(source: str, *, batch: bool = False) -> bool:
    return load_pages(source, (PAGE,), batch=batch)


def fail_after_landing(source: str) -> None:
    def load() -> dict[str, int]:
        land_source(source, (PAGE,))
        raise RuntimeError("parse failed")

    with pytest.raises(RuntimeError, match="parse failed"):
        tracked_ingestion(source, f"load_{source}")(load)()


@pytest.mark.integration
class TestLandSource:
    def test_it_commits_the_records_and_says_when_to_skip(
        self, committed_source, disposable_database_url, tmp_path
    ):
        fail_after_landing(committed_source)
        engine = create_engine(disposable_database_url)
        try:
            with engine.connect() as connection:
                (raw_uri,) = connection.execute(
                    text(
                        "SELECT raw_uri FROM source_records r "
                        "JOIN data_sources d ON d.id = r.source_id "
                        "WHERE d.code = :source"
                    ),
                    {"source": committed_source},
                ).one()
        finally:
            engine.dispose()

        assert (tmp_path / "ingestion-data" / raw_uri).read_bytes() == PAGE.content
        load = partial(load_page, committed_source)
        assert [load(), load(), load(batch=True)] == [False, True, True]
        with force_reload(True):
            assert load() is False
        assert load() is True

    def test_only_a_batch_can_skip_part_of_the_last_run(self, committed_source):
        second = RawPayload(
            external_key="other", content=b"two", content_type="text/plain"
        )

        assert load_pages(committed_source, (PAGE, second)) is False

        assert load_pages(committed_source, (PAGE,), batch=True) is True
        assert load_pages(committed_source, (PAGE, second)) is False
        assert load_pages(committed_source, (PAGE,), batch=False) is False
