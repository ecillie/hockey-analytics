"""CapWages lands every page it fetches and skips a set it has already processed.

Database cases need TEST_DATABASE_URL.
"""

from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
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
from app.ingestor.pipeline.landing import RawLandingError, RawPayload
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.sources.capwages.client import (
    ActiveContractService,
    StoredContractInputs,
)
from app.util.observability.domain import InvocationContext
from app.util.storage import StorageUnavailableError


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


def profile_page(
    slug: str, *, cap_hit: str = "$800,000", season: str = "2009-10"
) -> str:
    contract = {
        "type": "Standard",
        "details": [{"season": season, "capHit": cap_hit}],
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
    failure: Exception | None = None
    calls: list[tuple[str, tuple[RawPayload, ...], bool]] = field(default_factory=list)

    def __call__(self, source_code: str, payloads: Sequence[RawPayload]) -> bool:
        self.calls.append(
            (source_code, tuple(payloads), current_thread() is main_thread())
        )
        if self.failure is not None:
            # As land_source does over the Azure SDK, whose `from None` hides
            # the error that was being handled when landing started.
            try:
                raise StorageUnavailableError("fixture") from None
            except StorageUnavailableError as error:
                raise self.failure from error
        return self.unchanged


@dataclass(slots=True, kw_only=True)
class Repository:
    salary_caps: dict[int, int] = field(default_factory=dict)
    team_ids: dict[str, int] = field(default_factory=dict)
    saved: list[ActiveContractSnapshot] = field(default_factory=list)
    events: list[str] = field(default_factory=list)

    def load_stored_inputs(self) -> StoredContractInputs:
        self.events.append("read")
        return StoredContractInputs(
            salary_caps=self.salary_caps, team_ids=self.team_ids
        )

    def save_snapshot(self, snapshot: ActiveContractSnapshot) -> dict[str, int | str]:
        self.events.append("save")
        self.saved.append(snapshot)
        return {}

    @contextmanager
    def open(self) -> Generator["Repository"]:
        self.events.append("open")
        yield self
        self.events.append("close")


def run_service(
    site: Site,
    lander: Lander,
    repository: Repository,
    *,
    ratio: float = 1.0,
    context: IngestionContext | None = None,
) -> dict[str, int | str]:
    service = ActiveContractService(
        session_factory=site.open_session,
        repository_factory=repository.open,
        context=context,
        land=lander,
    )
    return service.run(
        ActiveContractOptions(
            minimum_players=2, minimum_profile_success_ratio=ratio, workers=2
        )
    )


def landed_pages(lander: Lander) -> dict[str, bytes]:
    """The landed bytes by URL, which is the first word of the key."""
    ((_, payloads, _),) = lander.calls
    return {payload.external_key.split(" ")[0]: payload.content for payload in payloads}


def landed_inputs(repository: Repository, site: Site | None = None) -> str:
    """The one database part that every key of a run carries after its URL."""
    lander = Lander()
    run_service(Site() if site is None else site, lander, repository)
    ((_, payloads, _),) = lander.calls
    assert len(payloads) == 3
    (inputs,) = {payload.external_key.split(" ", 1)[1] for payload in payloads}
    return inputs


class TestKeysCarryTheStoredInputs:
    def test_equal_inputs_in_another_order_give_the_same_key(self):
        first = Repository(
            salary_caps={2009: 5, 2010: 6}, team_ids={"BOS": 1, "DET": 2}
        )
        second = Repository(
            salary_caps={2010: 6, 2009: 5}, team_ids={"DET": 2, "BOS": 1}
        )

        assert landed_inputs(first) == landed_inputs(second)

    @pytest.mark.parametrize(
        "changed",
        [
            pytest.param(
                Repository(salary_caps={2009: 6}, team_ids={"DET": 2}), id="cap-changed"
            ),
            pytest.param(
                Repository(salary_caps={2009: 5, 2010: 6}, team_ids={"DET": 2}),
                id="cap-added",
            ),
            pytest.param(
                Repository(salary_caps={2009: 5}, team_ids={"DET": 3}), id="team-id"
            ),
            pytest.param(
                Repository(salary_caps={2009: 5}, team_ids={"DTR": 2}),
                id="team-abbreviation",
            ),
        ],
    )
    def test_a_changed_input_changes_every_key(self, changed):
        stored = Repository(salary_caps={2009: 5}, team_ids={"DET": 2})

        assert landed_inputs(changed) != landed_inputs(stored)

    def test_an_unreadable_index_carries_them_too(self):
        keys = []
        for cap in (5, 6):
            lander = Lander()
            with pytest.raises(ContractDocumentError):
                run_service(
                    Site(pages={INDEX_URL: "not an index"}),
                    lander,
                    Repository(salary_caps={2009: cap}),
                )
            ((_, (payload,), _),) = lander.calls
            keys.append(payload.external_key)

        assert keys[0] != keys[1]

    def test_the_read_is_closed_before_landing(self):
        repository = Repository()

        class RecordingLander(Lander):
            def __call__(
                self, source_code: str, payloads: Sequence[RawPayload]
            ) -> bool:
                repository.events.append("land")
                return Lander.__call__(self, source_code, payloads)

        run_service(Site(), RecordingLander(), repository)

        assert repository.events == [
            "open",
            "read",
            "close",
            "land",
            "open",
            "save",
            "close",
        ]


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

    def test_an_unparsable_index_is_landed(self, ingestor_json_log):
        site, lander = Site(pages={INDEX_URL: "not an index"}), Lander()

        with pytest.raises(ContractDocumentError):
            run_service(site, lander, Repository())

        assert landed_pages(lander) == {INDEX_URL: b"not an index"}
        assert ingestor_json_log.getvalue() == ""

    @pytest.mark.parametrize(
        ("context", "context_fields"),
        [
            pytest.param(
                IngestionContext(
                    invocation=InvocationContext(
                        invocation_id="fixture-run", source="command", started_ns=0
                    ),
                    source="capwages",
                    stage="ingest_capwages",
                    run_id=17,
                ),
                {
                    "invocation_id": "fixture-run",
                    "source": "capwages",
                    "stage": "ingest_capwages",
                    "run_id": 17,
                },
                id="tracked-run",
            ),
            pytest.param(None, {}, id="no-context"),
        ],
    )
    @pytest.mark.parametrize(
        "landing_error",
        [
            pytest.param(RawLandingError(source="capwages"), id="storage"),
            pytest.param(RuntimeError("fixture"), id="other"),
        ],
    )
    def test_an_unparsable_index_is_logged_when_landing_fails_too(
        self, landing_error, context, context_fields, ingestor_json_log
    ):
        with pytest.raises(RuntimeError) as raised:
            run_service(
                Site(pages={INDEX_URL: "not an index"}),
                Lander(failure=landing_error),
                Repository(),
                context=context,
            )

        assert raised.value is landing_error
        assert isinstance(raised.value.__cause__, StorageUnavailableError)
        (line,) = ingestor_json_log.getvalue().splitlines()
        warning = json.loads(line)
        assert warning["event"] == "ingestion.fetch_failed"
        assert warning["severity"] == "WARNING"
        assert warning["exceptions"][0]["type"] == "ContractDocumentError"
        assert "StorageUnavailableError" not in line
        logged_context = {
            name: warning[name]
            for name in ("invocation_id", "source", "stage", "run_id")
            if name in warning
        }
        assert logged_context == context_fields

    def test_a_storage_error_alone_logs_no_fetch_failure(self, ingestor_json_log):
        storage_error = RawLandingError(source="capwages")
        repository = Repository()

        with pytest.raises(RawLandingError) as raised:
            run_service(Site(), Lander(failure=storage_error), repository)

        assert raised.value is storage_error
        assert repository.saved == []
        assert ingestor_json_log.getvalue() == ""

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
    "SELECT r.ingestion_run_id, split_part(r.external_key, ' ', 1), "
    "r.payload_hash, r.raw_uri FROM source_records r JOIN data_sources d ON d.id = r.source_id "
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

    def write(self, statement: str, **values: object) -> None:
        engine = create_engine(self.url)
        try:
            with engine.begin() as connection:
                connection.execute(text(statement), values)
        finally:
            engine.dispose()

    def set_salary_cap(self, year: int, cap: int | None) -> None:
        self.write(
            "UPDATE seasons SET salary_cap_cents=:cap WHERE start_year=:year",
            year=year,
            cap=cap,
        )

    def read_cap_percentages(self) -> set[Decimal | None]:
        return {
            percentage
            for (percentage,) in self.read(
                text("SELECT cap_percentage FROM contract_seasons")
            )
        }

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


@pytest.fixture
def seasons(landing) -> Generator[None]:
    """Restore the migrated seasons after a test adds or edits one."""
    before = {
        year: cap
        for year, cap in landing.read(
            text("SELECT start_year, salary_cap_cents FROM seasons")
        )
    }
    try:
        yield
    finally:
        landing.write("TRUNCATE contracts CASCADE")
        landing.write(
            "DELETE FROM seasons WHERE start_year <> ALL(:years)", years=list(before)
        )
        for year, cap in before.items():
            landing.set_salary_cap(year, cap)


def ingest(site: Site) -> dict[str, int | str]:
    return ingestion.ingest_capwages(site, minimum_players=2)


def future_site() -> Site:
    """Pages whose contracts run in a season the database does not hold yet."""
    return Site(
        pages=site_pages()
        | {
            ANN_URL: profile_page("ann-alpha", season="2040-41"),
            CY_URL: profile_page("cy-gamma", season="2040-41"),
        }
    )


@pytest.mark.integration
class TestStoredInputsDecideTheSkip:
    def test_a_season_the_first_run_added_does_not_reload_the_second(
        self, landing, seasons
    ):
        select_season = text(
            "SELECT salary_cap_cents FROM seasons WHERE start_year = 2040"
        )
        assert landing.read(select_season) == []
        ingest(future_site())
        assert landing.read(select_season) == [(None,)]

        assert ingest(future_site())["records_skipped"] == 3

    def test_an_added_cap_fills_the_percentage(self, landing, seasons):
        ingest(future_site())
        assert landing.read_cap_percentages() == {None}
        landing.set_salary_cap(2040, 8_000_000_000)

        summary = ingest(future_site())

        assert summary["records_skipped"] == 0
        assert landing.read_cap_percentages() == {Decimal("0.01")}
        assert ingest(future_site())["records_skipped"] == 3

    def test_a_changed_cap_replaces_the_percentage(self, landing, seasons):
        landing.set_salary_cap(2009, 8_000_000_000)
        ingest(Site())
        assert landing.read_cap_percentages() == {Decimal("0.01")}
        landing.set_salary_cap(2009, 4_000_000_000)

        summary = ingest(Site())

        assert summary["records_skipped"] == 0
        assert landing.read_cap_percentages() == {Decimal("0.02")}

    @pytest.mark.parametrize(
        "name",
        [
            pytest.param("Detroit Red Wings", id="named-team"),
            # The first run inserts the team itself, named by its abbreviation.
            pytest.param(None, id="team-the-first-run-added"),
        ],
    )
    def test_a_moved_abbreviation_moves_the_contracts(self, landing, name):
        if name is not None:
            landing.write(
                "INSERT INTO teams (abbreviation, name) VALUES ('DET', :name)",
                name=name,
            )
        ingest(Site())
        assert ingest(Site())["records_skipped"] == 3
        landing.write("UPDATE teams SET abbreviation='OLD' WHERE abbreviation='DET'")

        summary = ingest(Site())

        assert summary["records_skipped"] == 0
        assert landing.read(
            text(
                "SELECT DISTINCT t.abbreviation FROM contract_seasons s "
                "JOIN teams t ON t.id = s.owning_team_id"
            )
        ) == [("DET",)]
        assert ingest(Site())["records_skipped"] == 3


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
