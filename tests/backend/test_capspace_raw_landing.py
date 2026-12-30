"""CapSpace lands every page it fetches and skips a commit batch it has processed.

Database cases need TEST_DATABASE_URL.
"""

from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal
import os
from pathlib import Path
from threading import current_thread, main_thread
from types import MappingProxyType

import pytest
import requests
from sqlalchemy import create_engine, text

from app.ingestor.pipeline.contracts.domain import (
    Candidate,
    ContractBatchInputs,
    FetchedPage,
    HistoricalContractOptions,
    ProfileHttpOptions,
    ProfileResult,
    ProfileSource,
    ProfileStatuses,
    build_parsed_profile,
)
from app.ingestor.pipeline.contracts.repository import (
    http as profile_http,
    load_team_lookup,
)
from app.ingestor.pipeline.contracts.repository.http import (
    BorrowedProfileSessionFactory,
    ProfileSession,
)
from app.ingestor.pipeline.contracts.services import (
    HistoricalContractService,
    ProfileFetcher,
)
from app.ingestor.pipeline.contracts.tests.fixtures import SavedResponse
from app.ingestor.pipeline.contracts.tests.postgres import seed_player
from app.ingestor.pipeline.landing import (
    RawLandingError,
    RawPayload,
    SourceLanding,
    force_reload,
    force_reload_enabled,
)
from app.ingestor.pipeline.tracking import ingestion_tracking
from app.ingestor.pipeline.tracking.errors import IngestionBatchError
from app.ingestor.pipeline.tracking.ingestion_tracking import tracked_ingestion
from app.ingestor.pipeline.tracking.tests.fakes import TrackingScenario
from app.ingestor.sources.capspace import capspace as capspace_command
from app.ingestor.sources.capspace import client as capspace_client
from app.ingestor.sources.capspace.tests.transport import capwages_html
from app.util.cli import ExitCode
from app.util.config import ConfigurationError
from app.util.tests.fakes import StageOutcome
from tests.backend.test_run_all_isolation import select_events


FIXTURE = Path(__file__).parent.joinpath(
    "fixtures", "ingestion", "capspace_datsyuk.html"
)
# The line two fetches of one live page differed in.
TOKEN_LINE = "<script>const CSRF_TOKEN = '{token}'</script>"


def profile_url(nhl_id: str) -> str:
    return f"https://cap-space.com/person/nhl:{nhl_id}"


def profile_page(nhl_id: str, *, token: str = "first.fetch") -> str:
    body = FIXTURE.read_text(encoding="utf-8")
    body = body.replace("8467514", nhl_id).replace("datsyuk-2007", f"c-{nhl_id}")
    return body + TOKEN_LINE.format(token=token)


def candidate(player_id: int, *seasons: int) -> Candidate:
    return Candidate(
        player_id=player_id,
        first_name="Fixture",
        last_name=f"Player {player_id}",
        nhl_id=str(8_100_000 + player_id),
        missing_seasons=seasons or (2008, 2009),
    )


@dataclass(slots=True, kw_only=True, frozen=True)
class Site:
    """Serves saved pages by URL; an unknown URL is a 404."""

    pages: Mapping[str, str]
    statuses: dict[str, list[int]] = field(default_factory=dict)

    def get(self, url: str, *, timeout: float) -> SavedResponse:
        queued = self.statuses.get(url)
        status = queued.pop(0) if queued else 200 if url in self.pages else 404
        if status == 0:
            raise requests.ConnectionError("down")
        body = self.pages.get(url, "gone") if status == 200 else f"error {status}"
        return SavedResponse(status_code=status, headers={}, text=body, url=url)


@dataclass(slots=True, kw_only=True)
class Lander:
    unchanged: bool = False
    failure: Exception | None = None
    failing_call: int = 1
    events: list[str] = field(default_factory=list)
    calls: list[tuple[str, tuple[RawPayload, ...], bool, bool]] = field(
        default_factory=list
    )

    def __call__(
        self, source_code: str, payloads: Sequence[RawPayload], *, batch: bool = False
    ) -> SourceLanding:
        self.events.append("land")
        self.calls.append(
            (source_code, tuple(payloads), batch, current_thread() is main_thread())
        )
        if self.failure is not None and len(self.calls) == self.failing_call:
            raise self.failure
        return SourceLanding(landings=(), unchanged=self.unchanged)


NO_INPUTS = ContractBatchInputs(season_caps={}, team_lookup={}, stint_teams={})


