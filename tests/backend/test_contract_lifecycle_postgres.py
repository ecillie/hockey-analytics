"""Committed batches, failed run accounting, and lock ownership in PostgreSQL."""

from collections import defaultdict
from collections.abc import Generator
from pathlib import Path
import logging

import pytest
from sqlalchemy.engine import Connection
from app.util.config import AppEnvironment, DatabaseSettings
from app.db.database import (
    open_database_connection_transaction,
    open_database_cursor,
    open_driver_cursor,
)
from app.ingestor.sources.capspace import client as capspace_client
from app.ingestor.sources.capwages.persist import (
    resolve_active_player,
    save_active_snapshot,
)
from app.ingestor.pipeline.contracts.domain import (
    ActiveContractProfile,
    ActiveContractSnapshot,
    ActivePlayer,
)
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.util.observability.domain import InvocationContext
from app.ingestor.pipeline.contracts.tests.postgres import (
    ContractDatabaseScenario,
    HistoricalFixtureSession,
    open_contract_scenario,
)
from app.ingestor.pipeline.tracking.errors import (
    ConcurrentIngestionError,
    IngestionBatchError,
    UnknownIngestionSourceError,
)
from app.ingestor.pipeline.tracking.repository import (
    build_advisory_lock_key,
    open_ingestion_run,
    PostgresIngestionRun,
)


@pytest.mark.integration
class TestCommittedContractBatches:
    @pytest.fixture
    def logging_context(self, caplog):
        caplog.set_level(logging.INFO)
        return IngestionContext(
            invocation=InvocationContext(
                invocation_id="contract-invocation",
                source="contract_probe",
                started_ns=0,
            ),
            source="capspace",
            stage="historical",
        )

    @pytest.fixture
    def scenario(self, disposable_database_url) -> Generator[ContractDatabaseScenario]:
        body = (
            Path(__file__)
            .parent.joinpath("fixtures", "ingestion", "capspace_datsyuk.html")
            .read_text()
        )
        settings = DatabaseSettings(
            environment=AppEnvironment.DEV, database_url=disposable_database_url
        )
        with open_contract_scenario(
            settings, HistoricalFixtureSession(body=body), cleanup_batch_failure=True
        ) as scenario:
            yield scenario

    @pytest.fixture
    def failing_batch(self, scenario):
        scenario.install_batch_failure()
        return scenario

    def test_committed_hundred_survive_later_failure_and_resume(
        self, failing_batch, logging_context, caplog
    ):
        with pytest.raises(
            IngestionBatchError, match="late contract batch failed"
        ) as raised:
            capspace_client.ingest_historical_contracts(
                failing_batch.session,
                first_season=2008,
                last_season=2009,
                context=logging_context,
            )

        assert raised.value.committed_summary["batches_processed"] == 1
        assert failing_batch.count_rows() == (100, 200, 100)
        status, created, read, metadata = failing_batch.latest_run()
        assert (status, created, read) == ("failed", 300, 300)
        assert metadata["failure_stage"] == "persist"
        assert metadata["committed_summary"]["processed_player_seasons"] == 200
        batches = [
            record
            for record in caplog.records
            if getattr(record, "event", None) == "ingestion.batch_committed"
        ]
        assert len(batches) == 1
        assert batches[0].committed == created == 300
        finished = [
            record
            for record in caplog.records
            if getattr(record, "event", None) == "ingestion.finished"
        ]
        assert len(finished) == 1
        assert finished[0].outcome == "failed"
        assert finished[0].committed == created
        assert batches[0].run_id == finished[0].run_id
        assert batches[0].invocation_id == "contract-invocation"
        caplog.clear()
        failing_batch.remove_batch_failure()

        result = capspace_client.ingest_historical_contracts(
            failing_batch.session,
            first_season=2008,
            last_season=2009,
            context=logging_context,
        )

        assert result["candidate_players"] == 1
        assert result["remaining_uncovered_player_seasons"] == 0
        assert failing_batch.count_rows() == (101, 202, 101)
        assert len(failing_batch.session.calls) == 102
        assert failing_batch.latest_run()[0] == "succeeded"
        resumed = [
            record
            for record in caplog.records
            if getattr(record, "event", None) == "ingestion.finished"
        ]
        assert resumed[0].outcome == "completed"
        assert resumed[0].run_id != finished[0].run_id

    def test_preview_mutates_neither_contracts_snapshots_nor_tracking(
        self, scenario, logging_context, caplog
    ):
        summary = capspace_client.preview_historical_contracts(
            scenario.session,
            first_season=2008,
            last_season=2009,
            context=logging_context,
        )

        assert summary["candidate_player_seasons"] == 202
        assert summary["records_created"] == 0
        assert scenario.count_rows() == (0, 0, 0)
        assert len(scenario.session.calls) == 101
        with open_database_cursor(scenario.connection) as cursor:
            cursor.execute("SELECT count(*) FROM ingestion_runs")
            assert cursor.fetchone() == (0,)
        batches = [
            record
            for record in caplog.records
            if getattr(record, "event", None) == "ingestion.batch_previewed"
        ]
        assert len(batches) == 2
        assert all(record.committed == 0 for record in batches)
        assert not any(
            getattr(record, "event", None) == "ingestion.batch_committed"
            for record in caplog.records
        )

    def test_unknown_source_releases_lock_and_control_resources(self, scenario):
        with pytest.raises(UnknownIngestionSourceError):
            with open_ingestion_run(
                source_code="missing-phase9-source", job_name="phase9-unknown"
            ):
                raise AssertionError("unknown source entered ingestion")
        with open_database_cursor(scenario.connection) as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_lock(%s)",
                (build_advisory_lock_key("phase9-unknown"),),
            )
            assert cursor.fetchone() == (True,)
            cursor.execute(
                "SELECT pg_advisory_unlock(%s)",
                (build_advisory_lock_key("phase9-unknown"),),
            )

    def test_overlap_is_cancelled_then_lock_can_be_reacquired(self, scenario):
        with open_ingestion_run(
            source_code="capspace", job_name="phase9-overlap"
        ) as run:
            with pytest.raises(ConcurrentIngestionError):
                with open_ingestion_run(
                    source_code="capspace", job_name="phase9-overlap"
                ):
                    raise AssertionError("overlap entered ingestion")
            run.succeed({"records_created": 3})
        assert isinstance(run, PostgresIngestionRun)
        assert run.connection.closed != 0
        assert run.cursor.closed
        with open_ingestion_run(
            source_code="capspace", job_name="phase9-overlap"
        ) as resumed:
            resumed.succeed({"records_created": 0})
        with open_database_cursor(scenario.connection) as cursor:
            cursor.execute(
                "SELECT status FROM ingestion_runs WHERE job_name='phase9-overlap' ORDER BY id"
            )
            assert cursor.fetchall() == [("succeeded",), ("cancelled",), ("succeeded",)]


