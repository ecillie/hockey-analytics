"""A CapSpace source record points at its stored page and carries a status.

Database cases need TEST_DATABASE_URL.
"""

import pytest
from sqlalchemy import text

from app.ingestor.pipeline.contracts import repository as persistence
from app.ingestor.pipeline.contracts.domain import (
    HistoricalContractOptions,
    ProfileHttpOptions,
)
from app.ingestor.pipeline.contracts.errors import ProfileFailureRatioError
from app.ingestor.pipeline.contracts.repository import http as profile_http
from app.ingestor.pipeline.contracts.repository.http import (
    BorrowedProfileSessionFactory,
)
from app.ingestor.pipeline.contracts.services import (
    HistoricalContractService,
    ProfileFetcher,
)
from app.ingestor.pipeline.landing import force_reload
from app.ingestor.pipeline.tracking.ingestion_tracking import tracked_ingestion
from app.ingestor.sources.capspace import client as capspace_client
from app.ingestor.sources.capspace.tests.transport import capwages_html
from tests.backend.test_capspace_raw_landing import (
    Site,
    datsyuk_site,
    ingest,
    landing as landing,
    profile_page,
    profile_url,
)

pytestmark = pytest.mark.integration

URL = profile_url("8467514")
SECOND_URL = profile_url("8100002")
CAPWAGES_URL = "https://capwages.com/players/pavel-datsyuk"
CAPWAGES_PAGE = capwages_html(8467514, season=2008)
SELECT_RECORDS = text(
    "SELECT external_key, status, raw_uri, payload FROM source_records "
    "WHERE entity_type <> 'raw_payload' ORDER BY id"
)
SELECT_SOURCES = text(
    "SELECT d.code, r.external_key, r.status FROM source_records r "
    "JOIN data_sources d ON d.id = r.source_id "
    "WHERE r.entity_type <> 'raw_payload' ORDER BY r.id"
)
INSERT_ROW = (
    "INSERT INTO source_records "
    "(source_id, entity_type, external_key, payload_hash, payload, status, fetched_at) "
    "SELECT id, code || '_player_profile', :key, :hash, "
    "CAST(:payload AS jsonb), :status, CAST(:at AS timestamptz) "
    "FROM data_sources WHERE code = :source"
)


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch) -> None:
    def skip_wait(seconds: float) -> None:
        return None

    monkeypatch.setattr(profile_http.time, "sleep", skip_wait)


def answering(status: int) -> Site:
    return Site(pages={}, statuses={URL: [status] * 4})


def read_outcomes() -> dict[str, dict[str, int]]:
    report = persistence.load_coverage_report(first_season=2008, last_season=2009)
    outcomes = report["source_outcomes"]
    assert isinstance(outcomes, dict)
    return outcomes


def insert_row(
    landing,
    payload_hash: str,
    *,
    source: str = "capspace",
    key: str = "8467514",
    payload: str | None = None,
    status: str | None = None,
    at: str = "2020-01-01T00:00:00Z",
) -> None:
    landing.write(
        INSERT_ROW,
        source=source,
        key=key,
        hash=payload_hash,
        payload=payload,
        status=status,
        at=at,
    )


def fallback_site() -> Site:
    """CapSpace does not know the player, and CapWages does."""
    return Site(pages={CAPWAGES_URL: CAPWAGES_PAGE}, statuses={URL: [404]})


@tracked_ingestion("capspace", "populate_historical_contracts")
def ingest_with_fallback(site: Site) -> dict[str, int]:
    """The tracked ``ingest`` run, with the CapWages fallback turned on."""
    service = HistoricalContractService(
        repository_factory=persistence.open_contract_repository,
        fetcher=ProfileFetcher(
            session_factory=BorrowedProfileSessionFactory(session=site),
            options=ProfileHttpOptions(max_attempts=1, capwages_fallback=True),
        ),
    )
    return service.run(
        HistoricalContractOptions(first_season=2008, last_season=2009, force=True),
        dry_run=False,
    )


