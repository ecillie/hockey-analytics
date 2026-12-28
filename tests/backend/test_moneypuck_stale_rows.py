"""A MoneyPuck team row removes the rows an earlier run left stale for its key."""

from collections.abc import Generator

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from app.ingestor import ingestion
from app.ingestor.pipeline.domain import (
    DataQualityReport,
    MoneyPuckSummary,
    PlayerKind,
    RowSkip,
    StatRow,
    select_stat_layout,
)
from app.ingestor.pipeline.tests.fakes import MemorySourceClient
from app.ingestor.sources.moneypuck.client import MoneyPuckService
from app.ingestor.sources.moneypuck.persist import PostgresMoneyPuckRepository
from app.ingestor.sources.moneypuck.rules import (
    MoneyPuckOptions,
    MoneyPuckSnapshot,
    build_report_source,
)

pytestmark = pytest.mark.integration

TABLES = {
    PlayerKind.SKATER: "skater_advanced_season_stats",
    PlayerKind.GOALIE: "goalie_advanced_season_stats",
}


def stat(
    external_id: str,
    *,
    kind: PlayerKind = PlayerKind.SKATER,
    team: str | None = None,
    season: int = 2025,
    situation: str = "all",
) -> StatRow:
    layout = select_stat_layout(kind, advanced=True)
    return StatRow(
        kind=kind,
        external_id=external_id,
        season=season,
        name=f"Player {external_id}",
        position="G" if kind == PlayerKind.GOALIE else "C",
        teams=() if team is None else (team,),
        game_type=2,
        situation=situation,
        metrics=(None,) * len(layout.metrics),
        source_row_hash="hash",
        extra_metrics_json="{}",
    )


def skipped_report(kind: PlayerKind, player_id: str | None) -> DataQualityReport:
    skip = RowSkip(
        source=f"{build_report_source(kind)} current",
        line=2,
        reason="bad",
        fields=("icetime",),
        player_id=player_id,
    )
    return DataQualityReport(
        source=build_report_source(kind),
        records_read=1,
        records_valid=0,
        duplicate_records=0,
        seasons=(),
        skipped=(skip,),
    )


def persist(
    *rows: StatRow, quality: tuple[DataQualityReport, ...] = ()
) -> MoneyPuckSummary:
    repository = PostgresMoneyPuckRepository(
        transaction=ingestion.open_database_connection_transaction
    )
    return repository.persist(MoneyPuckSnapshot(rows=rows, quality=quality))


def teams_stored(database: Engine, kind: PlayerKind) -> set[tuple[str, str | None]]:
    """Each row as (MoneyPuck id, team abbreviation)."""
    query = f"""
        SELECT links.external_id, teams.abbreviation
        FROM {TABLES[kind]} stats
        JOIN player_external_ids links ON links.player_id = stats.player_id
        LEFT JOIN teams ON teams.id = stats.team_id
    """
    with database.connect() as connection:
        return {tuple(row) for row in connection.execute(text(query))}


def stored(database: Engine, kind: PlayerKind) -> set[tuple[str, int, str, str, str]]:
    """Each row as (MoneyPuck id, season, situation, scope, source)."""
    query = f"""
        SELECT links.external_id, stats.season_start_year, stats.situation,
               stats.stat_scope, sources.code
        FROM {TABLES[kind]} stats
        JOIN player_external_ids links ON links.player_id = stats.player_id
        JOIN data_sources moneypuck
          ON moneypuck.id = links.source_id AND moneypuck.code = 'moneypuck'
        JOIN data_sources sources ON sources.id = stats.source_id
    """
    with database.connect() as connection:
        return {tuple(row) for row in connection.execute(text(query))}


def link(database: Engine, external_id: str, *, source: str, player_of: str) -> None:
    """Give the player of one MoneyPuck id another external id under a source."""
    statement = """
        INSERT INTO player_external_ids (player_id, source_id, external_id)
        SELECT links.player_id,
               (SELECT id FROM data_sources WHERE code = :source),
               :external_id
        FROM player_external_ids links
        JOIN data_sources sources ON sources.id = links.source_id
        WHERE sources.code = 'moneypuck' AND links.external_id = :player_of
    """
    values = {"source": source, "external_id": external_id, "player_of": player_of}
    with database.begin() as connection:
        connection.execute(text(statement), values)


