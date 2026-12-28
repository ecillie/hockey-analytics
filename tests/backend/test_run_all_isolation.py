"""A failed MoneyPuck load leaves the other ingestion sources running."""

from dataclasses import dataclass
import json
import logging

import pytest
import requests

from app.ingestor import ingestion, run_all
from app.ingestor.pipeline import errors
from app.ingestor.pipeline.errors import SeasonCoverageViolation
from app.ingestor.pipeline.tests.responses import SessionLifecycle
from app.ingestor.pipeline.tracking.errors import ConcurrentIngestionError
from app.ingestor.sources.capspace import client as capspace_client
from app.util.cli import ExitCode
from app.util.tests.fakes import StageOutcome

STAGES_THROUGH_MONEYPUCK = ("init", "moneypuck")
LATER_STAGES = ("rosters", "stats", "current", "historical", "schedule")
ROSTER_SYNC = ("command-init", "roster-sync")


@dataclass(slots=True, kw_only=True, frozen=True)
class IngestionStages:
    events: list[str]
    session: SessionLifecycle


def build_later_results():
    return {
        "nhl_rosters": {"teams": 32},
        "nhl_stats": {"rows": 40},
        "current_contracts": {"players": 600},
        "historical_contracts": {"player_seasons": 100},
        "schedule": {"games": 10},
    }


def install_stages(monkeypatch, *, failing_stage=None, failure=None):
    """Replace every run_all stage where ingestion.py looks it up."""
    events = []
    session = SessionLifecycle()
    later = build_later_results()
    monkeypatch.setattr(ingestion, "http_session", StageOutcome(result=session))
    for module, attribute, stage, result in (
        (ingestion, "init_db", "init", None),
        (ingestion, "ingest_moneypuck", "moneypuck", {"records_read": 7}),
        (ingestion, "ingest_nhl_rosters", "rosters", later["nhl_rosters"]),
        (ingestion, "ingest_nhl_stats", "stats", later["nhl_stats"]),
        (
            capspace_client,
            "ingest_current_contracts",
            "current",
            later["current_contracts"],
        ),
        (
            capspace_client,
            "ingest_historical_contracts",
            "historical",
            later["historical_contracts"],
        ),
        (ingestion, "ingest_schedule", "schedule", later["schedule"]),
    ):
        monkeypatch.setattr(
            module,
            attribute,
            StageOutcome(
                result=result,
                failure=failure if stage == failing_stage else None,
                name=stage,
                events=events,
            ),
        )
    return IngestionStages(events=events, session=session)


def install_roster_sync(monkeypatch, events):
    """Replace the database work run_all.py does after the sources."""
    for attribute, stage in zip(
        ("init_db", "sync_roster_status"), ROSTER_SYNC, strict=True
    ):
        monkeypatch.setattr(
            run_all,
            attribute,
            StageOutcome(result=None, name=stage, events=events),
        )


def select_events(caplog, event):
    return [
        record for record in caplog.records if getattr(record, "event", None) == event
    ]


@pytest.fixture(
    params=[
        pytest.param("http", id="http-error"),
        pytest.param("connection", id="connection-error"),
        pytest.param("runtime", id="runtime-error"),
        pytest.param("validation", id="validation-error"),
    ]
)
def recoverable_failure(request):
    if request.param == "http":
        response = requests.Response()
        response.status_code = 404
        return requests.HTTPError("404 Not Found", response=response)
    if request.param == "connection":
        return requests.ConnectionError("feed unreachable")
    if request.param == "runtime":
        return RuntimeError("bad stats")
    return SeasonCoverageViolation(source="moneypuck", seasons=(2025,))


@pytest.fixture(
    params=[
        pytest.param(KeyError, id="key-error"),
        pytest.param(ValueError, id="plain-value-error"),
        pytest.param(FileNotFoundError, id="missing-file"),
    ]
)
def unrelated_failure(request):
    """ValueError and OSError are bases of the recoverable error types."""
    return request.param("unrelated")


