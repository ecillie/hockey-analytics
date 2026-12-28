"""Command boundaries validate before resources and preserve output contracts."""

from app.util.tests.fakes import CommandCase
from app.util.cli import ExitCode
from collections.abc import Generator
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from typing import Self
from dataclasses import dataclass
import pytest
from unittest.mock import Mock
from app.ingestor.sources.capspace import capspace
from app.ingestor import run_all
from app.ingestor.derived.roster_status import populate_roster_status
from app.ingestor.derived.roster_status.errors import (
    IncompleteRosterFeedError,
)
from ml.features import build_features, replacement_level
from ml.pipelines import (
    build_model_dataset,
    load_player_stats,
    load_salary_cap,
    run_pipeline,
)
from ml.training import train_skater_value
from backend import export_openapi
from app.db import database
from app.db.tooling import (
    backfill_team_stints,
    catalog_diff,
    container_smoke,
    migration_preflight,
    migration_smoke,
    stamp_baseline,
    verify_migrations,
    verify_python_rules,
)
from ml.evaluation import evaluate_skater_model, gate
from app.util.tests.fakes import (
    CommandFailure,
    FailingAction,
    RecordingAction,
    RepairConnection,
    CommandInvocation,
    CommandModeScenario,
    StageOutcome,
)


pytestmark = pytest.mark.usefixtures("isolate_command_logging")


