"""Golden rows that NHL rosters, schedule and stats ingestion write to PostgreSQL.

Each scenario seeds rows, then drives the public ingestion entry point several
times over saved feed payloads. After the seed and after every run, every column
of every row in the written tables, plus the returned summary, must equal the
committed recording. ``seasons`` is reference data, so only the rows a scenario
adds or changes are recorded.

Generated values are masked without hiding whether they were written:

- a row id or write timestamp reads as the run that first produced it, so
  ``"updated_at": "changed"`` means the "changed" run wrote that column;
- ``player_id``, ``team_id`` and ``source_id`` read as the player's external ids,
  the team abbreviation and the source code.

Rows are sorted by content. A normal run only compares. To rewrite the
recordings from the current code, which skips the comparisons, run this file
with ``--record-nhl-golden`` and review the diff.
"""

import json
import re
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path

import pytest
from sqlalchemy import Connection, Engine, MetaData, Table, text

from app.db.database import open_database_resources
from app.ingestor import ingestion
from app.ingestor.pipeline.domain import PlayerKind, select_stat_layout
from app.ingestor.pipeline.landing import force_reload
from app.ingestor.pipeline.tests.responses import CsvResponse, build_json_response
from app.util.config import AppEnvironment, DatabaseSettings

pytestmark = pytest.mark.integration

RECORDINGS_PATH = Path(__file__).parent / "fixtures" / "golden" / "nhl_rows.json"
RESET_SQL = "TRUNCATE teams, players, ingestion_runs RESTART IDENTITY CASCADE"
# The migration seeds no such season, so ingesting it has to insert one.
NEW_SEASON = 2101
TABLES = (
    "seasons",
    "teams",
    "players",
    "player_external_ids",
    "player_team_stints",
    "games",
    *(select_stat_layout(kind, advanced=False).table for kind in PlayerKind),
)
WRITE_TIMESTAMPS = frozenset(
    {"created_at", "updated_at", "last_synced_at", "roster_status_updated_at"}
)
TEAM_COLUMNS = frozenset({"team_id", "away_team_id", "home_team_id"})

type Row = dict[str, object]
type Tables = dict[str, list[Row]]
type Ingest = Callable[[], Mapping[str, object]]


@dataclass(slots=True, kw_only=True, frozen=True)
class Scenario:
    id: str
    seed: Callable[[Connection], None]
    runs: tuple[tuple[str, Ingest], ...]


@dataclass(slots=True, kw_only=True)
class RowMasker:
    """Replaces generated values with stable names, remembering earlier runs."""

    source_codes: dict[object, str]
    seed_run_id: int | None
    times: dict[datetime, str] = field(default_factory=dict)
    row_ids: dict[tuple[str, object], str] = field(default_factory=dict)

    def mask(self, run: str, tables: Tables) -> Tables:
        written = sorted(
            {
                value
                for rows in tables.values()
                for row in rows
                for column, value in row.items()
                if column in WRITE_TIMESTAMPS
                and isinstance(value, datetime)
                and value not in self.times
            }
        )
        # One run is one transaction, so a second new timestamp is itself a change.
        for position, value in enumerate(written, start=1):
            self.times[value] = run if position == 1 else f"{run}#{position}"
        for table, rows in tables.items():
            for row in rows:
                if "id" in row:
                    self.row_ids.setdefault((table, row["id"]), run)
        teams = {row["id"]: row["abbreviation"] for row in tables["teams"]}
        links: dict[object, list[str]] = {}
        for row in tables["player_external_ids"]:
            code = self.source_codes[row["source_id"]]
            links.setdefault(row["player_id"], []).append(
                f"{code}:{row['external_id']}"
            )
        players = {
            row["id"]: ",".join(sorted(links.get(row["id"], ["unlinked"])))
            for row in tables["players"]
        }
        return {
            table: sorted(
                (self.mask_row(table, row, teams, players) for row in rows),
                key=encode,
            )
            for table, rows in tables.items()
        }

    def mask_row(
        self,
        table: str,
        row: Row,
        teams: Mapping[object, object],
        players: Mapping[object, str],
    ) -> Row:
        masked: Row = {}
        for column, value in row.items():
            if value is None:
                masked[column] = None
            elif column == "id":
                masked[column] = (
                    players[value] if table == "players" else self.row_ids[table, value]
                )
            elif column == "player_id":
                masked[column] = players[value]
            elif column in TEAM_COLUMNS:
                masked[column] = teams[value]
            elif column == "source_id":
                masked[column] = self.source_codes[value]
            elif column == "ingestion_run_id":
                masked[column] = "seed-run" if value == self.seed_run_id else "run"
            elif column in WRITE_TIMESTAMPS and isinstance(value, datetime):
                masked[column] = self.times[value]
            elif isinstance(value, datetime):
                masked[column] = value.astimezone(UTC).isoformat()
            elif isinstance(value, date):
                masked[column] = value.isoformat()
            else:
                masked[column] = value
        return masked


