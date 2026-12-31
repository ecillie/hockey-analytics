"""MoneyPuck files are landed byte for byte before parsing; an unchanged set skips."""

import hashlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sqlalchemy import text

from app.ingestor import ingestion
from app.ingestor.pipeline.domain import PlayerKind
from app.ingestor.pipeline.errors import PayloadViolation
from app.ingestor.pipeline.landing import RawPayload
from app.ingestor.pipeline.repository.http import SessionSourceClient
from app.ingestor.sources.moneypuck.tests.fakes import MemoryMoneyPuckRepository
from app.ingestor.sources.moneypuck.client import MoneyPuckService
from app.ingestor.sources.moneypuck.rules import MoneyPuckOptions

HEADER = "playerId,season,name,team,position,situation,games_played,icetime\n"
HISTORICAL = {
    PlayerKind.SKATER: HEADER + "1,2024,Old Skater,AAA,C,all,10,1200\n",
    PlayerKind.GOALIE: HEADER + "2,2024,Old Goalie,BBB,G,all,10,1200\n",
}
CURRENT = {
    PlayerKind.SKATER: HEADER + "1,2025,Old Skater,AAA,C,all,11,1300\n",
    PlayerKind.GOALIE: HEADER + "2,2025,Old Goalie,BBB,G,all,11,1300\n",
}
CLEAN_TABLES = (
    "players",
    "player_external_ids",
    "skater_advanced_season_stats",
    "goalie_advanced_season_stats",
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
        raise AssertionError("a CSV feed is not JSON")


@dataclass(slots=True, kw_only=True, frozen=True)
class FileSession:
    skaters: bytes = CURRENT[PlayerKind.SKATER].encode()
    goalies: bytes = CURRENT[PlayerKind.GOALIE].encode()

    def get(
        self, url: str, *, timeout: float, params: Mapping[str, str | int] | None = None
    ) -> BytesResponse:
        is_skaters = url.endswith("/skaters.csv")
        return BytesResponse(content=self.skaters if is_skaters else self.goalies)


@dataclass(slots=True, kw_only=True)
class RecordingLand:
    unchanged: bool
    calls: list[tuple[str, tuple[RawPayload, ...]]] = field(default_factory=list)

    def __call__(self, source_code: str, payloads: Sequence[RawPayload]) -> bool:
        self.calls.append((source_code, tuple(payloads)))
        return self.unchanged


def write_options(directory: Path) -> MoneyPuckOptions:
    options = MoneyPuckOptions(
        skater_file=directory / "skaters.csv",
        goalie_file=directory / "goalies.csv",
        latest_season=2025,
        expected_seasons=(),
        minimum_rows_per_kind=0,
    )
    for kind in PlayerKind:
        options.historical_file(kind).write_bytes(HISTORICAL[kind].encode("utf-8-sig"))
    return options


def build_service(
    options: MoneyPuckOptions, session: FileSession, land: RecordingLand
) -> tuple[MoneyPuckService, MemoryMoneyPuckRepository]:
    repository = MemoryMoneyPuckRepository()
    service = MoneyPuckService(
        client=SessionSourceClient(session=session),
        repository=repository,
        options=options,
        land=land,
    )
    return service, repository


@pytest.mark.unit
class TestLandingBeforeParsing:
    def test_every_file_is_landed_in_one_call_with_its_exact_bytes(self, tmp_path):
        options = write_options(tmp_path)
        land = RecordingLand(unchanged=False)
        service, repository = build_service(options, FileSession(), land)

        service.ingest()

        ((source, payloads),) = land.calls
        assert source == "moneypuck"
        assert {payload.external_key: payload.content for payload in payloads} == {
            "skater/historical": HISTORICAL[PlayerKind.SKATER].encode("utf-8-sig"),
            "skater/2025": CURRENT[PlayerKind.SKATER].encode(),
            "goalie/historical": HISTORICAL[PlayerKind.GOALIE].encode("utf-8-sig"),
            "goalie/2025": CURRENT[PlayerKind.GOALIE].encode(),
        }
        assert {payload.content_type for payload in payloads} == {"text/csv"}
        assert len(repository.snapshots[0].rows) == 4

    def test_an_unchanged_set_is_neither_parsed_nor_persisted(self, tmp_path):
        options = write_options(tmp_path)
        unparsable = b'"never closed'
        land = RecordingLand(unchanged=True)
        service, repository = build_service(
            options, FileSession(skaters=unparsable), land
        )

        summary = service.ingest()

        assert repository.snapshots == []
        assert (summary.players, summary.skater, summary.goalie) == (0, 0, 0)
        assert summary.counts.records_read == 0
        assert summary.counts.records_skipped == 4

    def test_a_file_that_is_not_utf8_is_landed_then_refused(self, tmp_path):
        options = write_options(tmp_path)
        land = RecordingLand(unchanged=False)
        service, repository = build_service(
            options, FileSession(skaters=b"\xff\xfe"), land
        )

        with pytest.raises(PayloadViolation, match="UTF-8"):
            service.ingest()

        assert len(land.calls) == 1
        assert repository.snapshots == []


@pytest.fixture
def landing_environment(
    migrated_database, disposable_database_url, monkeypatch, tmp_path
) -> Path:
    for name in ("DATABASE_URL", "DEV_DATABASE_URL"):
        monkeypatch.setenv(name, disposable_database_url)
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("TRADEVALUE_ENV_FILE", os.devnull)
    monkeypatch.delenv("TRADEVALUE_STORAGE_BACKEND", raising=False)
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setenv("TRADEVALUE_STORAGE_ROOT", str(store))
    return store


def run_moneypuck(options: MoneyPuckOptions) -> dict[str, int | str | list[str]]:
    return ingestion.ingest_moneypuck(FileSession(), options=options)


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
class TestMoneyPuckRuns:
    def test_a_second_run_on_identical_files_changes_nothing(
        self, landing_environment, migrated_database, tmp_path
    ):
        options = write_options(tmp_path)
        first = run_moneypuck(options)
        before = read_row_versions(migrated_database)

        second = run_moneypuck(options)

        assert first["records_created"] == 4
        assert second["records_skipped"] == 4
        assert (second["records_created"], second["records_updated"]) == (0, 0)
        assert read_row_versions(migrated_database) == before
        with migrated_database.connect() as connection:
            runs = connection.execute(
                text(
                    "SELECT status, records_skipped FROM ingestion_runs "
                    "ORDER BY started_at, id"
                )
            ).all()
        assert [tuple(run) for run in runs] == [("succeeded", 0), ("succeeded", 4)]

    def test_every_file_has_a_record_whose_key_resolves_to_its_bytes(
        self, landing_environment, migrated_database, tmp_path
    ):
        options = write_options(tmp_path)
        run_moneypuck(options)
        run_moneypuck(options)

        with migrated_database.connect() as connection:
            records = connection.execute(
                text(
                    "SELECT external_key, payload_hash, raw_uri, ingestion_run_id "
                    "FROM source_records"
                )
            ).all()
        by_run: dict[int, dict[str, str]] = {}
        for key, digest, raw_uri, run_id in records:
            content = (landing_environment / "ingestion-data" / raw_uri).read_bytes()
            assert hashlib.sha256(content).hexdigest() == digest
            by_run.setdefault(run_id, {})[key] = digest
        first, second = by_run.values()
        assert sorted(first) == [
            "goalie/2025",
            "goalie/historical",
            "skater/2025",
            "skater/historical",
        ]
        assert first == second

    def test_a_changed_historical_file_is_processed(
        self, landing_environment, migrated_database, tmp_path
    ):
        options = write_options(tmp_path)
        run_moneypuck(options)
        options.skater_file.write_text(
            HISTORICAL[PlayerKind.SKATER].replace(",10,1200", ",12,1500"),
            encoding="utf-8",
        )

        summary: dict[str, int | str | list[str]] = run_moneypuck(options)

        assert summary["records_read"] == 4
        with migrated_database.connect() as connection:
            games = connection.execute(
                text(
                    "SELECT games_played FROM skater_advanced_season_stats "
                    "WHERE season_start_year = 2024"
                )
            ).scalar_one()
        assert games == 12
