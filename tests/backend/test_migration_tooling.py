from app.shared.tests.fakes import build_migration_history, build_migration_revision
from pathlib import Path
import json
import asyncio
import os
import subprocess
import sys
from collections.abc import Generator
from app.shared.tests.fakes import (
    CatalogDatabase,
    SavedApiClient,
    StageOutcome,
    MigrationCleanupScenario,
)
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, text
from app import database
from app.config import AppEnvironment, DatabaseSettings
from app.database import open_database_resources
from backend.database import (
    migration_preflight,
    migration_smoke,
    schema_snapshot,
    verify_migrations,
)
from app.shared.tests.fakes import (
    SnapshotScenario,
    build_http_response,
)
from app.shared.tests.migrations import (
    run_command,
    open_migration_database,
    MigrationDatabase,
)

ROOT = Path(__file__).parents[2]
ALEMBIC_CONFIG = ROOT.joinpath("backend", "alembic.ini")
BASELINE_REVISION = "20261220_0001"
SOURCE_CODES = ("ahl", "capspace", "capwages", "moneypuck", "nhl")


class TestBaselineRevision:
    def test_baseline_is_the_only_revision(self):
        script = ScriptDirectory.from_config(Config(str(ALEMBIC_CONFIG)))
        revisions = list(script.walk_revisions())
        assert [revision.revision for revision in revisions] == [BASELINE_REVISION]
        assert revisions[0].down_revision is None


