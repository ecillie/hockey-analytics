"""Golden rows that MoneyPuck ingestion writes to PostgreSQL.

Stored rows are seeded, then the public ingestion entry point runs twice over a
historical CSV file and a current-season CSV for skaters and goalies. After the
seed and after each run, every column of every row in the written tables, plus
the returned summary, must equal the committed recording. Masking and rendering
are those of ``test_nhl_golden_rows``; the start and finish times of an ingestion
run read as ``"set"``.

A normal run only compares. To rewrite the recording from the current code, which
skips the comparison, run this file with ``--record-moneypuck-golden`` and review
the diff.
"""

import csv
import io
import json
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import Connection, Engine, text

from app.db.database import open_database_resources
from app.ingestor import ingestion
from app.ingestor.pipeline.tests.responses import CsvResponse
from app.ingestor.sources.moneypuck.rules import MoneyPuckOptions
from app.util.config import AppEnvironment, DatabaseSettings
from tests.backend.test_nhl_golden_rows import (
    RESET_SQL,
    RowMasker,
    Tables,
    encode,
    lines,
    render,
    seed_player,
    seed_team,
)

pytestmark = pytest.mark.integration

RECORDING_PATH = Path(__file__).parent / "fixtures" / "golden" / "moneypuck_rows.json"
TABLES = (
    "teams",
    "players",
    "player_external_ids",
    "player_team_stints",
    "skater_advanced_season_stats",
    "goalie_advanced_season_stats",
    "ingestion_runs",
)

# The feed's metric columns: whole-number counts, then fractional rates.
SKATER_COUNTS = (
    "shifts",
    "I_F_points",
    "I_F_goals",
    "I_F_primaryAssists",
    "I_F_secondaryAssists",
    "I_F_shotsOnGoal",
    "I_F_unblockedShotAttempts",
    "shotsBlockedByPlayer",
    "I_F_takeaways",
    "I_F_giveaways",
    "penalties",
    "penaltiesDrawn",
    "I_F_oZoneShiftStarts",
    "I_F_dZoneShiftStarts",
    "I_F_neutralZoneShiftStarts",
)
SKATER_RATES = ("gameScore", "I_F_xGoals", "onIce_xGoalsPercentage")
GOALIE_COUNTS = (
    "goals",
    "unblocked_shot_attempts",
    "blocked_shot_attempts",
    "rebounds",
    "freeze",
    "ongoal",
    "lowDangerShots",
    "mediumDangerShots",
    "highDangerShots",
    "lowDangerGoals",
    "mediumDangerGoals",
    "highDangerGoals",
)
GOALIE_RATES = (
    "xGoals",
    "xRebounds",
    "xFreeze",
    "xOnGoal",
    "flurryAdjustedxGoals",
    "lowDangerxGoals",
    "mediumDangerxGoals",
    "highDangerxGoals",
)

type CsvRow = dict[str, str]


def puck_row(
    counts: tuple[str, ...],
    rates: tuple[str, ...],
    player_id: str,
    season: int,
    name: str,
    team: str,
    base: int,
    position: str,
    situation: str,
) -> CsvRow:
    """Every metric differs within a row, so swapped columns show."""
    metrics = (*counts, *rates)
    values = {column: base + offset for offset, column in enumerate(metrics, 1)}
    return {
        "playerId": player_id,
        "season": str(season),
        "name": name,
        "team": team,
        "position": position,
        "situation": situation,
        "games_played": f"{base}.0",
        "icetime": f"{base * 60}.5",
        **{column: f"{values[column]}.0" for column in counts},
        **{column: str(values[column] / 64) for column in rates},
        # Columns with no table column of their own reach extra_metrics only.
        "iceTimeRank": str(base + 90),
        "lineNote": "top line",
    }


def skater(
    player_id: str,
    season: int,
    name: str,
    team: str,
    base: int,
    *,
    position: str = "C",
    situation: str = "all",
) -> CsvRow:
    return puck_row(
        SKATER_COUNTS,
        SKATER_RATES,
        player_id,
        season,
        name,
        team,
        base,
        position,
        situation,
    )


def goalie(
    player_id: str,
    season: int,
    name: str,
    team: str,
    base: int,
    *,
    situation: str = "all",
) -> CsvRow:
    return puck_row(
        GOALIE_COUNTS,
        GOALIE_RATES,
        player_id,
        season,
        name,
        team,
        base,
        "G",
        situation,
    )