def encode(value: object) -> str:
    return json.dumps(value, sort_keys=True)


def render(value: object, indent: str = "") -> str:
    """JSON with one row or summary per line, so a changed value is one diff line."""
    inner = indent + " "
    if isinstance(value, dict) and any(
        isinstance(item, dict | list) for item in value.values()
    ):
        body = ",\n".join(
            f"{inner}{json.dumps(key)}: {render(item, inner)}"
            for key, item in value.items()
        )
        return f"{{\n{body}\n{indent}}}"
    if isinstance(value, list) and len(value) > 0:
        body = ",\n".join(f"{inner}{render(item, inner)}" for item in value)
        return f"[\n{body}\n{indent}]"
    return encode(value)


def source_id(connection: Connection, code: str) -> int:
    return connection.execute(
        text("SELECT id FROM data_sources WHERE code=:code"), {"code": code}
    ).scalar_one()


def seed_team(
    connection: Connection, abbreviation: str, name: str, nhl_id: int
) -> None:
    connection.execute(
        text(
            """INSERT INTO teams
                   (abbreviation,name,city,nhl_team_id,nhl_franchise_id,active)
               VALUES (:abbreviation,:name,:city,:nhl_id,:franchise_id,FALSE)"""
        ),
        {
            "abbreviation": abbreviation,
            "name": name,
            "city": f"{name} City",
            "nhl_id": nhl_id,
            "franchise_id": nhl_id + 100,
        },
    )


def seed_player(
    connection: Connection,
    first_name: str,
    *links: tuple[str, str],
    slug: str | None = None,
) -> int:
    """A player with every optional field filled, so a lost value shows."""
    player_id = connection.execute(
        text(
            """INSERT INTO players (first_name,last_name,birth_date,primary_position,
                   shoots_catches,nationality,active,roster_status)
               VALUES (:first_name,'Stored','1990-01-02','D','R','SWE',FALSE,'LTIR')
               RETURNING id"""
        ),
        {"first_name": first_name},
    ).scalar_one()
    for code, external_id in links:
        connection.execute(
            text(
                """INSERT INTO player_external_ids
                       (player_id,source_id,external_id,source_slug,source_name)
                   VALUES (:player_id,:source_id,:external_id,:slug,:name)"""
            ),
            {
                "player_id": player_id,
                "source_id": source_id(connection, code),
                "external_id": external_id,
                "slug": slug,
                "name": f"{first_name} Stored",
            },
        )
    return player_id


def seed_stint(
    connection: Connection,
    player_id: int,
    abbreviation: str,
    *,
    joined_on: date | None = None,
) -> None:
    connection.execute(
        text(
            """INSERT INTO player_team_stints
                   (player_id,season_start_year,team_id,joined_on,roster_status)
               SELECT :player_id,2025,id,:joined_on,'MINORS'
               FROM teams WHERE abbreviation=:abbreviation"""
        ),
        {
            "player_id": player_id,
            "abbreviation": abbreviation,
            "joined_on": joined_on,
        },
    )


# Rosters


@dataclass(slots=True, kw_only=True, frozen=True)
class RosterSession:
    """Standings and current rosters; a team's groups are F, D and G."""

    standings: tuple[Row, ...]
    rosters: Mapping[str, tuple[list[Row], list[Row], list[Row]]]

    def get(self, url, timeout, params=None) -> CsvResponse:
        if url.endswith("/standings/now"):
            return build_json_response({"standings": list(self.standings)})
        forwards, defensemen, goalies = self.rosters[url.split("/")[-2]]
        return build_json_response(
            {"forwards": forwards, "defensemen": defensemen, "goalies": goalies}
        )