@pytest.mark.integration
class TestContractSourceOwnership:
    @pytest.fixture
    def scenario(self, disposable_database_url) -> Generator[ContractDatabaseScenario]:
        body = (
            Path(__file__)
            .parent.joinpath("fixtures", "ingestion", "capspace_datsyuk.html")
            .read_text()
        )
        settings = DatabaseSettings(
            environment=AppEnvironment.DEV, database_url=disposable_database_url
        )
        with open_contract_scenario(
            settings, HistoricalFixtureSession(body=body)
        ) as scenario:
            with open_database_cursor(scenario.connection) as cursor:
                cursor.execute("""INSERT INTO contracts(player_id,source_id,external_id,start_season,end_season,term_years,total_value_cents)
                    SELECT 10101,id,'contract-8100001',2008,2009,7,4690000000 FROM data_sources WHERE code='capspace'""")
            scenario.connection.commit()
            yield scenario

    def test_same_source_id_for_another_player_is_a_conflict(self, scenario):
        result = capspace_client.ingest_historical_contracts(
            scenario.session, first_season=2008, last_season=2009, player_id=10001
        )

        assert result["reconciliation_conflicts"] == 1
        assert result["records_created"] == 0
        assert scenario.count_rows() == (1, 0, 1)
        with open_database_cursor(scenario.connection) as cursor:
            cursor.execute("SELECT player_id FROM contracts")
            assert cursor.fetchone() == (10101,)

    @pytest.fixture
    def missing_nhl_id(self, scenario):
        with open_database_cursor(scenario.connection) as cursor:
            cursor.execute(
                "UPDATE player_external_ids SET external_id='' WHERE player_id=10001"
            )
        scenario.connection.commit()
        return scenario

    def test_empty_legacy_nhl_id_stays_an_unfetched_missing_identity(
        self, missing_nhl_id
    ):
        result = capspace_client.ingest_historical_contracts(
            missing_nhl_id.session, first_season=2008, last_season=2009, player_id=10001
        )

        assert result["players_without_nhl_ids"] == 1
        assert result["profiles_requested"] == 0
        assert result["records_created"] == 0
        assert missing_nhl_id.session.calls == []
        with open_database_cursor(missing_nhl_id.connection) as cursor:
            cursor.execute("SELECT external_key,payload->>'status' FROM source_records")
            assert cursor.fetchone() == ("10001", "no_nhl_id")


