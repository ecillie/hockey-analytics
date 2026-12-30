"""NHL stats responses are landed as fetched before any row is parsed from them."""

import hashlib
import json
import logging
import re
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, field
from io import StringIO

import pytest
import requests
from sqlalchemy import text

from app.ingestor import ingestion
from app.ingestor.ingestion import BorrowedSourceClientFactory
from app.ingestor.pipeline.errors import PayloadViolation
from app.ingestor.pipeline.landing import RawLandingError, RawPayload, force_reload
from app.ingestor.pipeline.repository.http import (
    SessionSourceClient,
    SourceHttpOptions,
    SynchronizedSourceClient,
)
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.sources.nhl.stats.client import NhlStatsService
from app.ingestor.sources.nhl.stats.rules import NhlStatsOptions
from app.ingestor.sources.nhl.tests.fakes import MemoryNhlStatsRepository
from app.util.environment import load_storage_settings
from app.util.observability.domain import (
    InvocationContext,
    LogFormat,
    LoggingSettings,
)
from app.util.observability.sinks import build_diagnostic_handler
from app.util.storage import open_store

SEASON = 2025
CLEAN_TABLES = (
    "players",
    "player_external_ids",
    "skater_season_stats",
    "goalie_season_stats",
)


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


def encode_page(kind: str, game_type: int, start: int, limit: int) -> bytes:
    """Two players per job, spaced unlike json.dumps so re-encoding would show."""
    identity = 1000 if kind == "skater" else 2000
    rows = [
        {
            "playerId": identity + number,
            f"{kind}FullName": f"Fixture {kind.title()}{number}",
            "positionCode": "C" if kind == "skater" else "G",
            "teamAbbrevs": "AAA",
            "gamesPlayed": 10 + game_type,
            "goals": 1,
            "assists": 2,
            "points": 3,
            "shotsAgainst": 30,
            "saves": 28,
            "goalsAgainst": 2,
        }
        for number in (1, 2)
    ]
    page = {"data": rows[start : start + limit], "total": len(rows)}
    return json.dumps(page, indent=1).encode()


@dataclass(slots=True, kw_only=True, frozen=True)
class PageSession:
    """Serve encode_page, except where an (kind, game type) job is replaced."""

    replaced: Mapping[tuple[str, int], bytes | Exception] = field(default_factory=dict)
    timeouts: list[float] = field(default_factory=list)

    def get(
        self, url: str, *, timeout: float, params: Mapping[str, str | int] | None = None
    ) -> BytesResponse:
        assert params is not None
        self.timeouts.append(timeout)
        kind = "skater" if "/skater/" in url else "goalie"
        game = re.match(r"gameTypeId=(\d)", str(params["cayenneExp"]))
        assert game is not None
        job = (kind, int(game[1]))
        if job not in self.replaced:
            return BytesResponse(
                content=encode_page(*job, int(params["start"]), int(params["limit"]))
            )
        replacement = self.replaced[job]
        if isinstance(replacement, Exception):
            raise replacement
        return BytesResponse(content=replacement)


@dataclass(slots=True, kw_only=True)
class RecordingLand:
    repository: MemoryNhlStatsRepository
    unchanged: bool = False
    failure: Exception | None = None
    calls: list[tuple[str, tuple[RawPayload, ...]]] = field(default_factory=list)

    def __call__(self, source_code: str, payloads: Sequence[RawPayload]) -> bool:
        assert self.repository.snapshots == []
        self.calls.append((source_code, tuple(payloads)))
        if self.failure is not None:
            raise self.failure
        return self.unchanged

    def landed(self) -> dict[str, bytes]:
        ((_, payloads),) = self.calls
        return {payload.external_key: payload.content for payload in payloads}


def build_service(
    session: PageSession,
    *,
    unchanged: bool = False,
    land_failure: Exception | None = None,
    http_options: SourceHttpOptions = SourceHttpOptions(),
    context: IngestionContext | None = None,
) -> tuple[NhlStatsService, RecordingLand]:
    repository = MemoryNhlStatsRepository()
    land = RecordingLand(
        repository=repository, unchanged=unchanged, failure=land_failure
    )
    service = NhlStatsService(
        client_factory=BorrowedSourceClientFactory(
            client=SynchronizedSourceClient(
                client=SessionSourceClient(session=session, options=http_options)
            )
        ),
        repository=repository,
        options=NhlStatsOptions(first_season=SEASON, last_season=SEASON, page_size=1),
        context=context,
        land=land,
    )
    return service, land