@dataclass(slots=True, kw_only=True, frozen=True)
class Repository:
    candidates: tuple[Candidate, ...]
    events: list[str]
    inputs: ContractBatchInputs = NO_INPUTS
    statuses: ProfileStatuses = MappingProxyType({})

    def select_candidates(
        self, options: HistoricalContractOptions
    ) -> tuple[Candidate, ...]:
        return self.candidates

    def load_batch_inputs(
        self, candidates: tuple[Candidate, ...], options: HistoricalContractOptions
    ) -> ContractBatchInputs:
        self.events.append(f"read {len(candidates)}")
        return self.inputs

    def load_latest_statuses(
        self, candidates: tuple[Candidate, ...]
    ) -> ProfileStatuses:
        self.events.append("statuses")
        return self.statuses

    def persist_batch(
        self,
        candidates: tuple[Candidate, ...],
        results: tuple[ProfileResult, ...],
        options: HistoricalContractOptions,
        *,
        dry_run: bool,
        raw_uris: Mapping[int, str] = MappingProxyType({}),
    ) -> Mapping[str, int]:
        self.events.append("persist")
        return {}

    def coverage_counts(
        self, options: HistoricalContractOptions
    ) -> Mapping[str, object]:
        return {"missing_player_seasons": 0}

    @contextmanager
    def open(self) -> Generator["Repository"]:
        self.events.append("open")
        yield self
        self.events.append("close")


def run_service(
    site: Site,
    lander: Lander,
    *candidates: Candidate,
    dry_run: bool = False,
    batch_size: int = 100,
    http: ProfileHttpOptions | None = None,
    inputs: ContractBatchInputs = NO_INPUTS,
    statuses: ProfileStatuses = MappingProxyType({}),
) -> dict[str, int]:
    service = HistoricalContractService(
        repository_factory=Repository(
            candidates=candidates,
            events=lander.events,
            inputs=inputs,
            statuses=statuses,
        ).open,
        fetcher=ProfileFetcher(
            session_factory=BorrowedProfileSessionFactory(session=site),
            options=ProfileHttpOptions() if http is None else http,
        ),
        land=lander,
    )
    return service.run(
        HistoricalContractOptions(batch_size=batch_size), dry_run=dry_run
    )


def site_for(*candidates: Candidate, token: str = "first.fetch") -> Site:
    return Site(
        pages={
            profile_url(str(item.nhl_id)): profile_page(str(item.nhl_id), token=token)
            for item in candidates
        }
    )


def landed(lander: Lander) -> list[RawPayload]:
    return [payload for _, payloads, _, _ in lander.calls for payload in payloads]


def steps(lander: Lander) -> list[str]:
    """What the run did, without its transactions and the status read of a batch."""
    hidden = ("open", "statuses", "close")
    return [event for event in lander.events if event not in hidden]


def recorded(*statuses: str) -> dict[tuple[str, str], str]:
    """The latest stored CapSpace status of candidate 1, 2 and so on."""
    return {
        ("capspace", str(8_100_000 + player_id)): status
        for player_id, status in enumerate(statuses, start=1)
    }


class TestPagesAreLandedBeforeSaving:
    def test_each_commit_batch_lands_once_on_the_run_thread_before_it_saves(self):
        players = (candidate(1), candidate(2), candidate(3))
        lander = Lander()

        run_service(site_for(*players), lander, *players, batch_size=2)

        assert steps(lander) == [
            "read 2",
            "land",
            "persist",
            "read 1",
            "land",
            "persist",
        ]
        assert [
            (source, len(payloads), batch, on_main_thread)
            for source, payloads, batch, on_main_thread in lander.calls
        ] == [("capspace", 2, True, True), ("capspace", 1, True, True)]
        assert {payload.content_type for payload in landed(lander)} == {"text/html"}

    def test_a_preview_neither_reads_the_stored_inputs_nor_lands(self):
        lander = Lander()

        run_service(site_for(candidate(1)), lander, candidate(1), dry_run=True)

        assert steps(lander) == ["persist"]

    def test_stored_values_are_read_in_one_transaction_closed_before_landing(self):
        lander = Lander(unchanged=True)

        run_service(site_for(candidate(1)), lander, candidate(1))

        landing_call = lander.events.index("land")
        assert lander.events[landing_call - 4 : landing_call] == [
            "open",
            "read 1",
            "statuses",
            "close",
        ]

    def test_an_unchanged_batch_is_not_saved_and_counts_as_skipped(self):
        players = (candidate(1), candidate(2))
        lander = Lander(unchanged=True)

        summary = run_service(
            site_for(*players),
            lander,
            *players,
            statuses=recorded("succeeded", "succeeded"),
        )

        assert steps(lander) == ["read 2", "land"]
        assert summary["records_skipped"] == 2
        assert (summary["records_created"], summary["records_updated"]) == (0, 0)

    def test_an_unchanged_batch_counts_each_missing_page_once(self):
        players = (candidate(1), candidate(2))

        summary = run_service(
            site_for(players[0]),
            Lander(unchanged=True),
            *players,
            statuses=recorded("succeeded", "not_found"),
        )

        assert summary["records_skipped"] == 2

    @pytest.mark.parametrize(
        "statuses",
        [
            pytest.param(recorded("succeeded", "failed"), id="another-status"),
            pytest.param(recorded("succeeded"), id="no-record"),
            pytest.param(
                {**recorded("succeeded"), ("capwages", "8100002"): "succeeded"},
                id="another-source",
            ),
        ],
    )
    def test_one_out_of_date_status_saves_the_unchanged_batch(self, statuses):
        players = (candidate(1), candidate(2))
        lander = Lander(unchanged=True)

        run_service(site_for(*players), lander, *players, statuses=statuses)

        assert steps(lander) == ["read 2", "land", "persist"]

    @pytest.mark.parametrize("status", (404, 403))
    def test_a_page_that_is_only_a_status_is_landed(self, status):
        url = profile_url("8100001")
        lander = Lander()

        run_service(Site(pages={}, statuses={url: [status]}), lander, candidate(1))

        assert [payload.content for payload in landed(lander)] == [
            f"error {status}".encode()
        ]

    def test_only_the_final_answer_of_a_retried_address_lands(self):
        url = profile_url("8100001")
        site = Site(pages={url: "no profile"}, statuses={url: [503]})
        lander = Lander()

        run_service(
            site, lander, candidate(1), http=ProfileHttpOptions(maximum_backoff=0)
        )

        assert [payload.content for payload in landed(lander)] == [b"no profile"]

    def test_an_address_that_ends_without_an_answer_lands_nothing(self):
        url = profile_url("8100001")
        site = Site(pages={}, statuses={url: [503, 0]})
        lander = Lander()

        run_service(
            site,
            lander,
            candidate(1),
            http=ProfileHttpOptions(max_attempts=2, maximum_backoff=0),
        )

        assert landed(lander) == []

    def test_every_fallback_address_is_landed(self):
        base = "https://capwages.com/players/fixture-player-1"
        lander = Lander()

        run_service(
            Site(pages={base: "not a profile"}),
            lander,
            candidate(1),
            http=ProfileHttpOptions(capwages_fallback=True),
        )

        assert [payload.external_key.split()[0] for payload in landed(lander)] == [
            profile_url("8100001"),
            base,
            f"{base}-1",
            f"{base}-2",
            f"{base}-3",
        ]


