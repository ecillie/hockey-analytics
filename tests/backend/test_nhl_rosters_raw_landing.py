"""NHL standings and roster responses are landed before players are parsed."""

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
from app.ingestor.sources.nhl.rosters.client import NhlRosterService
from app.ingestor.sources.nhl.rosters.rules import NhlRosterOptions
from app.ingestor.sources.nhl.tests.fakes import MemoryRosterRepository
from app.util.environment import load_storage_settings
from app.util.observability.domain import (
    InvocationContext,
    LogFormat,
    LoggingSettings,
)
from app.util.observability.sinks import build_diagnostic_handler
from app.util.storage import StorageUnavailableError, open_store

SEASON = 2025
TEAMS = ("AAA", "BBB")
STANDINGS_KEY = f"standings/{SEASON}"
ROSTER_KEYS = {f"roster/{team}/{SEASON}" for team in TEAMS}
KEYS = ROSTER_KEYS | {STANDINGS_KEY}
CLEAN_TABLES = ("teams", "players", "player_external_ids", "player_team_stints")
FETCHED_AT = "2026-01-02T03:04:05Z"
LATER = "2026-01-02T09:00:00Z"


def encode_standings(teams: Sequence[str], fetched_at: str = FETCHED_AT) -> bytes:
    """Compact, as the feed sends it, and unlike json.dumps' default spacing."""
    body = {
        "standingsDateTimeUtc": fetched_at,
        "standings": [{"teamAbbrev": {"default": team}} for team in teams],
    }
    return json.dumps(body, separators=(",", ":")).encode()


def encode_roster(team: str) -> bytes:
    player = {"id": 100 + TEAMS.index(team), "firstName": {"default": team}}
    body = {"forwards": [player], "defensemen": [], "goalies": []}
    return json.dumps(body, indent=1).encode()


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
class RosterSession:
    """Standings of the given teams and one player a roster, unless replaced."""

    teams: tuple[str, ...] = TEAMS
    fetched_at: str = FETCHED_AT
    replaced: Mapping[str, bytes | Exception] = field(default_factory=dict)

    def get(
        self, url: str, *, timeout: float, params: Mapping[str, str | int] | None = None
    ) -> BytesResponse:
        name = "standings" if "/standings/" in url else url.split("/")[-2]
        content = self.replaced.get(name)
        if isinstance(content, Exception):
            raise content
        if content is None:
            content = (
                encode_standings(self.teams, self.fetched_at)
                if name == "standings"
                else encode_roster(name)
            )
        return BytesResponse(content=content)


@dataclass(slots=True, kw_only=True)
class RecordingLand:
    repository: MemoryRosterRepository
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
    session: RosterSession,
    *,
    unchanged: bool = False,
    land_failure: Exception | None = None,
    season: int = SEASON,
    minimum_active_players: int = 1,
    context: IngestionContext | None = None,
) -> tuple[NhlRosterService, RecordingLand]:
    repository = MemoryRosterRepository()
    land = RecordingLand(
        repository=repository, unchanged=unchanged, failure=land_failure
    )
    service = NhlRosterService(
        client=SessionSourceClient(session=session),
        repository=repository,
        options=NhlRosterOptions(
            season=season,
            minimum_teams=1,
            minimum_active_players=minimum_active_players,
        ),
        context=context,
        land=land,
    )
    return service, land


@pytest.fixture
def rosters_log(monkeypatch, caplog) -> Generator[StringIO]:
    """What the rosters module writes, as the production JSON formatter puts it."""
    output = StringIO()
    handler = build_diagnostic_handler(LoggingSettings(format=LogFormat.JSON), output)
    target = logging.getLogger("app.ingestor.sources.nhl.rosters.client")
    caplog.set_level(logging.DEBUG, logger=target.name)
    monkeypatch.setattr(target, "handlers", [handler])
    monkeypatch.setattr(target, "propagate", False)
    yield output
    handler.close()


def land_once(session: RosterSession, *, season: int = SEASON) -> dict[str, bytes]:
    service, land = build_service(session, season=season)
    service.ingest()
    return land.landed()