class TestANewRecordPointsAtItsStoredPage:
    @pytest.mark.parametrize(
        ("site", "status", "body"),
        [
            pytest.param(
                datsyuk_site(),
                "succeeded",
                profile_page("8467514", token=""),
                id="succeeded",
            ),
            pytest.param(
                datsyuk_site(body="not a profile"),
                "parse_failed",
                "not a profile",
                id="parse-failed",
            ),
            pytest.param(answering(404), "not_found", "error 404", id="not-found"),
            pytest.param(answering(403), "failed", "error 403", id="http-error"),
        ],
    )
    def test_an_answered_player(self, landing, site, status, body):
        ingest(site)

        ((key, stored_status, raw_uri, payload),) = landing.read(SELECT_RECORDS)
        assert (key, stored_status, payload) == ("8467514", status, None)
        assert (landing.store_root / raw_uri).read_bytes() == body.encode()

    def test_a_request_without_a_response_has_no_key(self, landing):
        ingest(answering(0))

        assert landing.read(SELECT_RECORDS) == [("8467514", "failed", None, None)]

    def test_a_player_without_an_nhl_id_has_no_key(self, landing):
        landing.add_second_player(nhl_id=None)

        ingest(datsyuk_site())

        records = {row[0]: row[1:] for row in landing.read(SELECT_RECORDS)}
        assert records["8002"] == ("no_nhl_id", None, None)

    def test_an_untracked_run_records_the_key(self, landing):
        capspace_client.run_contract_sync(
            datsyuk_site(), dry_run=False, first_season=2008, last_season=2009
        )

        ((_, status, raw_uri, _),) = landing.read(SELECT_RECORDS)
        assert status == "succeeded"
        assert (landing.store_root / raw_uri).is_file()

    @pytest.mark.parametrize(
        ("answer", "status", "body"),
        [
            pytest.param(404, "not_found", "error 404", id="answered"),
            pytest.param(0, "failed", None, id="unanswered"),
        ],
    )
    def test_another_page_of_the_player_is_not_used(
        self, landing, answer, status, body
    ):
        site = Site(pages={CAPWAGES_URL: "not a profile"}, statuses={URL: [answer]})

        ingest_with_fallback(site)

        ((_, stored_status, raw_uri, _),) = landing.read(SELECT_RECORDS)
        assert stored_status == status
        stored = None if raw_uri is None else (landing.store_root / raw_uri).read_text()
        assert stored == body

    def test_a_chosen_fallback_result_points_at_the_fallback_page(self, landing):
        ingest_with_fallback(fallback_site())

        assert landing.read(SELECT_SOURCES) == [("capwages", "8467514", "succeeded")]
        ((_, _, raw_uri, _),) = landing.read(SELECT_RECORDS)
        assert (landing.store_root / raw_uri).read_text() == CAPWAGES_PAGE


class TestAnOutOfDateOutcomeIsNotSkipped:
    """Every run below fetches the pages the last successful run landed."""

    def ingest_roster(self, site: Site) -> dict[str, int]:
        return capspace_client.ingest_current_contracts(
            site, season=2008, horizon_years=1, workers=1
        )

    def test_a_player_who_recovers_from_a_failed_run_counts_as_succeeded(self, landing):
        landing.add_second_player()
        landing.write(
            "INSERT INTO player_team_stints (player_id, season_start_year, team_id) "
            "VALUES (8001, 2008, 900), (8002, 2008, 900)"
        )
        pages = {**datsyuk_site().pages, SECOND_URL: profile_page("8100002")}
        self.ingest_roster(Site(pages=pages))
        with pytest.raises(ProfileFailureRatioError):
            self.ingest_roster(Site(pages=pages, statuses={SECOND_URL: [0] * 4}))
        assert read_outcomes() == {"capspace": {"succeeded": 1, "failed": 1}}

        self.ingest_roster(Site(pages=pages))

        assert read_outcomes() == {"capspace": {"succeeded": 2}}
        records = landing.count_profile_records()
        assert self.ingest_roster(Site(pages=pages))["records_skipped"] == 2
        assert landing.count_profile_records() == records == 6

    @pytest.mark.parametrize(
        "missing",
        [
            pytest.param("8467514", id="with-an-nhl-id"),
            pytest.param("8002", id="without-an-nhl-id"),
        ],
    )
    def test_a_player_without_a_record_gets_one_and_is_then_skipped(
        self, landing, missing
    ):
        landing.add_second_player(nhl_id=None)
        ingest(datsyuk_site())
        landing.write(
            "DELETE FROM source_records "
            "WHERE entity_type = 'capspace_player_profile' AND external_key = :key",
            key=missing,
        )

        assert ingest(datsyuk_site())["contracts_matched"] == 1
        assert read_outcomes() == {"capspace": {"succeeded": 1, "no_nhl_id": 1}}
        assert landing.count_profile_records() == 3

        assert "contracts_matched" not in ingest(datsyuk_site())
        assert landing.count_profile_records() == 3

    @pytest.mark.parametrize(
        ("status", "records"),
        [
            pytest.param("succeeded", 2, id="equal"),
            pytest.param("failed", 3, id="different"),
        ],
    )
    def test_a_status_kept_in_the_payload_is_compared(self, landing, status, records):
        ingest(datsyuk_site())
        insert_row(landing, "old", payload=f'{{"status": "{status}"}}', at="now")

        ingest(datsyuk_site())

        assert landing.count_profile_records() == records
        assert read_outcomes() == {"capspace": {"succeeded": 1}}

    def test_a_record_from_before_the_nhl_id_is_compared(self, landing):
        landing.add_second_player()
        pages = {**datsyuk_site().pages, SECOND_URL: profile_page("8100002")}
        ingest(Site(pages=pages))
        insert_row(landing, "old", key="8002", status="no_nhl_id", at="now")
        assert read_outcomes() == {"capspace": {"succeeded": 1, "no_nhl_id": 1}}

        ingest(Site(pages=pages))

        assert read_outcomes() == {"capspace": {"succeeded": 2}}

    @pytest.mark.parametrize(
        ("source", "records"),
        [
            pytest.param("capwages", 3, id="source-of-the-result"),
            pytest.param("capspace", 2, id="other-source"),
        ],
    )
    def test_only_the_source_of_the_result_is_compared(self, landing, source, records):
        ingest_with_fallback(fallback_site())
        insert_row(landing, "newer", source=source, status="failed", at="now")

        ingest_with_fallback(fallback_site())

        assert len(landing.read(SELECT_RECORDS)) == records


