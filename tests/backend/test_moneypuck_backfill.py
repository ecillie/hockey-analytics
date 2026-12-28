"""A MoneyPuck backfill to an older season leaves newer-season data alone."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.ingestor import ingestion
from app.ingestor.pipeline.domain import PlayerKind
from app.ingestor.pipeline.tests.fakes import MemorySourceClient
from app.ingestor.sources.moneypuck.client import MoneyPuckService
from app.ingestor.sources.moneypuck.persist import PostgresMoneyPuckRepository
from app.ingestor.sources.moneypuck.rules import MoneyPuckOptions
from app.queries.players.selects import PLAYER_IDENTITY

pytestmark = pytest.mark.integration

HEADER = "playerId,season,name,team,position,situation,games_played,icetime\n"
TABLES = {
    PlayerKind.SKATER: "skater_advanced_season_stats",
    PlayerKind.GOALIE: "goalie_advanced_season_stats",
}
# The player in both seasons: (name, team, position, games, ice time).
IN_2025 = ("Old Name", "AAA", "C", 10, 1000)
IN_2026 = ("New Surname", "BBB", "D", 20, 2000)


def line(external_id: str, season: int, values: tuple[str, str, str, int, int]) -> str:
    name, team, position, games, icetime = values
    return f"{external_id},{season},{name},{team},{position},all,{games},{icetime}\n"


def filler(kind: PlayerKind, season: int) -> str:
    """A bystander row, because the service refuses a kind that has no rows."""
    external_id = "8" if kind == PlayerKind.SKATER else "9"
    return line(external_id, season, ("Other Player", "EEE", "C", 1, 100))


@dataclass(slots=True, kw_only=True, frozen=True)
class MoneyPuckFeed:
    """Load one kind's live seasons through a target, as an ingestion run does."""

    directory: Path
    kind: PlayerKind

    def load(self, through: int, live: Mapping[int, str]) -> None:
        files = {kind: self.directory / f"{kind.value}.csv" for kind in PlayerKind}
        for kind, path in files.items():
            path.write_text(HEADER + filler(kind, 2024))
        options = MoneyPuckOptions(
            skater_file=files[PlayerKind.SKATER],
            goalie_file=files[PlayerKind.GOALIE],
            latest_season=through,
            expected_seasons=(),
            minimum_rows_per_kind=0,
        )
        csv_files = {
            url: HEADER
            + filler(kind, season)
            + (live[season] if kind == self.kind else "")
            for kind in PlayerKind
            for season, url in zip(
                range(2025, through + 1), options.current_urls(kind), strict=True
            )
        }
        MoneyPuckService(
            client=MemorySourceClient(csv_files=csv_files),
            repository=PostgresMoneyPuckRepository(
                transaction=ingestion.open_database_connection_transaction
            ),
            options=options,
        ).ingest()


@pytest.fixture(params=list(PlayerKind))
def kind(request) -> PlayerKind:
    return request.param


@pytest.fixture
def feed(migrated_database, tmp_path, kind) -> MoneyPuckFeed:
    return MoneyPuckFeed(directory=tmp_path, kind=kind)


def live_files() -> dict[int, str]:
    """Player 1 changes between seasons; player 3 appears in 2026 only."""
    return {
        2025: line("1", 2025, IN_2025),
        2026: line("1", 2026, IN_2026)
        + line("3", 2026, ("Only Later", "CCC", "R", 5, 500)),
    }


def find_player(database: Engine, external_id: str) -> int:
    query = """
        SELECT links.player_id
        FROM player_external_ids links
        JOIN data_sources sources ON sources.id = links.source_id
        WHERE sources.code = 'moneypuck' AND links.external_id = :external_id
    """
    with database.connect() as connection:
        return connection.execute(
            text(query), {"external_id": external_id}
        ).scalar_one()


def seen_identity(database: Engine, external_id: str) -> dict[str, object]:
    """Return the player's identity and current team as the API selects them."""
    player_id = find_player(database, external_id)
    with database.connect() as connection:
        row = connection.execute(PLAYER_IDENTITY, {"player_id": player_id}).one()
    return dict(row._mapping)


def stored_rows(
    database: Engine, kind: PlayerKind, external_id: str, season: int
) -> list[dict[str, object]]:
    """Return every column of the player's advanced rows in one season."""
    query = f"""
        SELECT stats.*, teams.abbreviation
        FROM {TABLES[kind]} stats
        LEFT JOIN teams ON teams.id = stats.team_id
        WHERE stats.player_id = :player_id AND stats.season_start_year = :season
        ORDER BY stats.id
    """
    values = {"player_id": find_player(database, external_id), "season": season}
    with database.connect() as connection:
        return [dict(row._mapping) for row in connection.execute(text(query), values)]


