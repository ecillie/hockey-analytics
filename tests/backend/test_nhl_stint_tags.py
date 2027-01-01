"""How the NHL roster and stats saves tag the team stints they write."""

from collections.abc import Callable, Generator
from datetime import UTC, date, datetime
from functools import partial

import pytest
from sqlalchemy import Engine, select, text, update

from app.db.database import (
    open_database_connection_transaction,
    open_database_resources,
)
from app.db.models.players import PlayerTeamStint
from app.ingestor.pipeline.domain import (
    Player,
    PlayerKind,
    RosterPlayer,
    StatRow,
    Team,
    select_stat_layout,
)
from app.ingestor.pipeline.repository import load_source_ids
from app.ingestor.sources.nhl.rosters.persist import PostgresNhlRosterRepository
from app.ingestor.sources.nhl.rosters.rules import NhlRosterSnapshot
from app.ingestor.sources.nhl.stats.persist import PostgresNhlStatsRepository
from app.ingestor.sources.nhl.stats.rules import NhlStatsSnapshot
from app.util.config import AppEnvironment, DatabaseSettings

pytestmark = pytest.mark.integration

RESET_SQL = "TRUNCATE teams, players RESTART IDENTITY CASCADE"
STORED_TIME = datetime(2020, 1, 1, tzinfo=UTC)

type Save = Callable[[DatabaseSettings], None]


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


def save_roster(settings: DatabaseSettings) -> None:
    PostgresNhlRosterRepository(
        transaction=partial(open_database_connection_transaction, settings)
    ).persist(
        NhlRosterSnapshot(
            season=2025,
            teams=(Team(abbreviation="TOR"),),
            players=(
                RosterPlayer(
                    team="TOR",
                    player=Player(external_id="7", name="Fixture Player"),
                ),
            ),
        )
    )


def save_stats(settings: DatabaseSettings) -> None:
    layout = select_stat_layout(PlayerKind.SKATER, advanced=False)
    PostgresNhlStatsRepository(
        transaction=partial(open_database_connection_transaction, settings)
    ).persist(
        NhlStatsSnapshot(
            rows=(
                StatRow(
                    kind=PlayerKind.SKATER,
                    external_id="7",
                    season=2025,
                    name="Fixture Player",
                    position="C",
                    teams=("TOR",),
                    game_type=2,
                    situation=None,
                    metrics=(0,) * len(layout.metrics),
                    source_row_hash="fixture",
                ),
            )
        )
    )


both_saves = pytest.mark.parametrize(
    "save", [save_roster, save_stats], ids=["roster", "stats"]
)


def read_stint(engine: Engine):
    with engine.connect() as connection:
        return connection.execute(select(PlayerTeamStint.__table__)).one()


def read_source_ids(engine: Engine) -> dict[str, int]:
    with engine.connect() as connection:
        return load_source_ids(connection)


def store_stint(engine: Engine, *, source_id: int | None, is_derived: bool) -> None:
    """Replace the tags of the saved stint with those of an older one."""
    with engine.begin() as connection:
        connection.execute(
            update(PlayerTeamStint).values(
                source_id=source_id,
                is_derived=is_derived,
                joined_on=None,
                departed_on=date(2026, 1, 2),
                roster_status="MINORS",
                updated_at=STORED_TIME,
            )
        )


@both_saves
def test_new_stint_is_tagged_as_reported_by_nhl(settings, engine, save: Save):
    save(settings)

    stint = read_stint(engine)
    assert (stint.source_id, stint.is_derived) == (
        read_source_ids(engine)["nhl"],
        False,
    )


@both_saves
@pytest.mark.parametrize(
    ("source", "is_derived"),
    [(None, False), ("moneypuck", True), ("nhl", True)],
    ids=["untagged", "derived", "derived-nhl"],
)
def test_untagged_or_derived_stint_takes_the_nhl_tag(
    settings, engine, save: Save, source: str | None, is_derived: bool
):
    save(settings)
    sources = read_source_ids(engine)
    source_id = None if source is None else sources[source]
    store_stint(engine, source_id=source_id, is_derived=is_derived)
    before = read_stint(engine)

    save(settings)

    after = read_stint(engine)
    assert (after.source_id, after.is_derived) == (sources["nhl"], False)
    assert after.updated_at > before.updated_at
    assert (
        after.id,
        after.team_id,
        after.joined_on,
        after.departed_on,
        after.roster_status,
        after.created_at,
    ) == (
        before.id,
        before.team_id,
        before.joined_on,
        before.departed_on,
        before.roster_status,
        before.created_at,
    )


@both_saves
def test_saving_again_leaves_the_stint_unchanged(settings, engine, save: Save):
    save(settings)
    before = read_stint(engine)

    save(settings)

    assert read_stint(engine) == before


@both_saves
def test_stint_reported_by_another_source_keeps_its_tag(settings, engine, save: Save):
    save(settings)
    store_stint(
        engine, source_id=read_source_ids(engine)["moneypuck"], is_derived=False
    )
    before = read_stint(engine)

    save(settings)

    assert read_stint(engine) == before
