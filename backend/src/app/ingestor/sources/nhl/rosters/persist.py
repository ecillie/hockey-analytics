"""Atomic NHL roster persistence."""

from dataclasses import dataclass
from app.db.database import open_driver_cursor
from app.ingestor.pipeline.domain import RosterSummary
from app.ingestor.pipeline.repository import (
    ConnectionTransactionFactory,
    load_source_ids,
    ensure_teams,
    ensure_seasons,
    upsert_player,
    link_external_id,
)
from app.ingestor.pipeline.util import split_name
from app.ingestor.sources.nhl.rosters.rules import (
    NhlRosterSnapshot,
)


@dataclass(slots=True, kw_only=True, frozen=True)
class PostgresNhlRosterRepository:
    transaction: ConnectionTransactionFactory

    def persist(self, snapshot: NhlRosterSnapshot) -> RosterSummary:
        with (
            self.transaction() as connection,
            open_driver_cursor(connection) as cursor,
        ):
            sources = load_source_ids(connection)
            moneypuck_id, nhl_id = sources["moneypuck"], sources["nhl"]
            ensure_seasons(connection, (snapshot.season,))
            team_ids = ensure_teams(
                connection,
                (team.abbreviation for team in snapshot.teams),
                {team.abbreviation: team for team in snapshot.teams},
            )
            for row in snapshot.players:
                player = row.player
                cursor.execute(
                    "SELECT player_id FROM player_external_ids WHERE source_id=%s AND external_id=%s",
                    (moneypuck_id, player.external_id),
                )
                found = cursor.fetchone()
                if found is not None:
                    player_id = found[0]
                    link_external_id(
                        connection, player_id, nhl_id, player.external_id, player.name
                    )
                    cursor.execute(
                        """UPDATE players SET first_name=%s,last_name=%s,birth_date=%s,primary_position=%s,
                        shoots_catches=%s,nationality=%s,active=TRUE,updated_at=CURRENT_TIMESTAMP WHERE id=%s""",
                        (
                            *split_name(player.name),
                            player.birth_date,
                            player.position,
                            player.shoots_catches,
                            row.birth_country,
                            player_id,
                        ),
                    )
                if found is None:
                    player_id = upsert_player(connection, nhl_id, player)
                cursor.execute(
                    """INSERT INTO player_team_stints (player_id,season_start_year,team_id,roster_status)
                    VALUES (%s,%s,%s,'ACTIVE') ON CONFLICT DO NOTHING""",
                    (player_id, snapshot.season, team_ids[row.team]),
                )
        return RosterSummary(
            teams=len(snapshot.teams), active_players=len(snapshot.players)
        )
