"""Atomic NHL roster persistence."""

from dataclasses import dataclass
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from app.db.models.players import (
    Player as PlayerRecord,
    PlayerExternalId,
    PlayerTeamStint,
)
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
        with self.transaction() as connection:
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
                player_id = connection.execute(
                    select(PlayerExternalId.player_id).where(
                        PlayerExternalId.source_id == moneypuck_id,
                        PlayerExternalId.external_id == player.external_id,
                    )
                ).scalar_one_or_none()
                if player_id is not None:
                    link_external_id(
                        connection, player_id, nhl_id, player.external_id, player.name
                    )
                    first_name, last_name = split_name(player.name)
                    connection.execute(
                        update(PlayerRecord)
                        .where(PlayerRecord.id == player_id)
                        .values(
                            first_name=first_name,
                            last_name=last_name,
                            birth_date=func.coalesce(
                                player.birth_date, PlayerRecord.birth_date
                            ),
                            primary_position=func.coalesce(
                                player.position, PlayerRecord.primary_position
                            ),
                            shoots_catches=func.coalesce(
                                player.shoots_catches, PlayerRecord.shoots_catches
                            ),
                            nationality=func.coalesce(
                                player.nationality, PlayerRecord.nationality
                            ),
                            active=True,
                            updated_at=func.current_timestamp(),
                        )
                    )
                else:
                    player_id = upsert_player(connection, nhl_id, player)
                connection.execute(
                    insert(PlayerTeamStint)
                    .values(
                        player_id=player_id,
                        season_start_year=snapshot.season,
                        team_id=team_ids[row.team],
                        roster_status="ACTIVE",
                    )
                    .on_conflict_do_nothing()
                    .inline()
                )
        return RosterSummary(
            teams=len(snapshot.teams), active_players=len(snapshot.players)
        )