class TestRunAllIsolation:
    def test_moneypuck_failure_runs_later_sources_and_carries_their_results(
        self, recoverable_failure, monkeypatch, caplog
    ):
        caplog.set_level(logging.WARNING, logger="app")
        stages = install_stages(
            monkeypatch, failing_stage="moneypuck", failure=recoverable_failure
        )
        with pytest.raises(Exception) as raised:
            ingestion.run_all()
        assert stages.events == [*STAGES_THROUGH_MONEYPUCK, *LATER_STAGES]
        assert isinstance(raised.value, errors.MoneyPuckRefreshFailed)
        assert isinstance(raised.value, RuntimeError)
        assert raised.value.results == build_later_results()
        assert raised.value.__cause__ is recoverable_failure
        assert stages.session.closures == [True]
        (warning,) = select_events(caplog, "ingestion.source_unavailable")
        assert warning.exc_info is not None
        assert warning.exc_info[1] is recoverable_failure

    def test_lock_refusal_stops_later_sources(self, monkeypatch):
        failure = ConcurrentIngestionError(job_name="ingest_moneypuck")
        stages = install_stages(monkeypatch, failing_stage="moneypuck", failure=failure)
        with pytest.raises(Exception) as raised:
            ingestion.run_all()
        assert raised.value is failure
        assert stages.events == list(STAGES_THROUGH_MONEYPUCK)
        assert stages.session.closures == [True]

    def test_roster_failure_after_moneypuck_failure_keeps_the_warning(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.WARNING, logger="app")
        moneypuck_failure = RuntimeError("bad stats")
        roster_failure = RuntimeError("roster feed down")
        stages = install_stages(
            monkeypatch, failing_stage="moneypuck", failure=moneypuck_failure
        )
        monkeypatch.setattr(
            ingestion,
            "ingest_nhl_rosters",
            StageOutcome(
                result=None,
                failure=roster_failure,
                name="rosters",
                events=stages.events,
            ),
        )
        with pytest.raises(Exception) as raised:
            ingestion.run_all()
        assert raised.value is roster_failure
        assert stages.events == [*STAGES_THROUGH_MONEYPUCK, "rosters"]
        (warning,) = select_events(caplog, "ingestion.source_unavailable")
        assert warning.exc_info is not None
        assert warning.exc_info[1] is moneypuck_failure

    def test_unrelated_moneypuck_error_stops_later_sources(
        self, unrelated_failure, monkeypatch
    ):
        stages = install_stages(
            monkeypatch, failing_stage="moneypuck", failure=unrelated_failure
        )
        with pytest.raises(Exception) as raised:
            ingestion.run_all()
        assert raised.value is unrelated_failure
        assert stages.events == list(STAGES_THROUGH_MONEYPUCK)
        assert stages.session.closures == [True]

    def test_later_source_failure_is_not_reported_as_a_moneypuck_failure(
        self, monkeypatch
    ):
        failure = RuntimeError("roster feed down")
        stages = install_stages(monkeypatch, failing_stage="rosters", failure=failure)
        with pytest.raises(Exception) as raised:
            ingestion.run_all()
        assert raised.value is failure
        assert stages.events == [*STAGES_THROUGH_MONEYPUCK, "rosters"]


@pytest.mark.usefixtures("isolate_command_logging")
class TestRunIngestionIsolation:
    def test_moneypuck_failure_syncs_roster_status_and_exits_one(
        self, recoverable_failure, monkeypatch, capsys, caplog
    ):
        caplog.set_level(logging.INFO, logger="app")
        stages = install_stages(
            monkeypatch, failing_stage="moneypuck", failure=recoverable_failure
        )
        install_roster_sync(monkeypatch, stages.events)
        exit_code = run_all.run_ingestion()
        assert stages.events == [
            *STAGES_THROUGH_MONEYPUCK,
            *LATER_STAGES,
            *ROSTER_SYNC,
        ]
        assert exit_code == ExitCode.FAILURE
        assert json.loads(capsys.readouterr().out) == build_later_results()
        (failed,) = select_events(caplog, "command.failed")
        assert failed.levelno == logging.ERROR
        assert failed.exc_info is not None
        logged = failed.exc_info[1]
        assert logged is not None
        assert recoverable_failure in (logged, logged.__cause__)
        (finished,) = select_events(caplog, "command.finished")
        assert getattr(finished, "outcome") == "failed"

    def test_unrelated_moneypuck_error_exits_one_without_roster_sync(
        self, unrelated_failure, monkeypatch, capsys
    ):
        stages = install_stages(
            monkeypatch, failing_stage="moneypuck", failure=unrelated_failure
        )
        install_roster_sync(monkeypatch, stages.events)
        assert run_all.run_ingestion() == ExitCode.FAILURE
        assert stages.events == list(STAGES_THROUGH_MONEYPUCK)
        assert capsys.readouterr().out == ""

    def test_successful_moneypuck_run_exits_zero(self, monkeypatch, capsys, caplog):
        caplog.set_level(logging.INFO, logger="app")
        stages = install_stages(monkeypatch)
        install_roster_sync(monkeypatch, stages.events)
        assert run_all.run_ingestion() == ExitCode.SUCCESS
        assert stages.events == [
            *STAGES_THROUGH_MONEYPUCK,
            *LATER_STAGES,
            *ROSTER_SYNC,
        ]
        assert json.loads(capsys.readouterr().out) == build_later_results() | {
            "moneypuck": {"records_read": 7}
        }
        assert select_events(caplog, "command.failed") == []
        (finished,) = select_events(caplog, "command.finished")
        assert getattr(finished, "outcome") == "completed"
