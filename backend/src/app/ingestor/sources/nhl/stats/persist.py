"""Atomic NHL identity and traditional-stat persistence."""

from dataclasses import dataclass
from app.db.database import open_driver_cursor
from psycopg2.extras import execute_values

from app.ingestor.pipeline.domain import (
    NhlStatsSummary,
    PlayerKind,
    WriteCounts,
)
from app.ingestor.pipeline.domain import select_stat_layout
from app.ingestor.sources.nhl.stats.rules import (
    NhlStatsSnapshot,
)
from app.ingestor.pipeline.repository import (
    ConnectionTransactionFactory,
    load_source_ids,
    ensure_teams,
    resolve_nhl_player,
    build_stat_values,
    write_stats,
)


@dataclass(slots=True, kw_only=True, frozen=True)
class PostgresNhlStatsRepository:
    transaction: ConnectionTransactionFactory

    def persist(self, snapshot: NhlStatsSnapshot) -> NhlStatsSummary:
        with (
            self.transaction() as connection,
            open_driver_cursor(connection) as cursor,
        ):
            sources = load_source_ids(connection)
            nhl_id, moneypuck_id = sources["nhl"], sources["moneypuck"]
            team_ids = ensure_teams(
                connection, (team for row in snapshot.rows for team in row.teams)
            )
            first_profiles = {}
            for row in snapshot.rows:
                first_profiles.setdefault(row.external_id, row)
            player_cache = {
                external_id: resolve_nhl_player(connection, nhl_id, moneypuck_id, row)
                for external_id, row in first_profiles.items()
            }
            final_teams = {
                (player_cache[row.external_id], row.season): team_ids[row.teams[-1]]
                for row in snapshot.rows
                if row.game_type == 2 and len(row.teams) > 0
            }
            counts: dict[PlayerKind, int] = {}
            created = updated = 0
            for kind in PlayerKind:
                incoming = (
                    build_stat_values(
                        row,
                        player_cache[row.external_id],
                        team_ids,
                        nhl_id,
                        advanced=False,
                    )
                    for row in snapshot.rows
                    if row.kind == kind
                )
                by_grain = {tuple(value[:6]): value for value in incoming}
                values = tuple(by_grain.values())
                new, changed = write_stats(
                    cursor, select_stat_layout(kind, advanced=False), nhl_id, values
                )
                created += new
                updated += changed
                counts[kind] = len(values)
            if len(final_teams) > 0:
                execute_values(
                    cursor,
                    "INSERT INTO player_team_stints (player_id,season_start_year,team_id) VALUES %s ON CONFLICT DO NOTHING",
                    [
                        (player_id, season, team_id)
                        for (player_id, season), team_id in sorted(final_teams.items())
                    ],
                    page_size=1000,
                )
        written = sum(counts.values())
        return NhlStatsSummary(
            skater=counts[PlayerKind.SKATER],
            goalie=counts[PlayerKind.GOALIE],
            team_stints=len(final_teams),
            counts=WriteCounts(
                records_read=len(snapshot.rows),
                records_created=created,
                records_updated=updated,
                records_skipped=len(snapshot.rows) - written,
            ),
        )