class TestSourceOutcomesCountEachPlayerOnce:
    def test_a_player_recorded_in_both_sources_counts_once_in_each(self, landing):
        ingest(answering(403))
        ingest(answering(404))
        insert_row(landing, "older", source="capwages", status="failed")
        ingest_with_fallback(fallback_site())

        assert {row[:2] for row in landing.read(SELECT_SOURCES)} == {
            ("capspace", "8467514"),
            ("capwages", "8467514"),
        }
        assert len(landing.read(SELECT_RECORDS)) == 4
        assert read_outcomes() == {
            "capspace": {"not_found": 1},
            "capwages": {"succeeded": 1},
        }

    def test_a_failure_that_later_succeeded_counts_as_succeeded(self, landing):
        ingest(answering(403))
        assert read_outcomes() == {"capspace": {"failed": 1}}

        ingest(datsyuk_site())

        assert len(landing.read(SELECT_RECORDS)) == 2
        assert read_outcomes() == {"capspace": {"succeeded": 1}}

    def test_an_unchanged_rerun_does_not_grow_the_report(self, landing):
        ingest(datsyuk_site())
        first = read_outcomes()

        ingest(datsyuk_site(token="second.fetch"))
        with force_reload(True):
            ingest(datsyuk_site())

        assert len(landing.read(SELECT_RECORDS)) == 2
        assert read_outcomes() == first == {"capspace": {"succeeded": 1}}

    def test_a_player_with_one_old_and_one_new_row_counts_once(self, landing):
        insert_row(landing, "old", payload='{"status": "failed"}')

        ingest(datsyuk_site())

        assert read_outcomes() == {"capspace": {"succeeded": 1}}

    def test_an_old_row_that_is_the_latest_counts(self, landing):
        insert_row(landing, "new", status="succeeded")
        insert_row(
            landing,
            "old",
            payload='{"status": "failed"}',
            at="2021-01-01T00:00:00Z",
        )

        assert read_outcomes() == {"capspace": {"failed": 1}}

    def test_the_latest_fetch_wins_over_the_highest_id(self, landing):
        insert_row(landing, "a", status="succeeded", at="2021-01-01T00:00:00Z")
        insert_row(landing, "b", status="failed")

        assert read_outcomes() == {"capspace": {"succeeded": 1}}

    def test_the_highest_id_breaks_a_tie(self, landing):
        insert_row(landing, "a", status="succeeded")
        insert_row(landing, "b", status="failed")

        assert read_outcomes() == {"capspace": {"failed": 1}}

    def test_an_old_row_without_a_status_still_counts(self, landing):
        insert_row(landing, "old", payload="{}")

        assert read_outcomes() == {"capspace": {None: 1}}

    def test_a_player_who_gains_an_nhl_id_counts_once(self, landing):
        landing.add_second_player(nhl_id=None)
        ingest(datsyuk_site())
        landing.write(
            "INSERT INTO player_external_ids (player_id, source_id, external_id) "
            "SELECT 8002, id, '8100002' FROM data_sources WHERE code = 'nhl'"
        )

        ingest(Site(pages=datsyuk_site().pages))

        assert read_outcomes() == {"capspace": {"succeeded": 1, "not_found": 1}}