class TestAStorageFailureStopsTheRun:
    def test_nothing_of_the_batch_is_saved(self):
        failure = RawLandingError(source="capspace")
        lander = Lander(failure=failure)

        with pytest.raises(IngestionBatchError) as raised:
            run_service(site_for(candidate(1)), lander, candidate(1))

        assert raised.value.stage == "landing"
        assert raised.value.failure is failure
        assert steps(lander) == ["read 1", "land"]

    def test_an_earlier_batch_stays_committed_and_no_later_one_starts(self):
        players = (candidate(1), candidate(2), candidate(3))
        failure = RawLandingError(source="capspace")
        lander = Lander(failure=failure, failing_call=2)

        with pytest.raises(IngestionBatchError) as raised:
            run_service(site_for(*players), lander, *players, batch_size=1)

        assert raised.value.stage == "landing"
        assert raised.value.failure is failure
        assert raised.value.committed_summary["batches_processed"] == 1
        assert steps(lander) == ["read 1", "land", "persist", "read 1", "land"]


class TestAnUnansweredRequestPreventsASkip:
    """Every stored status below equals the run's, so it does not prevent one."""

    def run_unchanged(
        self,
        site: Site,
        *players: Candidate,
        statuses: ProfileStatuses,
        fallback: bool = False,
    ) -> Lander:
        lander = Lander(unchanged=True)
        run_service(
            site,
            lander,
            *players,
            http=ProfileHttpOptions(max_attempts=1, capwages_fallback=fallback),
            statuses=statuses,
        )
        return lander

    def test_the_batch_is_landed_once_and_saved(self):
        players = (candidate(1), candidate(2))
        site = site_for(*players)
        site.statuses[profile_url("8100002")] = [0]

        lander = self.run_unchanged(
            site, *players, statuses=recorded("succeeded", "failed")
        )

        assert steps(lander) == ["read 2", "land", "persist"]
        assert len(landed(lander)) == 1

    def test_answered_fallback_addresses_do_not_hide_it(self):
        site = Site(pages={}, statuses={profile_url("8100001"): [0]})

        lander = self.run_unchanged(
            site, candidate(1), statuses=recorded("failed"), fallback=True
        )

        assert len(landed(lander)) == 1
        assert steps(lander)[-1] == "persist"

    @pytest.mark.parametrize(
        ("answer", "last_step"),
        [
            pytest.param(0, "persist", id="unanswered"),
            pytest.param(404, "land", id="answered"),
        ],
    )
    def test_a_fallback_page_that_covers_the_player_does_not_hide_it(
        self, answer, last_step
    ):
        site = Site(
            pages={
                "https://capwages.com/players/fixture-player-1": capwages_html(
                    8_100_001, season=2008
                )
            },
            statuses={profile_url("8100001"): [answer]},
        )

        lander = self.run_unchanged(
            site,
            candidate(1),
            statuses={("capwages", "8100001"): "succeeded"},
            fallback=True,
        )

        assert steps(lander)[-1] == last_step

    @pytest.mark.parametrize(
        ("answer", "status"), ((404, "not_found"), (403, "failed"))
    )
    def test_an_answer_that_is_only_a_status_is_still_skipped(self, answer, status):
        site = Site(pages={}, statuses={profile_url("8100001"): [answer]})

        lander = self.run_unchanged(site, candidate(1), statuses=recorded(status))

        assert steps(lander)[-1] == "land"

    def test_a_player_without_an_nhl_id_does_not_prevent_it(self):
        nameless = replace(candidate(2), nhl_id=None)

        lander = self.run_unchanged(
            site_for(candidate(1)),
            candidate(1),
            nameless,
            statuses={**recorded("succeeded"), ("capspace", "2"): "no_nhl_id"},
        )

        assert steps(lander)[-1] == "land"


