"""What an NHL roster run leaves on players that are already stored."""

from collections.abc import Generator
from datetime import date
from functools import partial

import pytest
from sqlalchemy import Engine, insert, select, text

from app.db.database import (
    open_database_connection_transaction,
    open_database_resources,
)
from app.db.models.players import Player as PlayerRecord, PlayerExternalId
from app.ingestor.pipeline.domain import Team
from app.ingestor.pipeline.repository import load_source_ids
from app.ingestor.pipeline.schemas import Roster
from app.ingestor.sources.nhl.rosters.parse import parse_roster_players
from app.ingestor.sources.nhl.rosters.persist import PostgresNhlRosterRepository
from app.ingestor.sources.nhl.rosters.rules import NhlRosterSnapshot
from app.util.config import AppEnvironment, DatabaseSettings

pytestmark = pytest.mark.integration

RESET_SQL = "TRUNCATE teams, players RESTART IDENTITY CASCADE"


@pytest.fixture
def settings(disposable_database_url):
    return DatabaseSettings(
        environment=AppEnvironment.DEV, database_url=disposable_database_url
    )


@pytest.fixture
def engine(settings) -> Generator[Engine]:
    with open_database_resources(settings) as resources:
        with resources.engine.begin() as connection:
            connection.execute(text(RESET_SQL))
        try:
            yield resources.engine
        finally:
            with resources.engine.begin() as connection:
                connection.execute(text(RESET_SQL))


def seed_player(engine: Engine, *links: tuple[str, str], first_name: str) -> int:
    """An inactive player with every optional field filled, so a lost value shows."""
    with engine.begin() as connection:
        player_id = connection.execute(
            insert(PlayerRecord)
            .values(
                first_name=first_name,
                last_name="Stored",
                birth_date=date(1990, 1, 2),
                primary_position="D",
                shoots_catches="R",
                nationality="SWE",
                active=False,
            )
            .returning(PlayerRecord.id)
        ).scalar_one()
        sources = load_source_ids(connection)
        for code, external_id in links:
            connection.execute(
                insert(PlayerExternalId).values(
                    player_id=player_id,
                    source_id=sources[code],
                    external_id=external_id,
                )
            )
    return player_id


def ingest_roster(settings: DatabaseSettings, *entries: dict[str, object]) -> None:
    roster = Roster.model_validate(
        {"forwards": list(entries), "defensemen": [], "goalies": []}
    )
    PostgresNhlRosterRepository(
        transaction=partial(open_database_connection_transaction, settings)
    ).persist(
        NhlRosterSnapshot(
            season=2025,
            teams=(Team(abbreviation="TOR"),),
            players=parse_roster_players(roster, team="TOR"),
        )
    )


def entry(
    player_id: int, first: str | None, last: str | None, **fields: str
) -> dict[str, object]:
    return {
        "id": player_id,
        "firstName": None if first is None else {"default": first},
        "lastName": None if last is None else {"default": last},
        **fields,
    }


def read_player(engine: Engine, player_id: int):
    with engine.connect() as connection:
        return connection.execute(
            select(PlayerRecord.__table__).where(PlayerRecord.id == player_id)
        ).one()


def test_moneypuck_linked_country_is_saved_as_three_letter_code(settings, engine):
    player_id = seed_player(engine, ("moneypuck", "1"), first_name="Puck")

    ingest_roster(settings, entry(1, "Puck", "Stored", birthCountry=" can "))

    assert read_player(engine, player_id).nationality == "CAN"


def test_moneypuck_linked_missing_values_keep_the_stored_ones(settings, engine):
    player_id = seed_player(engine, ("moneypuck", "1"), first_name="Puck")

    ingest_roster(settings, entry(1, "Puck", "Stored"))

    player = read_player(engine, player_id)
    assert (
        player.nationality,
        player.birth_date,
        player.primary_position,
        player.shoots_catches,
    ) == ("SWE", date(1990, 1, 2), "D", "R")


def test_nhl_link_wins_over_a_different_moneypuck_link(settings, engine):
    puck = seed_player(engine, ("moneypuck", "1"), first_name="Puck")
    nhl = seed_player(engine, ("nhl", "1"), first_name="Nhl")
    before = read_player(engine, puck)

    ingest_roster(settings, entry(1, "New", "Name"))

    player = read_player(engine, nhl)
    assert (player.first_name, player.last_name) == ("New", "Name")
    assert read_player(engine, puck) == before


@pytest.mark.parametrize("code", ["nhl", "moneypuck"])
def test_blank_feed_name_keeps_the_stored_name(code, settings, engine):
    player_id = seed_player(engine, (code, "1"), first_name="Kept")

    ingest_roster(settings, entry(1, None, None))

    player = read_player(engine, player_id)
    assert (player.first_name, player.last_name) == ("Kept", "Stored")


@pytest.mark.parametrize("code", ["nhl", "moneypuck"])
def test_rostered_player_is_left_active(code, settings, engine):
    player_id = seed_player(engine, (code, "1"), first_name="Idle")

    ingest_roster(settings, entry(1, "Idle", "Stored"))

    assert read_player(engine, player_id).active is True
