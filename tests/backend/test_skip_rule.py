"""A source whose landed payloads match its last successful run is skipped."""

from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Connection, create_engine, text

from app.ingestor.pipeline.landing import (
    RawLanding,
    RawPayload,
    force_reload,
    is_unchanged,
    land_raw,
)
from app.ingestor.pipeline.tracking.ingestion_tracking import current_run_id
from app.util.storage.local import LocalStore


pytestmark = pytest.mark.integration

SOURCE = "skip-test"
OTHER_SOURCE = "skip-test-other"
JOB = "load"
STARTED_AT = datetime(2026, 12, 28, 15, 30, tzinfo=UTC)
A = {"players?page=1": b"one", "players?page=2": b"two"}
B = {"players?page=1": b"one", "players?page=2": b"changed"}


@dataclass(slots=True, kw_only=True)
class Loads:
    """Runs of one ingestion job, each landing what it fetched."""

    connection: Connection
    store: LocalStore
    started: int = 0

    def start(self, *, source: str = SOURCE, job: str = JOB) -> int:
        self.started += 1
        return self.connection.execute(
            text(
                "INSERT INTO ingestion_runs (source_id, job_name, started_at) "
                "SELECT id, :job, :started_at FROM data_sources WHERE code = :source "
                "RETURNING id"
            ),
            {
                "source": source,
                "job": job,
                "started_at": STARTED_AT + timedelta(minutes=self.started),
            },
        ).scalar_one()

    def finish(self, run_id: int, status: str) -> None:
        self.connection.execute(
            text("UPDATE ingestion_runs SET status = :status WHERE id = :id"),
            {"status": status, "id": run_id},
        )

    def land(
        self, run_id: int, pages: dict[str, bytes], *, source: str = SOURCE
    ) -> tuple[RawLanding, ...]:
        token = current_run_id.set(run_id)
        try:
            return land_raw(
                self.store,
                self.connection,
                source_code=source,
                payloads=tuple(
                    RawPayload(
                        external_key=key, content=content, content_type="text/plain"
                    )
                    for key, content in pages.items()
                ),
                fetched_at=STARTED_AT,
            )
        finally:
            current_run_id.reset(token)

    def decide(
        self,
        run_id: int,
        landings: tuple[RawLanding, ...],
        *,
        force: bool = False,
        batch: bool = False,
    ) -> bool:
        token = current_run_id.set(run_id)
        try:
            return is_unchanged(
                self.connection, landings=landings, force=force, batch=batch
            )
        finally:
            current_run_id.reset(token)

    def load(
        self,
        pages: dict[str, bytes],
        *,
        status: str = "succeeded",
        source: str = SOURCE,
        job: str = JOB,
    ) -> None:
        run_id = self.start(source=source, job=job)
        self.land(run_id, pages, source=source)
        self.finish(run_id, status)

    def next_skips(self, pages: dict[str, bytes], *, batch: bool = False) -> bool:
        run_id = self.start()
        return self.decide(run_id, self.land(run_id, pages), batch=batch)


