"""Stat rows are validated, shaped and keyed before they reach the database."""

from dataclasses import dataclass, field
from unittest.mock import create_autospec

import pytest
from sqlalchemy import Column, Index, Integer, MetaData, Table
from sqlalchemy.engine import Connection

from app.ingestor.pipeline import repository
from app.ingestor.pipeline.domain import (
    PlayerKind,
    StatLayout,
    StatRow,
    select_stat_layout,
)
from app.ingestor.pipeline.errors import PayloadViolation
from app.ingestor.pipeline.repository import (
    StatSqlRow,
    build_grain_key,
    build_stat_values,
)
from app.ingestor.sources.moneypuck.persist import PostgresMoneyPuckRepository
from app.ingestor.sources.moneypuck.rules import MoneyPuckSnapshot


def advanced_row(external_id: str, extra_metrics_json: str | None) -> StatRow:
    layout = select_stat_layout(PlayerKind.SKATER, advanced=True)
    return StatRow(
        kind=PlayerKind.SKATER,
        external_id=external_id,
        season=2025,
        name="Fixture Player",
        position="C",
        teams=("TOR",),
        game_type=2,
        situation="all",
        metrics=(None,) * len(layout.metrics),
        source_row_hash="hash",
        extra_metrics_json=extra_metrics_json,
    )


@dataclass(slots=True, kw_only=True, frozen=True)
class UnopenedTransaction:
    opened: list[bool] = field(default_factory=list)

    def __call__(self):
        self.opened.append(True)
        raise AssertionError("no transaction should be opened")


class TestAdvancedExtraMetrics:
    def test_missing_document_is_rejected_before_any_write(self):
        transaction = UnopenedTransaction()
        snapshot = MoneyPuckSnapshot(
            rows=(advanced_row("7", "{}"), advanced_row("8", None)), quality=()
        )
        with pytest.raises(PayloadViolation, match="player 8 .*extra_metrics_json"):
            PostgresMoneyPuckRepository(transaction=transaction).persist(snapshot)
        assert transaction.opened == []

    def test_missing_document_is_rejected_when_building_values(self):
        with pytest.raises(PayloadViolation, match="extra_metrics_json"):
            build_stat_values(advanced_row("8", None), 1, {}, 2, advanced=True)

    def test_every_advanced_row_has_the_same_keys(self):
        built = [
            build_stat_values(advanced_row("7", document), 1, {}, 2, advanced=True)
            for document in ("{}", '{"gameScore": 1.5}')
        ]
        assert list(built[0]) == list(built[1])
        assert "extra_metrics" in built[0]


@dataclass(slots=True, kw_only=True, frozen=True)
class DeclaredTables:
    metadata: MetaData


class TestStatConflictTarget:
    def test_a_table_with_two_unique_indexes_is_refused(self, monkeypatch):
        metadata = MetaData()
        Table(
            "ambiguous_stats",
            metadata,
            Column("first", Integer),
            Column("second", Integer),
            Index("ambiguous_first", "first", unique=True),
            Index("ambiguous_second", "second", unique=True),
        )
        monkeypatch.setattr(repository, "Base", DeclaredTables(metadata=metadata))
        layout = StatLayout(table="ambiguous_stats", advanced=False, metrics=())
        connection = create_autospec(Connection, instance=True)
        with pytest.raises(ValueError, match="too many values to unpack"):
            repository.write_stats(connection, layout, 1, ())
        assert connection.method_calls == []


class TestStatGrainKey:
    @pytest.fixture(
        params=[
            pytest.param(True, id="advanced"),
            pytest.param(False, id="traditional"),
        ]
    )
    def advanced(self, request):
        return request.param

    def test_key_follows_column_names_not_column_order(self, advanced):
        values: StatSqlRow = {
            "player_id": 1,
            "season_start_year": 2025,
            "team_id": None,
            "stat_scope": "TOTAL",
            "situation" if advanced else "game_type": "all" if advanced else 2,
            "source_id": 3,
            "games_played": 4,
        }
        reordered = dict(reversed(values.items()))
        key = build_grain_key(values, advanced=advanced)
        assert build_grain_key(reordered, advanced=advanced) == key
        assert key == (1, 2025, None, "TOTAL", "all" if advanced else 2, 3)