@pytest.fixture
def stats_log(monkeypatch, caplog) -> Generator[StringIO]:
    """What the NHL stats module writes, as the production JSON formatter puts it."""
    output = StringIO()
    handler = build_diagnostic_handler(LoggingSettings(format=LogFormat.JSON), output)
    target = logging.getLogger("app.ingestor.sources.nhl.stats.client")
    # caplog sets and restores the level with setLevel, which also clears the
    # levels every logger has cached. Without that, the progress a tracked run
    # reports here at DEBUG stays switched off for the tests that run later.
    caplog.set_level(logging.DEBUG, logger=target.name)
    monkeypatch.setattr(target, "handlers", [handler])
    monkeypatch.setattr(target, "propagate", False)
    yield output
    handler.close()


def expected_pages() -> dict[str, bytes]:
    return {
        f"{kind}/summary/{SEASON}/{game_type}/{start}": encode_page(
            kind, game_type, start, 1
        )
        for kind in ("skater", "goalie")
        for game_type in (2, 3)
        for start in (0, 1)
    }


@pytest.mark.unit
class TestLandingBeforeParsing:
    def test_every_page_is_landed_in_one_call_with_its_exact_bytes(self):
        service, land = build_service(PageSession())

        summary = service.ingest()

        assert land.calls[0][0] == "nhl"
        assert land.landed() == expected_pages()
        assert {payload.content_type for payload in land.calls[0][1]} == {
            "application/json"
        }
        assert summary.counts.records_read == 8

    def test_an_unchanged_set_is_not_persisted(self):
        service, land = build_service(PageSession(), unchanged=True)

        summary = service.ingest()

        assert land.repository.snapshots == []
        assert (summary.skater, summary.goalie, summary.team_stints) == (0, 0, 0)
        assert summary.counts.records_read == 0
        assert summary.counts.records_skipped == 8

    @pytest.mark.parametrize(
        ("content", "reason"),
        [
            pytest.param(b"<html>busy</html>", "not JSON", id="not-json"),
            pytest.param(b'{"data": {}}', "data must be a list", id="no-list"),
            pytest.param(
                b'{"data": [{"goals": 1}]}', "missing playerId", id="no-player"
            ),
            pytest.param(
                b'{"data": [{"playerId": 1, "gamesPlayed": -1}], "total": 1}',
                "NHL",
                id="bad-row",
            ),
        ],
    )
    def test_a_refused_response_is_landed_with_the_rest(self, content, reason):
        service, land = build_service(PageSession(replaced={("goalie", 3): content}))

        with pytest.raises(ValueError, match=reason):
            service.ingest()

        landed = land.landed()
        assert landed[f"goalie/summary/{SEASON}/3/0"] == content
        assert len(landed) == 7
        assert land.repository.snapshots == []

    def test_a_failed_request_still_lands_what_was_fetched(self):
        failure = requests.ConnectionError("fixture")
        service, land = build_service(PageSession(replaced={("goalie", 3): failure}))

        with pytest.raises(requests.ConnectionError):
            service.ingest()

        assert len(land.landed()) == 6
        assert land.repository.snapshots == []

    def test_an_empty_job_is_landed_then_refused(self):
        content = b'{"data": [], "total": 0}'
        service, land = build_service(PageSession(replaced={("skater", 2): content}))

        with pytest.raises(PayloadViolation, match="incomplete"):
            service.ingest()

        assert land.landed()[f"skater/summary/{SEASON}/2/0"] == content

    @pytest.mark.parametrize(
        ("context", "context_fields"),
        [
            pytest.param(
                IngestionContext(
                    invocation=InvocationContext(
                        invocation_id="fixture-run", source="command", started_ns=0
                    ),
                    source="nhl",
                    stage="ingest_nhl_stats",
                    run_id=17,
                ),
                {
                    "invocation_id": "fixture-run",
                    "source": "nhl",
                    "stage": "ingest_nhl_stats",
                    "run_id": 17,
                },
                id="tracked-run",
            ),
            pytest.param(None, {}, id="no-context"),
        ],
    )
    def test_a_storage_error_names_the_fetch_error_and_stays_contained(
        self, context, context_fields, stats_log
    ):
        storage_error = RawLandingError(source="nhl")
        failure = requests.ConnectionError("fixture refused")
        service, _ = build_service(
            PageSession(replaced={("goalie", 3): failure}),
            land_failure=storage_error,
            context=context,
        )
        contained: list[RuntimeError] = []

        with ingestion.contain_landing_failure(contained, None):
            service.ingest()

        assert len(contained) == 1
        assert contained[0] is storage_error
        (note,) = storage_error.__notes__
        assert "ConnectionError('fixture refused')" in note
        (line,) = stats_log.getvalue().splitlines()
        warning = json.loads(line)
        assert warning["event"] == "ingestion.fetch_failed"
        assert warning["severity"] == "WARNING"
        assert [item["type"] for item in warning["exceptions"]] == ["ConnectionError"]
        logged_context = {
            name: warning[name]
            for name in ("invocation_id", "source", "stage", "run_id")
            if name in warning
        }
        assert logged_context == context_fields
        assert "fixture refused" not in line

    def test_a_storage_error_alone_has_no_note(self, stats_log):
        storage_error = RawLandingError(source="nhl")
        service, _ = build_service(PageSession(), land_failure=storage_error)

        with pytest.raises(RawLandingError) as raised:
            service.ingest()

        assert raised.value is storage_error
        assert getattr(storage_error, "__notes__", []) == []
        assert stats_log.getvalue() == ""


