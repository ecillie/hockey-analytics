"""The catalog_diff tool compares a database with the latest revision."""

import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.util.tests.migrations import ROOT, run_command
from app.db.tooling import catalog_diff
from app.db.tooling.catalog_diff import Catalog, diff_catalogs

pytestmark = pytest.mark.usefixtures("isolate_command_logging")

LEGACY_SCHEMA = ROOT.joinpath("tests", "backend", "fixtures", "legacy_schema")
ALEMBIC = ("-m", "alembic", "-c", str(ROOT.joinpath("backend", "alembic.ini")))
SCRIPT = "backend/src/app/db/tooling/catalog_diff.py"
# The legacy schema predates every later revision, so it is compared with the baseline.
BASELINE_REVISION = "20261220_0001"
REVERSIBLE_REVISIONS = tuple(
    pytest.param(script.revision, script.down_revision, id=script.revision)
    for script in ScriptDirectory.from_config(
        Config(str(ROOT.joinpath("backend", "alembic.ini")))
    ).walk_revisions()
    if script.down_revision is not None
)


def build_catalog(**overrides: tuple[tuple[str, ...], ...]) -> Catalog:
    empty = {field: () for field in Catalog.__dataclass_fields__}
    return Catalog(**{**empty, **overrides})


@pytest.mark.unit
class TestDiffCatalogs:
    def test_equal_catalogs_have_no_differences(self):
        catalog = build_catalog(tables=(("players",),))
        assert diff_catalogs(catalog, catalog) == []

    def test_each_difference_names_its_object(self):
        expected = build_catalog(
            constraints=(("seasons", "seasons_valid_dates", "c", "CHECK (a)"),),
            enums=(("roster_status", "1", "ACTIVE"),),
        )
        actual = replace(
            expected,
            constraints=(("seasons", "seasons_valid_dates", "c", "CHECK (b)"),),
            enums=(("roster_status", "1", "ACTIVE_X"),),
        )
        report = "\n".join(diff_catalogs(expected, actual))
        assert "constraints: missing from target" in report
        assert "constraints: unexpected in target" in report
        assert "seasons_valid_dates" in report
        assert "ACTIVE_X" in report

    def test_a_changed_function_body_is_reported_with_its_name(self):
        expected = build_catalog(functions=(("touch", "", "BEGIN RETURN 1; END"),))
        actual = build_catalog(functions=(("touch", "", "BEGIN RETURN 2; END"),))
        report = "\n".join(diff_catalogs(expected, actual))
        assert "functions: missing from target" in report
        assert "functions: unexpected in target" in report
        assert "touch" in report


@pytest.mark.unit
class TestScratchMigration:
    def test_the_scratch_database_is_built_at_head(self, monkeypatch):
        calls: list[list[str]] = []

        def record(command: list[str], **_: object) -> subprocess.CompletedProcess:
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr(catalog_diff.subprocess, "run", record)
        catalog_diff.migrate_scratch("postgresql://u:p@localhost/tradevalue_test_x")
        assert calls[0][-2:] == ["upgrade", "head"]


