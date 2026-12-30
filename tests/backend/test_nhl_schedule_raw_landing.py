"""NHL schedule pages are landed before any game is saved."""

import hashlib
import json
import logging
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, field
from io import StringIO

import pytest
import requests
from sqlalchemy import text

from app.ingestor import ingestion
from app.ingestor.pipeline.errors import IngestionValidationError
from app.ingestor.pipeline.landing import RawLandingError, RawPayload, force_reload
from app.ingestor.pipeline.repository.http import SessionSourceClient
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.sources.nhl.schedule.client import ScheduleService
from app.ingestor.sources.nhl.schedule.rules import ScheduleOptions
from app.ingestor.sources.nhl.tests.fakes import MemoryScheduleRepository
from app.util.environment import load_storage_settings
from app.util.observability.domain import (
    InvocationContext,
    LogFormat,
    LoggingSettings,
)
from app.util.observability.sinks import build_diagnostic_handler
from app.util.storage import StorageUnavailableError, open_store

SEASON = 2025
FIRST_DATE = f"{SEASON}-10-01"
SECOND_DATE = f"{SEASON}-10-08"
FIRST_KEY = f"schedule/{FIRST_DATE}/{SEASON}"
SECOND_KEY = f"schedule/{SECOND_DATE}/{SEASON}"
KEYS = {FIRST_KEY, SECOND_KEY}


def encode_page(day: str, game_id: int, next_date: str | None) -> bytes:
    """Compact, as the feed sends it, and unlike json.dumps' default spacing."""
    game = {
        "id": game_id,
        "gameType": 2,
        "awayTeam": {"abbrev": "AAA", "score": 2},
        "homeTeam": {"abbrev": "BBB", "score": 3},
        "gameState": "FINAL",
    }
    body = {"nextStartDate": next_date, "gameWeek": [{"date": day, "games": [game]}]}
    return json.dumps(body, separators=(",", ":")).encode()


FIRST_PAGE = encode_page(FIRST_DATE, 2025020001, SECOND_DATE)
SECOND_PAGE = encode_page(SECOND_DATE, 2025020002, None)


@dataclass(slots=True, kw_only=True, frozen=True)
class BytesResponse:
    content: bytes

    @property
    def text(self) -> str:
        raise AssertionError("the exact bytes are wanted, not decoded text")

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        raise AssertionError("the response is parsed from the bytes that are landed")


@dataclass(slots=True, kw_only=True, frozen=True)
class ScheduleBytesSession:
    """Two pages of one game each, unless replaced; keyed by the date asked for."""

    replaced: Mapping[str, bytes | Exception] = field(default_factory=dict)

    def get(
        self, url: str, *, timeout: float, params: Mapping[str, str | int] | None = None
    ) -> BytesResponse:
        day = url.rsplit("/", 1)[-1]
        pages = {FIRST_DATE: FIRST_PAGE, SECOND_DATE: SECOND_PAGE}
        content = self.replaced.get(day, pages.get(day, FIRST_PAGE))
        if isinstance(content, Exception):
            raise content
        return BytesResponse(content=content)


@dataclass(slots=True, kw_only=True)
class RecordingLand:
    repository: MemoryScheduleRepository
    unchanged: bool = False
    failure: Exception | None = None
    calls: list[tuple[str, tuple[RawPayload, ...]]] = field(default_factory=list)

    def __call__(self, source_code: str, payloads: Sequence[RawPayload]) -> bool:
        assert self.repository.snapshots == []
        self.calls.append((source_code, tuple(payloads)))
        if self.failure is not None:
            # As land_source does over the Azure SDK, whose `from None` hides
            # the error that was being handled when landing started.
            try:
                raise StorageUnavailableError("fixture") from None
            except StorageUnavailableError as error:
                raise self.failure from error
        return self.unchanged

    def landed(self) -> dict[str, bytes]:
        ((source_code, payloads),) = self.calls
        assert source_code == "nhl"
        assert {payload.content_type for payload in payloads} == {"application/json"}
        return {payload.external_key: payload.content for payload in payloads}


def build_service(
    session: ScheduleBytesSession,
    *,
    unchanged: bool = False,
    land_failure: Exception | None = None,
    season: int = SEASON,
    minimum_games: int = 1,
    context: IngestionContext | None = None,
) -> tuple[ScheduleService, RecordingLand]:
    repository = MemoryScheduleRepository()
    land = RecordingLand(
        repository=repository, unchanged=unchanged, failure=land_failure
    )
    service = ScheduleService(
        client=SessionSourceClient(session=session),
        repository=repository,
        options=ScheduleOptions(season=season, minimum_games=minimum_games),
        context=context,
        land=land,
    )
    return service, land