def count_identities(database: Engine) -> tuple[int, int]:
    """Return how many players and external id links are stored."""
    query = """
        SELECT (SELECT count(*) FROM players),
               (SELECT count(*) FROM player_external_ids)
    """
    with database.connect() as connection:
        players, links = connection.execute(text(query)).one()
    return players, links


@pytest.fixture(params=list(PlayerKind))
def kind(request) -> PlayerKind:
    return request.param


class TestStaleTotal:
    def test_the_team_row_replaces_the_total(self, migrated_database, kind):
        persist(stat("1", kind=kind))

        summary = persist(stat("1", kind=kind, team="AAA"))

        assert stored(migrated_database, kind) == {
            ("1", 2025, "all", "TEAM", "moneypuck")
        }
        assert (summary.counts.records_created, summary.counts.records_updated) == (
            1,
            0,
        )
        assert summary.stale_rows_removed == 1

    def test_counts_are_right_when_other_rows_are_updated(
        self, migrated_database, kind
    ):
        persist(stat("1", kind=kind), stat("2", kind=kind, team="AAA"))

        summary = persist(
            stat("1", kind=kind, team="AAA"), stat("2", kind=kind, team="AAA")
        )

        assert (summary.counts.records_created, summary.counts.records_updated) == (
            1,
            1,
        )


class TestKeptTotals:
    @pytest.fixture(
        params=[
            pytest.param({"external_id": "2"}, id="other-player"),
            pytest.param(
                {"external_id": "1", "situation": "5on5"}, id="other-situation"
            ),
            pytest.param({"external_id": "1", "season": 2024}, id="other-season"),
        ]
    )
    def other(self, request, kind):
        return stat(kind=kind, **request.param)

    def test_a_total_under_another_key_is_kept(self, migrated_database, kind, other):
        persist(stat("1", kind=kind), other)

        persist(stat("1", kind=kind, team="AAA"))

        assert stored(migrated_database, kind) == {
            ("1", 2025, "all", "TEAM", "moneypuck"),
            (other.external_id, other.season, other.situation, "TOTAL", "moneypuck"),
        }

    def test_a_total_the_same_run_supplies_is_kept(self, migrated_database, kind):
        persist(stat("1", kind=kind))

        summary = persist(stat("1", kind=kind), stat("1", kind=kind, team="AAA"))

        assert stored(migrated_database, kind) == {
            ("1", 2025, "all", "TOTAL", "moneypuck"),
            ("1", 2025, "all", "TEAM", "moneypuck"),
        }
        assert (summary.counts.records_created, summary.counts.records_updated) == (
            1,
            1,
        )

    def test_a_total_from_another_source_is_kept(self, migrated_database, kind):
        persist(stat("1", kind=kind))
        copy_to_nhl = f"""
            INSERT INTO {TABLES[kind]}
                (player_id, season_start_year, stat_scope, situation, source_id)
            SELECT player_id, season_start_year, stat_scope, situation,
                   (SELECT id FROM data_sources WHERE code = 'nhl')
            FROM {TABLES[kind]}
        """
        with migrated_database.begin() as connection:
            connection.execute(text(copy_to_nhl))

        persist(stat("1", kind=kind, team="AAA"))

        assert stored(migrated_database, kind) == {
            ("1", 2025, "all", "TOTAL", "nhl"),
            ("1", 2025, "all", "TEAM", "moneypuck"),
        }

    def test_a_skater_team_row_keeps_the_goalie_total(self, migrated_database):
        persist(stat("1", kind=PlayerKind.GOALIE))

        persist(stat("1", team="AAA"))

        assert stored(migrated_database, PlayerKind.GOALIE) == {
            ("1", 2025, "all", "TOTAL", "moneypuck")
        }