class TestMigrationHistory:
    @pytest.fixture
    def direct_script(self):
        environment = dict(os.environ)
        environment.pop("PYTHONPATH", None)
        return subprocess.run(
            [
                sys.executable,
                str(ROOT.joinpath("backend", "database", "verify_migrations.py")),
            ],
            cwd=ROOT,
            env=environment
            | {
                "ENV": "dev",
                "LOG_LEVEL": "INFO",
                "LOG_FORMAT": "json",
                "TRADEVALUE_ENV_FILE": os.devnull,
            },
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def test_direct_history_command_loads_revisions_without_pythonpath(
        self, direct_script
    ):
        assert direct_script.returncode == 0, direct_script.stderr
        assert (
            direct_script.stdout
            == "Migration history has one linear head and valid revision metadata.\n"
        )

    @pytest.fixture(
        params=[
            pytest.param(
                (build_migration_history(build_migration_revision("one")), None),
                id="linear",
            ),
            pytest.param(
                (
                    build_migration_history(build_migration_revision(), heads=()),
                    "exactly one migration head",
                ),
                id="no-head",
            ),
            pytest.param(
                (
                    build_migration_history(
                        build_migration_revision(), heads=("one", "two")
                    ),
                    "exactly one migration head",
                ),
                id="multiple-heads",
            ),
            pytest.param(
                (build_migration_history(heads=("one",)), "migration history is empty"),
                id="empty-history",
            ),
            pytest.param(
                (
                    build_migration_history(build_migration_revision(doc="")),
                    "has no description",
                ),
                id="missing-description",
            ),
            pytest.param(
                (
                    build_migration_history(build_migration_revision(merge=True)),
                    "unapproved merge point",
                ),
                id="merge-point",
            ),
        ]
    )
    def history(self, request, monkeypatch):
        scripts, message = request.param
        monkeypatch.setattr(
            verify_migrations.ScriptDirectory,
            "from_config",
            StageOutcome(result=scripts),
        )
        return message

    def test_only_documented_linear_history_is_accepted(self, history):
        errors = verify_migrations.validate(ALEMBIC_CONFIG)
        if history is None:
            assert errors == []
            return
        assert any(history in error for error in errors)


class TestMigrationDatabaseSettings:
    @pytest.fixture(
        params=[
            pytest.param(
                (
                    (
                        ("DATABASE_URL", "postgresql://primary/db"),
                        ("TEST_DATABASE_URL", "postgresql://test/db"),
                    ),
                    "postgresql://primary/db",
                ),
                id="primary",
            ),
            pytest.param(
                (
                    (("TEST_DATABASE_URL", "postgresql://test/db"),),
                    "postgresql://test/db",
                ),
                id="test-fallback",
            ),
            pytest.param(((), None), id="missing"),
        ]
    )
    def url(self, request, monkeypatch):
        values, expected = request.param
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
        for name, value in values:
            monkeypatch.setenv(name, value)
        return expected

    def test_url_precedence_and_required_value(self, url):
        if url is None:
            with pytest.raises(RuntimeError, match="DATABASE_URL or TEST_DATABASE_URL"):
                schema_snapshot.resolve_database_url()
            with pytest.raises(RuntimeError, match="DATABASE_URL or TEST_DATABASE_URL"):
                migration_preflight.resolve_database_url()
            return
        assert schema_snapshot.resolve_database_url() == url
        assert migration_preflight.resolve_database_url() == url


class TestSchemaSnapshotRendering:
    @pytest.fixture
    def catalog(self):
        return {"tables": [{"table_name": "players"}]}

    def test_schema_snapshot_render_is_deterministic(self, catalog):
        assert schema_snapshot.render(catalog) == (
            '{\n  "tables": [\n    {\n      "table_name": "players"\n    }\n  ]\n}\n'
        )


@pytest.mark.usefixtures("isolate_command_logging")
class TestSchemaSnapshot:
    @pytest.fixture
    def paths(self, tmp_path):
        return SnapshotScenario(
            expected=tmp_path.joinpath("expected.json"),
            actual=tmp_path.joinpath("actual.json"),
        )

    @pytest.fixture
    def catalog(self, monkeypatch):
        catalog = {"tables": [{"table_name": "players"}]}
        monkeypatch.setattr(
            schema_snapshot, "capture_schema_catalog", StageOutcome(result=catalog)
        )
        return catalog

    @pytest.mark.usefixtures("catalog")
    def test_schema_snapshot_update_then_compare(self, paths):
        assert (
            schema_snapshot.main(["--expected", str(paths.expected), "--update"]) == 0
        )
        assert (
            schema_snapshot.main(
                ["--expected", str(paths.expected), "--actual", str(paths.actual)]
            )
            == 0
        )
        assert paths.expected.read_text(encoding="utf-8") == paths.actual.read_text(
            encoding="utf-8"
        )

    @pytest.fixture
    def drifted(self, paths, catalog):
        paths.expected.write_text(
            schema_snapshot.render({"tables": []}), encoding="utf-8"
        )
        return paths

    def test_schema_snapshot_reports_drifted_contract(self, drifted, caplog):
        assert (
            schema_snapshot.main(
                ["--expected", str(drifted.expected), "--actual", str(drifted.actual)]
            )
            == 1
        )
        assert "does not match" in caplog.text
        assert "players" in drifted.actual.read_text(encoding="utf-8")

    @pytest.mark.usefixtures("catalog")
    def test_schema_snapshot_reports_missing_contract(self, paths, caplog):
        assert schema_snapshot.main(["--expected", str(paths.expected)]) == 1
        assert "snapshot is missing" in caplog.text


@pytest.mark.parametrize(
    ("tables", "versions", "expected"),
    [
        pytest.param((), (), None, id="empty-database"),
        pytest.param(("players",), (BASELINE_REVISION,), None, id="versioned-database"),
        pytest.param(("players",), (), "no Alembic revision", id="unversioned-tables"),
        pytest.param(
            ("players",),
            ("one", "two"),
            "multiple Alembic revisions",
            id="multiple-revisions",
        ),
    ],
)
def test_migration_preflight_decisions(tables, versions, expected):
    error = migration_preflight.validate_preconditions(tables, versions)

    if expected is None:
        assert error is None
        return
    assert error is not None
    assert expected in error


class TestMigrationPreflightInspectsTablesAndRevision:
    @pytest.fixture
    def scenario(self):
        connection = CatalogDatabase(
            tables=("players", "teams"),
            versions=(BASELINE_REVISION,),
            version_table_exists=True,
        )
        return connection

    def test_migration_preflight_inspects_tables_and_revision(self, scenario):
        connection = scenario
        assert migration_preflight.inspect_database(connection) == (
            ["players", "teams"],
            [BASELINE_REVISION],
        )


class TestMigrationPreflightDoesNotQueryMissingVersionTable:
    @pytest.fixture
    def scenario(self):
        connection = CatalogDatabase()
        return connection

    def test_migration_preflight_does_not_query_missing_version_table(self, scenario):
        connection = scenario
        assert migration_preflight.inspect_database(connection) == ([], [])
        assert len(connection.statements) == 2


class TestReferenceDataSmokeAcceptsCompleteBaseline:
    @pytest.fixture
    def scenario(self):
        session = CatalogDatabase(sources=SOURCE_CODES, seasons=22)
        return session

    def test_reference_data_smoke_accepts_complete_baseline(self, scenario):
        session = scenario
        migration_smoke.validate_reference_data(session)


class TestReferenceDataSmokeRejectsIncompleteBaseline:
    cases = [
        pytest.param((("nhl",), 22), id="missing-sources"),
        pytest.param((SOURCE_CODES, 21), id="missing-seasons"),
    ]

    @pytest.fixture(params=cases)
    def scenario(self, request):
        sources, seasons = request.param
        session = CatalogDatabase(sources=tuple(sources), seasons=seasons)
        return session

    def test_reference_data_smoke_rejects_incomplete_baseline(self, scenario):
        session = scenario
        with pytest.raises(RuntimeError, match="initial reference data is incomplete"):
            migration_smoke.validate_reference_data(session)


class TestApiSmokeAcceptsExpectedEmptyDatabaseResponses:
    @pytest.fixture
    def scenario(self):
        client = SavedApiClient(
            responses=dict(
                zip(
                    ("/api/health", "/api/seasons", "/api/teams"),
                    [
                        build_http_response(200, {"status": "ok"}),
                        build_http_response(
                            200, {"availableSeasons": [{}], "currentSeason": 2026}
                        ),
                        build_http_response(200, []),
                    ],
                )
            )
        )
        return client

    def test_api_smoke_accepts_expected_empty_database_responses(self, scenario):
        client = scenario
        migration_smoke.build_smoke_checks(client)

        assert client.paths == [
            "/api/health",
            "/api/seasons",
            "/api/teams",
        ]


class TestApiSmokeRejectsBadStatusOrPayload:
    cases = (
        pytest.param(((503, '{"error":"down"}'),), id="unhealthy-status"),
        pytest.param(((200, '{"status":"wrong"}'),), id="invalid-health"),
        pytest.param(
            (
                (200, '{"status":"ok"}'),
                (200, '{"availableSeasons":[],"currentSeason":2026}'),
            ),
            id="missing-seasons",
        ),
        pytest.param(
            (
                (200, '{"status":"ok"}'),
                (200, '{"availableSeasons":[{}],"currentSeason":2026}'),
                (200, '[{"id":1}]'),
            ),
            id="nonempty-teams",
        ),
    )

    @pytest.fixture(params=cases)
    def scenario(self, request):
        responses = tuple(
            build_http_response(status, json.loads(payload))
            for status, payload in request.param
        )
        return SavedApiClient(
            responses=dict(
                zip(("/api/health", "/api/seasons", "/api/teams"), responses)
            )
        )

    def test_api_smoke_rejects_bad_status_or_payload(self, scenario):
        client = scenario
        with pytest.raises(RuntimeError, match="post-migration smoke check failed"):
            migration_smoke.build_smoke_checks(client)


class TestApiSmokeRejectsInvalidJson:
    @pytest.fixture
    def scenario(self):
        client = SavedApiClient(
            responses={"/api/health": build_http_response(200, {}, "not-json")}
        )
        return client

    def test_api_smoke_rejects_invalid_json(self, scenario):
        client = scenario
        with pytest.raises(RuntimeError, match="body=not-json"):
            migration_smoke.build_smoke_checks(client)


class TestAlembicDatabaseDialect:
    @pytest.fixture
    def rejected_database(self, tmp_path):
        return run_command(
            f"sqlite:///{tmp_path.joinpath('wrong.db')}",
            "-m",
            "alembic",
            "-c",
            str(ALEMBIC_CONFIG),
            "upgrade",
            "head",
            "--sql",
            success=False,
        )

    def test_alembic_environment_rejects_non_postgresql_database(
        self, rejected_database
    ):
        events = [json.loads(line) for line in rejected_database.stderr.splitlines()]
        failures = [item for item in events if item["event"] == "command.failed"]
        assert len(failures) == 1
        assert failures[0]["stage"] == "postgresql_required"
        assert failures[0]["exceptions"][0]["type"] == "ConfigurationError"
        assert "wrong.db" not in rejected_database.stderr


@pytest.mark.integration
class TestCompleteMigrationLifecycle:
    alembic = ("-m", "alembic", "-c", str(ALEMBIC_CONFIG))

    @pytest.fixture
    def isolated_database(self, disposable_database_url) -> Generator[str]:
        with open_migration_database(disposable_database_url) as database_url:
            yield database_url

    @pytest.fixture
    def isolated_resources(self, isolated_database):
        settings = DatabaseSettings(
            environment=AppEnvironment.DEV, database_url=isolated_database
        )
        with open_database_resources(settings) as resources:
            yield resources

    @pytest.fixture
    def unversioned_preflight(self, isolated_database, isolated_resources):
        run_command(isolated_database, "backend/database/verify_migrations.py")
        run_command(isolated_database, "backend/database/migration_preflight.py")
        with isolated_resources.engine.begin() as connection:
            connection.execute(text("CREATE TABLE players (id bigint PRIMARY KEY)"))
        unsafe = run_command(
            isolated_database,
            "backend/database/migration_preflight.py",
            success=False,
        )
        with isolated_resources.engine.begin() as connection:
            connection.execute(text("DROP TABLE players"))
        return unsafe

    def test_complete_migration_lifecycle_on_isolated_database(
        self, tmp_path, isolated_database, isolated_resources, unversioned_preflight
    ):
        database_url = isolated_database
        unsafe_events = [
            json.loads(line) for line in unversioned_preflight.stderr.splitlines()
        ]
        assert unsafe_events[1]["event"] == "command.verification_failed"
        assert unsafe_events[1]["stage"] == "unversioned_schema"
        assert unsafe_events[-1]["outcome"] == "failed"

        offline_sql = run_command(
            database_url,
            "-m",
            "alembic",
            "-c",
            str(ALEMBIC_CONFIG),
            "upgrade",
            "head",
            "--sql",
        ).stdout
        assert "CREATE TABLE players" in offline_sql
        assert BASELINE_REVISION in offline_sql

        run_command(database_url, *self.alembic, "upgrade", "head")
        run_command(database_url, *self.alembic, "upgrade", "head")
        current = run_command(database_url, *self.alembic, "current", "--check-heads")
        assert f"{BASELINE_REVISION} (head)" in current.stdout
        run_command(
            database_url,
            "backend/database/schema_snapshot.py",
            "--actual",
            str(tmp_path.joinpath("actual.json")),
        )
        run_command(database_url, "backend/database/migration_smoke.py")

        run_command(database_url, *self.alembic, "downgrade", "base")
        run_command(database_url, "backend/database/migration_preflight.py")
        run_command(database_url, *self.alembic, "upgrade", "head")
        run_command(database_url, "backend/database/schema_snapshot.py")

        with isolated_resources.engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == BASELINE_REVISION
            )
            assert (
                connection.execute(text("SELECT COUNT(*) FROM seasons")).scalar_one()
                == 22
            )
            assert (
                connection.execute(
                    text("SELECT COUNT(*) FROM data_sources")
                ).scalar_one()
                == 5
            )