@pytest.fixture
def schedule_log(monkeypatch, caplog) -> Generator[StringIO]:
    """What the schedule module writes, as the production JSON formatter puts it."""
    output = StringIO()
    handler = build_diagnostic_handler(LoggingSettings(format=LogFormat.JSON), output)
    target = logging.getLogger("app.ingestor.sources.nhl.schedule.client")
    caplog.set_level(logging.WARNING, logger=target.name)
    monkeypatch.setattr(target, "handlers", [handler])
    monkeypatch.setattr(target, "propagate", False)
    yield output
    handler.close()


def land_once(session: ScheduleBytesSession) -> dict[str, bytes]:
    service, land = build_service(session)
    service.ingest()
    return land.landed()


@pytest.mark.unit
class TestLandingBeforeSaving:
    def test_the_pages_are_landed_as_received_in_one_call(self):
        service, land = build_service(ScheduleBytesSession())

        summary = service.ingest()

        assert land.landed() == {FIRST_KEY: FIRST_PAGE, SECOND_KEY: SECOND_PAGE}
        assert summary.games == 2

    def test_two_fetches_of_unchanged_data_land_the_same_bytes(self):
        assert land_once(ScheduleBytesSession()) == land_once(ScheduleBytesSession())

    def test_a_new_season_lands_under_new_keys(self):
        first_date = f"{SEASON + 1}-10-01"
        page = encode_page(first_date, 2026020001, None)
        service, land = build_service(
            ScheduleBytesSession(replaced={first_date: page}), season=SEASON + 1
        )

        service.ingest()

        assert land.landed() == {f"schedule/{first_date}/{SEASON + 1}": page}

    def test_an_unchanged_set_is_not_persisted(self):
        service, land = build_service(ScheduleBytesSession(), unchanged=True)

        summary = service.ingest()

        assert land.repository.snapshots == []
        assert summary.games == 0
        assert summary.counts is not None
        assert (
            summary.counts.records_read,
            summary.counts.records_created,
            summary.counts.records_updated,
            summary.counts.records_skipped,
        ) == (0, 0, 0, 2)

    @pytest.mark.parametrize(
        ("content", "reason"),
        [
            pytest.param(b"<html>busy</html>", "not JSON", id="not-json"),
            pytest.param(b'{"gameWeek": 1}', "gameWeek", id="invalid"),
            pytest.param(
                encode_page(SECOND_DATE, 2025020002, SECOND_DATE),
                "nextStartDate must advance",
                id="nonadvancing-date",
            ),
        ],
    )
    def test_a_refused_page_is_landed_with_the_earlier_ones(
        self, content, reason, schedule_log
    ):
        service, land = build_service(
            ScheduleBytesSession(replaced={SECOND_DATE: content})
        )

        with pytest.raises(IngestionValidationError, match=reason):
            service.ingest()

        assert land.landed() == {FIRST_KEY: FIRST_PAGE, SECOND_KEY: content}
        assert land.repository.snapshots == []
        assert schedule_log.getvalue() == ""

    def test_too_few_games_are_refused_with_the_pages_landed(self):
        service, land = build_service(ScheduleBytesSession(), minimum_games=3)

        with pytest.raises(IngestionValidationError, match="minimum is 3"):
            service.ingest()

        assert set(land.landed()) == KEYS
        assert land.repository.snapshots == []

    def test_a_failed_request_lands_what_was_received(self, schedule_log):
        failure = requests.ConnectionError("fixture")
        service, land = build_service(
            ScheduleBytesSession(replaced={SECOND_DATE: failure})
        )

        with pytest.raises(requests.ConnectionError):
            service.ingest()

        assert land.landed() == {FIRST_KEY: FIRST_PAGE}
        assert land.repository.snapshots == []
        assert schedule_log.getvalue() == ""

    def test_a_failed_first_request_has_nothing_to_land(self):
        failure = requests.ConnectionError("fixture")
        service, land = build_service(
            ScheduleBytesSession(replaced={FIRST_DATE: failure}),
            land_failure=RawLandingError(source="nhl"),
        )

        with pytest.raises(requests.ConnectionError):
            service.ingest()

        assert land.calls == []

    def test_a_storage_error_alone_logs_no_fetch_failure(self, schedule_log):
        storage_error = RawLandingError(source="nhl")
        service, land = build_service(
            ScheduleBytesSession(), land_failure=storage_error
        )

        with pytest.raises(RawLandingError) as raised:
            service.ingest()

        assert raised.value is storage_error
        assert land.repository.snapshots == []
        assert schedule_log.getvalue() == ""


