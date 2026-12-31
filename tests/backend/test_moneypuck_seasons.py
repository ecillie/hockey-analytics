"""MoneyPuck fetches one live file per season up to its target and requires each."""

from collections.abc import Mapping
from dataclasses import dataclass
import json
import logging
from pathlib import Path

import pytest
import requests

from app.ingestor.pipeline.domain import PlayerKind
from app.ingestor.pipeline.errors import (
    PayloadViolation,
    SeasonCoverageViolation,
    SkippedRatioViolation,
)
from app.ingestor.pipeline.tests.fakes import MemorySourceClient
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.sources.moneypuck.client import MoneyPuckService
from app.ingestor.sources.moneypuck.rules import MoneyPuckOptions
from app.ingestor.sources.moneypuck.tests.fakes import (
    MemoryMoneyPuckRepository,
    land_as_new,
)
from app.util.observability.domain import InvocationContext
from app.util.observability.formatting import SafeFormatter

pytestmark = pytest.mark.unit

HEADER = "playerId,season,name,team,position,situation,games_played,icetime\n"
HISTORICAL_SEASONS = tuple(range(2008, 2025))
BOTH_KINDS = [
    pytest.param(PlayerKind.SKATER, id="skaters"),
    pytest.param(PlayerKind.GOALIE, id="goalies"),
]


def live_url(season: int, kind: PlayerKind) -> str:
    return (
        "https://moneypuck.com/moneypuck/playerData/seasonSummary/"
        f"{season}/regular/{kind.value}s.csv"
    )


def row(player_id: int, season: int, *, games: str = "10") -> str:
    return f"{player_id},{season},Player,AAA,C,all,{games},1200\n"


def season_file(season: int) -> str:
    return HEADER + row(1, season)


def live_files(*seasons: int) -> dict[str, str]:
    """One complete file of each kind for each season, keyed by its live URL."""
    return {
        live_url(season, kind): season_file(season)
        for season in seasons
        for kind in PlayerKind
    }


class NotFoundFiles(dict[str, str]):
    """Live files where an unpublished URL answers as the source client does."""

    def __missing__(self, url: str) -> str:
        response = requests.Response()
        response.status_code = 404
        response.url = url
        raise requests.HTTPError(f"404 Client Error for url: {url}", response=response)


@dataclass(slots=True, kw_only=True, frozen=True)
class Run:
    service: MoneyPuckService
    client: MemorySourceClient
    repository: MemoryMoneyPuckRepository

    def requested(self) -> list[str]:
        return sorted(url for url, _ in self.client.calls)

    def stored_seasons(self, kind: PlayerKind) -> list[int]:
        (snapshot,) = self.repository.snapshots
        return sorted(stored.season for stored in snapshot.rows if stored.kind == kind)


@pytest.fixture
def build_run(tmp_path: Path):
    """Own the historical files (2008 to 2024, both kinds) under tmp_path."""
    historical = HEADER + "".join(row(1, season) for season in HISTORICAL_SEASONS)
    skaters = tmp_path / "skaters.csv"
    goalies = tmp_path / "goalies.csv"
    skaters.write_text(historical, encoding="utf-8", newline="")
    goalies.write_text(historical, encoding="utf-8", newline="")

    def build(
        files: Mapping[str, str],
        *,
        latest_season: int,
        expected_seasons: tuple[int, ...] | None = None,
        context: IngestionContext | None = None,
    ) -> Run:
        options = MoneyPuckOptions(
            skater_file=skaters,
            goalie_file=goalies,
            latest_season=latest_season,
            expected_seasons=expected_seasons,
            minimum_rows_per_kind=0,
            # Duplicates are another rule; these files repeat rows on purpose.
            maximum_duplicate_ratio=1.0,
        )
        client = MemorySourceClient(csv_files=files)
        repository = MemoryMoneyPuckRepository()
        return Run(
            service=MoneyPuckService(
                client=client,
                repository=repository,
                options=options,
                context=context,
                land=land_as_new,
            ),
            client=client,
            repository=repository,
        )

    return build


@pytest.mark.parametrize(
    ("latest_season", "live_seasons"),
    [
        pytest.param(2025, (2025,), id="target-2025"),
        pytest.param(2026, (2025, 2026), id="target-2026"),
    ],
)
def test_each_live_season_up_to_the_target_is_fetched_once_and_stored(
    build_run, latest_season, live_seasons
):
    run = build_run(live_files(*live_seasons), latest_season=latest_season)

    run.service.ingest()

    assert run.requested() == sorted(
        live_url(season, kind) for season in live_seasons for kind in PlayerKind
    )
    for kind in PlayerKind:
        assert run.stored_seasons(kind) == [*HISTORICAL_SEASONS, *live_seasons]