@pytest.mark.unit
class TestOptionValidation:
    scratch = "postgresql://u:p@localhost/tradevalue_test_scratch"

    def test_scratch_url_is_required(self, capsys):
        with pytest.raises(SystemExit) as error:
            catalog_diff.main(())
        assert error.value.code == 2
        assert "--scratch-url" in capsys.readouterr().err

    def test_scratch_name_outside_the_test_prefix_is_refused(self, capsys, monkeypatch):
        monkeypatch.setattr(catalog_diff, "build_scratch_catalog", pytest.fail)
        with pytest.raises(SystemExit) as error:
            catalog_diff.main(("--scratch-url", "postgresql://u:p@localhost/prod"))
        assert error.value.code == 2
        assert "--scratch-ok-to-drop" in capsys.readouterr().err

    def test_confirmed_scratch_name_is_accepted(self, monkeypatch, capsys):
        catalog = build_catalog(tables=(("players",),))

        def return_catalog(url: str) -> Catalog:
            return catalog

        def return_identity(url: str) -> tuple[str, ...]:
            return (url,)

        monkeypatch.setattr(catalog_diff, "build_scratch_catalog", return_catalog)
        monkeypatch.setattr(catalog_diff, "read_catalog", return_catalog)
        monkeypatch.setattr(catalog_diff, "read_database_identity", return_identity)
        arguments = (
            "--scratch-url",
            "postgresql://u:p@localhost/other",
            "--target-url",
            "postgresql://u:p@localhost/target",
            "--scratch-ok-to-drop",
        )
        assert catalog_diff.main(arguments) == 0
        assert capsys.readouterr().out == "no differences\n"

    def test_scratch_and_target_must_be_different_databases(self, monkeypatch, capsys):
        monkeypatch.setattr(catalog_diff, "build_scratch_catalog", pytest.fail)
        arguments = ("--scratch-url", self.scratch, "--target-url", self.scratch)
        assert catalog_diff.main(arguments) == 2
        assert capsys.readouterr().out == ""

    def test_scratch_and_target_spelled_differently_still_need_the_identity_check(
        self, monkeypatch, capsys
    ):
        def return_identity(url: str) -> tuple[str, ...]:
            return ("cluster", "1", "tradevalue_test_a")

        monkeypatch.setattr(catalog_diff, "build_scratch_catalog", pytest.fail)
        monkeypatch.setattr(catalog_diff, "read_database_identity", return_identity)
        arguments = (
            "--scratch-url",
            "postgresql://u:p@localhost/tradevalue_test_a",
            "--target-url",
            "postgresql://u:p@127.0.0.1/tradevalue_test_a",
        )
        assert catalog_diff.main(arguments) == 2

    @pytest.mark.parametrize("flag", ("--scratch-url", "--target-url"))
    def test_a_non_numeric_port_exits_two_without_a_traceback(
        self, flag, monkeypatch, capsys
    ):
        monkeypatch.setattr(catalog_diff, "build_scratch_catalog", pytest.fail)
        bad = "postgresql://u:p@localhost:abc/tradevalue_test_x"
        good = "postgresql://u:p@localhost/tradevalue_test_y"
        other = "--target-url" if flag == "--scratch-url" else "--scratch-url"
        with pytest.raises(SystemExit) as error:
            catalog_diff.main((flag, bad, other, good))
        assert error.value.code == 2
        assert "Traceback" not in capsys.readouterr().err

    def test_an_unreadable_identity_is_refused_before_any_write(
        self, monkeypatch, capsys
    ):
        def fail_identity(url: str) -> tuple[str, ...]:
            raise catalog_diff.IdentityUnreadableError(url)

        monkeypatch.setattr(catalog_diff, "build_scratch_catalog", pytest.fail)
        monkeypatch.setattr(catalog_diff, "read_database_identity", fail_identity)
        arguments = (
            "--scratch-url",
            "postgresql://u:p@localhost/tradevalue_test_a",
            "--target-url",
            "postgresql://u:p@127.0.0.1/tradevalue_test_b",
        )
        assert catalog_diff.main(arguments) == 2
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        "arguments",
        (
            pytest.param(
                ("--scratch-url", "not a url", "--target-url", "postgresql://u@h/t"),
                id="malformed-scratch",
            ),
            pytest.param(
                (
                    "--scratch-url",
                    "postgresql://u:p@localhost/tradevalue_test_scratch",
                    "--target-url",
                    "not a url",
                ),
                id="malformed-target",
            ),
        ),
    )
    def test_unusable_urls_exit_two_without_a_traceback(
        self, arguments, monkeypatch, capsys
    ):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
        monkeypatch.setattr(catalog_diff, "build_scratch_catalog", pytest.fail)
        with pytest.raises(SystemExit) as error:
            catalog_diff.main(arguments)
        assert error.value.code == 2
        err = capsys.readouterr().err
        assert "Traceback" not in err
        assert "error:" in err

    def test_missing_target_exits_two_naming_the_variable(self, monkeypatch, capsys):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
        monkeypatch.setattr(catalog_diff, "build_scratch_catalog", pytest.fail)
        arguments = ("--scratch-url", self.scratch)
        assert catalog_diff.main(arguments) == 2
        assert "DATABASE_URL or TEST_DATABASE_URL" in capsys.readouterr().err


