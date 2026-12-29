"""CapWages lands every page it fetches and skips a set it has already processed.

Database cases need TEST_DATABASE_URL.
"""

from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
from threading import current_thread, main_thread

import pytest
import requests
from sqlalchemy import create_engine, text

from app.ingestor import ingestion
from app.ingestor.pipeline.contracts.domain import (
    ActiveContractOptions,
    ActiveContractSnapshot,
)
from app.ingestor.pipeline.contracts.errors import (
    ActiveProfileCoverageError,
    ContractDocumentError,
)
from app.ingestor.pipeline.contracts.tests.fixtures import SavedResponse
from app.ingestor.pipeline.landing import RawPayload
from app.ingestor.sources.capwages.client import ActiveContractService


INDEX_URL = "https://capwages.com/players/active"
ANN_URL = "https://capwages.com/players/ann-alpha"
CY_URL = "https://capwages.com/players/cy-gamma"


def next_data(page_props: Mapping[str, object]) -> str:
    return (
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps({"props": {"pageProps": page_props}})
        + "</script>"
    )


def index_page() -> str:
    rows = [
        [name, slug, "DET", "C"] + [None] * 27
        for name, slug in (("Ann Alpha", "ann-alpha"), ("Cy Gamma", "cy-gamma"))
    ]
    return next_data({"playersArray": rows})


def profile_page(slug: str, *, cap_hit: str = "$800,000") -> str:
    contract = {
        "type": "Standard",
        "details": [{"season": "2009-10", "capHit": cap_hit}],
    }
    return next_data({"player": {"slug": slug, "contracts": [contract]}})


def site_pages() -> dict[str, str]:
    return {
        INDEX_URL: index_page(),
        ANN_URL: profile_page("ann-alpha"),
        CY_URL: profile_page("cy-gamma"),
    }


@dataclass(slots=True, kw_only=True, frozen=True)
class PageResponse(SavedResponse):
    @property
    def content(self) -> bytes:
        return self.text.encode()


@dataclass(slots=True, kw_only=True, frozen=True)
class Site:
    """Serves saved pages; a URL it does not hold is a failed request."""

    pages: dict[str, str] = field(default_factory=site_pages)

    def get(self, url: str, *, timeout: float) -> PageResponse:
        body = self.pages.get(url)
        return PageResponse(
            status_code=404 if body is None else 200,
            headers={},
            text="" if body is None else body,
            url=url,
        )

    @contextmanager
    def open_session(self) -> Generator["Site"]:
        yield self


@dataclass(slots=True, kw_only=True)
class Lander:
    unchanged: bool = False
    calls: list[tuple[str, tuple[RawPayload, ...], bool]] = field(default_factory=list)

    def __call__(self, source_code: str, payloads: Sequence[RawPayload]) -> bool:
        self.calls.append(
            (source_code, tuple(payloads), current_thread() is main_thread())
        )
        return self.unchanged


@dataclass(slots=True, kw_only=True)
class Repository:
    saved: list[ActiveContractSnapshot] = field(default_factory=list)

    def save_snapshot(self, snapshot: ActiveContractSnapshot) -> dict[str, int | str]:
        self.saved.append(snapshot)
        return {}

    @contextmanager
    def open(self) -> Generator["Repository"]:
        yield self


def run_service(
    site: Site,
    lander: Lander,
    repository: Repository,
    *,
    ratio: float = 1.0,
) -> dict[str, int | str]:
    service = ActiveContractService(
        session_factory=site.open_session,
        repository_factory=repository.open,
        land=lander,
    )
    return service.run(
        ActiveContractOptions(
            minimum_players=2, minimum_profile_success_ratio=ratio, workers=2
        )
    )


def landed_pages(lander: Lander) -> dict[str, bytes]:
    ((_, payloads, _),) = lander.calls
    return {payload.external_key: payload.content for payload in payloads}


