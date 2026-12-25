"""Single-row NHL inserts ask PostgreSQL to return nothing."""

from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import date
from functools import partial

import pytest
from sqlalchemy import Engine, event

from app.db.database import (
    open_database_connection_transaction,
    open_database_cursor,
    open_database_transaction,
)
from app.ingestor.pipeline.domain import Game, Player, RosterPlayer, Team
from app.ingestor.sources.nhl.rosters.persist import PostgresNhlRosterRepository
from app.ingestor.sources.nhl.rosters.rules import NhlRosterSnapshot
from app.ingestor.sources.nhl.schedule.persist import PostgresScheduleRepository
from app.ingestor.sources.nhl.schedule.rules import ScheduleSnapshot
from app.util.config import AppEnvironment, DatabaseSettings


@dataclass(slots=True, kw_only=True, frozen=True)
class StatementRecorder:
    statements: list[str] = field(default_factory=list)

    def record(
        self,
        connection: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        self.statements.append(statement)


@pytest.mark.integration
class TestSingleRowInserts:
    @pytest.fixture
    def settings(self, disposable_database_url):
        settings = DatabaseSettings(
            environment=AppEnvironment.DEV, database_url=disposable_database_url
        )
        with (
            open_database_transaction(settings) as connection,
            open_database_cursor(connection) as cursor,
        ):
            cursor.execute("TRUNCATE teams, players, games RESTART IDENTITY CASCADE")
        return settings

    @pytest.fixture
    def recorder(self) -> Generator[StatementRecorder]:
        recorder = StatementRecorder()
        event.listen(Engine, "before_cursor_execute", recorder.record)
        try:
            yield recorder
        finally:
            event.remove(Engine, "before_cursor_execute", recorder.record)

    def inserts(self, recorder: StatementRecorder, table: str) -> list[str]:
        return [
            statement
            for statement in recorder.statements
            if statement.startswith(f"INSERT INTO {table} ")
        ]

    def test_roster_stint_insert_returns_nothing(self, settings, recorder):
        repository = PostgresNhlRosterRepository(
            transaction=partial(open_database_connection_transaction, settings)
        )
        repository.persist(
            NhlRosterSnapshot(
                season=2025,
                teams=(Team(abbreviation="TOR"),),
                players=(
                    RosterPlayer(
                        team="TOR",
                        player=Player(external_id="7", name="Fixture Player"),
                        birth_country=None,
                    ),
                ),
            )
        )
        (statement,) = self.inserts(recorder, "player_team_stints")
        assert "RETURNING" not in statement

    def test_game_insert_returns_nothing(self, settings, recorder):
        repository = PostgresScheduleRepository(
            transaction=partial(open_database_connection_transaction, settings)
        )
        repository.persist(
            ScheduleSnapshot(
                season=2025,
                games=(
                    Game(
                        external_id=2025020001,
                        game_date=date(2025, 10, 7),
                        away_team="TOR",
                        home_team="MTL",
                        start_time_utc=None,
                        venue=None,
                        game_state="FUT",
                        away_score=None,
                        home_score=None,
                    ),
                ),
                records_read=1,
            )
        )
        (statement,) = self.inserts(recorder, "games")
        assert "RETURNING" not in statement
