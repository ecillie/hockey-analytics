"""Settings builders snapshot the environment and child processes inherit it."""

import os
from pathlib import Path

import pytest

from app.util.config import (
    AhlFeedSettings,
    ApiSettings,
    ConfigurationError,
    DatabaseSettings,
    IngestionSettings,
    LoggingSettings,
    MlPathSettings,
    TelemetrySettings,
)
from app.util.environment import (
    child_environment,
    load_ahl_settings,
    load_api_settings,
    load_database_settings,
    load_ingestion_settings,
    load_logging_settings,
    load_ml_path_settings,
    load_telemetry_settings,
    snapshot_environment,
)

DATABASE_VALUES = {"ENV": "dev", "DATABASE_URL": "postgresql://example.test/db"}


class TestSnapshotEnvironment:
    def test_process_environment_overrides_env_file(self, monkeypatch, tmp_path: Path):
        env_file = tmp_path / "settings.env"
        env_file.write_text("SNAPSHOT_A=file\nSNAPSHOT_B=file\n")
        monkeypatch.setenv("SNAPSHOT_A", "process")
        monkeypatch.delenv("SNAPSHOT_B", raising=False)

        values = snapshot_environment(env_file=env_file)

        assert values["SNAPSHOT_A"] == "process"
        assert values["SNAPSHOT_B"] == "file"

    def test_env_file_comes_from_tradevalue_env_file(self, monkeypatch, tmp_path: Path):
        env_file = tmp_path / "named.env"
        env_file.write_text("SNAPSHOT_C=named\n")
        monkeypatch.setenv("TRADEVALUE_ENV_FILE", str(env_file))
        monkeypatch.delenv("SNAPSHOT_C", raising=False)

        assert snapshot_environment()["SNAPSHOT_C"] == "named"


class TestBuilders:
    def test_builders_use_only_a_given_mapping(self, monkeypatch):
        monkeypatch.setenv("LOG_LEVEL", "debug")
        monkeypatch.setenv("TRADEVALUE_DATA_DIR", "/from/process")

        assert load_logging_settings({}).level.name == "INFO"
        assert load_ingestion_settings({}).data_dir is None

    def test_builders_without_mapping_read_the_snapshot(
        self, monkeypatch, tmp_path: Path
    ):
        env_file = tmp_path / "builders.env"
        env_file.write_text("TRADEVALUE_MODEL_DIR=/from/file\n")
        monkeypatch.setenv("TRADEVALUE_ENV_FILE", str(env_file))
        monkeypatch.setenv("TRADEVALUE_EVALUATION_DIR", "/from/process")
        monkeypatch.setenv("ENV", "dev")
        monkeypatch.setenv("DATABASE_URL", "postgresql://example.test/db")

        paths = load_ml_path_settings()

        assert paths.model_dir == Path("/from/file")
        assert paths.evaluation_dir == Path("/from/process")
        assert load_database_settings().environment.value == "dev"

    def test_each_builder_returns_its_model(self):
        assert isinstance(load_database_settings(DATABASE_VALUES), DatabaseSettings)
        assert isinstance(load_api_settings({}), ApiSettings)
        assert isinstance(load_logging_settings({}), LoggingSettings)
        assert isinstance(load_telemetry_settings({}), TelemetrySettings)
        assert isinstance(load_ingestion_settings({}), IngestionSettings)
        assert isinstance(load_ahl_settings({}), AhlFeedSettings)
        assert isinstance(load_ml_path_settings({}), MlPathSettings)

    @pytest.mark.parametrize(
        ("builder", "values", "field"),
        [
            (
                load_database_settings,
                {"ENV": "dev", "DB_USER": "u", "DB_NAME": "n", "DB_PORT": "99999"},
                "DB_PORT",
            ),
            (load_database_settings, {**DATABASE_VALUES, "ENV": "staging"}, "ENV"),
            (load_logging_settings, {"ENV": "staging"}, "ENV"),
            (load_logging_settings, {"GIT_COMMIT_SHA": "abc123"}, "GIT_COMMIT_SHA"),
            (
                load_ingestion_settings,
                {"TRADEVALUE_DATA_BLOB_URL": "http://example.test/"},
                "TRADEVALUE_DATA_BLOB_URL",
            ),
        ],
    )
    def test_invalid_mapping_names_the_failing_field(self, builder, values, field):
        with pytest.raises(ConfigurationError) as raised:
            builder(values)

        assert field in str(raised.value)


class TestChildEnvironment:
    def test_overrides_replace_and_inherited_values_survive(self, monkeypatch):
        monkeypatch.setenv("CHILD_KEPT", "kept")
        monkeypatch.setenv("CHILD_REPLACED", "old")

        child = child_environment({"CHILD_REPLACED": "new", "CHILD_ADDED": "added"})

        assert child["CHILD_KEPT"] == "kept"
        assert child["CHILD_REPLACED"] == "new"
        assert child["CHILD_ADDED"] == "added"

    def test_process_environment_is_unchanged(self, monkeypatch):
        monkeypatch.setenv("CHILD_REPLACED", "old")

        child_environment({"CHILD_REPLACED": "new"})

        assert os.environ["CHILD_REPLACED"] == "old"