@pytest.mark.parametrize("kind", BOTH_KINDS)
@pytest.mark.parametrize(
    "absent",
    [
        pytest.param(2025, id="lacks-2025"),
        pytest.param(2026, id="lacks-2026"),
    ],
)
def test_a_live_file_without_its_season_is_refused_by_coverage(build_run, kind, absent):
    # The file answers, but its rows belong to the last historical season.
    files = live_files(2025, 2026) | {live_url(absent, kind): season_file(2024)}
    run = build_run(files, latest_season=2026)

    with pytest.raises(SeasonCoverageViolation) as failure:
        run.service.ingest()

    assert failure.value.seasons == (absent,)
    assert failure.value.source == f"MoneyPuck {kind}"
    assert run.repository.snapshots == []


@pytest.mark.parametrize("kind", BOTH_KINDS)
def test_a_missing_newest_live_file_fails_the_load(build_run, kind):
    files = NotFoundFiles(live_files(2025, 2026))
    newest_url = live_url(2026, kind)
    files.pop(newest_url)
    # Coverage is off, so only the 404 itself can stop the load.
    run = build_run(files, latest_season=2026, expected_seasons=())

    with pytest.raises(requests.HTTPError) as failure:
        run.service.ingest()

    assert failure.value.response.status_code == 404
    assert failure.value.response.url == newest_url
    assert run.repository.snapshots == []


@pytest.mark.parametrize(
    "expected_seasons",
    [
        pytest.param((), id="empty-disables-the-check"),
        pytest.param((2024,), id="narrower-than-the-derived-range"),
    ],
)
def test_passed_expected_seasons_win_over_the_derived_range(
    build_run, expected_seasons
):
    # Neither live season has a row, which the derived range would refuse.
    files = {url: season_file(2024) for url in live_files(2025, 2026)}
    run = build_run(files, latest_season=2026, expected_seasons=expected_seasons)

    run.service.ingest()

    assert len(run.repository.snapshots) == 1


def test_a_passed_season_outside_the_derived_range_is_still_required(build_run):
    run = build_run(
        live_files(2025, 2026), latest_season=2026, expected_seasons=(2007,)
    )

    with pytest.raises(SeasonCoverageViolation) as failure:
        run.service.ingest()

    assert failure.value.seasons == (2007,)
    assert run.repository.snapshots == []


def test_a_live_row_replaces_the_historical_row(build_run):
    files = live_files(2025, 2026)
    files[live_url(2025, PlayerKind.SKATER)] += row(1, 2024, games="42")
    run = build_run(files, latest_season=2026)

    run.service.ingest()

    (snapshot,) = run.repository.snapshots
    (replaced,) = [
        stored
        for stored in snapshot.rows
        if stored.kind == PlayerKind.SKATER and stored.season == 2024
    ]
    assert replaced.metrics[0] == 42


@pytest.mark.parametrize(
    ("bad_season", "origin"),
    [
        pytest.param(2025, "2025", id="bad-2025"),
        pytest.param(2026, "current", id="bad-2026"),
    ],
)
def test_a_bad_live_file_is_not_diluted_by_a_good_one(
    build_run, caplog, bad_season, origin
):
    skaters = PlayerKind.SKATER
    good_season = 2025 if bad_season == 2026 else 2026
    files = live_files(2025, 2026)
    files[live_url(good_season, skaters)] = HEADER + "".join(
        row(player_id, good_season) for player_id in range(1, 201)
    )
    # Half of this file is bad; over both live files it is under one percent.
    files[live_url(bad_season, skaters)] += row(2, bad_season, games="x")
    context = IngestionContext(
        invocation=InvocationContext(
            invocation_id="test", source="moneypuck", started_ns=0
        ),
        source="moneypuck",
        stage="ingest_moneypuck",
    )
    run = build_run(files, latest_season=2026, context=context)

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(SkippedRatioViolation) as failure,
    ):
        run.service.ingest()

    assert failure.value.actual == 0.5
    assert failure.value.source == f"MoneyPuck skater {origin}"
    (warning,) = [
        json.loads(SafeFormatter().format(record).removeprefix("event "))
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert warning["file"] == f"skater.{origin}"
    assert run.repository.snapshots == []


def test_a_malformed_earlier_live_file_is_named_by_its_season(build_run):
    files = live_files(2025, 2026)
    files[live_url(2025, PlayerKind.SKATER)] = HEADER + '1,2025,"Player\n'
    run = build_run(files, latest_season=2026)

    with pytest.raises(PayloadViolation) as failure:
        run.service.ingest()

    assert failure.value.source == "MoneyPuck skater 2025"
    assert run.repository.snapshots == []


def test_each_live_file_may_skip_up_to_the_limit_on_its_own(build_run):
    skaters = PlayerKind.SKATER
    files = live_files(2025, 2026)
    for season in (2025, 2026):
        good = "".join(row(player_id, season) for player_id in range(1, 100))
        files[live_url(season, skaters)] = HEADER + good + row(100, season, games="x")
    run = build_run(files, latest_season=2026)

    summary = run.service.ingest()

    assert summary.counts.records_skipped == 2