def standing(
    abbreviation: str, name: str | None = None, city: str | None = None
) -> Row:
    return {
        "teamAbbrev": {"default": abbreviation},
        "teamName": None if name is None else {"default": name},
        "placeName": None if city is None else {"default": city},
    }


def skater(
    player_id: int,
    first: str | None,
    last: str | None,
    *,
    born: str | None = None,
    position: str | None = None,
    shoots: str | None = None,
    country: str | None = None,
) -> Row:
    """A roster entry; an omitted optional field is absent from the feed."""
    return {
        "id": player_id,
        "firstName": None if first is None else {"default": first},
        "lastName": None if last is None else {"default": last},
        "birthDate": born,
        "positionCode": position,
        "shootsCatches": shoots,
        "birthCountry": country,
    }


FIRST_ROSTERS = RosterSession(
    standings=(
        standing("EQA", "EQA"),
        standing("REN", "New Name", "New Town"),
        standing("FRS", "Fresh Team", "Fresh City"),
        standing("BRE"),
    ),
    rosters={
        "EQA": (
            [
                skater(
                    101,
                    "Money",
                    "Updated",
                    born="1991-02-03",
                    position="C",
                    shoots="L",
                    country="can",
                ),
                skater(102, "Money", "Sparse"),
                skater(
                    301,
                    "Brand",
                    "Van New",
                    born="2001-03-04",
                    position="L",
                    shoots="L",
                    country="FIN",
                ),
            ],
            [skater(201, "Nhl", "Sparse"), skater(203, None, None)],
            [skater(302, "Solo", None)],
        ),
        "REN": (
            [
                skater(
                    202,
                    "Nhl",
                    "Changed",
                    born="1992-04-05",
                    position="R",
                    shoots="L",
                    country="USA",
                ),
                skater(103, "Both", "Linked", position="C", country="CZE"),
                skater(104, "Split", "Identity", position="C", country="SVK"),
            ],
            [skater(303, None, None)],
            [],
        ),
        "FRS": ([], [], [skater(304, "Fresh", "Goalie", country=" deu ")]),
        "BRE": ([skater(301, "Brand", "Twice", position="R")], [], []),
    },
)

CHANGED_ROSTERS = RosterSession(
    standings=(
        standing("EQA", "Equal Renamed", "Equal Town"),
        standing("REN", ""),
        standing("FRS", "Fresher Team", "Fresher City"),
        standing("BRE", "Bravo", "Bravo City"),
    ),
    rosters={
        "EQA": (
            [
                skater(
                    101,
                    "Money",
                    "Again",
                    born="1993-05-06",
                    position="R",
                    shoots="R",
                    country="USA",
                ),
                skater(
                    102,
                    "Money",
                    "Filled",
                    born="1994-06-07",
                    position="D",
                    shoots="R",
                    country="NOR",
                ),
                skater(301, "Brand", "Renamed", position="D"),
            ],
            [
                skater(
                    201,
                    "Nhl",
                    "Filled",
                    born="1995-07-08",
                    position="D",
                    shoots="L",
                    country="DNK",
                )
            ],
            [skater(302, "Solo", "Surname")],
        ),
        "REN": (
            [skater(103, "Both", "Renamed"), skater(104, None, None)],
            [skater(303, "Now", "Named")],
            [],
        ),
        "FRS": (
            [skater(202, "Nhl", None), skater(305, "Late", "Arrival")],
            [],
            [skater(304, "Fresh", "Keeper")],
        ),
        "BRE": ([], [], []),
    },
)


def seed_rosters(connection: Connection) -> None:
    seed_team(connection, "EQA", "Kept Name", 10)
    seed_team(connection, "REN", "Old Name", 11)
    seed_player(connection, "PuckFull", ("moneypuck", "101"))
    seed_player(connection, "PuckSparse", ("moneypuck", "102"))
    seed_player(
        connection, "Both", ("moneypuck", "103"), ("nhl", "103"), slug="kept-slug"
    )
    seed_player(connection, "PuckSide", ("moneypuck", "104"))
    seed_player(connection, "NhlSide", ("nhl", "104"))
    moved = seed_player(connection, "NhlSparse", ("nhl", "201"), slug="stored-slug")
    stayed = seed_player(connection, "NhlChanged", ("nhl", "202"))
    seed_player(connection, "NhlNameless", ("nhl", "203"))
    seed_stint(connection, moved, "EQA", joined_on=date(2025, 7, 1))
    seed_stint(connection, stayed, "REN")