class TestMigrationDatabaseOwnership:
    cases = (
        pytest.param("completed", id="created-dropped-disposed"),
        pytest.param("create", id="setup-failed-disposed"),
        pytest.param("create-drop", id="setup-primary-retained"),
        pytest.param("body-drop", id="body-primary-retained"),
        pytest.param("cancelled-drop", id="cancellation-retained"),
        pytest.param("drop", id="cleanup-failed-disposed"),
    )

    @pytest.fixture(params=cases)
    def scenario(self, request, monkeypatch):
        mode = request.param
        events = []
        create = StageOutcome(
            result=None,
            failure=RuntimeError("creation failed")
            if mode.startswith("create")
            else None,
            name="create",
            events=events,
        )
        drop = StageOutcome(
            result=None,
            failure=RuntimeError("drop failed") if "drop" in mode else None,
            name="drop",
            events=events,
        )
        primary = None
        if mode == "body-drop":
            primary = RuntimeError("body failed")
        if mode == "cancelled-drop":
            primary = asyncio.CancelledError("body cancelled")
        engine = create_engine("sqlite://")

        def record_disposal(engine):
            events.append("dispose")

        event.listen(engine, "engine_disposed", record_disposal)
        monkeypatch.setattr(database, "create_engine", StageOutcome(result=engine))
        monkeypatch.setattr(MigrationDatabase, "create_database", create)
        monkeypatch.setattr(MigrationDatabase, "drop_database", drop)
        return MigrationCleanupScenario(
            create=create, drop=drop, primary=primary, events=events
        )

    @pytest.fixture
    def observed(self, scenario):
        observed = None
        try:
            with open_migration_database(
                "postgresql://unused.invalid/tradevalue_test_fixture"
            ):
                if scenario.primary is not None:
                    raise scenario.primary
        except BaseException as failure:
            observed = failure
        return observed

    def test_cleanup_retains_primary_and_always_disposes(self, observed, scenario):
        assert observed is scenario.expected_failure
        assert scenario.events == ["create", "drop", "dispose"]
        if (
            observed is not None
            and scenario.drop.failure is not None
            and observed is not scenario.drop.failure
        ):
            assert observed.tradevalue_cleanup is scenario.drop.failure
