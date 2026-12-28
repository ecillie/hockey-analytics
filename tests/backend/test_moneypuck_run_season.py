"""An ingestion run takes its MoneyPuck target season from the run date."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date

import pytest

from app.ingestor import ingestion
from app.ingestor.pipeline import util as pipeline_util
from app.ingestor.pipeline.domain import MoneyPuckSummary, WriteCounts
from app.ingestor.pipeline.tests.responses import SessionLifecycle
from app.ingestor.pipeline.tracking import ingestion_tracking
from app.ingestor.pipeline.tracking.tests.fakes import TrackingScenario
from app.ingestor.sources.capspace import client as capspace_client
from app.ingestor.sources.moneypuck.rules import MoneyPuckOptions
from app.util.tests.fakes import StageOutcome

pytestmark = pytest.mark.unit


class UnfetchedSession:
    def get(
        self, url: str, *, timeout: float, params: Mapping[str, str | int] | None = None
    ):
        raise AssertionError(f"the MoneyPuck service is substituted, fetched {url}")


@dataclass(slots=True, kw_only=True)
class SubstituteService:
    """Stand in for MoneyPuckService and keep the options each run was built with."""

    built: list[MoneyPuckOptions] = field(default_factory=list)

    def __call__(self, *, options: MoneyPuckOptions, **dependencies: object):
        self.built.append(options)
        return self

    def ingest(self) -> MoneyPuckSummary:
        return MoneyPuckSummary(
            players=0,
            skater=0,
            goalie=0,
            counts=WriteCounts(
                records_read=0,
                records_created=0,
                records_updated=0,
                records_skipped=0,
            ),
        )


@pytest.fixture
def built_options(monkeypatch) -> list[MoneyPuckOptions]:
    """Run the real ingest_moneypuck without a database or a fetch."""
    service = SubstituteService()
    monkeypatch.setenv("TRADEVALUE_ENV_FILE", os.devnull)
    monkeypatch.setattr(ingestion, "MoneyPuckService", service)
    monkeypatch.setattr(
        ingestion_tracking, "open_ingestion_run", TrackingScenario().open_run
    )
    return service.built


@pytest.fixture
def set_run_date(monkeypatch):
    """Set today where the season helper ingestion uses looks it up."""

    def set_today(today: date) -> None:
        class RunDate(date):
            @classmethod
            def today(cls):
                return today

        monkeypatch.setattr(pipeline_util, "date", RunDate)

    return set_today


@pytest.fixture
def other_stages(monkeypatch) -> None:
    """Replace every run_all stage except MoneyPuck where ingestion.py finds it."""
    monkeypatch.setattr(
        ingestion, "http_session", StageOutcome(result=SessionLifecycle())
    )
    for module, attribute in (
        (ingestion, "init_db"),
        (ingestion, "ingest_nhl_rosters"),
        (ingestion, "ingest_nhl_stats"),
        (capspace_client, "ingest_current_contracts"),
        (capspace_client, "ingest_historical_contracts"),
        (ingestion, "ingest_schedule"),
    ):
        monkeypatch.setattr(module, attribute, StageOutcome(result={}))


@pytest.mark.parametrize(
    ("today", "season"),
    [
        pytest.param(date(2026, 6, 30), 2025, id="june-30-2026"),
        pytest.param(date(2026, 7, 1), 2026, id="july-1-2026"),
    ],
)
def test_run_date_sets_the_target_and_the_required_seasons(
    today, season, set_run_date, built_options
):
    set_run_date(today)
    ingestion.ingest_moneypuck(UnfetchedSession())
    (options,) = built_options
    assert options.latest_season == season
    assert options.required_seasons() == tuple(range(2008, season + 1))
    assert ingestion.build_moneypuck_options() == options


def test_explicit_season_wins_over_the_run_date(set_run_date, built_options):
    set_run_date(date(2027, 7, 1))
    ingestion.ingest_moneypuck(UnfetchedSession(), latest_season=2026)
    (options,) = built_options
    assert options.latest_season == 2026
    assert options.required_seasons() == tuple(range(2008, 2027))
    assert ingestion.build_moneypuck_options(latest_season=2026) == options


@pytest.mark.parametrize(
    "expected_seasons",
    [pytest.param((2009, 2010), id="two-seasons"), pytest.param((), id="none")],
)
def test_explicit_expected_seasons_are_the_required_seasons(
    expected_seasons, set_run_date, built_options
):
    set_run_date(date(2026, 7, 1))
    ingestion.ingest_moneypuck(UnfetchedSession(), expected_seasons=expected_seasons)
    (options,) = built_options
    assert options.required_seasons() == expected_seasons


@pytest.mark.usefixtures("other_stages")
@pytest.mark.parametrize(
    ("arguments", "season"),
    [
        pytest.param({}, 2027, id="from-run-date"),
        pytest.param({"moneypuck_season": 2026}, 2026, id="moneypuck-season"),
    ],
)
def test_run_all_loads_moneypuck_up_to_the_target_season(
    arguments, season, set_run_date, built_options
):
    set_run_date(date(2027, 7, 1))
    ingestion.run_all(**arguments)
    (options,) = built_options
    assert options.latest_season == season
    assert options.required_seasons() == tuple(range(2008, season + 1))