def ingest_rosters(session: RosterSession, season: int) -> Ingest:
    """Persist every run: an unchanged set would otherwise be skipped."""

    def ingest() -> Mapping[str, object]:
        with force_reload(True):
            return ingestion.ingest_nhl_rosters(
                session,
                minimum_teams=1,
                minimum_active_players=1,
                season_start_year=season,
            )

    return ingest


# Schedule


@dataclass(slots=True, kw_only=True, frozen=True)
class SchedulePageSession:
    days: Mapping[str, list[Row]]

    def get(self, url, timeout, params=None) -> CsvResponse:
        return build_json_response(
            {
                "gameWeek": [
                    {"date": day, "games": games} for day, games in self.days.items()
                ],
                "nextStartDate": None,
            }
        )


def game(
    game_id: int,
    away: str,
    home: str,
    *,
    score: tuple[int, int] | None = None,
    venue: str | None = None,
    state: str | None = None,
    start: str | None = None,
    game_type: int = 2,
) -> Row:
    away_score, home_score = (None, None) if score is None else score
    return {
        "id": game_id,
        "gameType": game_type,
        "awayTeam": {"abbrev": away, "score": away_score},
        "homeTeam": {"abbrev": home, "score": home_score},
        "venue": None if venue is None else {"default": venue},
        "gameState": state,
        "startTimeUTC": start,
    }


FIRST_SCHEDULE = SchedulePageSession(
    days={
        "2025-10-01": [
            game(2025020001, "EQA", "BBB", score=(9, 9), state="LIVE"),
            game(
                2025020001,
                "EQA",
                "BBB",
                score=(2, 3),
                venue="Arena One",
                state="FINAL",
                start="2025-10-01T23:00:00Z",
            ),
            game(2025020002, "CCC", "DDD"),
            game(2025010001, "PRE", "SEA", game_type=1),
        ],
        "2025-10-02": [
            game(
                2025020003,
                "BBB",
                "CCC",
                score=(4, 1),
                venue="Arena Three",
                state="FINAL",
                start="2025-10-02T19:00:00-04:00",
            ),
            game(
                2025020009,
                "BBB",
                "DDD",
                score=(5, 6),
                venue="Arena Nine",
                state="FINAL",
                start="2025-10-02T23:00:00Z",
            ),
        ],
    }
)

CHANGED_SCHEDULE = SchedulePageSession(
    days={
        "2025-11-05": [
            game(
                2025020001,
                "BBB",
                "EQA",
                score=(7, 8),
                venue="Moved Arena",
                state="OFF",
                start="2025-11-05T01:00:00Z",
            ),
            game(
                2025020002,
                "CCC",
                "DDD",
                score=(1, 0),
                venue="Late Arena",
                state="FINAL",
                start="2025-11-05T02:00:00Z",
            ),
            game(2025020003, "BBB", "CCC"),
            game(2025020004, "DDD", "EQA", venue="Arena Four", state="FUT"),
        ]
    }
)


def seed_schedule(connection: Connection) -> None:
    seed_team(connection, "EQA", "Kept Name", 10)
    seed_team(connection, "OLD", "Old Name", 11)
    connection.execute(
        text(
            """INSERT INTO games (nhl_game_id,season_start_year,game_type,game_date,
                   away_team_id,home_team_id,venue,game_state)
               SELECT 2025020009,2024,3,'2024-01-01',a.id,h.id,'Seed Arena','FUT'
               FROM teams a, teams h
               WHERE a.abbreviation='EQA' AND h.abbreviation='OLD'"""
        )
    )


def ingest_games(session: SchedulePageSession) -> Ingest:
    """Persist every run: an unchanged set would otherwise be skipped."""

    def ingest() -> Mapping[str, object]:
        with force_reload(True):
            return ingestion.ingest_schedule(session, 2025, minimum_games=1)

    return ingest


