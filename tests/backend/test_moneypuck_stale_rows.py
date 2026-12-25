"""A MoneyPuck team row removes the total row an earlier run left for its key."""

from collections.abc import Generator

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from app.ingestor import ingestion
from app.ingestor.pipeline.domain import (
    MoneyPuckSummary,
    PlayerKind,
    StatRow,
    select_stat_layout,
)
from app.ingestor.sources.moneypuck.persist import PostgresMoneyPuckRepository
from app.ingestor.sources.moneypuck.rules import MoneyPuckSnapshot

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


def persist(*rows: StatRow) -> MoneyPuckSummary:
    repository = PostgresMoneyPuckRepository(
        transaction=ingestion.open_database_connection_transaction
    )
    return repository.persist(MoneyPuckSnapshot(rows=rows, quality=()))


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