@pytest.mark.unit
class TestRequestTimeout:
    @pytest.mark.parametrize(
        ("http_options", "expected"),
        [
            pytest.param(SourceHttpOptions(), 30, id="default"),
            pytest.param(
                SourceHttpOptions(json_timeout=7, csv_timeout=11), 7, id="own"
            ),
        ],
    )
    def test_every_request_uses_the_json_timeout_of_the_client(
        self, http_options, expected
    ):
        session = PageSession()
        service, _ = build_service(session, http_options=http_options)

        service.ingest()

        assert session.timeouts == [expected] * 8


def run_stats(session: PageSession) -> dict[str, int | str | list[str]]:
    return ingestion.ingest_nhl_stats(session, SEASON, SEASON)


def read_row_versions(engine) -> dict[str, list[tuple[str, int]]]:
    """Each row's transaction id, which any rewrite of the row changes."""
    with engine.connect() as connection:
        return {
            table: [
                (str(version), identity)
                for version, identity in connection.execute(
                    text(f"SELECT xmin, id FROM {table} ORDER BY id")
                )
            ]
            for table in CLEAN_TABLES
        }


@pytest.mark.integration
class TestNhlStatsRuns:
    def test_a_second_run_on_identical_responses_changes_nothing(
        self, migrated_database
    ):
        first = run_stats(PageSession())
        before = read_row_versions(migrated_database)

        second = run_stats(PageSession())

        assert first["records_created"] == 8
        assert second["records_skipped"] == 4
        assert (second["records_created"], second["records_updated"]) == (0, 0)
        assert read_row_versions(migrated_database) == before
        with migrated_database.connect() as connection:
            counted = connection.execute(
                text(
                    """SELECT status, records_skipped FROM ingestion_runs
                       WHERE job_name='ingest_nhl_stats' ORDER BY id"""
                )
            ).all()
        assert [tuple(row) for row in counted] == [("succeeded", 0), ("succeeded", 4)]

    def test_every_response_has_a_record_that_resolves_in_storage(
        self, migrated_database
    ):
        run_stats(PageSession())

        with migrated_database.connect() as connection:
            records = connection.execute(
                text(
                    """SELECT external_key, raw_uri, payload_hash FROM source_records
                       WHERE entity_type='raw_payload'"""
                )
            ).all()
        assert len(records) == 4
        settings = load_storage_settings()
        with open_store(settings, settings.ingestion_container) as store:
            for key, raw_uri, payload_hash in records:
                stored = store.read(raw_uri)
                assert hashlib.sha256(stored).hexdigest() == payload_hash, key

    def test_forcing_a_reload_persists_an_unchanged_set(self, migrated_database):
        run_stats(PageSession())

        with force_reload(True):
            second = run_stats(PageSession())

        assert second["records_updated"] == 8