@pytest.mark.unit
class TestLandingBeforeParsing:
    def test_the_whole_set_is_landed_in_one_call_keyed_by_season(self):
        service, land = build_service(RosterSession())

        summary = service.ingest()

        landed = land.landed()
        assert set(landed) == KEYS
        for team in TEAMS:
            assert landed[f"roster/{team}/{SEASON}"] == encode_roster(team)
        assert (summary.teams, summary.active_players) == (2, 2)
        assert summary.records_skipped == 0

    def test_the_standings_timestamp_is_the_only_thing_blanked(self):
        first = land_once(RosterSession(fetched_at=FETCHED_AT))
        second = land_once(RosterSession(fetched_at=LATER))

        assert first == second
        assert first[STANDINGS_KEY] == encode_standings(TEAMS, "")

    def test_the_order_of_fetching_changes_no_roster_key_or_bytes(self):
        forward = land_once(RosterSession())
        backward = land_once(RosterSession(teams=("BBB", "AAA")))

        assert set(forward) == set(backward) == KEYS
        assert {key: forward[key] for key in ROSTER_KEYS} == {
            key: backward[key] for key in ROSTER_KEYS
        }

    def test_a_new_season_lands_under_new_keys(self):
        landed = land_once(RosterSession(), season=SEASON + 1)

        assert set(landed).isdisjoint(KEYS)

    def test_an_unchanged_set_is_not_persisted(self):
        service, land = build_service(RosterSession(), unchanged=True)

        summary = service.ingest()

        assert land.repository.snapshots == []
        assert (summary.teams, summary.active_players) == (0, 0)
        assert summary.records_skipped == 3

    @pytest.mark.parametrize(
        ("content", "reason"),
        [
            pytest.param(b"<html>busy</html>", "not JSON", id="not-json"),
            pytest.param(b'{"standings": 1}', "Standings", id="invalid"),
            pytest.param(b'{"standings": []}', "minimum is 1", id="too-few-teams"),
        ],
    )
    def test_refused_standings_are_landed(self, content, reason, rosters_log):
        service, land = build_service(RosterSession(replaced={"standings": content}))

        with pytest.raises(IngestionValidationError, match=reason):
            service.ingest()

        assert land.landed() == {STANDINGS_KEY: content}
        assert land.repository.snapshots == []
        assert rosters_log.getvalue() == ""

    def test_a_refused_roster_is_landed_with_the_rest(self):
        service, land = build_service(RosterSession(replaced={"BBB": b"{}"}))

        with pytest.raises(IngestionValidationError, match="NHL roster BBB"):
            service.ingest()

        assert set(land.landed()) == KEYS
        assert land.repository.snapshots == []

    def test_too_few_players_are_refused_after_landing(self):
        service, land = build_service(RosterSession(), minimum_active_players=3)

        with pytest.raises(IngestionValidationError, match="minimum is 3"):
            service.ingest()

        assert set(land.landed()) == KEYS
        assert land.repository.snapshots == []

    def test_a_failed_roster_request_lands_what_was_received(self, rosters_log):
        failure = requests.ConnectionError("fixture")
        service, land = build_service(RosterSession(replaced={"BBB": failure}))

        with pytest.raises(requests.ConnectionError):
            service.ingest()

        assert set(land.landed()) == KEYS - {f"roster/BBB/{SEASON}"}
        assert land.repository.snapshots == []
        assert rosters_log.getvalue() == ""

    def test_a_storage_error_alone_logs_no_fetch_failure(self, rosters_log):
        storage_error = RawLandingError(source="nhl")
        service, land = build_service(RosterSession(), land_failure=storage_error)

        with pytest.raises(RawLandingError) as raised:
            service.ingest()

        assert raised.value is storage_error
        assert land.repository.snapshots == []
        assert rosters_log.getvalue() == ""

    def test_a_failed_standings_request_has_nothing_to_land(self):
        failure = requests.ConnectionError("fixture")
        service, land = build_service(
            RosterSession(replaced={"standings": failure}),
            land_failure=RawLandingError(source="nhl"),
        )

        with pytest.raises(requests.ConnectionError):
            service.ingest()

        assert land.calls == []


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
                    stage="ingest_nhl_rosters",
                    run_id=17,
                ),
                {
                    "invocation_id": "fixture-run",
                    "source": "nhl",
                    "stage": "ingest_nhl_rosters",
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
                {"BBB": requests.ConnectionError("fixture")},
                "ConnectionError",
                id="fetch",
            ),
            pytest.param(
                {"standings": b'{"standings": []}'},
                "RowCountViolation",
                id="validation",
            ),
        ],
    )
    def test_the_storage_error_is_contained_and_the_first_error_logged(
        self, replaced, first_error, context, context_fields, rosters_log
    ):
        storage_error = RawLandingError(source="nhl")
        service, _ = build_service(
            RosterSession(replaced=replaced),
            land_failure=storage_error,
            context=context,
        )
        contained: list[RuntimeError] = []

        with ingestion.contain_landing_failure(contained, None):
            service.ingest()

        assert len(contained) == 1
        assert contained[0] is storage_error
        (line,) = rosters_log.getvalue().splitlines()
        warning = json.loads(line)
        assert warning["event"] == "ingestion.fetch_failed"
        assert warning["severity"] == "WARNING"
        assert [item["type"] for item in warning["exceptions"]] == [first_error]
        logged_context = {
            name: warning[name]
            for name in ("invocation_id", "source", "stage", "run_id")
            if name in warning
        }
        assert logged_context == context_fields


