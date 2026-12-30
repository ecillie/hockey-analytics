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
from app.ingestor.pipeline.contracts.repository import http as profile_http
from app.ingestor.pipeline.contracts.repository.http import (
    BorrowedProfileSessionFactory,
)
from app.ingestor.pipeline.contracts.services import (
    HistoricalContractService,
    ProfileFetcher,
)
from app.ingestor.pipeline.landing import force_reload
from app.ingestor.sources.capspace import client as capspace_client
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
SELECT_RECORDS = text(
    "SELECT external_key, status, raw_uri, payload FROM source_records "
    "WHERE entity_type <> 'raw_payload' ORDER BY id"
)
INSERT_ROW = (
    "INSERT INTO source_records "
    "(source_id, entity_type, external_key, payload_hash, payload, status, fetched_at) "
    "SELECT id, 'capspace_player_profile', '8467514', :hash, "
    "CAST(:payload AS jsonb), :status, CAST(:at AS timestamptz) "
    "FROM data_sources WHERE code = 'capspace'"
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
    payload: str | None = None,
    status: str | None = None,
    at: str = "2020-01-01T00:00:00Z",
) -> None:
    landing.write(INSERT_ROW, hash=payload_hash, payload=payload, status=status, at=at)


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
        fallback = "https://capwages.com/players/fixture-player"
        site = Site(pages={fallback: "not a profile"}, statuses={URL: [answer]})
        service = HistoricalContractService(
            repository_factory=persistence.open_contract_repository,
            fetcher=ProfileFetcher(
                session_factory=BorrowedProfileSessionFactory(session=site),
                options=ProfileHttpOptions(max_attempts=1, capwages_fallback=True),
            ),
        )

        service.run(
            HistoricalContractOptions(first_season=2008, last_season=2009),
            dry_run=False,
        )

        ((_, stored_status, raw_uri, _),) = landing.read(SELECT_RECORDS)
        assert stored_status == status
        stored = None if raw_uri is None else (landing.store_root / raw_uri).read_text()
        assert stored == body


class TestSourceOutcomesCountEachPlayerOnce:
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