class TestABuiltFallbackResult:
    CAPWAGES_URL = "https://capwages.com/players/fixture-player-1"

    @pytest.mark.parametrize(
        ("answered_url", "was_answered"),
        [
            pytest.param(profile_url("8100001"), True, id="capspace"),
            pytest.param(CAPWAGES_URL, False, id="only-the-fallback"),
        ],
    )
    def test_it_reports_on_the_capspace_address(self, answered_url, was_answered):
        built = build_parsed_profile(
            candidate=candidate(1),
            url=self.CAPWAGES_URL,
            contracts=(),
            source_code=ProfileSource.CAPWAGES,
            fallback_attempted=True,
            primary_url=profile_url("8100001"),
        )

        result = replace(built, pages=(FetchedPage(url=answered_url, content=b""),))

        assert result.was_answered is was_answered


STORED = ContractBatchInputs(
    season_caps={2008: 5, 2009: 6},
    team_lookup={"det": 900, "ana": 901},
    stint_teams={1: {2008: (900,), 2009: (900, 901)}, 2: {2008: (901,)}},
)


class TestKeysCarryTheStoredInputs:
    def key(self, inputs: ContractBatchInputs) -> str:
        lander = Lander()
        run_service(site_for(candidate(1)), lander, candidate(1), inputs=inputs)
        (payload,) = landed(lander)
        return payload.external_key

    @pytest.mark.parametrize(
        "equal",
        [
            pytest.param(
                ContractBatchInputs(
                    season_caps={2009: 6, 2008: 5},
                    team_lookup={"ana": 901, "det": 900},
                    stint_teams={1: {2009: (901, 900), 2008: (900,)}},
                ),
                id="another-order",
            ),
            pytest.param(
                replace(STORED, season_caps={2008: 5, 2009: 6, 2010: None}),
                id="season-without-a-cap",
            ),
            pytest.param(
                replace(STORED, stint_teams={1: STORED.stint_teams[1]}),
                id="another-players-stints",
            ),
        ],
    )
    def test_what_a_save_would_not_use_leaves_the_key_alone(self, equal):
        assert self.key(equal) == self.key(STORED)

    @pytest.mark.parametrize(
        "changed",
        [
            pytest.param(
                replace(STORED, season_caps={2008: 5, 2009: 7}), id="cap-changed"
            ),
            pytest.param(
                replace(STORED, season_caps={2008: 5, 2009: 6, 2010: 7}),
                id="cap-added",
            ),
            pytest.param(
                replace(STORED, team_lookup={"det": 902, "ana": 901}), id="team-id"
            ),
            pytest.param(
                replace(STORED, team_lookup={"dtr": 900, "ana": 901}), id="team-name"
            ),
            pytest.param(
                replace(STORED, stint_teams={1: {2008: (900,), 2009: (900,)}}),
                id="stint-removed",
            ),
            pytest.param(replace(STORED, stint_teams={}), id="no-stints"),
        ],
    )
    def test_a_changed_input_changes_the_key(self, changed):
        assert self.key(changed) != self.key(STORED)


class TestLandedIdentity:
    def land_one(self, item: Candidate, *, token: str = "first.fetch") -> RawPayload:
        lander = Lander()
        run_service(site_for(item, token=token), lander, item)
        (payload,) = landed(lander)
        return payload

    def test_two_fetches_of_unchanged_data_are_the_same_bytes(self):
        first = self.land_one(candidate(1))
        second = self.land_one(candidate(1), token="second.fetch")

        assert first == second
        assert b"fetch" not in first.content
        assert TOKEN_LINE.format(token="").encode() in first.content

    def test_the_key_names_the_address_and_the_target_seasons(self):
        first = self.land_one(candidate(1, 2008, 2009))
        second = self.land_one(candidate(1, 2009))

        assert first.external_key.startswith(f"{profile_url('8100001')} ")
        assert first.external_key != second.external_key
        assert first.content == second.content


OUTER_AND_OWN_FORCE = pytest.mark.parametrize(
    ("outer", "forced"),
    [
        pytest.param(False, False, id="neither"),
        pytest.param(False, True, id="own"),
        pytest.param(True, False, id="outer"),
        pytest.param(True, True, id="both"),
    ],
)


