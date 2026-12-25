"""Atomic MoneyPuck identity and advanced-stat persistence."""

from dataclasses import dataclass
from app.db.database import open_driver_cursor
from psycopg2.extensions import cursor as PgCursor
from sqlalchemy.engine import Connection
from app.ingestor.pipeline.domain import (
    MoneyPuckSummary,
    Player,
    PlayerKind,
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
    link_external_id,
    upsert_player,
    build_stat_values,
    build_grain_key,
    require_extra_metrics,
    write_stats,
)


def link_nhl_player(
    connection: Connection,
    cursor: PgCursor,
    moneypuck_id: int,
    nhl_id: int,
    external_id: str,
    name: str,
) -> None:
    """Attach a MoneyPuck id to the player already known only by its NHL id."""
    cursor.execute(
        "SELECT source_id, player_id FROM player_external_ids WHERE source_id IN (%s,%s) AND external_id=%s",
        (moneypuck_id, nhl_id, external_id),
    )
    players = dict(cursor.fetchall())
    if moneypuck_id not in players and nhl_id in players:
        link_external_id(connection, players[nhl_id], moneypuck_id, external_id, name)


@dataclass(slots=True, kw_only=True, frozen=True)
class PostgresMoneyPuckRepository:
    transaction: ConnectionTransactionFactory

    def persist(self, snapshot: MoneyPuckSnapshot) -> MoneyPuckSummary:
        for row in snapshot.rows:
            require_extra_metrics(row)
        with (
            self.transaction() as connection,
            open_driver_cursor(connection) as cursor,
        ):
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
            for external_id, row in latest.items():
                link_nhl_player(
                    connection, cursor, source_id, nhl_id, external_id, row.name
                )
            player_ids = {
                external_id: upsert_player(
                    connection,
                    source_id,
                    Player(
                        external_id=external_id, name=row.name, position=row.position
                    ),
                )
                for external_id, row in latest.items()
            }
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
                new, changed = write_stats(
                    connection,
                    select_stat_layout(kind, advanced=True),
                    source_id,
                    values,
                )
                created += new
                updated += changed
                counts[kind] = len(values)
        return MoneyPuckSummary(
            players=len(player_ids),
            skater=counts[PlayerKind.SKATER],
            goalie=counts[PlayerKind.GOALIE],
            counts=WriteCounts(
                records_read=sum(report.records_read for report in snapshot.quality),
                records_created=created,
                records_updated=updated,
                records_skipped=sum(
                    report.duplicate_records for report in snapshot.quality
                ),
            ),
        )