# Stats

# Name, position and handedness come from whichever of a player's pages finishes
# first, so each player carries one profile across every page of a run.
PROFILES: dict[int, Row] = {
    1001: {"skaterFullName": "Regular Skater", "positionCode": "C"},
    1002: {"skaterFullName": "Multi Team Skater", "positionCode": "R"},
    1003: {"skaterFullName": "Puck Linked", "positionCode": "L"},
    1004: {"skaterFullName": "Nhl Linked", "positionCode": "D"},
    1005: {"skaterFullName": "Split Identity", "positionCode": "C"},
    1006: {"skaterFullName": "Traded Skater", "positionCode": "D"},
    1007: {"lastName": "Mononym"},
    1008: {"skaterFullName": "Playoff Only", "positionCode": "C"},
    1009: {"skaterFullName": "Late Skater", "positionCode": "L"},
    2001: {"goalieFullName": "Regular Goalie", "shootsCatches": "L"},
    2002: {"goalieFullName": "Multi Goalie", "shootsCatches": "R"},
}


def skater_row(player_id: int, teams: str | None, base: int) -> Row:
    """Every metric differs within a row, so swapped columns show."""
    return {
        "playerId": player_id,
        "shootsCatches": "L",
        **PROFILES[player_id],
        "teamAbbrevs": teams,
        "gamesPlayed": base + 10,
        "goals": base + 1,
        "assists": base + 2,
        "points": 2 * base + 3,
        "plusMinus": -(base + 3),
        "penaltyMinutes": base + 4,
        "ppGoals": base + 5,
        "ppPoints": base + 6,
        "shGoals": base + 7,
        "shots": base + 40,
        "shootingPct": (base + 1) / 1024,
    }


def goalie_row(player_id: int, teams: str, base: int) -> Row:
    return {
        "playerId": player_id,
        **PROFILES[player_id],
        "teamAbbrevs": teams,
        "gamesPlayed": base + 10,
        "wins": base + 1,
        "losses": base + 2,
        "otLosses": base + 3,
        "shotsAgainst": base * 9,
        "saves": base * 8,
        "savePct": (base * 8) / 1024,
        "goalsAgainst": base,
        "goalsAgainstAverage": (base + 5) / 16,
        "shutouts": base + 6,
        "timeOnIce": base * 601,
    }


@dataclass(slots=True, kw_only=True, frozen=True)
class StatsSession:
    """Rows per (kind, season, game type), served in the requested pages."""

    pages: Mapping[tuple[str, int, int], list[Row]]

    def get(self, url, timeout, params=None) -> CsvResponse:
        assert params is not None
        query = re.match(r"gameTypeId=(\d) and seasonId<=(\d{4})", params["cayenneExp"])
        assert query is not None
        kind = "skater" if "/skater/" in url else "goalie"
        rows = self.pages[kind, int(query[2]), int(query[1])]
        start = params["start"]
        return build_json_response({"data": rows[start : start + params["limit"]]})


FIRST_STATS = StatsSession(
    pages={
        ("skater", 2024, 2): [skater_row(1001, "EQA", 50)],
        ("skater", 2024, 3): [skater_row(1001, "EQA", 55)],
        ("skater", 2025, 2): [
            skater_row(1001, "AAA", 60),
            skater_row(1001, "AAA", 65),
            skater_row(1002, "AAA,BBB", 70),
            skater_row(1003, "EQA", 75),
            skater_row(1004, "EQA", 80),
            skater_row(1005, "AAA", 85),
            skater_row(1006, "AAA", 90),
            skater_row(1006, "BBB", 95),
            skater_row(1007, None, 100),
        ],
        ("skater", 2025, 3): [
            skater_row(1001, "AAA", 105),
            skater_row(1004, "AAA,EQA", 110),
            skater_row(1008, "BBB", 115),
        ],
        ("goalie", 2024, 2): [goalie_row(2001, "EQA", 50)],
        ("goalie", 2024, 3): [goalie_row(2001, "EQA", 55)],
        ("goalie", 2025, 2): [
            goalie_row(2001, "AAA", 60),
            goalie_row(2002, "AAA,BBB", 70),
        ],
        ("goalie", 2025, 3): [goalie_row(2001, "AAA", 80)],
    }
)