class TestForceFlag:
    @pytest.fixture
    def seen(self, monkeypatch) -> list[bool]:
        """Whether each tracked run reloads; none of them has a database."""
        seen: list[bool] = []

        def run(*args: object, **kwargs: object) -> dict[str, int]:
            seen.append(force_reload_enabled.get())
            return {}

        monkeypatch.setattr(
            ingestion_tracking, "open_ingestion_run", TrackingScenario().open_run
        )
        monkeypatch.setattr(capspace_command, "init_db", StageOutcome(result=None))
        monkeypatch.setattr(capspace_client, "run_historical_contracts", run)
        return seen

    @OUTER_AND_OWN_FORCE
    def test_a_python_run_reloads_when_it_or_an_outer_run_is_forced(
        self, outer, forced, seen
    ):
        with force_reload(outer):
            capspace_client.ingest_historical_contracts(force=forced)
            assert force_reload_enabled.get() is outer

        assert seen == [outer or forced]

    @pytest.mark.parametrize("forced", (False, True))
    def test_the_command_reloads_only_when_asked(self, forced, seen, raw_storage):
        capspace_command.execute_historical_command(
            capspace_command.HistoricalCommandOptions(
                ingestion=HistoricalContractOptions(force=forced),
                mode=capspace_command.HistoricalCommandMode.APPLY,
            )
        )

        assert seen == [forced]
        assert force_reload_enabled.get() is False


@pytest.mark.usefixtures("isolate_command_logging")
class TestCommandWithoutStorageSettings:
    @pytest.fixture
    def events(self, monkeypatch) -> list[str]:
        """What the command did, with no storage settings to read."""
        events: list[str] = []
        monkeypatch.setenv("TRADEVALUE_ENV_FILE", os.devnull)
        for name in ("TRADEVALUE_STORAGE_BACKEND", "TRADEVALUE_STORAGE_ROOT"):
            monkeypatch.delenv(name, raising=False)
        for attribute, name in (
            ("init_db", "init"),
            ("track_historical_contracts", "apply"),
            ("run_historical_contracts", "preview"),
            ("coverage_report", "coverage"),
        ):
            monkeypatch.setattr(
                capspace_command,
                attribute,
                StageOutcome(result={}, name=name, events=events),
            )
        return events

    def test_apply_fails_before_any_work_and_names_the_variable(
        self, events, capsys, caplog
    ):
        assert capspace_command.main(["--apply"]) == ExitCode.INCOMPLETE

        assert events == []
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "TRADEVALUE_STORAGE_ROOT is required" in captured.err
        (finished,) = select_events(caplog, "command.finished")
        assert finished.outcome == "failed"

    @pytest.mark.parametrize(
        ("arguments", "mode"),
        [
            pytest.param([], "preview", id="default"),
            pytest.param(["--dry-run"], "preview", id="preview"),
            pytest.param(["--coverage"], "coverage", id="coverage"),
        ],
    )
    def test_a_mode_that_saves_nothing_still_runs(self, arguments, mode, events):
        assert capspace_command.main(arguments) == ExitCode.SUCCESS
        assert events == ["init", mode]


@pytest.mark.usefixtures("isolate_command_logging")
class TestAConfigurationErrorAfterTheStart:
    @pytest.mark.parametrize(
        ("arguments", "name"),
        [
            pytest.param(["--apply"], "TRADEVALUE_STORAGE_BACKEND", id="storage"),
            pytest.param(["--dry-run"], "DB_POOL_SIZE", id="database"),
        ],
    )
    def test_it_is_logged_once_without_the_value_and_exits_2(
        self, arguments, name, monkeypatch, capsys, caplog
    ):
        monkeypatch.setenv("TRADEVALUE_ENV_FILE", os.devnull)
        monkeypatch.setenv("ENV", "dev")
        monkeypatch.setenv("DEV_DATABASE_URL", "postgresql://localhost/unused")
        monkeypatch.setenv(name, "mistyped-value")

        assert capspace_command.main(arguments) == ExitCode.INCOMPLETE

        assert name in capsys.readouterr().err
        (started,) = select_events(caplog, "command.started")
        (failed,) = select_events(caplog, "command.failed")
        (finished,) = select_events(caplog, "command.finished")
        assert failed.levelname == "ERROR"
        assert failed.invocation_id == started.invocation_id
        assert failed.exc_info[0] is ConfigurationError
        assert finished.outcome == "failed"
        assert "mistyped-value" not in caplog.text