class TestPagesAreLandedBeforeParsing:
    def test_the_whole_set_lands_once_on_the_run_thread(self):
        site, lander = Site(), Lander()

        run_service(site, lander, Repository())

        ((source, payloads, on_main_thread),) = lander.calls
        assert (source, on_main_thread) == ("capwages", True)
        assert {payload.content_type for payload in payloads} == {"text/html"}
        assert landed_pages(lander) == {
            url: body.encode() for url, body in site.pages.items()
        }

    def test_an_unchanged_set_is_neither_parsed_nor_persisted(self):
        site = Site(pages=site_pages() | {ANN_URL: "not a profile"})
        repository = Repository()

        summary = run_service(site, Lander(unchanged=True), repository)

        assert repository.saved == []
        assert summary["records_skipped"] == 3
        assert (summary["records_created"], summary["records_updated"]) == (0, 0)

    def test_an_unparsable_profile_is_landed(self):
        site = Site(pages=site_pages() | {ANN_URL: "not a profile"})
        lander, repository = Lander(), Repository()

        with pytest.raises(ContractDocumentError):
            run_service(site, lander, repository)

        assert landed_pages(lander)[ANN_URL] == b"not a profile"
        assert repository.saved == []

    def test_an_unparsable_index_is_landed(self):
        site, lander = Site(pages={INDEX_URL: "not an index"}), Lander()

        with pytest.raises(ContractDocumentError):
            run_service(site, lander, Repository())

        assert landed_pages(lander) == {INDEX_URL: b"not an index"}

    def test_too_few_profiles_still_fails_after_landing_the_rest(self):
        site = Site(pages={INDEX_URL: index_page(), ANN_URL: "page"})
        lander = Lander(unchanged=True)

        with pytest.raises(ActiveProfileCoverageError):
            run_service(site, lander, Repository())

        assert set(landed_pages(lander)) == {INDEX_URL, ANN_URL}

    def test_an_unexpected_fetch_error_stops_the_run(self):
        class BrokenSite(Site):
            def get(self, url: str, *, timeout: float) -> PageResponse:
                if url != INDEX_URL:
                    raise ValueError("broken")
                return Site.get(self, url, timeout=timeout)

        lander = Lander()

        with pytest.raises(ValueError, match="broken"):
            run_service(BrokenSite(), lander, Repository())

        assert lander.calls == []

    def test_a_request_failure_leaves_that_page_out(self):
        class FlakySite(Site):
            def get(self, url: str, *, timeout: float) -> PageResponse:
                if url == CY_URL:
                    raise requests.ConnectionError("down")
                return Site.get(self, url, timeout=timeout)

        lander, repository = Lander(), Repository()

        run_service(FlakySite(), lander, repository, ratio=0.5)

        assert set(landed_pages(lander)) == {INDEX_URL, ANN_URL}
        (snapshot,) = repository.saved
        assert snapshot.failed_slugs == ("cy-gamma",)


SELECT_LANDED = text(
    "SELECT r.ingestion_run_id, r.external_key, r.payload_hash, r.raw_uri "
    "FROM source_records r JOIN data_sources d ON d.id = r.source_id "
    "WHERE d.code = 'capwages' ORDER BY r.ingestion_run_id, r.external_key"
)
CLEAN_TABLES = (
    "teams",
    "players",
    "player_external_ids",
    "contracts",
    "contract_seasons",
)


@dataclass(slots=True, kw_only=True, frozen=True)
class Landing:
    url: str
    store_root: Path

    def read(self, statement) -> list[tuple]:
        engine = create_engine(self.url)
        try:
            with engine.connect() as connection:
                return [tuple(row) for row in connection.execute(statement)]
        finally:
            engine.dispose()

    def read_clean_rows(self) -> dict[str, list[tuple]]:
        return {
            table: self.read(text(f"SELECT * FROM {table} ORDER BY id"))
            for table in CLEAN_TABLES
        }


@pytest.fixture
def landing(monkeypatch, tmp_path, disposable_database_url) -> Generator[Landing]:
    for name in ("DATABASE_URL", "DEV_DATABASE_URL"):
        monkeypatch.setenv(name, disposable_database_url)
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("TRADEVALUE_ENV_FILE", os.devnull)
    monkeypatch.delenv("TRADEVALUE_STORAGE_BACKEND", raising=False)
    monkeypatch.setenv("TRADEVALUE_STORAGE_ROOT", str(tmp_path))
    engine = create_engine(disposable_database_url)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "TRUNCATE teams, players, ingestion_runs, source_records "
                "RESTART IDENTITY CASCADE"
            )
    finally:
        engine.dispose()
    yield Landing(url=disposable_database_url, store_root=tmp_path / "ingestion-data")


def ingest(site: Site) -> dict[str, int | str]:
    return ingestion.ingest_capwages(site, minimum_players=2)


@pytest.mark.integration
class TestRepeatedRuns:
    def test_identical_pages_change_nothing_and_count_as_skipped(self, landing):
        ingest(Site())
        stored = landing.read_clean_rows()

        second = ingest(Site())

        assert landing.read_clean_rows() == stored
        assert second["records_skipped"] == 3
        assert landing.read(
            text(
                "SELECT status, records_skipped, records_created, records_updated "
                "FROM ingestion_runs ORDER BY id DESC LIMIT 1"
            )
        ) == [("succeeded", 3, 0, 0)]

    def test_every_fetched_page_has_a_record_that_resolves(self, landing):
        site = Site()

        ingest(site)
        ingest(site)

        rows = landing.read(SELECT_LANDED)
        first_run, second_run = rows[:3], rows[3:]
        assert [row[1:] for row in first_run] == [row[1:] for row in second_run]
        assert {
            url: (landing.store_root / raw_uri).read_bytes()
            for _, url, _, raw_uri in first_run
        } == {url: body.encode() for url, body in site.pages.items()}
        assert all(
            digest == hashlib.sha256(site.pages[url].encode()).hexdigest()
            for _, url, digest, _ in rows
        )

    def test_a_changed_page_is_processed(self, landing):
        ingest(Site())
        changed = site_pages() | {
            ANN_URL: profile_page("ann-alpha", cap_hit="$900,000")
        }

        summary = ingest(Site(pages=changed))

        assert summary["records_skipped"] == 0
        assert (90_000_000,) in landing.read(
            text("SELECT cap_hit_cents FROM contract_seasons")
        )

    def test_a_run_that_failed_to_parse_does_not_count_as_processed(self, landing):
        broken = Site(pages=site_pages() | {ANN_URL: "not a profile"})

        for _ in range(2):
            with pytest.raises(ContractDocumentError):
                ingest(broken)

        assert len(landing.read(SELECT_LANDED)) == 6