RENAMED_SKATER = {"skaterFullName": "Renamed Skater", "positionCode": "D"}

CHANGED_STATS = StatsSession(
    pages={
        ("skater", 2024, 2): [skater_row(1001, "EQA", 150) | RENAMED_SKATER],
        ("skater", 2024, 3): [skater_row(1001, "EQA", 155) | RENAMED_SKATER],
        ("skater", 2025, 2): [
            skater_row(1001, "BBB", 160)
            | RENAMED_SKATER
            | {"shots": None, "shootingPct": None},
            skater_row(1002, "BBB", 170),
            skater_row(1003, "EQA", 175) | {"shots": None, "shootingPct": None},
            skater_row(1004, "EQA", 180),
            skater_row(1005, "AAA", 185),
            skater_row(1006, "AAA", 190),
            skater_row(1009, "AAA", 200),
        ],
        ("skater", 2025, 3): [
            skater_row(1001, "AAA", 205) | RENAMED_SKATER,
            skater_row(1004, "AAA,EQA", 210),
            skater_row(1008, "BBB", 215),
        ],
        ("goalie", 2024, 2): [goalie_row(2001, "EQA", 150)],
        ("goalie", 2024, 3): [goalie_row(2001, "EQA", 155)],
        ("goalie", 2025, 2): [
            goalie_row(2001, "AAA", 160)
            | {"savePct": None, "goalsAgainstAverage": None},
            goalie_row(2002, "AAA,BBB", 170),
        ],
        ("goalie", 2025, 3): [goalie_row(2001, "AAA", 180)],
    }
)


def seed_stat(
    connection: Connection,
    table: str,
    player_id: int,
    *,
    team: str | None,
    game_type: int,
    source: str = "nhl",
) -> None:
    """A stored row with values in every column the upsert may or may not touch."""
    connection.execute(
        text(
            f"""INSERT INTO {table} (player_id,season_start_year,team_id,stat_scope,
                    game_type,source_id,ingestion_run_id,games_played,source_row_hash)
                VALUES (:player_id,2025,
                    (SELECT id FROM teams WHERE abbreviation=:team),
                    :scope,:game_type,:source_id,
                    (SELECT id FROM ingestion_runs WHERE job_name='golden-seed'),
                    999,'seeded-hash')"""
        ),
        {
            "player_id": player_id,
            "team": team,
            "scope": "TOTAL" if team is None else "TEAM",
            "game_type": game_type,
            "source_id": source_id(connection, source),
        },
    )


def seed_stats(connection: Connection) -> None:
    seed_team(connection, "EQA", "Kept Name", 10)
    seed_team(connection, "BBB", "Old Name", 11)
    connection.execute(
        text(
            """INSERT INTO ingestion_runs (source_id,job_name,status)
               VALUES (:source_id,'golden-seed','succeeded')"""
        ),
        {"source_id": source_id(connection, "nhl")},
    )
    multi = seed_player(connection, "Multi", ("nhl", "1002"))
    seed_player(connection, "PuckLinked", ("moneypuck", "1003"))
    linked = seed_player(connection, "NhlLinked", ("nhl", "1004"), slug="stored-slug")
    seed_player(connection, "PuckSide", ("moneypuck", "1005"))
    seed_player(connection, "NhlSide", ("nhl", "1005"))
    goalie = seed_player(connection, "Goalie", ("nhl", "2002"))
    seed_stint(connection, linked, "EQA")
    seed_stint(connection, multi, "BBB", joined_on=date(2025, 7, 1))
    seed_stat(connection, "skater_season_stats", linked, team="EQA", game_type=2)
    seed_stat(connection, "skater_season_stats", linked, team=None, game_type=3)
    seed_stat(
        connection,
        "skater_season_stats",
        linked,
        team="EQA",
        game_type=2,
        source="moneypuck",
    )
    seed_stat(connection, "goalie_season_stats", goalie, team=None, game_type=2)


def ingest_stats(session: StatsSession) -> Ingest:
    """Persist every run: an unchanged set would otherwise be skipped."""

    def ingest() -> Mapping[str, object]:
        with force_reload(True):
            return ingestion.ingest_nhl_stats(session, 2024, 2025)

    return ingest


