"""Raw payloads land in storage under their hash and are recorded in source_records.

Blob cases need TEST_STORAGE_CONNECTION_STRING.
"""

from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError
import pytest
from sqlalchemy import Connection, create_engine, text

from app.ingestor.pipeline.landing import (
    RawLanding,
    RawLandingError,
    RawPayload,
    land_raw,
)
from app.ingestor.pipeline.tracking.errors import UnknownIngestionSourceError
from app.ingestor.pipeline.tracking.ingestion_tracking import current_run_id
from app.util.environment import load_storage_settings
from app.util.storage import open_store
from app.util.storage.base import ObjectStore, StorageUnavailableError
from app.util.storage.local import LocalStore


pytestmark = pytest.mark.integration

SOURCE = "landing-test"
FETCHED_AT = datetime(2026, 12, 28, 15, 30, tzinfo=UTC)
CONTENT = b'\x00\xff\r\n{"player": 1}\n'
DIGEST = hashlib.sha256(CONTENT).hexdigest()
KEY = f"raw/{SOURCE}/2026-12-28/{DIGEST}"
PAYLOAD = RawPayload(
    external_key="players?page=1", content=CONTENT, content_type="application/json"
)

SELECT_ROWS = text(
    "SELECT d.code, r.entity_type, r.external_key, r.payload_hash, r.raw_uri, "
    "r.fetched_at, r.payload, r.status, r.ingestion_run_id "
    "FROM source_records r JOIN data_sources d ON d.id = r.source_id "
    "WHERE d.code = :source ORDER BY r.id"
)


@dataclass(slots=True, kw_only=True)
class FailingStore:
    """Writes through to a real store until its allowance is used up."""

    store: ObjectStore
    allowed: int
    failure: StorageUnavailableError = field(default_factory=StorageUnavailableError)

    def read(self, key: str) -> bytes:
        return self.store.read(key)

    def exists(self, key: str) -> bool:
        return self.store.exists(key)

    def write(self, key: str, data: bytes, *, overwrite: bool = False) -> None:
        if self.allowed == 0:
            raise self.failure
        self.allowed -= 1
        self.store.write(key, data, overwrite=overwrite)


@pytest.fixture
def connection(disposable_database_url) -> Generator[Connection]:
    """A transaction that is always rolled back, holding one data source."""
    engine = create_engine(disposable_database_url)
    try:
        with engine.connect() as opened:
            transaction = opened.begin()
            opened.execute(
                text(
                    "INSERT INTO data_sources (code, display_name) "
                    "VALUES (:source, 'Landing test')"
                ),
                {"source": SOURCE},
            )
            try:
                yield opened
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


@pytest.fixture
def local_store(tmp_path: Path) -> LocalStore:
    return LocalStore(directory=tmp_path / "ingestion-data")


@pytest.fixture
def blob_store() -> Generator[ObjectStore]:
    connection_string = os.environ.get("TEST_STORAGE_CONNECTION_STRING")
    if not connection_string:
        raise pytest.skip.Exception("blob tests require TEST_STORAGE_CONNECTION_STRING")
    from azure.storage.blob import ContainerClient

    container = f"landing-{uuid4().hex}"
    settings = load_storage_settings(
        {
            "TRADEVALUE_STORAGE_BACKEND": "blob",
            "TRADEVALUE_STORAGE_CONNECTION_STRING": connection_string,
        }
    )
    with ContainerClient.from_connection_string(connection_string, container) as client:
        client.create_container()
        try:
            with open_store(settings, container) as store:
                yield store
        finally:
            client.delete_container()


@pytest.fixture(params=("local_store", "blob_store"), ids=("local", "blob"))
def store(request: pytest.FixtureRequest) -> ObjectStore:
    return request.getfixturevalue(request.param)


def read_rows(connection: Connection) -> list[tuple[object, ...]]:
    return [tuple(row) for row in connection.execute(SELECT_ROWS, {"source": SOURCE})]


def land(
    store: ObjectStore,
    connection: Connection,
    *payloads: RawPayload,
    fetched_at: datetime = FETCHED_AT,
) -> tuple[RawLanding, ...]:
    return land_raw(
        store,
        connection,
        source_code=SOURCE,
        payloads=payloads,
        fetched_at=fetched_at,
    )


