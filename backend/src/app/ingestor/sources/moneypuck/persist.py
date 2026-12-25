"""Atomic MoneyPuck identity and advanced-stat persistence."""

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import batched
from sqlalchemy import delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from app.db.models.base import Base
from app.db.models.players import PlayerExternalId
from app.ingestor.pipeline.domain import (
    MoneyPuckSummary,
    Player,
    PlayerKind,
    StatLayout,
    StatRow,
    WriteCounts,
)
from app.ingestor.pipeline.domain import select_stat_layout
from app.ingestor.sources.moneypuck.rules import (
    MoneyPuckSnapshot,
)
from app.ingestor.pipeline.repository import (
    ConnectionTransactionFactory,
    load_source_ids,
    ensure_teams,
    insert_linked_players,
    replace_link_on_conflict,
    update_players,
    STAT_PAGE_SIZE,
    StatSqlRow,
    build_stat_values,
    build_grain_key,
    require_extra_metrics,
    write_stats,
)

# A broken download can skip thousands of rows; the run record keeps a sample.
STORED_SKIP_REASONS = 20


def resolve_moneypuck_players(
    connection: Connection,
    moneypuck_id: int,
    nhl_id: int,
    profiles: Mapping[str, StatRow],
) -> dict[str, int]:
    """Return the player id of each MoneyPuck id, storing players and links.

    Works on the whole batch: SQLAlchemy recompiles a PostgreSQL upsert on every
    execution, so one statement per player is slow.
    """
    if len(profiles) == 0:
        return {}
    links = connection.execute(
        select(
            PlayerExternalId.source_id,
            PlayerExternalId.external_id,
            PlayerExternalId.player_id,
        ).where(
            PlayerExternalId.source_id.in_((moneypuck_id, nhl_id)),
            PlayerExternalId.external_id.in_(tuple(profiles)),
        )
    )
    players = {
        (source_id, external_id): player_id
        for source_id, external_id, player_id in links
    }
    found = {
        external_id: players[moneypuck_id, external_id]
        for external_id in profiles
        if (moneypuck_id, external_id) in players
    }
    # A player already known only by its NHL id gets the MoneyPuck id too.
    nhl_only = [
        {
            "player_id": players[nhl_id, external_id],
            "source_id": moneypuck_id,
            "external_id": external_id,
            "source_name": row.name,
        }
        for external_id, row in profiles.items()
        if external_id not in found and (nhl_id, external_id) in players
    ]
    if len(nhl_only) > 0:
        attached = connection.execute(
            replace_link_on_conflict(insert(PlayerExternalId)).returning(
                PlayerExternalId.external_id, PlayerExternalId.player_id
            ),
            nhl_only,
            execution_options={"insertmanyvalues_page_size": STAT_PAGE_SIZE},
        )
        found.update({external_id: player_id for external_id, player_id in attached})
    incoming = {
        external_id: Player(
            external_id=external_id, name=row.name, position=row.position
        )
        for external_id, row in profiles.items()
    }
    update_players(
        connection,
        (
            (found[external_id], player)
            for external_id, player in incoming.items()
            if external_id in found
        ),
    )
    created = insert_linked_players(
        connection,
        moneypuck_id,
        tuple(
            player
            for external_id, player in incoming.items()
            if external_id not in found
        ),
    )
    return found | created


def delete_stale_totals(
    connection: Connection,
    layout: StatLayout,
    source_id: int,
    values: tuple[StatSqlRow, ...],
) -> None:
    """Delete the source's total rows that this write replaces with team rows.

    The API prefers a total row, so an old one would hide the new team figures.
    A total that the same write also supplies is kept.
    """
    team_keys, total_keys = (
        {
            (value["player_id"], value["season_start_year"], value["situation"])
            for value in values
            if value["stat_scope"] == scope
        }
        for scope in ("TEAM", "TOTAL")
    )
    table = Base.metadata.tables[layout.table]
    grain = tuple_(table.c.player_id, table.c.season_start_year, table.c.situation)
    for page in batched(team_keys - total_keys, STAT_PAGE_SIZE):
        connection.execute(
            delete(table).where(
                table.c.source_id == source_id,
                table.c.stat_scope == "TOTAL",
                grain.in_(page),
            )
        )


@dataclass(slots=True, kw_only=True, frozen=True)
class PostgresMoneyPuckRepository:
    transaction: ConnectionTransactionFactory

    def persist(self, snapshot: MoneyPuckSnapshot) -> MoneyPuckSummary:
        for row in snapshot.rows:
            require_extra_metrics(row)
        with self.transaction() as connection:
            sources = load_source_ids(connection)
            source_id, nhl_id = sources["moneypuck"], sources["nhl"]
            team_ids = ensure_teams(
                connection, (team for row in snapshot.rows for team in row.teams)
            )
            latest: dict[str, StatRow] = {}
            for row in snapshot.rows:
                if (
                    row.external_id not in latest
                    or row.season >= latest[row.external_id].season
                ):
                    latest[row.external_id] = row
            player_ids = resolve_moneypuck_players(
                connection, source_id, nhl_id, latest
            )
            counts: dict[PlayerKind, int] = {}
            created = updated = 0
            for kind in PlayerKind:
                incoming = (
                    build_stat_values(
                        row,
                        player_ids[row.external_id],
                        team_ids,
                        source_id,
                        advanced=True,
                    )
                    for row in snapshot.rows
                    if row.kind == kind
                )
                by_grain = {
                    build_grain_key(value, advanced=True): value for value in incoming
                }
                values = tuple(by_grain.values())
                layout = select_stat_layout(kind, advanced=True)
                # Before the write, which counts the source's rows around itself.
                delete_stale_totals(connection, layout, source_id, values)
                new, changed = write_stats(connection, layout, source_id, values)
                created += new
                updated += changed
                counts[kind] = len(values)
        skipped = tuple(skip for report in snapshot.quality for skip in report.skipped)
        return MoneyPuckSummary(
            players=len(player_ids),
            skater=counts[PlayerKind.SKATER],
            goalie=counts[PlayerKind.GOALIE],
            counts=WriteCounts(
                records_read=sum(report.records_read for report in snapshot.quality),
                records_created=created,
                records_updated=updated,
                records_skipped=len(skipped)
                + sum(report.duplicate_records for report in snapshot.quality),
            ),
            skip_reasons=tuple(
                f"{skip.source} line {skip.line}: {skip.reason}"
                for skip in skipped[:STORED_SKIP_REASONS]
            ),
        )