SELECT_LANDED = text(
    "SELECT r.ingestion_run_id, r.external_key, r.payload_hash, r.raw_uri "
    "FROM source_records r JOIN data_sources d ON d.id = r.source_id "
    "WHERE d.code = 'capspace' AND r.entity_type = 'raw_payload' "
    "ORDER BY r.ingestion_run_id, r.external_key"
)
CLEAN_TABLES = ("contracts", "contract_seasons")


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

    def add_second_player(self, nhl_id: str | None = "8100002") -> None:
        self.write(
            "INSERT INTO players (id, first_name, last_name, primary_position) "
            "VALUES (8002, 'Fixture', 'Second', 'C')"
        )
        self.write(
            "INSERT INTO skater_season_stats (player_id, season_start_year, "
            "stat_scope, game_type, source_id, games_played) "
            "SELECT 8002, 2008, 'TOTAL', 2, id, 1 "
            "FROM data_sources WHERE code = 'nhl'"
        )
        if nhl_id is not None:
            self.write(
                "INSERT INTO player_external_ids (player_id, source_id, external_id) "
                "SELECT 8002, id, :nhl_id FROM data_sources WHERE code = 'nhl'",
                nhl_id=nhl_id,
            )

    def read_season_values(self, column: str) -> dict[int, object]:
        """One column of the stored contract seasons, by season."""
        return {
            season: value
            for season, value in self.read(
                text(f"SELECT season_start_year, {column} FROM contract_seasons")
            )
        }

    def read_clean_rows(self) -> dict[str, list[tuple]]:
        return {
            table: self.read(text(f"SELECT * FROM {table} ORDER BY id"))
            for table in CLEAN_TABLES
        }

    def count_profile_records(self) -> int:
        ((count,),) = self.read(
            text(
                "SELECT count(*) FROM source_records "
                "WHERE entity_type = 'capspace_player_profile'"
            )
        )
        return count

    def stored_files(self) -> list[Path]:
        return [path for path in self.store_root.rglob("*") if path.is_file()]


@pytest.fixture
def landing(
    monkeypatch, raw_storage, database, disposable_database_url
) -> Generator[Landing]:
    for name in ("DATABASE_URL", "DEV_DATABASE_URL"):
        monkeypatch.setenv(name, disposable_database_url)
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("TRADEVALUE_ENV_FILE", os.devnull)
    with database.begin() as connection:
        connection.execute(text("TRUNCATE source_records"))
    seed_player(database, 8001)
    yield Landing(
        url=disposable_database_url, store_root=raw_storage / "ingestion-data"
    )


def datsyuk_site(*, token: str = "first.fetch", body: str | None = None) -> Site:
    page = profile_page("8467514", token=token) if body is None else body
    return Site(pages={profile_url("8467514"): page})


@tracked_ingestion("capspace", "populate_historical_contracts")
def ingest(site: ProfileSession, *, batch_size: int = 100) -> dict[str, int]:
    """A tracked run that selects covered players too, but forces no reload.

    ``force=True`` only selects those players here. A reload is forced by
    ``track_historical_contracts``, which this run does not go through.
    """
    return capspace_client.run_historical_contracts(
        site,
        options=HistoricalContractOptions(
            first_season=2008,
            last_season=2009,
            workers=1,
            batch_size=batch_size,
            force=True,
        ),
        dry_run=False,
    )


def ingest_historical(site: Site, *, force: bool = False) -> dict[str, int]:
    return capspace_client.ingest_historical_contracts(
        site, first_season=2008, last_season=2009, workers=1, force=force
    )


SELECT_LAST_RUN = text(
    "SELECT status, records_skipped, records_created, records_updated "
    "FROM ingestion_runs ORDER BY id DESC LIMIT 1"
)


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
        landing.write("TRUNCATE contracts, player_team_stints CASCADE")
        landing.write(
            "DELETE FROM seasons WHERE start_year <> ALL(:years)", years=list(before)
        )
        for year, cap in before.items():
            landing.set_salary_cap(year, cap)


def was_skipped(summary: Mapping[str, int]) -> bool:
    """Whether a run of one profile skipped it, rather than saved or refused it.

    A reconciliation conflict also counts as a skipped record.
    """
    return (
        summary["records_skipped"] == 1
        and "contracts_matched" not in summary
        and "reconciliation_conflicts" not in summary
    )


def team_column_site(team: str) -> Site:
    """The fixture page, naming the owning team of its last season."""
    head, middle, tail = profile_page("8467514").split("<td>NMC</td>")
    page = f"{head}<td>NMC</td><td></td>{middle}<td>NMC</td><td>{team}</td>{tail}"
    return datsyuk_site(
        body=page.replace("<th>Clause</th>", "<th>Clause</th><th>Team</th>")
    )


