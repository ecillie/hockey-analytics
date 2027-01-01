"""Schedule page and game parsing into game snapshots."""

from datetime import date

from app.ingestor.pipeline.domain import Game
from app.ingestor.pipeline.schemas import (
    SchedulePage,
    ScheduleGame,
    validate_payload,
)


def parse_schedule_page(page: SchedulePage, *, source: str) -> tuple[Game, ...]:
    rows = (
        (day.date, raw)
        for day in page.gameWeek
        for raw in day.games
        if raw.get("gameType") == 2
    )
    return tuple(
        parse_schedule_game(game_date, raw, source=source) for game_date, raw in rows
    )


def parse_schedule_game(
    game_date: date, raw: dict[str, object], *, source: str
) -> Game:
    value = validate_payload(raw, ScheduleGame, source=source)
    return Game(
        external_id=value.id,
        game_date=game_date,
        away_team=value.awayTeam.abbrev,
        home_team=value.homeTeam.abbrev,
        start_time_utc=value.startTimeUTC,
        venue=value.venue,
        game_state=value.gameState,
        away_score=value.awayTeam.score,
        home_score=value.homeTeam.score,
    )