class TestTradedPlayer:
    def test_the_old_team_row_is_removed_and_counted(self, migrated_database, kind):
        persist(stat("1", kind=kind, team="AAA"))

        summary = persist(stat("1", kind=kind, team="BBB"))

        assert teams_stored(migrated_database, kind) == {("1", "BBB")}
        assert summary.stale_rows_removed == 1
        assert (summary.counts.records_created, summary.counts.records_updated) == (
            1,
            0,
        )

    def test_both_rows_the_run_supplies_are_kept(self, migrated_database, kind):
        rows = (stat("1", kind=kind, team="AAA"), stat("1", kind=kind, team="BBB"))
        persist(*rows)

        summary = persist(*rows)

        assert teams_stored(migrated_database, kind) == {("1", "AAA"), ("1", "BBB")}
        assert summary.stale_rows_removed == 0

    def test_a_run_of_only_a_total_keeps_the_team_row(self, migrated_database, kind):
        persist(stat("1", kind=kind, team="AAA"))

        persist(stat("1", kind=kind))

        assert teams_stored(migrated_database, kind) == {("1", "AAA"), ("1", None)}

    @pytest.fixture(
        params=[
            pytest.param({"external_id": "2"}, id="other-player"),
            pytest.param(
                {"external_id": "1", "situation": "5on5"}, id="other-situation"
            ),
            pytest.param({"external_id": "1", "season": 2024}, id="other-season"),
        ]
    )
    def other(self, request, kind):
        return stat(kind=kind, team="CCC", **request.param)

    def test_a_team_row_under_another_key_is_kept(self, migrated_database, kind, other):
        persist(stat("1", kind=kind, team="AAA"), other)

        persist(stat("1", kind=kind, team="BBB"))

        assert teams_stored(migrated_database, kind) == {
            ("1", "BBB"),
            (other.external_id, "CCC"),
        }

    def test_a_team_row_from_another_source_is_kept(self, migrated_database, kind):
        persist(stat("1", kind=kind, team="AAA"))
        copy_to_nhl = f"""
            INSERT INTO {TABLES[kind]}
                (player_id, team_id, season_start_year, stat_scope, situation,
                 source_id)
            SELECT player_id, team_id, season_start_year, stat_scope, situation,
                   (SELECT id FROM data_sources WHERE code = 'nhl')
            FROM {TABLES[kind]}
        """
        with migrated_database.begin() as connection:
            connection.execute(text(copy_to_nhl))

        persist(stat("1", kind=kind, team="BBB"))

        assert {(row[3], row[4]) for row in stored(migrated_database, kind)} == {
            ("TEAM", "nhl"),
            ("TEAM", "moneypuck"),
        }
        assert teams_stored(migrated_database, kind) == {("1", "AAA"), ("1", "BBB")}

    def test_a_playoff_row_is_kept(self, migrated_database, kind):
        persist(stat("1", kind=kind, team="AAA"))
        with migrated_database.begin() as connection:
            connection.execute(text(f"UPDATE {TABLES[kind]} SET game_type = 3"))

        persist(stat("1", kind=kind, team="BBB"))

        assert teams_stored(migrated_database, kind) == {("1", "AAA"), ("1", "BBB")}

    def test_a_skater_team_row_keeps_the_goalie_team_row(self, migrated_database):
        persist(stat("1", kind=PlayerKind.GOALIE, team="AAA"))

        persist(stat("1", team="BBB"))

        assert teams_stored(migrated_database, PlayerKind.GOALIE) == {("1", "AAA")}