SCENARIOS = (
    Scenario(
        id="rosters",
        seed=seed_rosters,
        runs=(
            ("first", ingest_rosters(FIRST_ROSTERS, 2025)),
            ("changed", ingest_rosters(CHANGED_ROSTERS, 2025)),
            ("identical", ingest_rosters(CHANGED_ROSTERS, 2025)),
            ("new-season", ingest_rosters(CHANGED_ROSTERS, NEW_SEASON)),
        ),
    ),
    Scenario(
        id="schedule",
        seed=seed_schedule,
        runs=(
            ("first", ingest_games(FIRST_SCHEDULE)),
            ("changed", ingest_games(CHANGED_SCHEDULE)),
            ("identical", ingest_games(CHANGED_SCHEDULE)),
        ),
    ),
    Scenario(
        id="stats",
        seed=seed_stats,
        runs=(
            ("first", ingest_stats(FIRST_STATS)),
            ("changed", ingest_stats(CHANGED_STATS)),
            ("identical", ingest_stats(CHANGED_STATS)),
        ),
    ),
)


@pytest.fixture
def nhl_database(disposable_database_url, monkeypatch, tmp_path) -> Generator[Engine]:
    """Empty application tables and no NEW_SEASON; both are cleared again after."""
    # Stats runs land their responses through their own connection and store.
    for name in ("DATABASE_URL", "DEV_DATABASE_URL"):
        monkeypatch.setenv(name, disposable_database_url)
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.delenv("TRADEVALUE_STORAGE_BACKEND", raising=False)
    monkeypatch.setenv("TRADEVALUE_STORAGE_ROOT", str(tmp_path))
    # Without index scans an unordered lookup returns the row seeded first, so a
    # query that loses its ORDER BY picks the MoneyPuck link over the NHL one.
    monkeypatch.setenv(
        "PGOPTIONS",
        "-c enable_indexscan=off -c enable_indexonlyscan=off -c enable_bitmapscan=off",
    )
    settings = DatabaseSettings(
        environment=AppEnvironment.DEV, database_url=disposable_database_url
    )
    with open_database_resources(settings) as resources:
        engine = resources.engine
        with engine.begin() as connection:
            connection.execute(text(RESET_SQL))
            seasons = Table("seasons", MetaData(), autoload_with=connection)
            is_new = seasons.c.start_year == NEW_SEASON
            removed = [
                dict(row)
                for row in connection.execute(seasons.select().where(is_new)).mappings()
            ]
            connection.execute(seasons.delete().where(is_new))
        try:
            yield engine
        finally:
            with engine.begin() as connection:
                connection.execute(text(RESET_SQL))
                connection.execute(seasons.delete().where(is_new))
                if len(removed) > 0:
                    connection.execute(seasons.insert(), removed)


def read_tables(connection: Connection) -> Tables:
    return {
        table: [
            dict(row)
            for row in connection.execute(text(f"SELECT * FROM {table}")).mappings()
        ]
        for table in TABLES
    }


def capture(engine: Engine, scenario: Scenario) -> dict[str, dict[str, object]]:
    """Seed, run every ingestion, and mask what each one left behind."""
    with engine.begin() as connection:
        scenario.seed(connection)
    with engine.connect() as connection:
        masker = RowMasker(
            source_codes={
                row.id: row.code
                for row in connection.execute(text("SELECT id, code FROM data_sources"))
            },
            seed_run_id=connection.execute(
                text("SELECT max(id) FROM ingestion_runs")
            ).scalar_one(),
        )
        seeded = read_tables(connection)
    reference = {row["start_year"]: row for row in seeded["seasons"]}
    # Migration time, so an untouched season column never reads as written by a run.
    masker.times.update(
        (value, "baseline")
        for row in seeded["seasons"]
        for column, value in row.items()
        if column in WRITE_TIMESTAMPS and isinstance(value, datetime)
    )
    captured: dict[str, dict[str, object]] = {}
    for run, ingest in (("seed", None), *scenario.runs):
        summary = None if ingest is None else dict(ingest())
        with engine.connect() as connection:
            tables = read_tables(connection)
        years = {row["start_year"] for row in tables["seasons"]}
        assert reference.keys() <= years, f"{run} removed a season"
        rows = masker.mask(run, tables)
        rows["seasons"] = [
            row
            for row in rows["seasons"]
            if ingest is not None
            and next(
                raw
                for raw in tables["seasons"]
                if raw["start_year"] == row["start_year"]
            )
            != reference.get(row["start_year"])
        ]
        captured[run] = {"summary": summary, "rows": rows}
    return captured


