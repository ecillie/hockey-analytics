"""Database URL resolution reads only the mapping it is given, and every tool sees the env file.

The resolvers take the values mapping as a required argument and never read the process
environment. The migration tools (preflight, catalog diff, stamp baseline and the Alembic
entry) resolve the URL from the entrypoint snapshot, so a URL held only in the env file
named by TRADEVALUE_ENV_FILE is found by all four.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from app.util import environment
from app.util.config import ConfigurationError
from app.util.environment import resolve_database_url, resolve_migration_database_url
from backend.database import catalog_diff, migration_preflight, stamp_baseline
from backend.database.catalog_diff import Catalog
from backend.database.migrations import services

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("isolate_command_logging")]

AWAITING_SIGNATURE = pytest.mark.xfail(
    strict=True,
    reason="awaiting implementation: the migration resolver takes the values mapping",
)
AWAITING_REQUIRED_MAPPING = pytest.mark.xfail(
    strict=True,
    reason="awaiting implementation: resolve_database_url requires the values mapping",
)
AWAITING_SNAPSHOT = pytest.mark.xfail(
    strict=True,
    reason=(
        "awaiting implementation: tools resolve the database URL from the "
        "entrypoint snapshot"
    ),
)

# Typed loosely so the file type-checks before the mapping parameter exists.
resolve_migration: Callable[..., str] = resolve_migration_database_url

ENV_FILE_URL = "postgresql://u:p@localhost/tradevalue_test_x"
SCRATCH_URL = "postgresql://u:p@localhost/tradevalue_test_scratch"
URL_VARIABLES = ("DATABASE_URL", "TEST_DATABASE_URL", "DEV_DATABASE_URL")


class TestResolveDatabaseUrl:
    @pytest.mark.parametrize(
        ("values", "expected"),
        [
            pytest.param(
                {
                    "DATABASE_URL": "postgresql://primary/db",
                    "TEST_DATABASE_URL": "postgresql://fallback/db",
                },
                "postgresql://primary/db",
                id="database-url-wins-over-test-url",
            ),
            pytest.param(
                {"TEST_DATABASE_URL": "postgresql://fallback/db"},
                "postgresql://fallback/db",
                id="test-url-is-the-fallback",
            ),
            pytest.param(
                {
                    "DATABASE_URL": "",
                    "TEST_DATABASE_URL": "postgresql://fallback/db",
                },
                "postgresql://fallback/db",
                id="empty-database-url-counts-as-unset",
            ),
        ],
    )
    def test_the_mapping_decides_the_url(self, values, expected):
        assert resolve_database_url(values) == expected

    @pytest.mark.parametrize(
        "values",
        [
            pytest.param({}, id="neither-set"),
            pytest.param(
                {"DATABASE_URL": "", "TEST_DATABASE_URL": ""}, id="both-empty"
            ),
        ],
    )
    def test_a_missing_url_names_both_variables(self, values):
        with pytest.raises(ConfigurationError) as error:
            resolve_database_url(values)
        assert "DATABASE_URL" in str(error.value)
        assert "TEST_DATABASE_URL" in str(error.value)

    def test_the_process_environment_is_never_consulted(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql://stray/db")
        monkeypatch.setenv("TEST_DATABASE_URL", "postgresql://stray/test")
        with pytest.raises(ConfigurationError):
            resolve_database_url({})

    @AWAITING_REQUIRED_MAPPING
    def test_the_mapping_is_required(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql://stray/db")
        resolver: Callable[..., str] = resolve_database_url
        with pytest.raises(TypeError):
            resolver()

    @pytest.mark.xfail(
        strict=True,
        reason="awaiting implementation: the database_url alias is deleted",
    )
    @pytest.mark.parametrize("alias", ("database_url", "migration_database_url"))
    def test_the_no_argument_aliases_are_gone(self, alias):
        assert not hasattr(environment, alias)


class TestResolveMigrationDatabaseUrl:
    @AWAITING_SIGNATURE
    @pytest.mark.parametrize(
        "url",
        [
            pytest.param("postgresql://u:p@localhost/db", id="postgresql"),
            pytest.param(
                "postgresql+psycopg2://u:p@localhost/db", id="postgresql-psycopg2"
            ),
        ],
    )
    def test_postgresql_urls_are_accepted(self, url):
        assert resolve_migration({"DATABASE_URL": url}) == url

    @AWAITING_SIGNATURE
    @pytest.mark.parametrize(
        "url",
        [
            pytest.param("sqlite:///local.db", id="sqlite"),
            pytest.param("mysql://u:p@localhost/db", id="mysql"),
            pytest.param("postgres://u:p@localhost/db", id="postgres-scheme"),
        ],
    )
    def test_a_non_postgresql_url_names_database_url(self, url):
        with pytest.raises(ConfigurationError) as error:
            resolve_migration({"DATABASE_URL": url})
        assert "DATABASE_URL" in str(error.value)

    @AWAITING_SIGNATURE
    def test_the_test_url_fallback_is_accepted(self):
        url = "postgresql://u:p@localhost/tradevalue_test_x"
        assert resolve_migration({"TEST_DATABASE_URL": url}) == url

    @AWAITING_SIGNATURE
    def test_a_missing_url_names_both_variables(self):
        with pytest.raises(ConfigurationError) as error:
            resolve_migration({})
        assert "DATABASE_URL" in str(error.value)
        assert "TEST_DATABASE_URL" in str(error.value)

    @AWAITING_SIGNATURE
    def test_the_process_environment_is_never_consulted(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql://stray/db")
        with pytest.raises(ConfigurationError):
            resolve_migration({})


@pytest.fixture
def env_file_only(monkeypatch, tmp_path: Path) -> str:
    """The URL sits in the env file only; the process environment holds none."""
    env_file = tmp_path / "tools.env"
    env_file.write_text(f"DATABASE_URL={ENV_FILE_URL}\n")
    for name in URL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRADEVALUE_ENV_FILE", str(env_file))
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    return ENV_FILE_URL


@pytest.fixture
def no_url_anywhere(monkeypatch) -> None:
    for name in URL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRADEVALUE_ENV_FILE", "/dev/null")
    monkeypatch.setenv("LOG_LEVEL", "INFO")


def empty_catalog() -> Catalog:
    return Catalog(**{name: () for name in Catalog.__dataclass_fields__})


@dataclass(slots=True)
class UrlBoundary:
    """Records each URL that reaches a patched database boundary."""

    urls: list[str] = field(default_factory=list)

    def read_catalog(self, url: str) -> Catalog:
        self.urls.append(url)
        return empty_catalog()

    def read_stamped_revisions(self, url: str) -> list[str]:
        self.urls.append(url)
        return []

    def build_scratch_catalog(self, scratch_url: str) -> Catalog:
        return empty_catalog()

    def scratch_is_not_target(self, target_url: str, scratch_url: str) -> bool:
        return False


class TestEnvFileOnlyUrlReachesEveryTool:
    @AWAITING_SNAPSHOT
    def test_catalog_diff_reads_the_catalog_of_the_env_file_url(
        self, env_file_only, monkeypatch, capsys
    ):
        boundary = UrlBoundary()
        monkeypatch.setattr(
            catalog_diff, "scratch_is_target", boundary.scratch_is_not_target
        )
        monkeypatch.setattr(
            catalog_diff, "build_scratch_catalog", boundary.build_scratch_catalog
        )
        monkeypatch.setattr(catalog_diff, "read_catalog", boundary.read_catalog)

        assert catalog_diff.main(("--scratch-url", SCRATCH_URL)) == 0
        assert boundary.urls == [env_file_only]
        assert "no differences" in capsys.readouterr().out

    @AWAITING_SNAPSHOT
    def test_stamp_baseline_reads_the_env_file_url(
        self, env_file_only, monkeypatch, capsys
    ):
        boundary = UrlBoundary()
        monkeypatch.setattr(
            stamp_baseline, "scratch_is_target", boundary.scratch_is_not_target
        )
        monkeypatch.setattr(
            stamp_baseline, "build_scratch_catalog", boundary.build_scratch_catalog
        )
        monkeypatch.setattr(stamp_baseline, "read_catalog", boundary.read_catalog)
        monkeypatch.setattr(
            stamp_baseline, "read_stamped_revisions", boundary.read_stamped_revisions
        )

        assert stamp_baseline.main(("--scratch-url", SCRATCH_URL, "--dry-run")) == 0
        assert boundary.urls == [env_file_only, env_file_only]
        assert "dry run: would stamp" in capsys.readouterr().out

    @AWAITING_SNAPSHOT
    def test_migration_preflight_connects_to_the_env_file_url(
        self, env_file_only, monkeypatch, capsys
    ):
        engines = RecordingEngines()
        monkeypatch.setattr(migration_preflight, "create_engine", engines.create)
        monkeypatch.setattr(migration_preflight, "inspect_database", empty_inspection)

        assert migration_preflight.main(()) == 0
        assert engines.urls == [env_file_only]
        assert "Migration preflight passed" in capsys.readouterr().out

    @AWAITING_SNAPSHOT
    def test_the_alembic_entry_renders_offline_for_the_env_file_url(
        self, env_file_only, monkeypatch
    ):
        alembic = FakeAlembicContext(offline=True)
        monkeypatch.setattr(services, "context", alembic)

        assert services.main() == 0
        assert [options["url"] for options in alembic.configured] == [env_file_only]
        assert alembic.migrations_run == 1

    @AWAITING_SNAPSHOT
    def test_the_alembic_entry_connects_online_to_the_env_file_url(
        self, env_file_only, monkeypatch
    ):
        alembic = FakeAlembicContext(offline=False)
        engines = RecordingEngines()
        monkeypatch.setattr(services, "context", alembic)
        monkeypatch.setattr(services, "engine_from_config", engines.from_config)

        assert services.main() == 0
        assert engines.urls == [env_file_only]
        assert alembic.migrations_run == 1


@dataclass(slots=True)
class FakeEngine:
    url: str

    def connect(self) -> AbstractContextManager[object]:
        return nullcontext(object())

    def dispose(self) -> None:
        return None


@dataclass(slots=True)
class RecordingEngines:
    """Stands in for SQLAlchemy engine construction and records the URL it receives."""

    urls: list[str] = field(default_factory=list)

    def create(self, url: str, **options: object) -> FakeEngine:
        self.urls.append(url)
        return FakeEngine(url)

    def from_config(self, settings: dict[str, str], **options: object) -> FakeEngine:
        url = settings["sqlalchemy.url"]
        self.urls.append(url)
        return FakeEngine(url)


def empty_inspection(connection: object) -> tuple[list[str], list[str]]:
    return [], []


@dataclass(slots=True)
class FakeAlembicConfig:
    cmd_opts: None = None
    config_ini_section: str = "alembic"

    def get_section(
        self, name: str, default: dict[str, str] | None = None
    ) -> dict[str, str]:
        return {}


@dataclass(slots=True)
class FakeAlembicContext:
    """The Alembic context proxy for a programmatic (not command line) run."""

    offline: bool
    config: FakeAlembicConfig = field(default_factory=FakeAlembicConfig)
    configured: list[dict[str, object]] = field(default_factory=list)
    migrations_run: int = 0

    def is_offline_mode(self) -> bool:
        return self.offline

    def configure(self, **options: object) -> None:
        self.configured.append(options)

    def begin_transaction(self) -> AbstractContextManager[None]:
        return nullcontext()

    def run_migrations(self) -> None:
        self.migrations_run += 1


class TestStampBaselineWithoutTargetUrl:
    def test_missing_target_exits_two_naming_both_variables(
        self, no_url_anywhere, monkeypatch, capsys
    ):
        boundary = UrlBoundary()
        monkeypatch.setattr(
            stamp_baseline, "build_scratch_catalog", boundary.build_scratch_catalog
        )
        monkeypatch.setattr(stamp_baseline, "read_catalog", boundary.read_catalog)

        assert stamp_baseline.main(("--scratch-url", SCRATCH_URL, "--dry-run")) == 2

        error = capsys.readouterr().err
        assert "DATABASE_URL" in error
        assert "TEST_DATABASE_URL" in error
        assert "Traceback" not in error
        assert boundary.urls == []