@pytest.mark.unit
class TestBothFailing:
    @pytest.mark.parametrize(
        ("context", "context_fields"),
        [
            pytest.param(
                IngestionContext(
                    invocation=InvocationContext(
                        invocation_id="fixture-run", source="command", started_ns=0
                    ),
                    source="nhl",
                    stage="ingest_schedule",
                    run_id=17,
                ),
                {
                    "invocation_id": "fixture-run",
                    "source": "nhl",
                    "stage": "ingest_schedule",
                    "run_id": 17,
                },
                id="tracked-run",
            ),
            pytest.param(None, {}, id="no-context"),
        ],
    )
    @pytest.mark.parametrize(
        ("replaced", "first_error"),
        [
            pytest.param(
                {SECOND_DATE: requests.ConnectionError("fixture")},
                "ConnectionError",
                id="fetch",
            ),
            pytest.param(
                {SECOND_DATE: b"<html>busy</html>"},
                "PayloadViolation",
                id="validation",
            ),
        ],
    )
    def test_the_storage_error_is_contained_and_the_first_error_logged(
        self, replaced, first_error, context, context_fields, schedule_log
    ):
        storage_error = RawLandingError(source="nhl")
        service, _ = build_service(
            ScheduleBytesSession(replaced=replaced),
            land_failure=storage_error,
            context=context,
        )
        contained: list[RuntimeError] = []

        with ingestion.contain_landing_failure(contained, None):
            service.ingest()

        assert len(contained) == 1
        assert contained[0] is storage_error
        (line,) = schedule_log.getvalue().splitlines()
        warning = json.loads(line)
        assert warning["event"] == "ingestion.fetch_failed"
        assert warning["severity"] == "WARNING"
        # A validation error is logged with the decoding error that caused it.
        assert warning["exceptions"][0]["type"] == first_error
        assert "StorageUnavailableError" not in line
        logged_context = {
            name: warning[name]
            for name in ("invocation_id", "source", "stage", "run_id")
            if name in warning
        }
        assert logged_context == context_fields


def run_schedule() -> dict[str, int | str | list[str]]:
    return ingestion.ingest_schedule(
        ScheduleBytesSession(), season=SEASON, minimum_games=1
    )


def read_row_versions(engine) -> dict[str, list[str]]:
    """Each row's transaction id, which any rewrite of the row changes."""
    with engine.connect() as connection:
        return {
            table: sorted(
                str(version)
                for (version,) in connection.execute(text(f"SELECT xmin FROM {table}"))
            )
            for table in ("teams", "games")
        }


@pytest.mark.integration
class TestScheduleRuns:
    def test_a_second_run_on_identical_responses_changes_nothing(
        self, migrated_database
    ):
        first = run_schedule()
        before = read_row_versions(migrated_database)

        second = run_schedule()

        assert first["games"] == 2
        assert second == {
            "games": 0,
            "records_read": 0,
            "records_created": 0,
            "records_updated": 0,
            "records_skipped": 2,
            "reconciliation_policy": "retain_missing",
        }
        assert read_row_versions(migrated_database) == before
        with migrated_database.connect() as connection:
            runs = connection.execute(
                text(
                    """SELECT status, records_read, records_skipped
                       FROM ingestion_runs WHERE job_name='ingest_schedule'
                       ORDER BY id"""
                )
            ).all()
        assert [tuple(run) for run in runs] == [
            ("succeeded", 2, 0),
            ("succeeded", 0, 2),
        ]

    def test_forcing_a_reload_persists_an_unchanged_set(self, migrated_database):
        run_schedule()

        with force_reload(True):
            second = run_schedule()

        assert (second["games"], second["records_updated"]) == (2, 2)

    def test_every_response_has_a_record_that_resolves_in_storage(
        self, migrated_database
    ):
        run_schedule()

        with migrated_database.connect() as connection:
            records = connection.execute(
                text(
                    """SELECT external_key, raw_uri, payload_hash FROM source_records
                       WHERE entity_type='raw_payload'"""
                )
            ).all()
        assert {key for key, _, _ in records} == KEYS
        settings = load_storage_settings()
        with open_store(settings, settings.ingestion_container) as store:
            for key, raw_uri, payload_hash in records:
                stored = store.read(raw_uri)
                assert hashlib.sha256(stored).hexdigest() == payload_hash, key