@pytest.mark.integration
class TestStoredInputsDecideTheSkip:
    def test_an_added_cap_fills_the_blank_percentage(self, landing, seasons):
        landing.set_salary_cap(2009, None)
        ingest(datsyuk_site())
        assert landing.read_season_values("cap_percentage")[2009] is None
        assert was_skipped(ingest(datsyuk_site()))
        landing.set_salary_cap(2009, 6_700_000_000)

        summary = ingest(datsyuk_site())

        assert summary["records_skipped"] == 0
        assert landing.read_season_values("cap_percentage")[2009] == Decimal("0.1")
        assert was_skipped(ingest(datsyuk_site()))

    def test_a_changed_cap_processes_the_same_page(self, landing, seasons):
        ingest(datsyuk_site())
        landing.write("UPDATE contract_seasons SET cap_percentage = NULL")
        landing.set_salary_cap(2009, 6_700_000_000)

        assert ingest(datsyuk_site())["records_skipped"] == 0
        assert landing.read_season_values("cap_percentage")[2009] == Decimal("0.1")

    def test_a_cap_outside_the_seasons_a_save_reads_changes_nothing(
        self, landing, seasons
    ):
        ingest(datsyuk_site())
        landing.set_salary_cap(2010, 1)

        assert was_skipped(ingest(datsyuk_site()))

    def test_a_season_the_first_roster_run_added_does_not_reload_the_second(
        self, landing, seasons
    ):
        ((newest,),) = landing.read(text("SELECT max(start_year) FROM seasons"))
        landing.write(
            "INSERT INTO player_team_stints (player_id, season_start_year, team_id) "
            "VALUES (8001, :newest, 900)",
            newest=newest,
        )
        page = (
            profile_page("8467514")
            .replace("2009-2010", f"{newest + 1}-{newest + 2}")
            .replace("2008-2009", f"{newest}-{newest + 1}")
        )

        def ingest_roster() -> dict[str, int]:
            return capspace_client.ingest_current_contracts(
                datsyuk_site(body=page), season=newest, horizon_years=1, workers=1
            )

        first = ingest_roster()
        assert first["contract_seasons_created"] == 2
        assert landing.read(
            text(
                "SELECT salary_cap_cents FROM seasons WHERE start_year > :y"
            ).bindparams(y=newest)
        ) == [(None,)]
        assert was_skipped(ingest_roster())

        landing.set_salary_cap(newest + 1, 6_700_000_000)

        assert ingest_roster()["records_skipped"] == 0
        assert landing.read_season_values("cap_percentage")[newest + 1] == Decimal(
            "0.1"
        )

    def test_an_added_stint_fills_the_blank_owning_team(self, landing):
        ingest(datsyuk_site())
        assert landing.read_season_values("owning_team_id") == {2008: None, 2009: None}
        landing.write(
            "INSERT INTO player_team_stints (player_id, season_start_year, team_id) "
            "VALUES (8001, 2008, 900)"
        )

        summary = ingest(datsyuk_site())

        assert summary["records_skipped"] == 0
        assert landing.read_season_values("owning_team_id") == {2008: 900, 2009: None}
        assert was_skipped(ingest(datsyuk_site()))

    @pytest.mark.parametrize(
        "name",
        [
            pytest.param("Anaheim Ducks", id="named-team"),
            # A CapSpace save adds no team, so even a bare one is a change.
            pytest.param("ANA", id="only-an-abbreviation"),
        ],
    )
    def test_an_added_team_fills_the_blank_owning_team(self, landing, name):
        site = team_column_site("ANA")
        ingest(site)
        assert landing.read_season_values("owning_team_id") == {2008: None, 2009: None}
        assert was_skipped(ingest(site))
        landing.write(
            "INSERT INTO teams (id, abbreviation, name) VALUES (901, 'ANA', :name)",
            name=name,
        )

        summary = ingest(site)

        assert summary["records_skipped"] == 0
        assert landing.read_season_values("owning_team_id") == {2008: None, 2009: 901}
        assert was_skipped(ingest(site))

    def test_a_rewritten_team_that_shares_its_name_changes_nothing(self, landing):
        landing.write(
            "INSERT INTO teams (id, abbreviation, name) "
            "VALUES (901, 'DTC', 'Detroit Red Wings')"
        )
        ingest(datsyuk_site())
        # Moves the row behind the other one, as every roster run does.
        landing.write("UPDATE teams SET updated_at = now() WHERE id = 900")

        assert was_skipped(ingest(datsyuk_site()))

    def test_a_name_two_teams_share_means_the_one_with_the_highest_id(
        self, landing, database
    ):
        # The order of the rows and that of the abbreviations would choose 901.
        for team_id, abbreviation in ((902, "DTB"), (901, "DTC")):
            landing.write(
                "INSERT INTO teams (id, abbreviation, name) "
                "VALUES (:id, :abbreviation, 'Detroit Red Wings')",
                id=team_id,
                abbreviation=abbreviation,
            )

        with database.connect() as connection:
            lookup = load_team_lookup(connection)

        assert lookup == {
            "detroit red wings": 902,
            "det": 900,
            "dtb": 902,
            "dtc": 901,
        }


@pytest.mark.integration
class TestABatchWithAnUnansweredRequest:
    def test_it_is_processed_and_the_failure_is_recorded(self, landing, monkeypatch):
        def skip_wait(seconds: float) -> None:
            return None

        monkeypatch.setattr(profile_http.time, "sleep", skip_wait)
        landing.add_second_player()
        second_url = profile_url("8100002")
        pages = {**datsyuk_site().pages, second_url: profile_page("8100002")}
        ingest(Site(pages=pages))

        summary = ingest(Site(pages=pages, statuses={second_url: [0, 0, 0, 0]}))

        assert summary["contracts_matched"] == 1
        assert summary["profiles_failed"] == 1
        assert landing.read(
            text(
                "SELECT external_key, status FROM source_records "
                "WHERE entity_type = 'capspace_player_profile' AND ingestion_run_id = "
                "(SELECT max(id) FROM ingestion_runs) ORDER BY external_key"
            )
        ) == [("8100002", "failed"), ("8467514", "succeeded")]

    def test_a_player_without_an_nhl_id_does_not_prevent_a_skip(self, landing):
        landing.add_second_player(nhl_id=None)
        ingest(datsyuk_site())

        summary = ingest(datsyuk_site())

        assert summary["players_without_nhl_ids"] == 1
        assert summary["records_skipped"] == 2
        assert "contracts_matched" not in summary