def load_recordings() -> dict[str, dict[str, dict[str, object]]]:
    return json.loads(RECORDINGS_PATH.read_text())


def record(scenario_id: str, captured: dict[str, dict[str, object]]) -> None:
    recorded = load_recordings() if RECORDINGS_PATH.exists() else {}
    recorded[scenario_id] = captured
    ordered = {
        scenario.id: recorded[scenario.id]
        for scenario in SCENARIOS
        if scenario.id in recorded
    }
    RECORDINGS_PATH.write_text(render(ordered) + "\n")


def lines(run: Mapping[str, object]) -> dict[str, list[str]]:
    """Encoded rows compare by type as well as value, and diff one row a line."""
    rows = run["rows"]
    assert isinstance(rows, dict)
    return {table: [encode(row) for row in rows[table]] for table in rows}


@pytest.mark.parametrize(
    "scenario", SCENARIOS, ids=[scenario.id for scenario in SCENARIOS]
)
def test_written_rows_match_recording(scenario, nhl_database, request):
    captured = capture(nhl_database, scenario)
    if request.config.getoption("--record-nhl-golden"):
        record(scenario.id, captured)
        raise pytest.skip.Exception(
            "recorded golden rows; rerun without --record-nhl-golden"
        )
    recorded = load_recordings()[scenario.id]
    assert list(captured) == list(recorded)
    for run, observed in captured.items():
        assert encode(observed["summary"]) == encode(recorded[run]["summary"]), run
        written, expected = lines(observed), lines(recorded[run])
        assert written.keys() == expected.keys(), run
        for table in written:
            assert written[table] == expected[table], f"{run}: {table}"


@pytest.mark.parametrize(
    ("scenario_id", "table"),
    [
        ("rosters", "teams"),
        ("rosters", "players"),
        ("rosters", "player_external_ids"),
        ("schedule", "teams"),
        ("schedule", "games"),
        ("stats", "teams"),
        ("stats", "player_external_ids"),
        ("stats", "skater_season_stats"),
        ("stats", "goalie_season_stats"),
    ],
)
def test_recording_holds_new_and_updated_rows(scenario_id, table):
    """A re-recording that no longer inserts and updates would pin too little."""
    rows = load_recordings()[scenario_id]["identical"]["rows"]
    assert isinstance(rows, dict)
    written = [(row["created_at"], row["updated_at"]) for row in rows[table]]
    assert any(created != "seed" for created, _ in written), "no new row"
    assert any(updated != created for created, updated in written), "no updated row"


def test_stats_beyond_one_write_batch_are_all_stored(nhl_database):
    """More players than one 1000-row write batch, so a dropped batch shows."""
    skaters = [
        skater_row(1001, "AAA", 60) | {"playerId": player_id}
        for player_id in range(10_000, 11_001)
    ]
    session = StatsSession(
        pages={
            ("skater", 2025, 2): skaters,
            ("skater", 2025, 3): [skater_row(1001, "AAA", 70)],
            ("goalie", 2025, 2): [goalie_row(2001, "AAA", 60)],
            ("goalie", 2025, 3): [goalie_row(2001, "AAA", 70)],
        }
    )
    ingest = partial(ingestion.ingest_nhl_stats, session, 2025, 2025)
    for created, updated in ((1004, 0), (0, 1004)):
        with force_reload(True):
            summary = ingest()
        assert (summary["records_created"], summary["records_updated"]) == (
            created,
            updated,
        )
        assert summary["team_stints"] == 1002
        with nhl_database.connect() as connection:
            tables = read_tables(connection)
        assert len(tables["skater_season_stats"]) == 1002
        assert len(tables["goalie_season_stats"]) == 2
        assert len(tables["player_team_stints"]) == 1002