def run_rosters(
    session: RosterSession, season: int = SEASON
) -> dict[str, int | str | list[str]]:
    return ingestion.ingest_nhl_rosters(
        session, minimum_teams=1, minimum_active_players=1, season_start_year=season
    )


def read_row_versions(engine) -> dict[str, list[str]]:
    """Each row's transaction id, which any rewrite of the row changes."""
    with engine.connect() as connection:
        return {
            table: sorted(
                str(version)
                for (version,) in connection.execute(text(f"SELECT xmin FROM {table}"))
            )
            for table in CLEAN_TABLES
        }


def read_runs(engine) -> list[tuple[str, int, int, int, int]]:
    with engine.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                text(
                    """SELECT status, records_read, records_created,
                              records_updated, records_skipped
                       FROM ingestion_runs WHERE job_name='ingest_nhl_rosters'
                       ORDER BY id"""
                )
            )
        ]


@pytest.mark.integration
class TestNhlRosterRuns:
    def test_a_second_run_on_identical_responses_changes_nothing(
        self, migrated_database
    ):
        first = run_rosters(RosterSession())
        before = read_row_versions(migrated_database)

        second = run_rosters(RosterSession(fetched_at=LATER))

        assert first == {"teams": 2, "active_players": 2}
        assert second == {
            "teams": 0,
            "active_players": 0,
            "records_read": 0,
            "records_created": 0,
            "records_updated": 0,
            "records_skipped": 3,
        }
        assert read_row_versions(migrated_database) == before
        assert read_runs(migrated_database) == [
            ("succeeded", 2, 0, 2, 0),
            ("succeeded", 0, 0, 0, 3),
        ]

    def test_identical_responses_are_processed_after_the_season_rolls_over(
        self, migrated_database
    ):
        run_rosters(RosterSession())

        second = run_rosters(RosterSession(), SEASON + 1)

        assert second == {"teams": 2, "active_players": 2}
        with migrated_database.connect() as connection:
            seasons = connection.execute(
                text(
                    """SELECT DISTINCT season_start_year FROM player_team_stints
                       ORDER BY 1"""
                )
            ).scalars()
            assert list(seasons) == [SEASON, SEASON + 1]

    def test_forcing_a_reload_persists_an_unchanged_set(self, migrated_database):
        run_rosters(RosterSession())

        with force_reload(True):
            second = run_rosters(RosterSession())

        assert second == {"teams": 2, "active_players": 2}

    def test_every_response_has_a_record_that_resolves_in_storage(
        self, migrated_database
    ):
        run_rosters(RosterSession())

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