@pytest.mark.integration
class TestForcedRunsReloadUnchangedPages:
    def test_force_saves_a_covered_players_page_again(self, landing):
        ingest_historical(datsyuk_site())
        assert was_skipped(ingest(datsyuk_site()))

        summary = ingest_historical(datsyuk_site(), force=True)

        assert summary["contracts_matched"] == 1
        assert summary["records_skipped"] == 0

    @OUTER_AND_OWN_FORCE
    def test_an_outer_forced_run_is_never_switched_off(self, landing, outer, forced):
        # No contract is found, so the player still has a gap to select him for.
        site = datsyuk_site(body="not a profile")
        ingest_historical(site)
        assert landing.count_profile_records() == 1

        with force_reload(outer):
            ingest_historical(site, force=forced)

        assert landing.count_profile_records() == (2 if outer or forced else 1)


@dataclass(slots=True, kw_only=True, frozen=True)
class SiteThatLosesStorage:
    """Serves a site, and breaks the storage root when one address is fetched."""

    site: Site
    url: str
    store_root: Path

    def get(self, url: str, *, timeout: float) -> SavedResponse:
        if url == self.url:
            self.store_root.rename(self.store_root.with_name("lost"))
            self.store_root.write_text("not a directory", encoding="utf-8")
        return self.site.get(url, timeout=timeout)


@pytest.mark.integration
class TestStorageLostBetweenBatches:
    def test_only_the_batch_before_the_loss_is_stored(self, landing):
        landing.add_second_player()
        second_url = profile_url("8100002")
        site = SiteThatLosesStorage(
            site=Site(
                pages={**datsyuk_site().pages, second_url: profile_page("8100002")}
            ),
            url=second_url,
            store_root=landing.store_root,
        )

        with pytest.raises(IngestionBatchError) as raised:
            ingest(site, batch_size=1)

        assert raised.value.stage == "landing"
        assert isinstance(raised.value.failure, RawLandingError)
        assert landing.read(text("SELECT player_id FROM contracts")) == [(8001,)]
        assert set(
            landing.read(
                text("SELECT split_part(external_key, ' ', 1) FROM source_records")
            )
        ) == {("8467514",), (profile_url("8467514"),)}
        assert landing.read(
            text("SELECT status, metadata->>'failure_stage' FROM ingestion_runs")
        ) == [("failed", "landing")]


@pytest.mark.integration
class TestRepeatedRuns:
    def test_identical_pages_change_nothing_and_count_as_skipped(self, landing):
        ingest(datsyuk_site())
        stored = landing.read_clean_rows()
        profile_records = landing.count_profile_records()

        second = ingest(datsyuk_site(token="second.fetch"))

        assert landing.read_clean_rows() == stored
        assert landing.count_profile_records() == profile_records
        assert second["records_skipped"] == 1
        assert landing.read(SELECT_LAST_RUN) == [("succeeded", 1, 0, 0)]

    def test_each_batch_is_skipped_on_its_own(self, landing):
        landing.add_second_player()
        first_page = datsyuk_site().pages
        second_url = profile_url("8100002")
        ingest(
            Site(pages={**first_page, second_url: profile_page("8100002")}),
            batch_size=1,
        )

        summary = ingest(
            Site(pages={**first_page, second_url: profile_page("8100002") + " "}),
            batch_size=1,
        )

        assert summary["records_skipped"] == 1
        assert summary["contracts_matched"] == 1

    def test_every_fetched_page_has_a_record_that_resolves(self, landing):
        ingest(datsyuk_site())
        ingest(datsyuk_site())

        first, second = landing.read(SELECT_LANDED)
        assert first[1:] == second[1:]
        stored = (landing.store_root / first[3]).read_bytes()
        assert stored == profile_page("8467514", token="").encode()

    def test_a_change_of_missing_seasons_processes_the_same_page(self, landing):
        ingest_historical(datsyuk_site())
        landing.write("DELETE FROM contract_seasons WHERE season_start_year = 2009")

        summary = ingest_historical(datsyuk_site())

        assert summary["records_skipped"] == 0
        assert summary["contract_seasons_created"] == 1

    def test_a_preview_writes_no_object_and_no_row(self, landing):
        summary = capspace_client.preview_historical_contracts(
            datsyuk_site(), first_season=2008, last_season=2009, workers=1
        )

        assert summary["proposed_contracts"] == 1
        assert landing.stored_files() == []
        assert landing.read(text("SELECT count(*) FROM source_records")) == [(0,)]
        assert landing.read(text("SELECT count(*) FROM ingestion_runs")) == [(0,)]
        assert landing.read_clean_rows() == {"contracts": [], "contract_seasons": []}
