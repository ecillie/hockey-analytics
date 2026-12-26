"""The stamp_baseline tool stamps a database onto the baseline only when it matches."""

from collections.abc import Generator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.util.tests.migrations import run_command
from app.db.tooling import catalog_diff, stamp_baseline
from app.db.tooling.catalog_diff import BASELINE_REVISION, Catalog
from tests.backend.test_catalog_diff import (
    ALEMBIC,
    CATALOG_MUTATIONS,
    LEGACY_SCHEMA,
    execute_script,
    execute_statement,
    open_database,
)

pytestmark = pytest.mark.usefixtures("isolate_command_logging")

SCRIPT = "backend/src/app/db/tooling/stamp_baseline.py"


@pytest.mark.unit
class TestOptionValidation:
    scratch = "postgresql://u:p@localhost/tradevalue_test_scratch"

    def test_scratch_url_is_required(self, capsys):
        with pytest.raises(SystemExit) as error:
            stamp_baseline.main(("--dry-run",))
        assert error.value.code == 2
        assert "--scratch-url" in capsys.readouterr().err

    def test_scratch_name_outside_the_test_prefix_is_refused(self, capsys, monkeypatch):
        monkeypatch.setattr(stamp_baseline, "build_scratch_catalog", pytest.fail)
        with pytest.raises(SystemExit) as error:
            stamp_baseline.main(("--scratch-url", "postgresql://u:p@localhost/prod"))
        assert error.value.code == 2
        assert "--scratch-ok-to-drop" in capsys.readouterr().err

    def test_scratch_and_target_must_be_different_databases(self, monkeypatch, capsys):
        monkeypatch.setattr(stamp_baseline, "build_scratch_catalog", pytest.fail)
        arguments = ("--scratch-url", self.scratch, "--target-url", self.scratch)
        assert stamp_baseline.main(arguments) == 2
        assert capsys.readouterr().out == ""

    def test_a_difference_prints_it_and_never_stamps(self, monkeypatch, capsys):
        expected = Catalog(**{name: () for name in Catalog.__dataclass_fields__})
        actual = Catalog(
            **{name: () for name in Catalog.__dataclass_fields__}
            | {"tables": (("x",),)}
        )

        def return_expected(url: str) -> Catalog:
            return expected

        def return_actual(url: str) -> Catalog:
            return actual

        def return_identity(url: str) -> tuple[str, ...]:
            return (url,)

        monkeypatch.setattr(catalog_diff, "read_database_identity", return_identity)
        monkeypatch.setattr(stamp_baseline, "build_scratch_catalog", return_expected)
        monkeypatch.setattr(stamp_baseline, "read_catalog", return_actual)
        monkeypatch.setattr(stamp_baseline, "stamp_database", pytest.fail)
        arguments = (
            "--scratch-url",
            self.scratch,
            "--target-url",
            "postgresql://u:p@h/t",
        )
        assert stamp_baseline.main(arguments) == 1
        assert "unexpected in target" in capsys.readouterr().out

    def test_the_stamp_names_the_baseline_revision_constant(self):
        assert BASELINE_REVISION == "20261220_0001"

    def test_same_database_under_another_spelling_is_refused_before_any_write(
        self, monkeypatch, capsys
    ):
        def return_identity(url: str) -> tuple[str, ...]:
            return ("cluster", "1", "tradevalue_test_a")

        monkeypatch.setattr(catalog_diff, "read_database_identity", return_identity)
        monkeypatch.setattr(stamp_baseline, "build_scratch_catalog", pytest.fail)
        monkeypatch.setattr(stamp_baseline, "stamp_database", pytest.fail)
        arguments = (
            "--scratch-url",
            "postgresql://u:p@localhost/tradevalue_test_a",
            "--target-url",
            "postgresql://u:p@127.0.0.1/tradevalue_test_a",
        )
        assert stamp_baseline.main(arguments) == 2
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize("flag", ("--scratch-url", "--target-url"))
    def test_a_non_numeric_port_exits_two_without_a_traceback(
        self, flag, monkeypatch, capsys
    ):
        monkeypatch.setattr(stamp_baseline, "build_scratch_catalog", pytest.fail)
        monkeypatch.setattr(stamp_baseline, "stamp_database", pytest.fail)
        bad = "postgresql://u:p@localhost:abc/tradevalue_test_x"
        good = "postgresql://u:p@localhost/tradevalue_test_y"
        other = "--target-url" if flag == "--scratch-url" else "--scratch-url"
        with pytest.raises(SystemExit) as error:
            stamp_baseline.main((flag, bad, other, good))
        assert error.value.code == 2
        assert "Traceback" not in capsys.readouterr().err

    def test_an_unreadable_identity_is_refused_before_any_write(
        self, monkeypatch, capsys
    ):
        def fail_identity(url: str) -> tuple[str, ...]:
            raise catalog_diff.IdentityUnreadableError(url)

        monkeypatch.setattr(stamp_baseline, "build_scratch_catalog", pytest.fail)
        monkeypatch.setattr(stamp_baseline, "stamp_database", pytest.fail)
        monkeypatch.setattr(catalog_diff, "read_database_identity", fail_identity)
        arguments = (
            "--scratch-url",
            "postgresql://u:p@localhost/tradevalue_test_a",
            "--target-url",
            "postgresql://u:p@127.0.0.1/tradevalue_test_b",
        )
        assert stamp_baseline.main(arguments) == 2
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
    def test_malformed_urls_exit_two_without_a_traceback(
        self, arguments, monkeypatch, capsys
    ):
        monkeypatch.setattr(stamp_baseline, "build_scratch_catalog", pytest.fail)
        monkeypatch.setattr(stamp_baseline, "stamp_database", pytest.fail)
        with pytest.raises(SystemExit) as error:
            stamp_baseline.main(arguments)
        assert error.value.code == 2
        err = capsys.readouterr().err
        assert "Traceback" not in err
        assert "error:" in err