class TestSkippedRows:
    @pytest.fixture(params=["1", None], ids=["its-player", "unreadable-id"])
    def skipped_id(self, request) -> str | None:
        return request.param

    def test_nothing_is_removed(self, migrated_database, kind, skipped_id):
        persist(stat("1", kind=kind, team="AAA"))

        summary = persist(
            stat("1", kind=kind, team="BBB"),
            quality=(skipped_report(kind, skipped_id),),
        )

        assert teams_stored(migrated_database, kind) == {("1", "AAA"), ("1", "BBB")}
        assert summary.stale_rows_removed == 0

    def test_another_players_stale_row_is_still_removed(self, migrated_database, kind):
        persist(stat("1", kind=kind, team="AAA"), stat("2", kind=kind, team="AAA"))

        summary = persist(
            stat("1", kind=kind, team="BBB"),
            stat("2", kind=kind, team="BBB"),
            quality=(skipped_report(kind, "2"),),
        )

        assert teams_stored(migrated_database, kind) == {
            ("1", "BBB"),
            ("2", "AAA"),
            ("2", "BBB"),
        }
        assert summary.stale_rows_removed == 1

    @pytest.fixture(params=["moneypuck", "nhl"])
    def source(self, request) -> str:
        return request.param

    def test_a_skipped_second_id_protects_its_player(
        self, migrated_database, kind, source
    ):
        persist(stat("1", kind=kind, team="AAA"))
        link(migrated_database, "9", source=source, player_of="1")

        summary = persist(
            stat("1", kind=kind, team="BBB"),
            quality=(skipped_report(kind, "9"),),
        )

        assert {team for _, team in teams_stored(migrated_database, kind)} == {
            "AAA",
            "BBB",
        }
        assert summary.stale_rows_removed == 0

    def test_the_moneypuck_link_of_a_skipped_id_wins(self, migrated_database, kind):
        rows = (stat("1", kind=kind, team="AAA"), stat("2", kind=kind, team="AAA"))
        persist(*rows)
        link(migrated_database, "9", source="moneypuck", player_of="1")
        link(migrated_database, "9", source="nhl", player_of="2")

        persist(
            stat("1", kind=kind, team="BBB"),
            stat("2", kind=kind, team="BBB"),
            quality=(skipped_report(kind, "9"),),
        )

        assert {
            row for row in teams_stored(migrated_database, kind) if row[0] != "9"
        } == {("1", "AAA"), ("1", "BBB"), ("2", "BBB")}

    def test_an_unknown_skipped_id_creates_nothing(self, migrated_database, kind):
        persist(stat("1", kind=kind, team="AAA"))
        identities = count_identities(migrated_database)

        persist(
            stat("1", kind=kind, team="BBB"),
            quality=(skipped_report(kind, "9"),),
        )

        assert count_identities(migrated_database) == identities
        assert teams_stored(migrated_database, kind) == {("1", "BBB")}

    @pytest.fixture
    def other_kind(self, kind) -> PlayerKind:
        return next(found for found in PlayerKind if found != kind)

    def test_a_skip_of_the_other_kind_does_not_protect(
        self, migrated_database, kind, other_kind
    ):
        persist(stat("1", kind=kind, team="AAA"))

        persist(
            stat("1", kind=kind, team="BBB"),
            quality=(skipped_report(other_kind, None),),
        )

        assert teams_stored(migrated_database, kind) == {("1", "BBB")}


class TestSkippedRowInARun:
    def test_the_players_stored_rows_are_kept(self, migrated_database, kind, tmp_path):
        persist(stat("1", kind=kind, team="AAA"))
        header = "playerId,season,name,team,position,situation,games_played,icetime\n"
        files = {found: tmp_path / f"{found}.csv" for found in PlayerKind}
        for found, path in files.items():
            player = "1" if found == kind else "2"
            path.write_text(f"{header}{player},2025,P,BBB,,all,10,1200\n")
        options = MoneyPuckOptions(
            skater_file=files[PlayerKind.SKATER],
            goalie_file=files[PlayerKind.GOALIE],
            expected_seasons=(),
            minimum_rows_per_kind=0,
            maximum_duplicate_ratio=1.0,
            maximum_skipped_ratio=1.0,
        )
        current = {found: header for found in PlayerKind}
        current[kind] += "1,2025,P,CCC,,all,unreadable,1200\n"
        for found in PlayerKind:
            if found != kind:
                current[found] += "2,2025,P,BBB,,all,10,1200\n"
        service = MoneyPuckService(
            client=MemorySourceClient(
                csv_files={
                    options.current_urls(found)[0]: current[found]
                    for found in PlayerKind
                }
            ),
            repository=PostgresMoneyPuckRepository(
                transaction=ingestion.open_database_connection_transaction
            ),
            options=options,
        )

        summary = service.ingest()

        assert teams_stored(migrated_database, kind) == {("1", "AAA"), ("1", "BBB")}
        assert summary.stale_rows_removed == 0


class TestNoKeys:
    @pytest.fixture
    def statements(self) -> Generator[list[str]]:
        seen: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany):
            seen.append(statement)

        event.listen(Engine, "before_cursor_execute", record)
        yield seen
        event.remove(Engine, "before_cursor_execute", record)

    def test_a_run_of_only_totals_issues_no_delete(self, migrated_database, statements):
        persist(stat("1"), stat("2", kind=PlayerKind.GOALIE))

        assert any("INSERT INTO" in statement for statement in statements)
        assert not any("DELETE" in statement for statement in statements)

    def test_a_run_with_nothing_stale_issues_no_delete(
        self, migrated_database, statements
    ):
        persist(stat("1", team="AAA"))

        persist(stat("1", team="AAA"))

        assert not any("DELETE" in statement for statement in statements)