def add_stints(database: Engine, external_id: str) -> None:
    """Record the team of each stored season, as the NHL stages do."""
    query = """
        INSERT INTO player_team_stints (player_id, season_start_year, team_id)
        SELECT player_id, season_start_year, team_id
        FROM (
            SELECT player_id, season_start_year, team_id
            FROM skater_advanced_season_stats
            UNION
            SELECT player_id, season_start_year, team_id
            FROM goalie_advanced_season_stats
        ) stats
        WHERE player_id = :player_id
    """
    player_id = find_player(database, external_id)
    with database.begin() as connection:
        connection.execute(text(query), {"player_id": player_id})


def test_backfill_keeps_the_newer_identity(migrated_database, feed):
    feed.load(2026, live_files())
    before = seen_identity(migrated_database, "1")

    feed.load(2025, live_files())

    after = seen_identity(migrated_database, "1")
    identity = ("first_name", "last_name", "full_name", "primary_position")
    assert {name: after[name] for name in identity} == {
        name: before[name] for name in identity
    }


def test_player_missing_from_the_newest_file_keeps_the_newer_identity(
    migrated_database, feed
):
    feed.load(2026, live_files())
    before = seen_identity(migrated_database, "1")
    without_player = live_files() | {
        2026: line("3", 2026, ("Only Later", "CCC", "R", 5, 500))
    }

    feed.load(2026, without_player)

    after = seen_identity(migrated_database, "1")
    identity = ("first_name", "last_name", "full_name", "primary_position")
    assert {name: after[name] for name in identity} == {
        name: before[name] for name in identity
    }


def test_backfill_keeps_the_current_team(migrated_database, feed):
    feed.load(2026, live_files())
    add_stints(migrated_database, "1")
    before = seen_identity(migrated_database, "1")
    assert before["abbreviation"] == "BBB"

    feed.load(2025, live_files())

    after = seen_identity(migrated_database, "1")
    team = ("team_id", "abbreviation", "team_name", "team_city", "team_active")
    assert {name: after[name] for name in team} == {name: before[name] for name in team}


def test_backfill_keeps_the_newer_stat_rows(migrated_database, feed, kind):
    feed.load(2026, live_files())
    before = stored_rows(migrated_database, kind, "1", 2026)
    assert [row["abbreviation"] for row in before] == ["BBB"]

    feed.load(2025, live_files())

    assert stored_rows(migrated_database, kind, "1", 2026) == before


def test_backfill_keeps_a_player_of_the_newer_season_only(
    migrated_database, feed, kind
):
    feed.load(2026, live_files())
    add_stints(migrated_database, "3")
    identity = seen_identity(migrated_database, "3")
    rows = stored_rows(migrated_database, kind, "3", 2026)
    assert len(rows) == 1

    feed.load(2025, live_files())

    assert seen_identity(migrated_database, "3") == identity
    assert stored_rows(migrated_database, kind, "3", 2026) == rows


def test_backfill_still_loads_the_older_season(migrated_database, feed, kind):
    feed.load(2026, live_files())
    corrected = live_files() | {
        2025: line("1", 2025, ("Old Name", "AAA", "C", 11, 1100))
    }

    feed.load(2025, corrected)

    rows = stored_rows(migrated_database, kind, "1", 2025)
    assert [(row["abbreviation"], row["games_played"]) for row in rows] == [("AAA", 11)]


def test_later_season_load_still_updates_the_identity(migrated_database, feed, kind):
    feed.load(2025, live_files())

    feed.load(2026, live_files())

    seen = seen_identity(migrated_database, "1")
    position = "G" if kind == PlayerKind.GOALIE else "D"
    assert (seen["full_name"], seen["primary_position"]) == ("New Surname", position)


def test_backfill_still_corrects_a_player_without_a_newer_season(
    migrated_database, feed, kind
):
    feed.load(2026, live_files() | {2025: line("4", 2025, IN_2025)})

    feed.load(2025, {2025: line("4", 2025, IN_2026)})

    seen = seen_identity(migrated_database, "4")
    position = "G" if kind == PlayerKind.GOALIE else "D"
    assert (seen["full_name"], seen["primary_position"]) == ("New Surname", position)