def read_versions(database_url: str) -> list[str]:
    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            exists = connection.scalar(
                text("SELECT to_regclass('public.alembic_version')")
            )
            if exists is None:
                return []
            return [
                row[0]
                for row in connection.execute(
                    text("SELECT version_num FROM alembic_version")
                )
            ]
    finally:
        engine.dispose()


def run_stamp(target_url: str, scratch_url: str, *flags: str, expect_success: bool):
    return run_command(
        scratch_url,
        SCRIPT,
        "--target-url",
        target_url,
        "--scratch-url",
        scratch_url,
        *flags,
        success=expect_success,
    )


@pytest.mark.integration
class TestStampBaselineAgainstDatabases:
    @pytest.fixture(scope="class")
    def scratch_url(self, disposable_database_url) -> Generator[str]:
        with open_database(disposable_database_url) as url:
            yield url

    @pytest.fixture
    def legacy_target(self, disposable_database_url) -> Generator[str]:
        with open_database(disposable_database_url) as url:
            execute_script(url, LEGACY_SCHEMA.joinpath("schema.sql"))
            execute_script(url, LEGACY_SCHEMA.joinpath("capspace_seed.sql"))
            # The roster sync inserted this row at runtime before the baseline seeded it.
            execute_statement(
                url,
                "INSERT INTO data_sources (code, display_name, base_url) "
                "VALUES ('ahl', 'AHL', 'https://theahl.com')",
            )
            yield url

    def test_clean_database_is_stamped_and_alembic_current_shows_the_baseline(
        self, legacy_target, scratch_url
    ):
        result = run_stamp(legacy_target, scratch_url, expect_success=True)
        assert result.stdout == "stamped 20261220_0001\n"
        assert read_versions(legacy_target) == ["20261220_0001"]
        current = run_command(legacy_target, *ALEMBIC, "current")
        assert "20261220_0001" in current.stdout + current.stderr

    def test_dry_run_reports_the_revision_without_stamping(
        self, legacy_target, scratch_url
    ):
        result = run_stamp(legacy_target, scratch_url, "--dry-run", expect_success=True)
        assert result.stdout == "dry run: would stamp 20261220_0001\n"
        assert read_versions(legacy_target) == []

    mutations = (
        pytest.param(
            "ALTER TABLE seasons DROP CONSTRAINT seasons_consecutive_years, "
            "ADD CONSTRAINT seasons_consecutive_years CHECK (end_year > start_year)",
            "seasons_consecutive_years",
            id="check",
        ),
        pytest.param(
            "UPDATE data_sources SET display_name = 'Changed' WHERE code = 'nhl'",
            "Changed",
            id="seed-row",
        ),
        *CATALOG_MUTATIONS,
    )

    @pytest.mark.parametrize(("statement", "name"), mutations)
    def test_a_difference_refuses_the_stamp(
        self, legacy_target, scratch_url, statement, name
    ):
        execute_statement(legacy_target, statement)
        result = run_stamp(legacy_target, scratch_url, expect_success=False)
        assert result.returncode == 1
        assert name in result.stdout
        assert read_versions(legacy_target) == []

    def test_a_stamped_database_is_refused_with_a_message(
        self, disposable_database_url, scratch_url
    ):
        with open_database(disposable_database_url) as target_url:
            run_command(target_url, *ALEMBIC, "upgrade", "head")
            result = run_stamp(target_url, scratch_url, expect_success=False)
            assert result.returncode == 1
            assert "already holds an alembic_version row" in result.stdout
            assert read_versions(target_url) == ["20261220_0001"]

    def test_same_database_under_another_host_spelling_is_refused_untouched(
        self, disposable_database_url
    ):
        with open_database(disposable_database_url) as url:
            execute_statement(url, "CREATE TABLE marker (id int)")
            parsed = make_url(url)
            target = parsed.set(host="localhost").render_as_string(hide_password=False)
            scratch = parsed.set(host="127.0.0.1").render_as_string(hide_password=False)
            result = run_stamp(target, scratch, expect_success=False)
            assert result.returncode == 2
            assert read_versions(url) == []
            engine = create_engine(url)
            try:
                with engine.connect() as connection:
                    assert (
                        connection.scalar(text("SELECT to_regclass('public.marker')"))
                        is not None
                    )
            finally:
                engine.dispose()