CATALOG_MUTATIONS = (
    pytest.param(
        "CREATE VIEW extra_view AS SELECT 1 AS x", "extra_view", id="extra-view"
    ),
    pytest.param(
        "CREATE FUNCTION extra_fn() RETURNS int LANGUAGE sql AS 'SELECT 1'; "
        "CREATE OR REPLACE FUNCTION extra_fn() RETURNS int LANGUAGE sql AS 'SELECT 2'",
        "extra_fn",
        id="function-body",
    ),
    pytest.param(
        "CREATE FUNCTION extra_trigger_fn() RETURNS trigger LANGUAGE plpgsql AS "
        "'BEGIN RETURN NEW; END'; "
        "CREATE TRIGGER extra_trg BEFORE UPDATE ON seasons "
        "FOR EACH ROW EXECUTE FUNCTION extra_trigger_fn()",
        "extra_trg",
        id="extra-trigger",
    ),
    pytest.param(
        "ALTER SEQUENCE players_id_seq INCREMENT BY 5",
        "players_id_seq",
        id="sequence-increment",
    ),
    pytest.param(
        "COMMENT ON TABLE ltir_overrides IS 'changed'",
        "ltir_overrides",
        id="comment",
    ),
)


@contextmanager
def open_database(source_url: str, *, template: str | None = None) -> Generator[str]:
    url = make_url(source_url)
    name = f"tradevalue_test_catalog_{uuid4().hex[:10]}"
    admin = create_engine(
        url.set(database="postgres").render_as_string(hide_password=False),
        isolation_level="AUTOCOMMIT",
    )
    quoted = admin.dialect.identifier_preparer.quote(name)
    suffix = "" if template is None else f" TEMPLATE {template}"
    try:
        with admin.connect() as connection:
            connection.execute(text(f"CREATE DATABASE {quoted}{suffix}"))
        yield url.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as connection:
            connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :name AND pid <> pg_backend_pid()"
                ),
                {"name": name},
            )
            connection.execute(text(f"DROP DATABASE IF EXISTS {quoted}"))
        admin.dispose()


def execute_script(database_url: str, path: Path) -> None:
    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            cursor = connection.connection.cursor()
            cursor.execute(path.read_text(encoding="utf-8"))
            cursor.close()
            connection.connection.commit()
    finally:
        engine.dispose()


def execute_statement(database_url: str, statement: str) -> None:
    engine = create_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(text(statement))
    finally:
        engine.dispose()


def run_diff(target_url: str, scratch_url: str, *, expect_success: bool):
    return run_command(
        scratch_url,
        SCRIPT,
        "--target-url",
        target_url,
        "--scratch-url",
        scratch_url,
        success=expect_success,
    )


