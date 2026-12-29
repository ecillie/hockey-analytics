"""``run_all --season`` sets the MoneyPuck target season of one ingestion run."""

import os
from dataclasses import dataclass, field
from datetime import date

import pytest

from app.ingestor import run_all
from app.ingestor.pipeline import util as pipeline_util
from app.util.cli import ExitCode
from app.util.tests.fakes import StageOutcome

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("isolate_command_logging")]

IN_DECEMBER_2026 = date(2026, 12, 15)


@dataclass(slots=True, kw_only=True)
class RecordedCommand:
    """What one command run asked of ingestion and of the steps after it."""

    events: list[str] = field(default_factory=list)
    seasons: list[int | None] = field(default_factory=list)

    def ingest(
        self, *, context: object = None, moneypuck_season: int | None = None
    ) -> dict[str, object]:
        self.events.append("ingest")
        self.seasons.append(moneypuck_season)
        return {}


@pytest.fixture
def command(monkeypatch, tmp_path) -> RecordedCommand:
    """Run the real command without a database, a feed or telemetry."""
    recorded = RecordedCommand()
    monkeypatch.setenv("TRADEVALUE_ENV_FILE", os.devnull)
    monkeypatch.setenv("TRADEVALUE_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(run_all, "configure_telemetry", StageOutcome(result=None))
    monkeypatch.setattr(run_all, "run_all", recorded.ingest)
    for attribute in ("init_db", "sync_roster_status"):
        monkeypatch.setattr(
            run_all,
            attribute,
            StageOutcome(result=None, name=attribute, events=recorded.events),
        )
    return recorded


@pytest.fixture
def set_run_date(monkeypatch):
    """Set today where the season helper looks it up."""

    def set_today(today: date) -> None:
        class RunDate(date):
            @classmethod
            def today(cls):
                return today

        monkeypatch.setattr(pipeline_util, "date", RunDate)

    return set_today


@pytest.mark.parametrize(
    ("today", "season"),
    [
        pytest.param(IN_DECEMBER_2026, 2025, id="first-live-season"),
        pytest.param(IN_DECEMBER_2026, 2026, id="current-season"),
        pytest.param(date(2026, 6, 30), 2025, id="june-30-only-season"),
        pytest.param(date(2027, 7, 1), 2027, id="july-1-new-season"),
    ],
)
def test_accepted_season_reaches_ingestion(today, season, command, set_run_date):
    set_run_date(today)

    exit_code = run_all.main(["--season", str(season)])

    assert exit_code == ExitCode.SUCCESS
    assert command.seasons == [season]
    assert command.events == ["ingest", "init_db", "sync_roster_status"]


def test_omitted_season_leaves_the_target_to_ingestion(command, set_run_date):
    set_run_date(IN_DECEMBER_2026)

    exit_code = run_all.main([])

    assert exit_code == ExitCode.SUCCESS
    assert command.seasons == [None]
    assert command.events == ["ingest", "init_db", "sync_roster_status"]


@pytest.mark.parametrize(
    ("today", "season", "bounds"),
    [
        pytest.param(IN_DECEMBER_2026, 2024, ("2025", "2026"), id="historical-season"),
        pytest.param(IN_DECEMBER_2026, 2027, ("2025", "2026"), id="future-season"),
        pytest.param(date(2026, 6, 30), 2026, ("2025",), id="june-30-next-season"),
    ],
)
def test_season_outside_the_range_exits_two_and_runs_nothing(
    today, season, bounds, command, set_run_date, capsys
):
    set_run_date(today)

    with pytest.raises(SystemExit) as raised:
        run_all.main(["--season", str(season)])

    assert raised.value.code == ExitCode.INCOMPLETE
    error = capsys.readouterr().err
    for bound in bounds:
        assert bound in error
    assert command.events == []
