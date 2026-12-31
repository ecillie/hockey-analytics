"""The revision that tags team stints marks old roster rows and keeps every stint."""

from collections.abc import Generator

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import IntegrityError

from app.util.tests.migrations import ROOT, open_migration_database, run_command

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("isolate_command_logging"),
]

ALEMBIC = ("-m", "alembic", "-c", str(ROOT.joinpath("backend", "alembic.ini")))
PREVIOUS_REVISION = "20261228_0001"
REVISION = "20261231_0001"

INSERT_PLAYER = text(
    "INSERT INTO players (first_name, last_name) VALUES ('A', 'B') RETURNING id"
)
INSERT_TEAM = text(
    "INSERT INTO teams (abbreviation, name) VALUES ('AAA', 'Team') RETURNING id"
)
INSERT_STINT = text(
    "INSERT INTO player_team_stints "
    "(player_id, season_start_year, team_id, joined_on, roster_status, updated_at) "
    "VALUES (:player_id, 2024, :team_id, :joined_on, :status, '2020-01-01+00') "
    "RETURNING id"
)
SELECT_STINTS = text(
    "SELECT id, player_id, season_start_year, team_id, joined_on, departed_on, "
    "roster_status, created_at, updated_at FROM player_team_stints ORDER BY id"
)
SELECT_TAGS = text(
    "SELECT roster_status, code, is_derived FROM player_team_stints AS stint "
    "LEFT JOIN data_sources ON data_sources.id = stint.source_id ORDER BY stint.id"
)
OLD_STATUSES = ("ACTIVE", "MINORS", None, "ACTIVE")


@pytest.fixture
def database(disposable_database_url) -> Generator[tuple[str, Engine]]:
    with open_migration_database(disposable_database_url) as url:
        run_command(url, *ALEMBIC, "upgrade", PREVIOUS_REVISION)
        engine = create_engine(url)
        try:
            with engine.begin() as connection:
                player_id = connection.execute(INSERT_PLAYER).scalar_one()
                team_id = connection.execute(INSERT_TEAM).scalar_one()
                for day, status in enumerate(OLD_STATUSES, start=1):
                    connection.execute(
                        INSERT_STINT,
                        {
                            "player_id": player_id,
                            "team_id": team_id,
                            "joined_on": f"2024-10-0{day}",
                            "status": status,
                        },
                    )
            yield url, engine
        finally:
            engine.dispose()


@pytest.fixture
def upgraded(database) -> tuple[str, Engine]:
    run_command(database[0], *ALEMBIC, "upgrade", REVISION)
    return database


def read(engine: Engine, statement) -> list[tuple[object, ...]]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(statement)]


def test_upgrade_tags_only_active_stints_and_leaves_them_otherwise_alone(database):
    url, engine = database
    before = read(engine, SELECT_STINTS)

    run_command(url, *ALEMBIC, "upgrade", REVISION)

    assert read(engine, SELECT_STINTS) == before
    assert read(engine, SELECT_TAGS) == [
        ("ACTIVE", "nhl", False),
        ("MINORS", None, False),
        (None, None, False),
        ("ACTIVE", "nhl", False),
    ]


def test_a_stint_inserted_without_tags_has_no_source(upgraded):
    _, engine = upgraded

    with engine.begin() as connection:
        connection.execute(
            INSERT_STINT,
            {"player_id": 1, "team_id": 1, "joined_on": None, "status": "ACTIVE"},
        )

    assert read(engine, SELECT_TAGS)[-1] == ("ACTIVE", None, False)


def test_an_unknown_source_is_refused(upgraded):
    _, engine = upgraded

    with pytest.raises(IntegrityError, match="player_team_stints_source_id_fkey"):
        with engine.begin() as connection:
            connection.execute(text("UPDATE player_team_stints SET source_id = -1"))


def test_downgrade_removes_both_columns_and_keeps_every_stint(database):
    url, engine = database
    before = read(engine, SELECT_STINTS)
    run_command(url, *ALEMBIC, "upgrade", REVISION)

    run_command(url, *ALEMBIC, "downgrade", "-1")

    assert read(engine, SELECT_STINTS) == before
    columns = read(
        engine,
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'player_team_stints' "
            "AND column_name IN ('source_id', 'is_derived')"
        ),
    )
    assert columns == []