@pytest.mark.integration
class TestActivePlayerIdentity:
    @pytest.fixture
    def scenario(self, disposable_database_url) -> Generator[ContractDatabaseScenario]:
        settings = DatabaseSettings(
            environment=AppEnvironment.DEV, database_url=disposable_database_url
        )
        with open_contract_scenario(
            settings, HistoricalFixtureSession(body="")
        ) as scenario:
            yield scenario

    @pytest.fixture
    def connection(self, scenario, disposable_database_url) -> Generator[Connection]:
        settings = DatabaseSettings(
            environment=AppEnvironment.DEV, database_url=disposable_database_url
        )
        with open_database_connection_transaction(settings) as connection:
            yield connection
            connection.rollback()

    @pytest.fixture
    def cursor(self, connection):
        with open_driver_cursor(connection) as cursor:
            yield cursor

    @pytest.fixture
    def capwages_id(self, cursor):
        cursor.execute("SELECT id FROM data_sources WHERE code='capwages'")
        return cursor.fetchone()[0]

    def test_mapped_slug_keeps_its_player_over_a_name_match(
        self, connection, cursor, capwages_id
    ):
        cursor.execute("""INSERT INTO players(id,first_name,last_name,birth_date)
            VALUES (20001,'Renamed','Person',NULL),(20002,'Pat','Doe','1990-01-01')""")
        cursor.execute(
            """INSERT INTO player_external_ids(player_id,source_id,external_id)
               VALUES (20001,%s,'pat-doe')""",
            (capwages_id,),
        )
        item = ActivePlayer(
            name="Pat Doe",
            slug="pat-doe",
            team="DET",
            position="C",
            nationality=None,
            birth_date="1990-01-01",
        )

        player_id = resolve_active_player(
            connection,
            cursor,
            item,
            capwages_id,
            defaultdict(list, {("pat", "doe"): [20002]}),
        )

        assert player_id == 20001

    @pytest.mark.parametrize(
        ("stored", "profile", "links"),
        [
            pytest.param("1990-01-01", "2000-02-02", False, id="different"),
            pytest.param("1990-01-01", "1990-01-01", True, id="matching"),
            pytest.param(None, "1990-01-01", True, id="stored-missing"),
            pytest.param("1990-01-01", None, True, id="profile-missing"),
        ],
    )
    def test_unmapped_name_match_requires_compatible_birth_date(
        self, connection, cursor, capwages_id, stored, profile, links
    ):
        cursor.execute(
            """INSERT INTO players(id,first_name,last_name,birth_date)
               VALUES (20002,'Pat','Doe',%s)""",
            (stored,),
        )
        item = ActivePlayer(
            name="Pat Doe",
            slug="pat-doe",
            team="DET",
            position="C",
            nationality=None,
            birth_date=profile,
        )

        player_id = resolve_active_player(
            connection,
            cursor,
            item,
            capwages_id,
            defaultdict(list, {("pat", "doe"): [20002]}),
        )

        assert (player_id == 20002) is links
        cursor.execute(
            """SELECT player_id FROM player_external_ids
               WHERE source_id=%s AND external_id='pat-doe'""",
            (capwages_id,),
        )
        assert cursor.fetchall() == [(player_id,)]

    @pytest.fixture
    def original_and_namesake(self, cursor):
        cursor.execute("""INSERT INTO players(id,first_name,last_name,birth_date)
            VALUES (20002,'Pat','Doe','1990-01-01')""")
        return tuple(
            ActiveContractProfile(
                player=ActivePlayer(
                    name="Pat Doe",
                    slug=slug,
                    team="DET",
                    position="C",
                    nationality=None,
                    birth_date=birth_date,
                ),
                contracts=(),
            )
            for slug, birth_date in (
                ("pat-doe", "1990-01-01"),
                ("pat-doe-2", "2000-02-02"),
            )
        )

    @pytest.mark.parametrize(
        "runs",
        [
            pytest.param([[0, 1]], id="original-first"),
            pytest.param([[1, 0]], id="namesake-first"),
            pytest.param([[1], [1, 0]], id="namesake-from-earlier-run"),
        ],
    )
    def test_namesake_born_on_another_date_does_not_duplicate_the_original(
        self, connection, cursor, capwages_id, original_and_namesake, runs
    ):
        for order in runs:
            save_active_snapshot(
                connection,
                cursor,
                ActiveContractSnapshot(
                    profiles=tuple(original_and_namesake[index] for index in order),
                    failed_slugs=(),
                ),
            )

        cursor.execute(
            """SELECT external_id, player_id = 20002 FROM player_external_ids
               WHERE source_id=%s ORDER BY external_id""",
            (capwages_id,),
        )
        assert cursor.fetchall() == [("pat-doe", True), ("pat-doe-2", False)]
        cursor.execute(
            "SELECT count(*) FROM players WHERE first_name='Pat' AND last_name='Doe'"
        )
        assert cursor.fetchone() == (2,)