def test_landed_bytes_are_readable_and_recorded(store, connection):
    (landing,) = land(store, connection, PAYLOAD)

    assert store.read(landing.raw_uri) == CONTENT
    assert landing == RawLanding(
        source=SOURCE,
        external_key="players?page=1",
        raw_uri=KEY,
        payload_hash=DIGEST,
        fetched_at=FETCHED_AT,
        content_type="application/json",
    )
    assert read_rows(connection) == [
        (
            SOURCE,
            "raw_payload",
            "players?page=1",
            DIGEST,
            KEY,
            FETCHED_AT,
            None,
            None,
            None,
        )
    ]


def test_every_payload_is_landed_and_returned_in_order(store, connection):
    second = RawPayload(
        external_key="players?page=2", content=b"two", content_type="text/csv"
    )

    landings = land(store, connection, PAYLOAD, second)

    assert [item.external_key for item in landings] == [
        "players?page=1",
        "players?page=2",
    ]
    assert [store.read(item.raw_uri) for item in landings] == [CONTENT, b"two"]
    assert len(read_rows(connection)) == 2


def test_the_key_is_dated_by_the_utc_day(local_store, connection):
    evening = datetime(2026, 12, 27, 20, 0, tzinfo=timezone(timedelta(hours=-5)))

    (landing,) = land(local_store, connection, PAYLOAD, fetched_at=evening)

    assert landing.raw_uri == KEY


def test_the_row_carries_the_current_ingestion_run(local_store, connection):
    run_id = connection.execute(
        text(
            "INSERT INTO ingestion_runs (source_id, job_name) "
            "SELECT id, 'landing' FROM data_sources WHERE code = :source "
            "RETURNING id"
        ),
        {"source": SOURCE},
    ).scalar_one()
    token = current_run_id.set(run_id)
    try:
        land(local_store, connection, PAYLOAD)
    finally:
        current_run_id.reset(token)

    assert [row[-1] for row in read_rows(connection)] == [run_id]


def test_the_same_bytes_twice_in_a_day_are_not_rewritten(store, connection):
    first = land(store, connection, PAYLOAD)
    second = land(
        store, connection, PAYLOAD, fetched_at=FETCHED_AT + timedelta(hours=1)
    )

    assert [item.raw_uri for item in first + second] == [KEY, KEY]
    assert store.read(KEY) == CONTENT
    assert len(read_rows(connection)) == 1


def test_an_existing_file_is_left_alone(local_store, connection):
    land(local_store, connection, PAYLOAD)
    stored = local_store.locate(KEY)
    before = stored.stat()

    land(local_store, connection, PAYLOAD)

    after = stored.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


@pytest.mark.parametrize("allowed", (0, 1), ids=("first-write", "second-write"))
def test_a_failed_write_names_the_source_and_records_nothing(
    store, connection, allowed
):
    failing = FailingStore(store=store, allowed=allowed)
    second = RawPayload(
        external_key="players?page=2", content=b"two", content_type="text/csv"
    )

    with pytest.raises(RawLandingError, match=SOURCE) as raised:
        land(failing, connection, PAYLOAD, second)

    assert raised.value.source == SOURCE
    assert raised.value.__cause__ is failing.failure
    assert read_rows(connection) == []


def test_an_unwritable_local_store_records_nothing(connection, tmp_path):
    tmp_path.joinpath("blocked").write_bytes(b"")
    store = LocalStore(directory=tmp_path / "blocked")

    with pytest.raises(RawLandingError, match=SOURCE) as raised:
        land(store, connection, PAYLOAD)

    assert isinstance(raised.value.__cause__, StorageUnavailableError)
    assert read_rows(connection) == []


def test_an_unknown_source_writes_nothing(local_store, connection):
    with pytest.raises(UnknownIngestionSourceError):
        land_raw(
            local_store,
            connection,
            source_code="not-a-source",
            payloads=(PAYLOAD,),
            fetched_at=FETCHED_AT,
        )

    assert local_store.directory.exists() is False


@pytest.mark.parametrize(
    ("external_key", "fetched_at"),
    [
        pytest.param("", FETCHED_AT, id="empty-external-key"),
        pytest.param("players", datetime(2026, 12, 28), id="naive-fetch-time"),
    ],
)
def test_an_invalid_record_writes_nothing(
    local_store, connection, external_key, fetched_at
):
    payload = RawPayload(
        external_key=external_key, content=CONTENT, content_type="application/json"
    )

    with pytest.raises(ValidationError):
        land(local_store, connection, payload, fetched_at=fetched_at)

    assert local_store.directory.exists() is False
    assert read_rows(connection) == []
