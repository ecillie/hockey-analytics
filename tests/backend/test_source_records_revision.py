"""The revision that lets source_records point at raw files keeps existing rows."""

from collections.abc import Generator

import pytest
from sqlalchemy import Engine, create_engine, text

from app.db.models.ingestion import DataSource
from app.ingestor.pipeline.contracts.domain import Candidate
from app.ingestor.pipeline.contracts.repository import save_source_records_bulk
from app.ingestor.pipeline.tracking.ingestion_tracking import current_run_id
from app.util.tests.migrations import ROOT, open_migration_database, run_command

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("isolate_command_logging"),
]

ALEMBIC = ("-m", "alembic", "-c", str(ROOT.joinpath("backend", "alembic.ini")))
PREVIOUS_REVISION = "20261220_0001"
REVISION = "20261228_0001"

INSERT_OLD_ROW = text(
    "INSERT INTO source_records "
    "(source_id, entity_type, external_key, payload_hash, payload) "
    "SELECT id, 'player', 'old', 'hash-old', '{\"a\": 1}' "
    "FROM data_sources WHERE code = 'nhl'"
)
INSERT_RAW_ROW = text(
    "INSERT INTO source_records "
    "(source_id, entity_type, external_key, payload_hash, raw_uri, status) "
    "SELECT id, 'player', 'raw', 'hash-raw', 'nhl/raw.json', 'succeeded' "
    "FROM data_sources WHERE code = 'nhl'"
)
INSERT_RUN = text(
    "INSERT INTO ingestion_runs (source_id, job_name) "
    "SELECT id, 'contracts' FROM data_sources WHERE code = 'nhl' "
    "RETURNING id"
)
SELECT_ROWS = text(
    "SELECT external_key, payload_hash, payload FROM source_records ORDER BY id"
)


@pytest.fixture
def database(disposable_database_url) -> Generator[tuple[str, Engine]]:
    with open_migration_database(disposable_database_url) as url:
        run_command(url, *ALEMBIC, "upgrade", PREVIOUS_REVISION)
        engine = create_engine(url)
        try:
            with engine.begin() as connection:
                connection.execute(INSERT_OLD_ROW)
            yield url, engine
        finally:
            engine.dispose()


@pytest.fixture
def upgraded(database) -> tuple[str, Engine]:
    run_command(database[0], *ALEMBIC, "upgrade", REVISION)
    return database


def read_rows(engine: Engine) -> list[tuple[object, ...]]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(SELECT_ROWS)]


def save_in_run(engine: Engine, run_id: int | None, value: int) -> None:
    candidate = Candidate(
        player_id=1,
        first_name="A",
        last_name="B",
        nhl_id="8470000",
        missing_seasons=(),
    )
    token = current_run_id.set(run_id)
    try:
        with engine.begin() as connection:
            source_id = connection.execute(
                text(f"SELECT id FROM {DataSource.__tablename__} WHERE code = 'nhl'")
            ).scalar_one()
            save_source_records_bulk(
                connection,
                source_id,
                "capspace",
                [(candidate, {"status": "succeeded", "v": value})],
            )
    finally:
        current_run_id.reset(token)


def create_run(engine: Engine) -> int:
    with engine.begin() as connection:
        return connection.execute(INSERT_RUN).scalar_one()


def test_existing_rows_survive_upgrade_and_downgrade(database):
    url, engine = database
    before = read_rows(engine)

    run_command(url, *ALEMBIC, "upgrade", REVISION)
    upgraded_rows = read_rows(engine)
    run_command(url, *ALEMBIC, "downgrade", "-1")

    assert upgraded_rows == before
    assert read_rows(engine) == before


def test_a_raw_file_record_needs_no_payload(upgraded):
    _, engine = upgraded

    with engine.begin() as connection:
        connection.execute(INSERT_RAW_ROW)

    assert read_rows(engine)[-1] == ("raw", "hash-raw", None)


def test_a_hash_is_recorded_again_after_a_different_one(upgraded):
    _, engine = upgraded

    for value in (1, 2, 1):
        save_in_run(engine, create_run(engine), value)

    hashes = [row[1] for row in read_rows(engine)[1:]]
    assert len(hashes) == 3
    assert hashes[0] == hashes[2] != hashes[1]


@pytest.mark.parametrize("has_run", (True, False), ids=("same-run", "no-run"))
def test_a_repeated_hash_within_one_run_is_stored_once(upgraded, has_run):
    _, engine = upgraded
    run_id = create_run(engine) if has_run else None

    save_in_run(engine, run_id, 1)
    save_in_run(engine, run_id, 1)

    assert len(read_rows(engine)) == 2


@pytest.fixture(params=("null-payload", "repeated-hash"))
def new_style_rows(request, upgraded) -> tuple[str, Engine]:
    _, engine = upgraded
    if request.param == "null-payload":
        with engine.begin() as connection:
            connection.execute(INSERT_RAW_ROW)
        return upgraded
    save_in_run(engine, create_run(engine), 1)
    save_in_run(engine, create_run(engine), 1)
    return upgraded


def test_downgrade_fails_and_keeps_new_style_rows(new_style_rows):
    url, engine = new_style_rows
    before = read_rows(engine)

    run_command(url, *ALEMBIC, "downgrade", "-1", success=False)

    assert read_rows(engine) == before
    current = run_command(url, *ALEMBIC, "current")
    assert REVISION in current.stdout
