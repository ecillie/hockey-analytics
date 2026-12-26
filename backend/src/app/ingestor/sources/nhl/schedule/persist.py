"""Atomic, retain-missing schedule upserts."""

from dataclasses import dataclass
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.db.models.stats import Game
from app.ingestor.pipeline.domain import (
    ScheduleSummary,
    WriteCounts,
)
from app.ingestor.pipeline.repository import (
    ConnectionTransactionFactory,
    ensure_teams,
)
from app.ingestor.sources.nhl.schedule.rules import (
    ScheduleSnapshot,
)


@dataclass(slots=True, kw_only=True, frozen=True)
class PostgresScheduleRepository:
    transaction: ConnectionTransactionFactory

    def persist(self, snapshot: ScheduleSnapshot) -> ScheduleSummary:
        with self.transaction() as connection:
            incoming_before = connection.execute(
                select(func.count())
                .select_from(Game)
                .where(
                    Game.nhl_game_id.in_([game.external_id for game in snapshot.games])
                )
            ).scalar_one()
            team_ids = ensure_teams(
                connection,
                (
                    team
                    for game in snapshot.games
                    for team in (game.away_team, game.home_team)
                ),
            )
            for game in snapshot.games:
                statement = (
                    insert(Game)
                    .values(
                        nhl_game_id=game.external_id,
                        season_start_year=snapshot.season,
                        game_type=2,
                        game_date=game.game_date,
                        start_time_utc=game.start_time_utc,
                        away_team_id=team_ids[game.away_team],
                        home_team_id=team_ids[game.home_team],
                        venue=game.venue,
                        game_state=game.game_state,
                        away_score=game.away_score,
                        home_score=game.home_score,
                        last_synced_at=func.current_timestamp(),
                    )
                    .inline()
                )
                connection.execute(
                    statement.on_conflict_do_update(
                        index_elements=[Game.nhl_game_id],
                        set_={
                            "game_state": statement.excluded.game_state,
                            "away_score": statement.excluded.away_score,
                            "home_score": statement.excluded.home_score,
                            "last_synced_at": func.current_timestamp(),
                            "updated_at": func.current_timestamp(),
                        },
                    )
                )
        created = len(snapshot.games) - incoming_before
        return ScheduleSummary(
            games=len(snapshot.games),
            counts=WriteCounts(
                records_read=snapshot.records_read,
                records_created=created,
                records_updated=len(snapshot.games) - created,
                records_skipped=snapshot.records_read - len(snapshot.games),
            ),
        )
