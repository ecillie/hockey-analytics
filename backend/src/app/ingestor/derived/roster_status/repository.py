"""PostgreSQL persistence adapter for roster-status synchronization."""

from datetime import date
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from sqlalchemy import bindparam, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from app.db.models import DataSource, LtirOverride, Player, PlayerExternalId

from app.ingestor.derived.roster_status.domain import (
    StoredRoster,
    RosterStatus,
    StoredPlayer,
)


@runtime_checkable
class RosterRepository(Protocol):
    def load_players(self) -> StoredRoster: ...

    def load_active_ltir_player_ids(self, as_of: date) -> frozenset[int]: ...

    def bulk_update_statuses(self, updates: Mapping[int, RosterStatus]) -> None: ...

    def save_ahl_external_ids(
        self,
        matches: Iterable[tuple[int, str, str]],
    ) -> None: ...


@dataclass(slots=True, kw_only=True, frozen=True)
class PostgresRosterRepository:
    connection: Connection

    def load_players(self) -> StoredRoster:
        external_id = func.max(PlayerExternalId.external_id)
        statement = (
            select(
                Player.id,
                Player.first_name,
                Player.last_name,
                Player.birth_date,
                Player.roster_status,
                external_id.filter(DataSource.code == "nhl").label("nhl_external_id"),
                external_id.filter(DataSource.code == "ahl").label("ahl_external_id"),
            )
            .outerjoin(PlayerExternalId, PlayerExternalId.player_id == Player.id)
            .outerjoin(DataSource, DataSource.id == PlayerExternalId.source_id)
            .group_by(Player.id)
            .order_by(Player.id)
        )
        return tuple(
            StoredPlayer(
                id=row.id,
                first_name=row.first_name,
                last_name=row.last_name,
                birth_date=row.birth_date,
                roster_status=RosterStatus[row.roster_status],
                nhl_external_id=row.nhl_external_id,
                ahl_external_id=row.ahl_external_id,
            )
            for row in self.connection.execute(statement)
        )

    def load_active_ltir_player_ids(self, as_of: date) -> frozenset[int]:
        statement = (
            select(LtirOverride.player_id)
            .distinct()
            .where(
                LtirOverride.start_date <= as_of,
                or_(LtirOverride.end_date.is_(None), LtirOverride.end_date >= as_of),
            )
        )
        return frozenset(self.connection.execute(statement).scalars())

    def bulk_update_statuses(self, updates: Mapping[int, RosterStatus]) -> None:
        if len(updates) == 0:
            return
        statement = (
            update(Player)
            .where(Player.id == bindparam("stored_id"))
            .values(
                roster_status=bindparam("new_status"),
                roster_status_updated_at=func.current_timestamp(),
                updated_at=func.current_timestamp(),
            )
        )
        self.connection.execute(
            statement,
            [
                {"stored_id": player_id, "new_status": status.database_value}
                for player_id, status in updates.items()
            ],
        )

    def save_ahl_external_ids(
        self,
        matches: Iterable[tuple[int, str, str]],
    ) -> None:
        rows = [
            {"matched_id": player_id, "new_external_id": external_id, "new_name": name}
            for player_id, external_id, name in matches
        ]
        if len(rows) == 0:
            return
        statement = (
            insert(PlayerExternalId)
            .from_select(
                [
                    PlayerExternalId.player_id,
                    PlayerExternalId.source_id,
                    PlayerExternalId.external_id,
                    PlayerExternalId.source_name,
                ],
                select(
                    bindparam("matched_id", type_=PlayerExternalId.player_id.type),
                    DataSource.id,
                    bindparam(
                        "new_external_id", type_=PlayerExternalId.external_id.type
                    ),
                    bindparam("new_name", type_=PlayerExternalId.source_name.type),
                ).where(DataSource.code == "ahl"),
            )
            .on_conflict_do_nothing(
                index_elements=[
                    PlayerExternalId.source_id,
                    PlayerExternalId.external_id,
                ]
            )
        )
        self.connection.execute(statement, rows)