HISTORICAL_SKATERS = (
    skater("1001", 2023, "Old Spelling", "AAA", 10),
    skater("1001", 2024, "Middle Spelling", "L.A", 20),
    skater("1001", 2024, "Middle Spelling", "L.A", 30, situation="5on5"),
    # The latest season comes first, so "the last row wins" stores the older one.
    skater("1006", 2024, "Newer Name", "N.J", 40, position="R"),
    skater("1006", 2023, "Older Name", "T.B", 50, position="L"),
    skater("1002", 2024, "Nhl Only", "S.J", 60, position="D"),
    skater("1005", 2024, "Split Identity", "", 70),
    # The same grain as a current-season row, which has to win.
    skater("1001", 2025, "Historical Copy", "AAA", 80),
)
HISTORICAL_GOALIES = (
    goalie("2001", 2023, "Old Goalie", "AAA", 10),
    goalie("2001", 2024, "Linked Goalie", "L.A", 20),
    goalie("2001", 2024, "Linked Goalie", "L.A", 30, situation="4on5"),
    goalie("2002", 2024, "Nhl Goalie", "BBB", 40),
)

FIRST_SKATERS = (
    skater("1001", 2025, "Multi Season", "AAA", 100),
    skater("1003", 2025, "New Skater", "BBB", 110, position="R"),
    # The same player, season, team and situation once normalized: this one wins.
    skater("1003.0", 2025, "New Skater", " bbb ", 120, position="R"),
    skater("1002", 2025, "Nhl Only", "", 130, position="")
    | {"shifts": "", "gameScore": "NA", "I_F_points": "N/A", "I_F_xGoals": ""},
    skater("1007", 2025, "Quoted, Comma", "TOT", 140, position="W")
    | {"penalties": "NA"},
)
FIRST_GOALIES = (
    goalie("2001", 2025, "Linked Goalie", "AAA", 100),
    goalie("2002", 2025, "Nhl Goalie", "", 110)
    | {"xGoals": "", "goals": "NA", "ongoal": "", "freeze": "N/A"},
    goalie("2003", 2025, "New Goalie", "T.B", 120),
    goalie("2003", 2025, "New Goalie", "T.B", 130),
)

# 1007 is no longer sent and 1008 is new.
CHANGED_SKATERS = (
    skater("1001", 2025, "Multi Renamed", "AAA", 200, position="L"),
    skater("1003", 2025, "New Skater", "BBB", 210, position=""),
    skater("1002", 2025, "Nhl Renamed", "AAA", 230),
    skater("1008", 2025, "Second Run", "LAK", 250),
)
CHANGED_GOALIES = (
    goalie("2001", 2025, "Linked Goalie", "AAA", 200) | {"xRebounds": "NA"},
    goalie("2002", 2025, "Nhl Goalie", "", 210),
    goalie("2003", 2025, "New Goalie", "T.B", 220),
)

RUNS = (
    ("first", FIRST_SKATERS, FIRST_GOALIES),
    ("changed", CHANGED_SKATERS, CHANGED_GOALIES),
)


@dataclass(slots=True, kw_only=True, frozen=True)
class CurrentSeasonSession:
    """The only substitute: MoneyPuck's two current-season downloads."""

    skaters: str
    goalies: str

    def get(self, url, timeout, params=None) -> CsvResponse:
        body = self.skaters if url.endswith("/skaters.csv") else self.goalies
        return CsvResponse(text=body)