@pytest.fixture
def loads(disposable_database_url, tmp_path: Path) -> Generator[Loads]:
    """A transaction that is always rolled back, holding two data sources."""
    engine = create_engine(disposable_database_url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            connection.execute(
                text(
                    "INSERT INTO data_sources (code, display_name) "
                    "VALUES (:source, 'Skip test'), (:other, 'Skip test other')"
                ),
                {"source": SOURCE, "other": OTHER_SOURCE},
            )
            try:
                yield Loads(
                    connection=connection,
                    store=LocalStore(directory=tmp_path / "ingestion-data"),
                )
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_the_set_of_the_last_successful_run_is_skipped(loads):
    loads.load(A)

    assert loads.next_skips(A) is True


@pytest.mark.parametrize(
    "pages",
    [
        pytest.param(A | {"players?page=3": b"three"}, id="added"),
        pytest.param({"players?page=1": b"one"}, id="removed"),
        pytest.param(B, id="changed"),
        pytest.param(
            {"players?page=1": b"one", "players?page=3": b"two"}, id="renamed"
        ),
        pytest.param(
            {"players?page=1": b"two", "players?page=2": b"one"}, id="swapped"
        ),
    ],
)
def test_a_different_set_is_not_skipped(loads, pages):
    loads.load(A)

    assert loads.next_skips(pages) is False


@pytest.mark.parametrize("status", ("running", "failed", "cancelled"))
def test_a_set_that_never_committed_is_not_skipped(loads, status):
    loads.load(A, status=status)

    assert loads.next_skips(A) is False


@pytest.mark.parametrize("status", ("failed", "cancelled"))
def test_an_unsuccessful_run_does_not_replace_the_last_successful_one(loads, status):
    loads.load(A)
    loads.load(B, status=status)

    assert loads.next_skips(A) is True


def test_only_the_newest_successful_run_counts(loads):
    loads.load(A)
    loads.load(B)

    assert loads.next_skips(A) is False


def test_a_skipped_run_is_the_next_last_successful_one(loads):
    loads.load(A)
    run_id = loads.start()
    assert loads.decide(run_id, loads.land(run_id, A)) is True
    loads.finish(run_id, "succeeded")

    assert loads.next_skips(A) is True


def test_a_successful_run_without_payloads_is_passed_over(loads):
    loads.load(A)
    loads.load({})

    assert loads.next_skips(A) is True


@pytest.mark.parametrize(
    ("source", "job"),
    [
        pytest.param(SOURCE, "another-job", id="other-job"),
        pytest.param(OTHER_SOURCE, JOB, id="other-source"),
    ],
)
def test_other_runs_are_not_compared(loads, source, job):
    loads.load(A, source=source, job=job)

    assert loads.next_skips(A) is False


def test_the_set_includes_records_of_other_sources_in_the_run(loads):
    previous = loads.start()
    loads.land(previous, {"players?page=1": b"one"})
    loads.land(previous, {"fallback": b"page"}, source=OTHER_SOURCE)
    loads.finish(previous, "succeeded")
    current = loads.start()
    own = loads.land(current, {"players?page=1": b"one"})
    fallback = loads.land(current, {"fallback": b"page"}, source=OTHER_SOURCE)

    assert loads.decide(current, own + fallback) is True
    assert loads.decide(current, own) is False


def test_a_batch_is_skipped_when_every_pair_was_in_the_last_run(loads):
    loads.load(A)

    assert loads.next_skips({"players?page=2": b"two"}, batch=True) is True


@pytest.mark.parametrize(
    "pages",
    [
        pytest.param(B, id="changed"),
        pytest.param(A | {"players?page=3": b"three"}, id="added"),
    ],
)
def test_a_batch_with_a_new_pair_is_not_skipped(loads, pages):
    loads.load(A)

    assert loads.next_skips(pages, batch=True) is False


@pytest.mark.parametrize("status", ("running", "failed", "cancelled"))
def test_a_batch_changed_since_the_last_successful_run_is_not_skipped(loads, status):
    loads.load(A)
    loads.load({"players?page=2": b"changed"}, status=status)

    assert loads.next_skips({"players?page=2": b"two"}, batch=True) is False
    assert loads.next_skips({"players?page=1": b"one"}, batch=True) is True


def test_a_newer_run_of_the_same_payload_keeps_the_batch_skipped(loads):
    loads.load(A)
    loads.load(A, status="failed")

    assert loads.next_skips(A, batch=True) is True


def test_an_older_or_unrelated_change_does_not_stop_a_batch(loads):
    loads.load(B, status="failed")
    loads.load(A)
    loads.load(B, status="failed", job="another-job")

    assert loads.next_skips(A, batch=True) is True


@pytest.mark.parametrize("batch", (False, True), ids=("whole", "batch"))
def test_a_forced_reload_skips_nothing_until_it_ends(loads, batch):
    loads.load(A)
    run_id = loads.start()
    landings = loads.land(run_id, A)

    with force_reload(True):
        assert loads.decide(run_id, landings, batch=batch) is False
    assert loads.decide(run_id, landings, batch=batch) is True


@pytest.mark.parametrize("batch", (False, True), ids=("whole", "batch"))
def test_force_skips_nothing(loads, batch):
    loads.load(A)
    run_id = loads.start()

    assert loads.decide(run_id, loads.land(run_id, A), force=True, batch=batch) is False


@pytest.mark.parametrize("batch", (False, True), ids=("whole", "batch"))
def test_an_empty_set_is_not_skipped(loads, batch):
    loads.load(A)

    assert loads.decide(loads.start(), (), batch=batch) is False


def test_nothing_is_skipped_outside_a_run(loads):
    loads.load(A)
    landings = loads.land(loads.start(), A)

    assert is_unchanged(loads.connection, landings=landings) is False


def test_the_first_run_is_not_skipped(loads):
    assert loads.next_skips(A) is False


def test_the_decision_writes_nothing(loads):
    loads.load(A)
    run_id = loads.start()
    landings = loads.land(run_id, A)
    # PostgreSQL rejects every write from here until the rollback.
    loads.connection.execute(text("SET TRANSACTION READ ONLY"))

    assert loads.decide(run_id, landings) is True