@pytest.mark.integration
class TestCatalogDiffAgainstDatabases:
    @pytest.fixture(scope="class")
    def scratch_url(self, disposable_database_url) -> Generator[str]:
        with open_database(disposable_database_url) as url:
            yield url

    @pytest.fixture(scope="class")
    def migrated_source(self, disposable_database_url) -> Generator[tuple[str, str]]:
        with open_database(disposable_database_url) as url:
            run_command(url, *ALEMBIC, "upgrade", "head")
            yield url, make_url(url).database or ""

    def test_database_built_from_the_old_revisions_matches_the_baseline(
        self, disposable_database_url
    ):
        with (
            open_database(disposable_database_url) as baseline_url,
            open_database(disposable_database_url) as legacy_url,
        ):
            run_command(baseline_url, *ALEMBIC, "upgrade", BASELINE_REVISION)
            execute_script(legacy_url, LEGACY_SCHEMA.joinpath("schema.sql"))
            execute_script(legacy_url, LEGACY_SCHEMA.joinpath("capspace_seed.sql"))
            # The roster sync inserted this row at runtime before the baseline seeded it.
            execute_statement(
                legacy_url,
                "INSERT INTO data_sources (code, display_name, base_url) "
                "VALUES ('ahl', 'AHL', 'https://theahl.com')",
            )
            differences = diff_catalogs(
                catalog_diff.read_catalog(baseline_url),
                catalog_diff.read_catalog(legacy_url),
            )
        assert differences == []

    def test_migrated_database_matches_a_fresh_build(
        self, scratch_url, migrated_source
    ):
        result = run_diff(migrated_source[0], scratch_url, expect_success=True)
        assert result.stdout == "no differences\n"

    def test_downgraded_and_reupgraded_database_matches_a_fresh_build(
        self, disposable_database_url, scratch_url, migrated_source
    ):
        _, template = migrated_source
        with open_database(disposable_database_url, template=template) as target_url:
            run_command(target_url, *ALEMBIC, "downgrade", "base")
            run_command(target_url, *ALEMBIC, "upgrade", "head")
            result = run_diff(target_url, scratch_url, expect_success=True)
        assert result.stdout == "no differences\n"

    @pytest.mark.parametrize(("revision", "previous"), REVERSIBLE_REVISIONS)
    def test_one_step_downgrade_matches_the_previous_revision(
        self, disposable_database_url, revision, previous
    ):
        with (
            open_database(disposable_database_url) as previous_url,
            open_database(disposable_database_url) as downgraded_url,
        ):
            run_command(previous_url, *ALEMBIC, "upgrade", previous)
            run_command(downgraded_url, *ALEMBIC, "upgrade", revision)
            run_command(downgraded_url, *ALEMBIC, "downgrade", "-1")
            differences = diff_catalogs(
                catalog_diff.read_catalog(previous_url),
                catalog_diff.read_catalog(downgraded_url),
            )
        assert differences == []

    mutations = (
        pytest.param(
            "ALTER TABLE players ADD COLUMN added_by_hand text",
            "added_by_hand",
            id="added-column",
        ),
        pytest.param(
            "ALTER TABLE seasons DROP CONSTRAINT seasons_consecutive_years, "
            "ADD CONSTRAINT seasons_consecutive_years CHECK (end_year > start_year)",
            "seasons_consecutive_years",
            id="check",
        ),
        pytest.param(
            "DROP INDEX players_name_idx; "
            "CREATE INDEX players_name_idx ON players (id)",
            "players_name_idx",
            id="index",
        ),
        pytest.param(
            "ALTER TYPE roster_status RENAME VALUE 'LTIR' TO 'LTIR_X'",
            "LTIR_X",
            id="enum-label",
        ),
        pytest.param(
            "ALTER TABLE seasons ALTER COLUMN salary_cap_cents SET DEFAULT 5",
            "salary_cap_cents",
            id="default",
        ),
        pytest.param(
            "UPDATE data_sources SET display_name = 'Changed' WHERE code = 'nhl'",
            "Changed",
            id="seed-row",
        ),
        pytest.param(
            "UPDATE data_sources SET id = id + 1000",
            "data_sources",
            id="source-id",
        ),
        *CATALOG_MUTATIONS,
    )

    @pytest.mark.parametrize(("statement", "name"), mutations)
    def test_one_change_is_reported_by_name(
        self,
        disposable_database_url,
        scratch_url,
        migrated_source,
        statement,
        name,
    ):
        _, template = migrated_source
        with open_database(disposable_database_url, template=template) as target_url:
            execute_statement(target_url, statement)
            result = run_diff(target_url, scratch_url, expect_success=False)
        assert result.returncode == 1
        assert name in result.stdout

    def test_target_is_read_only_during_the_comparison(
        self, disposable_database_url, scratch_url, migrated_source
    ):
        url, _ = migrated_source
        engine = create_engine(url)
        try:
            with engine.connect() as connection:
                catalog_diff.capture_catalog(connection)
                with pytest.raises(Exception, match="read-only"):
                    connection.execute(text("CREATE TABLE must_not_exist (id int)"))
        finally:
            engine.dispose()

    def test_same_database_under_another_host_spelling_is_refused_untouched(
        self, disposable_database_url
    ):
        with open_database(disposable_database_url) as url:
            execute_statement(url, "CREATE TABLE marker (id int)")
            parsed = make_url(url)
            target = parsed.set(host="localhost").render_as_string(hide_password=False)
            scratch = parsed.set(host="127.0.0.1").render_as_string(hide_password=False)
            result = run_command(
                url,
                SCRIPT,
                "--target-url",
                target,
                "--scratch-url",
                scratch,
                success=False,
            )
            assert result.returncode == 2
            engine = create_engine(url)
            try:
                with engine.connect() as connection:
                    assert (
                        connection.execute(text("SELECT count(*) FROM marker")).scalar()
                        == 0
                    )
            finally:
                engine.dispose()