class TestCommandBoundaries:
    cases = (
        pytest.param(
            CommandCase(module=verify_python_rules, action="inspect_repository"),
            id="python-rules",
        ),
        pytest.param(CommandCase(module=capspace, action="init_db"), id="contracts"),
        pytest.param(
            CommandCase(module=populate_roster_status, action="init_db"), id="roster"
        ),
        pytest.param(CommandCase(module=run_all, action="run_all"), id="ingestion"),
        pytest.param(
            CommandCase(module=export_openapi, action="render_schema_text"),
            id="openapi",
        ),
        pytest.param(
            CommandCase(module=backfill_team_stints, action="init_db"), id="repair"
        ),
        pytest.param(
            CommandCase(module=container_smoke, action="validate_container_api"),
            id="container",
        ),
        pytest.param(
            CommandCase(module=migration_preflight, action="execute_command"),
            id="preflight",
        ),
        pytest.param(
            CommandCase(module=migration_smoke, action="execute_command"),
            id="migration-smoke",
        ),
        pytest.param(
            CommandCase(module=verify_migrations, action="validate_migration_history"),
            id="history",
        ),
        pytest.param(
            CommandCase(module=run_pipeline, action="run_pipeline"), id="pipeline"
        ),
        pytest.param(
            CommandCase(module=load_player_stats, action="load_player_stats"),
            id="players",
        ),
        pytest.param(
            CommandCase(module=load_salary_cap, action="load_salary_cap"), id="caps"
        ),
        pytest.param(
            CommandCase(module=build_model_dataset, action="build_model_dataset"),
            id="dataset",
        ),
        pytest.param(
            CommandCase(module=build_features, action="build_features"), id="features"
        ),
        pytest.param(
            CommandCase(module=replacement_level, action="calculate_replacement_level"),
            id="replacement",
        ),
        pytest.param(
            CommandCase(module=train_skater_value, action="train_skater_model"),
            id="training",
        ),
        pytest.param(
            CommandCase(module=evaluate_skater_model, action="evaluate_model"),
            id="evaluation",
        ),
        pytest.param(
            CommandCase(module=gate, action="validate_committed_model_metadata"),
            id="gate",
        ),
    )

    @pytest.fixture(params=cases)
    def command(self, request, monkeypatch) -> CommandCase:
        case = request.param
        monkeypatch.setattr(case.module, case.action, FailingAction())
        if case.module is migration_smoke:
            monkeypatch.setattr(migration_smoke, "load_database_settings", Mock())
        return case

    def test_help_exits_before_opening_resources(self, command, capsys):
        with pytest.raises(SystemExit) as error:
            command.module.main(("--help",))
        assert error.value.code == 0
        captured = capsys.readouterr()
        assert "usage:" in captured.out
        assert captured.err == ""

    @classmethod
    def start_help(cls, pool, module):
        invocation = ["-m", module.__name__]
        if module.__name__.startswith(("backend.", "app.db.tooling.")):
            invocation = [module.__file__]
        return pool.submit(
            subprocess.run,
            [sys.executable, *invocation, "--help"],
            env={**os.environ, "ENV": "", "TRADEVALUE_ENV_FILE": os.devnull},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    @pytest.fixture(scope="class")
    def help_processes(self):
        with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
            modules = [
                command.module
                for command in (case.values[0] for case in self.cases)
                if isinstance(command, CommandCase)
            ]
            yield {module.__name__: self.start_help(pool, module) for module in modules}

    @pytest.fixture
    def help_process(self, help_processes, command):
        return help_processes[command.module.__name__].result()

    def test_executable_guard_supports_help_without_configuration(self, help_process):
        assert help_process.returncode == 0, help_process.stderr
        assert "usage:" in help_process.stdout

    def test_unknown_argument_exits_before_opening_resources(self, command, capsys):
        with pytest.raises(SystemExit) as error:
            command.module.main(("--unknown-option",))
        assert error.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "unrecognized arguments" in captured.err

    def test_failure_returns_one_and_logs_once_without_stdout(
        self, command, capsys, caplog
    ):
        assert command.module.main(()) == 1
        assert capsys.readouterr().out == ""
        errors = [record for record in caplog.records if record.levelname == "ERROR"]
        assert len(errors) == 1
        assert errors[0].exc_info is not None
        assert "source unavailable" in caplog.text


class TestCatalogDiffBoundary:
    arguments = (
        "--target-url",
        "postgresql://u:p@localhost/target",
        "--scratch-url",
        "postgresql://u:p@localhost/tradevalue_test_scratch",
    )

    @pytest.fixture
    def failing(self, monkeypatch):
        def return_identity(url):
            return (url,)

        monkeypatch.setattr(catalog_diff, "read_database_identity", return_identity)
        monkeypatch.setattr(catalog_diff, "build_scratch_catalog", FailingAction())

    def test_help_exits_before_opening_resources(self, failing, capsys):
        with pytest.raises(SystemExit) as error:
            catalog_diff.main(("--help",))
        assert error.value.code == 0
        captured = capsys.readouterr()
        assert "usage:" in captured.out
        assert captured.err == ""

    def test_unknown_argument_exits_before_opening_resources(self, failing, capsys):
        with pytest.raises(SystemExit) as error:
            catalog_diff.main((*self.arguments, "--unknown-option"))
        assert error.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "unrecognized arguments" in captured.err

    def test_failure_returns_one_and_logs_once_without_stdout(
        self, failing, capsys, caplog
    ):
        assert catalog_diff.main(self.arguments) == 1
        assert capsys.readouterr().out == ""
        errors = [record for record in caplog.records if record.levelname == "ERROR"]
        assert len(errors) == 1
        assert errors[0].exc_info is not None
        assert "source unavailable" in caplog.text

    def test_executable_guard_supports_help_without_configuration(self):
        process = subprocess.run(
            [sys.executable, catalog_diff.__file__, "--help"],
            env={**os.environ, "ENV": "", "TRADEVALUE_ENV_FILE": os.devnull},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert process.returncode == 0, process.stderr
        assert "usage:" in process.stdout


class TestStampBaselineBoundary:
    arguments = (
        "--target-url",
        "postgresql://u:p@localhost/target",
        "--scratch-url",
        "postgresql://u:p@localhost/tradevalue_test_scratch",
    )

    @pytest.fixture
    def failing(self, monkeypatch):
        def return_identity(url):
            return (url,)

        monkeypatch.setattr(catalog_diff, "read_database_identity", return_identity)
        monkeypatch.setattr(stamp_baseline, "build_scratch_catalog", FailingAction())

    def test_help_exits_before_opening_resources(self, failing, capsys):
        with pytest.raises(SystemExit) as error:
            stamp_baseline.main(("--help",))
        assert error.value.code == 0
        captured = capsys.readouterr()
        assert "usage:" in captured.out
        assert captured.err == ""

    def test_unknown_argument_exits_before_opening_resources(self, failing, capsys):
        with pytest.raises(SystemExit) as error:
            stamp_baseline.main((*self.arguments, "--unknown-option"))
        assert error.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "unrecognized arguments" in captured.err

    def test_failure_returns_one_and_logs_once_without_stdout(
        self, failing, capsys, caplog
    ):
        assert stamp_baseline.main(self.arguments) == 1
        assert capsys.readouterr().out == ""
        errors = [record for record in caplog.records if record.levelname == "ERROR"]
        assert len(errors) == 1
        assert errors[0].exc_info is not None
        assert "source unavailable" in caplog.text

    def test_executable_guard_supports_help_without_configuration(self):
        process = subprocess.run(
            [sys.executable, stamp_baseline.__file__, "--help"],
            env={**os.environ, "ENV": "", "TRADEVALUE_ENV_FILE": os.devnull},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert process.returncode == 0, process.stderr
        assert "usage:" in process.stdout


class TestInvalidOptions:
    cases = (
        pytest.param(capspace, ("--workers", "0"), id="workers"),
        pytest.param(capspace, ("--batch-size", "1001"), id="batch"),
        pytest.param(
            capspace,
            ("--first-season", "2026", "--last-season", "2025"),
            id="contract-seasons",
        ),
        pytest.param(capspace, ("--apply", "--dry-run"), id="contract-modes"),
        pytest.param(
            backfill_team_stints,
            ("--first-season", "2026", "--last-season", "2025"),
            id="repair-seasons",
        ),
        pytest.param(container_smoke, ("--attempts", "0"), id="attempts"),
        pytest.param(container_smoke, ("--delay", "nan"), id="delay"),
        pytest.param(container_smoke, ("--timeout", "inf"), id="timeout"),
        pytest.param(container_smoke, ("--base-url", "file:///tmp/data"), id="url"),
        pytest.param(run_pipeline, ("--min-games", "0"), id="games"),
    )

    @pytest.fixture(
        params=tuple(pytest.param(case.values, id=case.id) for case in cases)
    )
    def invalid_command(self, request, monkeypatch):
        module, argv = request.param
        action = "init_db"
        if module is container_smoke:
            action = "validate_container_api"
        if module is run_pipeline:
            action = "run_pipeline"
        monkeypatch.setattr(module, action, FailingAction())
        return CommandInvocation(module=module, argv=argv)

    def test_invalid_options_are_usage_errors(self, invalid_command, capsys):
        with pytest.raises(SystemExit) as error:
            invalid_command.module.main(invalid_command.argv)
        assert error.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "error:" in captured.err
        assert "source unavailable" not in captured.err


class TestOpenApiOutput:
    @pytest.fixture
    def output(self, tmp_path) -> Path:
        return tmp_path.joinpath("outside-repo", "schema.json")

    @pytest.fixture
    def output_arguments(self, output):
        return ("--output", str(output))

    @pytest.fixture
    def check_arguments(self, output_arguments):
        return (*output_arguments, "--check")

    def test_export_and_check_accept_absolute_external_output(
        self, output, output_arguments, check_arguments, capsys
    ):
        assert export_openapi.main(output_arguments) == 0
        assert '"openapi"' in output.read_text()
        assert "Wrote" in capsys.readouterr().out
        assert export_openapi.main(check_arguments) == 0
        assert capsys.readouterr().out == ""

    def test_stale_schema_is_diagnostic_only(self, check_arguments, capsys, caplog):
        assert export_openapi.main(check_arguments) == 1
        assert capsys.readouterr().out == ""
        assert "stale" in caplog.text


class TestIngestionCommands:
    roster_summary = (
        ("statuses_updated", 1),
        ("active_count", 1),
        ("minors_count", 0),
        ("ltir_count", 0),
        ("unknown_count", 0),
        ("preserved_count", 0),
    )

    @pytest.fixture
    def summary(self):
        return dict(self.roster_summary)

    @pytest.fixture
    def events(self) -> Generator[StringIO]:
        with StringIO() as events:
            yield events

    @pytest.fixture
    def runner(self, monkeypatch, events, summary):
        monkeypatch.setattr(
            run_all,
            "run_all",
            RecordingAction(events=events, name="ingest", result={"loaded": 1}),
        )
        monkeypatch.setattr(
            run_all, "init_db", RecordingAction(events=events, name="init")
        )
        monkeypatch.setattr(
            run_all,
            "sync_roster_status",
            RecordingAction(events=events, name="roster", result=summary),
        )
        return run_all

    @pytest.fixture
    def roster(self, monkeypatch, events, summary):
        monkeypatch.setattr(
            populate_roster_status,
            "init_db",
            RecordingAction(events=events, name="init"),
        )
        monkeypatch.setattr(
            populate_roster_status,
            "sync_roster_status",
            RecordingAction(events=events, name="roster", result=summary),
        )
        return populate_roster_status

    def test_runner_calls_use_case_and_emits_one_json_document(
        self, runner, events, capsys
    ):
        assert runner.main(()) == 0
        assert events.getvalue() == "ingest\ninit\nroster\n"
        assert json.loads(capsys.readouterr().out) == {"loaded": 1}

    def test_roster_emits_json(self, roster, capsys, summary):
        assert roster.main(()) == 0
        assert json.loads(capsys.readouterr().out) == summary

    @pytest.fixture(
        params=(
            pytest.param(IncompleteRosterFeedError, id="incomplete"),
            pytest.param(CommandFailure, id="database"),
        )
    )
    def roster_failure(self, request, runner, roster, events, monkeypatch):
        failure = (
            IncompleteRosterFeedError(errors=("partial feed",))
            if request.param is IncompleteRosterFeedError
            else CommandFailure(source="database")
        )
        action = RecordingAction(events=events, name="roster", failure=failure)
        monkeypatch.setattr(runner, "sync_roster_status", action)
        monkeypatch.setattr(roster, "sync_roster_status", action)
        return (
            ExitCode.INCOMPLETE
            if isinstance(failure, IncompleteRosterFeedError)
            else ExitCode.FAILURE
        )

    def test_roster_failures_have_stable_exits_and_no_success_output(
        self, roster_failure, runner, roster, capsys, caplog
    ):
        assert runner.main(()) == roster_failure
        assert roster.main(()) == roster_failure
        assert capsys.readouterr().out == ""
        assert (
            len([record for record in caplog.records if record.levelname == "ERROR"])
            == 2
        )

    @pytest.fixture
    def failed_source(self, runner, monkeypatch, events):
        monkeypatch.setattr(
            runner,
            "run_all",
            RecordingAction(
                events=events, name="ingest", failure=CommandFailure(source="feed")
            ),
        )
        return runner

    def test_source_failure_stops_before_roster(self, failed_source, events, capsys):
        assert failed_source.main(()) == 1
        assert events.getvalue() == "ingest\n"
        assert capsys.readouterr().out == ""


class TestHistoricalModes:
    @pytest.fixture(
        params=(
            pytest.param(((), "preview"), id="default-preview"),
            pytest.param((("--dry-run",), "preview"), id="explicit-preview"),
            pytest.param((("--apply",), "apply"), id="apply"),
            pytest.param((("--coverage",), "coverage"), id="coverage"),
        )
    )
    def mode(self, request, monkeypatch):
        argv, expected = request.param
        with StringIO() as events:
            monkeypatch.setattr(
                capspace, "init_db", RecordingAction(events=events, name="init")
            )
            monkeypatch.setattr(
                capspace,
                "run_historical_contracts",
                RecordingAction(events=events, name="preview", result={"preview": 1}),
            )
            monkeypatch.setattr(
                capspace,
                "track_historical_contracts",
                RecordingAction(events=events, name="apply", result={"apply": 1}),
            )
            monkeypatch.setattr(
                capspace,
                "coverage_report",
                RecordingAction(events=events, name="coverage", result={"coverage": 1}),
            )
            yield CommandModeScenario(argv=argv, events=events, expected_mode=expected)

    def test_mode_runs_one_use_case_and_prints_json(self, mode, capsys):
        assert capspace.main(mode.argv) == 0
        assert mode.events.getvalue() == f"init\n{mode.expected_mode}\n"
        assert json.loads(capsys.readouterr().out) == {mode.expected_mode: 1}


@dataclass(slots=True, kw_only=True, frozen=True)
class LentRepairConnection(RepairConnection):
    """Also stands in for the engine, its Connection and the pooled connection."""

    def connect(self) -> Self:
        self.events.write("connect\n")
        return self

    def listen(self, target: object, identifier: str, listener: object) -> None:
        """Accept the engine listener, which this connection never fires."""

    def begin(self) -> None:
        """Start nothing: the events record only how a transaction ends."""

    def commit(self) -> None:
        # SQLAlchemy does not reach the driver once a rollback ended the transaction.
        if "rollback" not in self.events.getvalue():
            RepairConnection.commit(self)

    def dispose(self) -> None:
        """Dispose of nothing: the engine holds no pool."""

    @property
    def connection(self) -> Self:
        return self

    @property
    def dbapi_connection(self) -> Self:
        return self


class TestRepairTransaction:
    @pytest.fixture
    def events(self, monkeypatch) -> Generator[StringIO]:
        with StringIO() as events:
            monkeypatch.setattr(
                backfill_team_stints,
                "init_db",
                RecordingAction(events=events, name="init"),
            )
            connection = LentRepairConnection(events=events)
            monkeypatch.setattr(
                database, "create_engine", StageOutcome(result=connection)
            )
            monkeypatch.setattr(database, "event", connection)
            monkeypatch.setattr(
                backfill_team_stints,
                "apply_team_stint_backfill",
                RecordingAction(events=events, name="apply", result={"updated": 1}),
            )
            monkeypatch.setattr(
                backfill_team_stints,
                "plan_team_stint_backfill",
                RecordingAction(events=events, name="preview", result={"updated": 1}),
            )
            yield events

    def test_default_preview_rolls_back_and_closes(self, events, capsys):
        assert backfill_team_stints.main(()) == 0
        assert events.getvalue() == "init\nconnect\npreview\nrollback\nclose\n"
        assert json.loads(capsys.readouterr().out) == {"updated": 1, "applied": False}

    def test_apply_commits_and_closes(self, events, capsys):
        assert backfill_team_stints.main(("--apply",)) == 0
        assert events.getvalue() == "init\nconnect\napply\ncommit\nclose\n"
        assert json.loads(capsys.readouterr().out) == {"updated": 1, "applied": True}

    @pytest.fixture
    def failed_repair(self, events, monkeypatch):
        monkeypatch.setattr(
            backfill_team_stints,
            "apply_team_stint_backfill",
            RecordingAction(
                events=events, name="apply", failure=CommandFailure(source="database")
            ),
        )
        return events

    def test_failed_apply_rolls_back_and_closes(self, failed_repair, capsys):
        assert backfill_team_stints.main(("--apply",)) == 1
        assert failed_repair.getvalue() == "init\nconnect\napply\nrollback\nclose\n"
        assert capsys.readouterr().out == ""


class TestReadinessFailure:
    @pytest.fixture
    def events(self, monkeypatch):
        with StringIO() as events:
            monkeypatch.setattr(
                container_smoke,
                "request_json",
                RecordingAction(
                    events=events, name="request", result=(503, None, "starting")
                ),
            )
            monkeypatch.setattr(
                container_smoke.time,
                "sleep",
                RecordingAction(events=events, name="sleep"),
            )
            yield events

    def test_attempt_budget_reports_last_failure(self, events, capsys, caplog):
        assert container_smoke.main(("--attempts", "3", "--delay", "0")) == 1
        assert events.getvalue() == "request\nsleep\nrequest\nsleep\nrequest\n"
        assert "after 3 attempts" in caplog.text
        assert "status=503 body=starting" in caplog.text
        assert capsys.readouterr().out == ""


class TestMigrationSmokeSettings:
    def test_invalid_database_setting_exits_two_naming_the_field(
        self, monkeypatch, capsys
    ):
        for name in ("DATABASE_URL", "DEV_DATABASE_URL", "TEST_DATABASE_URL"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("TRADEVALUE_ENV_FILE", os.devnull)
        monkeypatch.setenv("ENV", "dev")
        monkeypatch.setenv("DB_PORT", "bogus")
        monkeypatch.setenv("DB_USER", "u")
        monkeypatch.setenv("DB_NAME", "n")
        monkeypatch.setenv("DB_PASSWORD", "p")
        monkeypatch.setattr(migration_smoke, "execute_command", FailingAction())
        assert migration_smoke.main(()) == 2
        captured = capsys.readouterr()
        assert "DB_PORT" in captured.err
        assert captured.out == ""
