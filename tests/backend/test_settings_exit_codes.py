"""An invalid setting exits 2 naming the field; alembic children get the database URLs."""

from importlib import import_module
import os
import subprocess

import pytest

from backend.database import catalog_diff, stamp_baseline

SCRATCH_URL = "postgresql://u:p@localhost/tradevalue_test_scratch"
TARGET_URL = "postgresql://u:p@localhost/tradevalue_target"
DATABASE_ARGUMENTS = ("--scratch-url", SCRATCH_URL, "--target-url", TARGET_URL)


@pytest.mark.unit
class TestInvalidLogLevel:
    @pytest.mark.parametrize(
        ("module", "arguments"),
        (
            pytest.param("backend.database.catalog_diff", DATABASE_ARGUMENTS),
            pytest.param("backend.database.stamp_baseline", DATABASE_ARGUMENTS),
            pytest.param("backend.database.migration_preflight", ()),
            pytest.param("backend.database.verify_migrations", ()),
            pytest.param("backend.database.container_smoke", ()),
            pytest.param("backend.database.verify_python_rules", ()),
            pytest.param("backend.database.migration_smoke", ()),
            pytest.param("backend.database.backfill_team_stints", ()),
            pytest.param(
                "app.ScriptingFiles.FullDataScript.populate_roster_status", ()
            ),
            pytest.param("app.ScriptingFiles.FullDataScript.capspace", ()),
            pytest.param(
                "app.ScriptingFiles.FullDataScript.fetch_data",
                ("--destination", "unused-destination"),
            ),
            pytest.param("app.ScriptingFiles.FullDataScript.run_all", ()),
        ),
    )
    def test_the_command_exits_2_and_names_the_field(
        self, module, arguments, monkeypatch, capsys
    ):
        monkeypatch.setenv("LOG_LEVEL", "bogus")
        assert import_module(module).main(arguments) == 2
        assert "LOG_LEVEL" in capsys.readouterr().err


@pytest.mark.unit
class TestChildEnvironment:
    urls = ("DATABASE_URL", "DEV_DATABASE_URL", "TEST_DATABASE_URL")

    def record_environment(self, module, monkeypatch) -> dict[str, dict]:
        seen: dict[str, dict] = {}

        def record(command: list[str], **options) -> subprocess.CompletedProcess:
            seen["env"] = options["env"]
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr(module.subprocess, "run", record)
        monkeypatch.setenv("UNRELATED_INHERITED_VARIABLE", "kept")
        return seen

    def expected(self, url: str) -> dict[str, str]:
        return (
            dict(os.environ)
            | dict.fromkeys(self.urls, url)
            | {"ENV": "dev", "TRADEVALUE_ENV_FILE": os.devnull}
        )

    def test_catalog_diff_migrates_the_scratch_database_with_its_url(self, monkeypatch):
        seen = self.record_environment(catalog_diff, monkeypatch)
        catalog_diff.migrate_scratch(SCRATCH_URL)
        assert seen["env"] == self.expected(SCRATCH_URL)
        assert seen["env"]["UNRELATED_INHERITED_VARIABLE"] == "kept"

    def test_stamp_baseline_stamps_the_target_database_with_its_url(self, monkeypatch):
        seen = self.record_environment(stamp_baseline, monkeypatch)
        stamp_baseline.stamp_database(TARGET_URL, "revision")
        assert seen["env"] == self.expected(TARGET_URL)
        assert seen["env"]["UNRELATED_INHERITED_VARIABLE"] == "kept"
