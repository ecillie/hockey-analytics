"""What the team-stint backfill plans and inserts, driven through its repair command."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import pytest
from sqlalchemy import Connection, Engine, TextClause, text

from app.db.tooling import backfill_team_stints

pytestmark = pytest.mark.integration

# The team id is the last tie-break, so the three are ordered.
LOW, MID, HIGH = 901, 902, 903
SEASON = 2010

SKATER = "skater_season_stats"
GOALIE = "goalie_season_stats"
SKATER_ADVANCED = "skater_advanced_season_stats"
GOALIE_ADVANCED = "goalie_advanced_season_stats"
OWN_SOURCE = {
    SKATER: "nhl",
    GOALIE: "nhl",
    SKATER_ADVANCED: "moneypuck",
    GOALIE_ADVANCED: "moneypuck",
}
ADVANCED = (SKATER_ADVANCED, GOALIE_ADVANCED)


@dataclass(slots=True, kw_only=True, frozen=True)
class StatRow:
    """One statistics row, eligible for the backfill unless a field says otherwise."""

    table: str
    player_id: int = 1
    team_id: int | None = LOW
    season: int = SEASON
    games: int | None = 10
    scope: str = "TEAM"
    game_type: int = 2
    situation: str = "all"
    source: str | None = None


@dataclass(slots=True, kw_only=True, frozen=True)
class Stint:
    player_id: int
    team_id: int
    season: int = SEASON
    joined_on: str | None = None
    roster_status: str | None = None
    source: str | None = None


INSERT_STINT = text(
    """INSERT INTO player_team_stints
           (player_id, season_start_year, team_id, joined_on, roster_status,
            source_id, created_at, updated_at)
       VALUES
           (:player_id, :season, :team_id, :joined_on, :roster_status,
            (SELECT id FROM data_sources WHERE code = :source),
            '2000-01-01+00', '2000-01-01+00')"""
)


def stint_values(stint: Stint) -> dict[str, int | str | None]:
    return {
        "player_id": stint.player_id,
        "season": stint.season,
        "team_id": stint.team_id,
        "joined_on": stint.joined_on,
        "roster_status": stint.roster_status,
        "source": stint.source,
    }


def insert_stat(connection: Connection, row: StatRow) -> None:
    columns = (
        "player_id, season_start_year, team_id, stat_scope, game_type, "
        "games_played, source_id"
    )
    values = (
        ":player_id, :season, :team_id, :scope, :game_type, :games, "
        "(SELECT id FROM data_sources WHERE code = :source)"
    )
    if row.table in ADVANCED:
        columns += ", situation"
        values += ", :situation"
    connection.execute(
        text(f"INSERT INTO {row.table} ({columns}) VALUES ({values})"),
        {
            "player_id": row.player_id,
            "season": row.season,
            "team_id": row.team_id,
            "scope": row.scope,
            "game_type": row.game_type,
            "games": row.games,
            "source": OWN_SOURCE[row.table] if row.source is None else row.source,
            "situation": row.situation,
        },
    )


def seed(
    engine: Engine,
    *,
    stats: tuple[StatRow, ...] = (),
    stints: tuple[Stint, ...] = (),
) -> None:
    """Insert the given rows, with a player for every player id they name."""
    player_ids = {row.player_id for row in stats} | {row.player_id for row in stints}
    with engine.begin() as connection:
        for player_id in sorted(player_ids):
            connection.execute(
                text(
                    """INSERT INTO players (id, first_name, last_name)
                       VALUES (:id, 'Stint', 'Player')"""
                ),
                {"id": player_id},
            )
        for row in stats:
            insert_stat(connection, row)
        for stint in stints:
            connection.execute(INSERT_STINT, stint_values(stint))


def read_stints(engine: Engine) -> list[dict]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                """SELECT * FROM player_team_stints
                   ORDER BY player_id, season_start_year, team_id, id"""
            )
        ).mappings()
        return [dict(row) for row in rows]


def read_assignments(engine: Engine) -> list[tuple[int, int, int]]:
    """(player, season, team) for every stint; a list, so duplicates show."""
    return [
        (row["player_id"], row["season_start_year"], row["team_id"])
        for row in read_stints(engine)
    ]


def read_source_ids(engine: Engine) -> dict[str, int]:
    with engine.connect() as connection:
        rows = connection.execute(text("SELECT code, id FROM data_sources"))
        return {code: source_id for code, source_id in rows}


def planned(canonical: int, missing: int) -> dict[str, int | bool]:
    return {
        "applied": False,
        "canonical_assignments": canonical,
        "missing_assignments": missing,
    }


def applied(canonical: int, missing: int, inserted: int) -> dict[str, int | bool]:
    return {
        "applied": True,
        "canonical_assignments": canonical,
        "missing_assignments": missing,
        "inserted_assignments": inserted,
    }


@dataclass(slots=True, kw_only=True, frozen=True)
class RepairCommand:
    capsys: pytest.CaptureFixture[str]

    def __call__(self, *argv: str) -> dict[str, int | bool]:
        assert backfill_team_stints.main(argv) == 0
        return json.loads(self.capsys.readouterr().out)


@pytest.fixture
def repair(capsys, isolate_command_logging) -> RepairCommand:
    return RepairCommand(capsys=capsys)


@pytest.fixture
def league(database: Engine) -> Engine:
    """An emptied database with three teams, inserted highest id first."""
    with database.begin() as connection:
        for team_id, abbreviation in ((HIGH, "TTH"), (MID, "TTM"), (LOW, "TTL")):
            connection.execute(
                text(
                    """INSERT INTO teams (id, abbreviation, name)
                       VALUES (:id, :abbreviation, :abbreviation)"""
                ),
                {"id": team_id, "abbreviation": abbreviation},
            )
    return database


class TestEachCandidateSource:
    """Rejects a rewrite that drops one of the four unioned sources, leaves the
    stint unmarked or under another source, or fills the stint dates, status or
    timestamps with anything but the column defaults."""

    @pytest.mark.parametrize(
        "table",
        [
            pytest.param(SKATER, id="skater-stats"),
            pytest.param(GOALIE, id="goalie-stats"),
            pytest.param(SKATER_ADVANCED, id="skater-advanced"),
            pytest.param(GOALIE_ADVANCED, id="goalie-advanced"),
        ],
    )
    def test_one_row_is_planned_and_inserted(self, league, repair, table):
        seed(league, stats=(StatRow(table=table, team_id=MID),))

        assert repair() == planned(1, 1)
        assert read_stints(league) == []
        assert repair("--apply") == applied(1, 1, 1)

        (stint,) = read_stints(league)
        assert stint == {
            "id": stint["id"],
            "player_id": 1,
            "season_start_year": SEASON,
            "team_id": MID,
            "joined_on": None,
            "departed_on": None,
            "roster_status": None,
            "created_at": stint["updated_at"],
            "updated_at": stint["updated_at"],
            "source_id": read_source_ids(league)[OWN_SOURCE[table]],
            "is_derived": True,
        }
        assert stint["updated_at"] is not None


EXCLUDED_ROWS = [
    pytest.param(StatRow(table=SKATER, game_type=3), id="skater-stats-playoffs"),
    pytest.param(StatRow(table=GOALIE, game_type=3), id="goalie-stats-playoffs"),
    pytest.param(
        StatRow(table=SKATER, scope="TOTAL", team_id=None), id="skater-stats-total"
    ),
    pytest.param(
        StatRow(table=GOALIE, scope="TOTAL", team_id=None), id="goalie-stats-total"
    ),
    pytest.param(
        StatRow(table=SKATER_ADVANCED, scope="TOTAL", team_id=None),
        id="skater-advanced-total",
    ),
    pytest.param(
        StatRow(table=GOALIE_ADVANCED, scope="TOTAL", team_id=None),
        id="goalie-advanced-total",
    ),
    pytest.param(
        StatRow(table=SKATER_ADVANCED, situation="5on5"),
        id="skater-advanced-situation",
    ),
    pytest.param(
        StatRow(table=GOALIE_ADVANCED, situation="5on5"),
        id="goalie-advanced-situation",
    ),
    pytest.param(
        StatRow(table=SKATER, source="moneypuck"), id="skater-stats-moneypuck"
    ),
    pytest.param(
        StatRow(table=GOALIE, source="moneypuck"), id="goalie-stats-moneypuck"
    ),
    pytest.param(
        StatRow(table=SKATER_ADVANCED, source="nhl"), id="skater-advanced-nhl"
    ),
    pytest.param(
        StatRow(table=GOALIE_ADVANCED, source="nhl"), id="goalie-advanced-nhl"
    ),
]


class TestFilters:
    """Rejects a rewrite that loses a filter on one source, or that accepts either
    source code on every table."""

    @pytest.mark.parametrize("excluded", EXCLUDED_ROWS)
    def test_the_excluded_row_adds_no_assignment(self, league, repair, excluded):
        # The other player's eligible row shows the run does find candidates.
        seed(league, stats=(excluded, StatRow(table=SKATER, player_id=2)))

        assert repair() == planned(1, 1)
        assert repair("--apply") == applied(1, 1, 1)
        assert read_assignments(league) == [(2, SEASON, LOW)]

    def test_excluded_rows_do_not_outrank_an_eligible_one(self, league, repair):
        """Rejects a rewrite that filters after picking one row per season."""
        seed(
            league,
            stats=(
                StatRow(table=SKATER_ADVANCED, team_id=HIGH, games=1),
                StatRow(table=SKATER, game_type=3, games=80),
                StatRow(table=GOALIE, source="moneypuck", games=80),
                StatRow(table=GOALIE_ADVANCED, situation="5on5", games=80),
            ),
        )

        assert repair("--apply") == applied(1, 1, 1)
        assert read_assignments(league) == [(1, SEASON, HIGH)]

    @pytest.mark.parametrize(
        "table",
        [
            pytest.param(SKATER_ADVANCED, id="skater-advanced"),
            pytest.param(GOALIE_ADVANCED, id="goalie-advanced"),
        ],
    )
    def test_advanced_rows_are_not_filtered_by_game_type(self, league, repair, table):
        """Pins the current statement: only the two stats tables filter game_type.
        Rejects a rewrite that applies one shared filter list to all four."""
        seed(league, stats=(StatRow(table=table, game_type=3),))

        assert repair("--apply") == applied(1, 1, 1)
        assert read_assignments(league) == [(1, SEASON, LOW)]


class TestStatsOutrankAdvancedStats:
    """Rejects a rewrite that ranks games played or team id above source priority,
    or ranks by skater and goalie instead of by kind of table."""

    @pytest.mark.parametrize(
        ("stats_table", "advanced_table", "stats_games"),
        [
            pytest.param(SKATER, SKATER_ADVANCED, 1, id="skater-over-skater"),
            pytest.param(SKATER, GOALIE_ADVANCED, 1, id="skater-over-goalie"),
            pytest.param(GOALIE, SKATER_ADVANCED, 1, id="goalie-over-skater"),
            pytest.param(GOALIE, GOALIE_ADVANCED, 1, id="goalie-over-goalie"),
            pytest.param(SKATER, SKATER_ADVANCED, None, id="unknown-games-still-win"),
        ],
    )
    def test_the_stats_team_is_inserted(
        self, league, repair, stats_table, advanced_table, stats_games
    ):
        seed(
            league,
            stats=(
                StatRow(table=advanced_table, team_id=LOW, games=80),
                StatRow(table=stats_table, team_id=HIGH, games=stats_games),
            ),
        )

        assert repair() == planned(1, 1)
        assert repair("--apply") == applied(1, 1, 1)
        assert read_assignments(league) == [(1, SEASON, HIGH)]
        (stint,) = read_stints(league)
        assert stint["source_id"] == read_source_ids(league)["nhl"]


# Each row is (team, games played); the rows alternate between two tables.
TIE_CASES = [
    pytest.param(((LOW, 10), (HIGH, 11)), HIGH, id="more-games-wins"),
    pytest.param(((LOW, None), (HIGH, 0)), HIGH, id="unknown-games-after-zero"),
    pytest.param(((HIGH, 20), (LOW, 20)), LOW, id="equal-games-lower-team-id"),
    pytest.param(((HIGH, None), (LOW, None)), LOW, id="unknown-games-lower-team-id"),
    pytest.param(((HIGH, 30), (HIGH, 30), (MID, 50)), MID, id="games-are-not-added-up"),
]


class TestGamesPlayedTieBreak:
    """Rejects a rewrite that sorts NULL games first (the PostgreSQL default for
    DESC) or as zero, sorts either key the wrong way, omits the team id or sums
    games per team."""

    @pytest.mark.parametrize(
        "tables",
        [
            pytest.param((SKATER, GOALIE), id="stats"),
            pytest.param((SKATER_ADVANCED, GOALIE_ADVANCED), id="advanced"),
        ],
    )
    @pytest.mark.parametrize(("entries", "winner"), TIE_CASES)
    def test_one_team_is_inserted(self, league, repair, tables, entries, winner):
        seed(
            league,
            stats=tuple(
                StatRow(table=tables[index % 2], team_id=team_id, games=games)
                for index, (team_id, games) in enumerate(entries)
            ),
        )

        assert repair() == planned(1, 1)
        assert repair("--apply") == applied(1, 1, 1)
        assert read_assignments(league) == [(1, SEASON, winner)]


ALL_SEASONS = (2010, 2011, 2012, 2013)

RANGE_CASES = [
    pytest.param((), ALL_SEASONS, id="unbounded"),
    pytest.param(("--first-season", "2011"), (2011, 2012, 2013), id="first-only"),
    pytest.param(("--last-season", "2012"), (2010, 2011, 2012), id="last-only"),
    pytest.param(
        ("--first-season", "2011", "--last-season", "2012"), (2011, 2012), id="both"
    ),
    pytest.param(
        ("--first-season", "2011", "--last-season", "2011"), (2011,), id="one-season"
    ),
    pytest.param(
        ("--first-season", "2020", "--last-season", "2021"), (), id="no-statistics"
    ),
    pytest.param(("--last-season", "0"), (), id="zero-is-a-bound"),
]


class TestSeasonBounds:
    """Rejects a rewrite with an exclusive bound, a bound missing from any of the
    four sources, a bound of zero treated as absent, or one assignment per player
    instead of one per player and season."""

    @pytest.fixture
    def four_seasons(self, league):
        tables = (SKATER, GOALIE, SKATER_ADVANCED, GOALIE_ADVANCED)
        seed(
            league,
            stats=tuple(
                StatRow(table=table, player_id=player_id, season=season)
                for player_id, table in enumerate(tables, start=1)
                for season in ALL_SEASONS
            ),
        )
        return league

    @pytest.mark.parametrize(("argv", "seasons"), RANGE_CASES)
    def test_only_seasons_inside_the_bounds_are_planned_and_inserted(
        self, four_seasons, repair, argv, seasons
    ):
        count = 4 * len(seasons)

        assert repair(*argv) == planned(count, count)
        assert read_stints(four_seasons) == []
        assert repair("--apply", *argv) == applied(count, count, count)
        assert read_assignments(four_seasons) == [
            (player_id, season, LOW) for player_id in (1, 2, 3, 4) for season in seasons
        ]


class TestExistingStints:
    """Rejects a rewrite that treats a tagged stint on another team as missing,
    ignores the season or the player when looking for one, touches a season with
    a tagged stint, counts a player once per stored stint, commits a dry run or
    inserts again on a second run."""

    @pytest.fixture
    def stored(self, league):
        seed(
            league,
            stats=tuple(
                StatRow(table=SKATER, player_id=player_id)
                for player_id in (1, 2, 3, 4, 5, 7)
            ),
            stints=(
                # Same season and team.
                Stint(
                    player_id=1,
                    team_id=LOW,
                    joined_on="2010-10-01",
                    roster_status="ACTIVE",
                    source="nhl",
                ),
                # Same season, another team.
                Stint(player_id=2, team_id=HIGH, source="nhl"),
                # Same season twice, as after a trade.
                Stint(player_id=3, team_id=MID, joined_on="2010-10-01", source="nhl"),
                Stint(player_id=3, team_id=HIGH, joined_on="2011-01-15", source="nhl"),
                # Another season only.
                Stint(player_id=4, team_id=LOW, season=SEASON - 1, source="nhl"),
                # No statistics at all.
                Stint(player_id=6, team_id=MID, source="nhl"),
                # Tagged on another team, untagged on the picked one.
                Stint(player_id=7, team_id=HIGH, source="moneypuck"),
                Stint(player_id=7, team_id=LOW),
            ),
        )
        return read_stints(league)

    def test_a_dry_run_counts_the_gaps_and_writes_nothing(self, stored, league, repair):
        assert repair() == planned(6, 2)
        assert read_stints(league) == stored

    def test_apply_fills_only_the_gaps(self, stored, league, repair):
        assert repair("--apply") == applied(6, 2, 2)

        after = read_stints(league)
        assert [row for row in after if row in stored] == stored
        assert [
            (row["player_id"], row["season_start_year"], row["team_id"])
            for row in after
            if row not in stored
        ] == [(4, SEASON, LOW), (5, SEASON, LOW)]

    def test_a_second_apply_inserts_nothing(self, stored, league, repair):
        repair("--apply")
        first = read_stints(league)

        assert repair("--apply") == applied(6, 0, 0)
        assert repair() == planned(6, 0)
        assert len(first) == len(stored) + 2
        assert read_stints(league) == first


class TestUntaggedStints:
    """Rejects a rewrite that lets an untagged stint of another team stand for the
    pick, tags another team or season or a player without statistics, lets the tag of
    another season or player protect this one, counts a tagged stint as missing or
    inserted, or tags during a dry run."""

    @pytest.fixture
    def stored(self, league):
        seed(
            league,
            stats=(
                *(
                    StatRow(table=SKATER, player_id=player_id)
                    for player_id in (1, 2, 3, 4, 5, 8)
                ),
                StatRow(table=SKATER_ADVANCED, player_id=7),
            ),
            stints=(
                # Same season and team.
                Stint(
                    player_id=1,
                    team_id=LOW,
                    joined_on="2010-10-01",
                    roster_status="ACTIVE",
                ),
                # Same season, another team.
                Stint(player_id=2, team_id=HIGH),
                # Two other teams in the season, as after a trade.
                Stint(player_id=3, team_id=MID, joined_on="2010-10-01"),
                Stint(player_id=3, team_id=HIGH, joined_on="2011-01-15"),
                # Another season only.
                Stint(player_id=4, team_id=LOW, season=SEASON - 1),
                # No statistics at all, on the team picked for the others.
                Stint(player_id=6, team_id=LOW),
                # Traded, and one of the two teams is the pick.
                Stint(player_id=7, team_id=LOW, joined_on="2010-10-01"),
                Stint(player_id=7, team_id=HIGH, joined_on="2011-01-15"),
                # Tagged in another season only.
                Stint(player_id=8, team_id=LOW, season=SEASON - 1, source="nhl"),
                Stint(player_id=8, team_id=LOW),
                # Another player's tag in the same season.
                Stint(player_id=9, team_id=MID, source="nhl"),
            ),
        )
        return read_stints(league)

    def test_a_dry_run_counts_the_gaps_and_writes_nothing(self, stored, league, repair):
        assert repair() == planned(7, 4)
        assert read_stints(league) == stored

    def test_apply_tags_the_picked_team_and_adds_the_rest(self, stored, league, repair):
        assert repair("--apply") == applied(7, 4, 4)

        sources = read_source_ids(league)
        tags = {
            (1, SEASON, LOW): sources["nhl"],
            (7, SEASON, LOW): sources["moneypuck"],
            (8, SEASON, LOW): sources["nhl"],
        }
        after = {row["id"]: row for row in read_stints(league)}
        for row in stored:
            key = (row["player_id"], row["season_start_year"], row["team_id"])
            kept = after.pop(row["id"])
            if key in tags:
                assert kept["updated_at"] > row["updated_at"]
                assert kept == row | {
                    "source_id": tags[key],
                    "is_derived": True,
                    "updated_at": kept["updated_at"],
                }
            else:
                assert kept == row
        assert [
            (
                row["player_id"],
                row["season_start_year"],
                row["team_id"],
                row["source_id"],
                row["is_derived"],
            )
            for row in after.values()
        ] == [
            (player_id, SEASON, LOW, sources["nhl"], True) for player_id in (2, 3, 4, 5)
        ]

    def test_a_second_apply_changes_nothing(self, stored, league, repair):
        repair("--apply")
        first = read_stints(league)

        assert repair("--apply") == applied(7, 0, 0)
        assert repair() == planned(7, 0)
        assert read_stints(league) == first


def commit_once_it_blocks_another(
    engine: Engine, writer: Connection, writer_pid: int
) -> bool:
    """Commit the writer when a session waits on it; say whether one ever did."""
    blocked = text(
        """SELECT count(*) FROM pg_stat_activity
           WHERE :pid = ANY(pg_blocking_pids(pid))"""
    )
    try:
        for _ in range(500):
            with engine.connect() as observer:
                if observer.execute(blocked, {"pid": writer_pid}).scalar_one():
                    return True
            time.sleep(0.02)
        return False
    finally:
        writer.commit()


def apply_during_write(
    engine: Engine,
    repair: RepairCommand,
    statement: TextClause,
    values: dict[str, int | str | None],
) -> dict[str, int | bool]:
    """Apply while another session holds the write, which commits once they meet."""
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        engine.connect() as writer,
    ):
        writer.execute(statement, values)
        writer_pid = writer.execute(text("SELECT pg_backend_pid()")).scalar_one()
        release = pool.submit(commit_once_it_blocks_another, engine, writer, writer_pid)

        summary = repair("--apply")

        assert release.result(), "the apply never met the uncommitted write"
    return summary


class TestStintCommittedWhileApplyRuns:
    """Rejects a rewrite whose insert raises on a conflicting stint, reports the
    planned count as the inserted count, or tags over a tag it waited for."""

    def test_the_other_stint_is_kept_and_not_counted_as_inserted(self, league, repair):
        seed(league, stats=(StatRow(table=SKATER),))

        summary = apply_during_write(
            league,
            repair,
            INSERT_STINT,
            stint_values(Stint(player_id=1, team_id=LOW, roster_status="ACTIVE")),
        )

        assert summary == applied(1, 1, 0)
        assert [row["roster_status"] for row in read_stints(league)] == ["ACTIVE"]

    def test_the_tag_of_an_nhl_save_is_kept_and_not_counted(self, league, repair):
        # The backfill's own tag would be moneypuck, so either column shows it.
        seed(
            league,
            stats=(StatRow(table=SKATER_ADVANCED),),
            stints=(Stint(player_id=1, team_id=LOW),),
        )

        summary = apply_during_write(
            league,
            repair,
            text(
                """UPDATE player_team_stints
                   SET source_id = (SELECT id FROM data_sources WHERE code = 'nhl'),
                       is_derived = false
                   WHERE player_id = :player_id"""
            ),
            {"player_id": 1},
        )

        assert summary == applied(1, 0, 0)
        assert [
            (row["source_id"], row["is_derived"]) for row in read_stints(league)
        ] == [(read_source_ids(league)["nhl"], False)]