def csv_text(rows: tuple[CsvRow, ...]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def write_historical_files(directory: Path) -> MoneyPuckOptions:
    """Saved files start with a byte order mark, as spreadsheet exports do."""
    options = MoneyPuckOptions(
        skater_file=directory / "skaters.csv",
        goalie_file=directory / "goalies.csv",
        expected_seasons=(2023, 2024, 2025),
        minimum_rows_per_kind=1,
        maximum_duplicate_ratio=0.5,
    )
    options.skater_file.write_text(csv_text(HISTORICAL_SKATERS), encoding="utf-8-sig")
    options.goalie_file.write_text(csv_text(HISTORICAL_GOALIES), encoding="utf-8-sig")
    return options


def seed_moneypuck(connection: Connection) -> None:
    seed_team(connection, "AAA", "Kept Name", 10)
    seed_team(connection, "LAK", "Stored Kings", 26)
    seed_player(connection, "PuckLinked", ("moneypuck", "1001"), slug="kept-slug")
    seed_player(connection, "NhlOnly", ("nhl", "1002"), slug="nhl-slug")
    # The MoneyPuck link comes first, so a lookup that ignores the source takes
    # the NHL one.
    seed_player(connection, "PuckSide", ("moneypuck", "1005"))
    seed_player(connection, "NhlSide", ("nhl", "1005"))
    seed_player(connection, "PuckGoalie", ("moneypuck", "2001"))
    seed_player(connection, "NhlGoalie", ("nhl", "2002"))
    seed_player(connection, "Bystander", ("moneypuck", "9999"))


def read_tables(connection: Connection) -> Tables:
    tables = {
        table: [
            dict(row)
            for row in connection.execute(text(f"SELECT * FROM {table}")).mappings()
        ]
        for table in TABLES
    }
    # A run is stamped by its own transactions; only whether it is stamped counts.
    for row in tables["ingestion_runs"]:
        for column in ("started_at", "finished_at"):
            if row[column] is not None:
                row[column] = "set"
    return tables


def capture(engine: Engine, directory: Path) -> dict[str, dict[str, object]]:
    """Seed, run both ingestions, and mask what each one left behind."""
    options = write_historical_files(directory)
    with engine.begin() as connection:
        seed_moneypuck(connection)
    with engine.connect() as connection:
        masker = RowMasker(
            source_codes={
                row.id: row.code
                for row in connection.execute(text("SELECT id, code FROM data_sources"))
            },
            seed_run_id=None,
        )
        seeded = masker.mask("seed", read_tables(connection))
    captured: dict[str, dict[str, object]] = {"seed": {"summary": None, "rows": seeded}}
    for run, skaters, goalies in RUNS:
        session = CurrentSeasonSession(
            skaters=csv_text(skaters), goalies=csv_text(goalies)
        )
        summary = ingestion.ingest_moneypuck(session, options=options)
        with engine.connect() as connection:
            tables = read_tables(connection)
        captured[run] = {"summary": summary, "rows": masker.mask(run, tables)}
    return captured


@pytest.fixture
def moneypuck_database(
    disposable_database_url, monkeypatch, tmp_path
) -> Generator[Engine]:
    """Empty application tables; they are emptied again after."""
    # The run lands its files through its own database connection and store.
    for name in ("DATABASE_URL", "DEV_DATABASE_URL"):
        monkeypatch.setenv(name, disposable_database_url)
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.delenv("TRADEVALUE_STORAGE_BACKEND", raising=False)
    monkeypatch.setenv("TRADEVALUE_STORAGE_ROOT", str(tmp_path))
    # Without index scans an unordered lookup returns the row seeded first, so a
    # lookup that loses the source picks the NHL link over the MoneyPuck one.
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
        try:
            yield engine
        finally:
            with engine.begin() as connection:
                connection.execute(text(RESET_SQL))


def load_recording() -> dict[str, dict[str, object]]:
    return json.loads(RECORDING_PATH.read_text())


def test_moneypuck_rows_match_recording(moneypuck_database, tmp_path, request):
    captured = capture(moneypuck_database, tmp_path)
    if request.config.getoption("--record-moneypuck-golden"):
        RECORDING_PATH.write_text(render(captured) + "\n")
        raise pytest.skip.Exception(
            "recorded golden rows; rerun without --record-moneypuck-golden"
        )
    recorded = load_recording()
    assert list(captured) == list(recorded)
    for run, observed in captured.items():
        assert encode(observed["summary"]) == encode(recorded[run]["summary"]), run
        written, expected = lines(observed), lines(recorded[run])
        assert written.keys() == expected.keys(), run
        for table in written:
            assert written[table] == expected[table], f"{run}: {table}"


@pytest.mark.parametrize(
    "table",
    [
        "teams",
        "players",
        "skater_advanced_season_stats",
        "goalie_advanced_season_stats",
    ],
)
def test_moneypuck_recording_holds_new_and_updated_rows(table):
    """A re-recording that no longer inserts and updates would pin too little."""
    rows = load_recording()["changed"]["rows"]
    assert isinstance(rows, dict)
    written = [(row["created_at"], row["updated_at"]) for row in rows[table]]
    assert any(created != "seed" for created, _ in written), "no new row"
    assert any(updated != created for created, updated in written), "no updated row"
