"""Real persistence links canonical IDs across sources and repeated snapshots."""

import pytest

from app.util.config import AppEnvironment, DatabaseSettings
from app.db.database import (
    open_database_connection_transaction,
    open_database_cursor,
    open_database_transaction,
)
from app.ingestor.pipeline.domain import (
    PlayerKind,
    select_stat_layout,
)
from app.ingestor.sources.moneypuck.rules import (
    MoneyPuckSnapshot,
)
from app.ingestor.sources.moneypuck.persist import (
    PostgresMoneyPuckRepository,
)
from app.ingestor.sources.moneypuck.parse import (
    normalize_row,
)
from app.ingestor.sources.nhl.stats.rules import (
    NhlStatsSnapshot,
    StatsJob,
)
from app.ingestor.sources.nhl.stats.parse import (
    normalize_stat_row,
)
from app.ingestor.sources.nhl.stats.persist import (
    PostgresNhlStatsRepository,
)
from app.ingestor.pipeline.policy import (
    RowPolicy,
    validate_rows,
)
from app.ingestor.sources.tests.scenarios import (
    IdentityPersistence,
    IdentityRepositories,
)
from app.ingestor.sources.tests.identities import (
    build_identity_rows,
)


@pytest.mark.integration
class TestCanonicalPersistence:
    @pytest.fixture
    def transaction(self, disposable_database_url):
        settings = DatabaseSettings(
            environment=AppEnvironment.DEV, database_url=disposable_database_url
        )

        def open_transaction(*, context=None):
            return open_database_transaction(settings, context=context)

        return open_transaction

    @pytest.fixture
    def connection_transaction(self, disposable_database_url):
        settings = DatabaseSettings(
            environment=AppEnvironment.DEV, database_url=disposable_database_url
        )

        def open_transaction(*, context=None):
            return open_database_connection_transaction(settings, context=context)

        return open_transaction

    @pytest.fixture(
        params=[
            pytest.param(PlayerKind.SKATER, id="skater"),
            pytest.param(PlayerKind.GOALIE, id="goalie"),
        ]
    )
    def scenario(self, request, transaction):
        with transaction() as connection, open_database_cursor(connection) as cursor:
            cursor.execute(
                "TRUNCATE teams, players, ingestion_runs RESTART IDENTITY CASCADE"
            )
        kind = request.param
        incoming = build_identity_rows(7)
        rows, report = validate_rows(
            incoming.moneypuck,
            RowPolicy(
                source="MoneyPuck",
                required_fields=("playerId", "season"),
                grain_fields=("playerId", "season", "team", "situation"),
                integer_fields=frozenset({"playerId", "season"}),
            ),
        )
        advanced, basic = (
            select_stat_layout(kind, advanced=True),
            select_stat_layout(kind, advanced=False),
        )
        return IdentityPersistence(
            moneypuck=MoneyPuckSnapshot(
                rows=tuple(normalize_row(row, kind, advanced) for row in rows),
                quality=(report,),
            ),
            nhl=NhlStatsSnapshot(
                rows=tuple(
                    normalize_stat_row(
                        row, StatsJob(kind=kind, season=2025, game_type=2), basic
                    )
                    for row in incoming.nhl
                )
            ),
            expected_puck_hash=incoming.moneypuck_hashes[-1],
            expected_nhl_hash=incoming.nhl_hashes[-1],
            advanced_table=advanced.table,
            basic_table=basic.table,
        )

    @pytest.fixture
    def repositories(self, connection_transaction):
        return IdentityRepositories(
            moneypuck=PostgresMoneyPuckRepository(transaction=connection_transaction),
            nhl=PostgresNhlStatsRepository(transaction=connection_transaction),
        )

    def test_aliases_share_one_player_and_one_stat_grain_across_repeat_ingestion(
        self, scenario, repositories, transaction
    ):
        puck, nhl = repositories.moneypuck, repositories.nhl
        assert puck.persist(scenario.moneypuck).counts.records_created == 1
        assert puck.persist(scenario.moneypuck).counts.records_created == 0
        first = nhl.persist(scenario.nhl)
        assert first.counts.records_created == 1
        assert first.counts.records_skipped == 4
        assert nhl.persist(scenario.nhl).counts.records_created == 0
        with transaction() as connection, open_database_cursor(connection) as cursor:
            cursor.execute("SELECT count(*) FROM players")
            assert cursor.fetchone() == (1,)
            cursor.execute(
                "SELECT count(*), count(DISTINCT player_id), array_agg(DISTINCT external_id) FROM player_external_ids"
            )
            assert cursor.fetchone() == (2, 1, ["7"])
            cursor.execute(f"SELECT source_row_hash FROM {scenario.advanced_table}")
            assert cursor.fetchall() == [(scenario.expected_puck_hash,)]
            cursor.execute(f"SELECT source_row_hash FROM {scenario.basic_table}")
            assert cursor.fetchall() == [(scenario.expected_nhl_hash,)]

    def test_nhl_only_player_gains_the_moneypuck_mapping_without_a_duplicate(
        self, scenario, repositories, transaction
    ):
        repositories.nhl.persist(scenario.nhl)
        repositories.moneypuck.persist(scenario.moneypuck)
        with transaction() as connection, open_database_cursor(connection) as cursor:
            cursor.execute("SELECT count(*) FROM players")
            assert cursor.fetchone() == (1,)
            cursor.execute(
                "SELECT count(*), count(DISTINCT player_id), array_agg(DISTINCT external_id) FROM player_external_ids"
            )
            assert cursor.fetchone() == (2, 1, ["7"])

    def test_moneypuck_link_wins_over_nhl_link_and_stored_players_are_updated(
        self, repositories, transaction
    ):
        with transaction() as connection, open_database_cursor(connection) as cursor:
            cursor.execute(
                "TRUNCATE teams, players, ingestion_runs RESTART IDENTITY CASCADE"
            )
            ids = {}
            for label, last_name in (
                ("nhl", "Nhl"),
                ("puck", "Puck"),
                ("only", "Only"),
            ):
                cursor.execute(
                    "INSERT INTO players (first_name, last_name) VALUES ('Old', %s) RETURNING id",
                    (last_name,),
                )
                ids[label] = cursor.fetchone()[0]
            for player_id, code, external_id in (
                (ids["nhl"], "nhl", "7"),
                (ids["puck"], "moneypuck", "7"),
                (ids["only"], "moneypuck", "8"),
            ):
                cursor.execute(
                    "INSERT INTO player_external_ids (player_id, source_id, external_id, source_name) "
                    "SELECT %s, id, %s, 'Old' FROM data_sources WHERE code = %s",
                    (player_id, external_id, code),
                )
        advanced = select_stat_layout(PlayerKind.SKATER, advanced=True)
        raw_rows: tuple[dict[str, object], ...] = (
            {
                "playerId": 7,
                "season": 2025,
                "name": "New Seven",
                "position": "D",
                "team": "AAA",
                "situation": "all",
                "games_played": 10,
                "icetime": 1200,
            },
            {
                "playerId": 8,
                "season": 2025,
                "name": "New Eight",
                "position": "C",
                "team": "AAA",
                "situation": "all",
                "games_played": 10,
                "icetime": 1200,
            },
        )
        repositories.moneypuck.persist(
            MoneyPuckSnapshot(
                rows=tuple(
                    normalize_row(row, PlayerKind.SKATER, advanced) for row in raw_rows
                ),
                quality=(),
            )
        )
        with transaction() as connection, open_database_cursor(connection) as cursor:
            cursor.execute(
                "SELECT id, first_name, last_name, primary_position FROM players ORDER BY id"
            )
            assert cursor.fetchall() == [
                (ids["nhl"], "Old", "Nhl", None),
                (ids["puck"], "New", "Seven", "D"),
                (ids["only"], "New", "Eight", "C"),
            ]
            cursor.execute(f"SELECT player_id FROM {advanced.table} ORDER BY player_id")
            assert cursor.fetchall() == sorted([(ids["puck"],), (ids["only"],)])
