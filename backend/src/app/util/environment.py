"""Snapshot the process environment and env file and build the settings models."""

import os
from collections.abc import Mapping
from pathlib import Path

from dotenv.main import DotEnv
from pydantic import ValidationError

from app.util.config import (
    AhlFeedSettings,
    ApiSettings,
    ConfigurationError,
    DatabaseSettings,
    IngestionSettings,
    LoggingSettings,
    MlPathSettings,
    SettingsModel,
    StorageSettings,
    TelemetrySettings,
    configuration_error,
)


def resolve_database_url(values: Mapping[str, str]) -> str:
    primary = values.get("DATABASE_URL")
    if primary is not None and primary != "":
        return primary
    fallback = values.get("TEST_DATABASE_URL")
    if fallback is not None and fallback != "":
        return fallback
    raise ConfigurationError(
        field="DATABASE_URL or TEST_DATABASE_URL", reason="is required"
    )


def resolve_migration_database_url(values: Mapping[str, str]) -> str:
    url = resolve_database_url(values)
    if not url.startswith(("postgresql://", "postgresql+psycopg2://")):
        raise ConfigurationError(field="DATABASE_URL", reason="requires PostgreSQL")
    return url


def snapshot_environment(*, env_file: Path | None = None) -> dict[str, str]:
    exported = dict(os.environ)
    selected = (
        env_file
        if env_file is not None
        else Path(
            exported.get(
                "TRADEVALUE_ENV_FILE",
                Path(__file__).resolve().parents[3].joinpath(".env"),
            )
        )
    )
    values = {
        key: value
        for key, value in DotEnv(selected, override=False).dict().items()
        if value is not None
    }
    return values | exported


def child_environment(overrides: Mapping[str, str]) -> dict[str, str]:
    return dict(os.environ) | dict(overrides)


def build_settings[Settings: SettingsModel](
    model: type[Settings], values: Mapping[str, str] | None
) -> Settings:
    source = snapshot_environment() if values is None else values
    try:
        return model.model_validate(source)
    except ValidationError as error:
        raise configuration_error(error) from None


def load_database_settings(
    values: Mapping[str, str] | None = None,
) -> DatabaseSettings:
    return build_settings(DatabaseSettings, values)


def load_api_settings(values: Mapping[str, str] | None = None) -> ApiSettings:
    return build_settings(ApiSettings, values)


def load_logging_settings(values: Mapping[str, str] | None = None) -> LoggingSettings:
    return build_settings(LoggingSettings, values)


def load_telemetry_settings(
    values: Mapping[str, str] | None = None,
) -> TelemetrySettings:
    return build_settings(TelemetrySettings, values)


def load_ingestion_settings(
    values: Mapping[str, str] | None = None,
) -> IngestionSettings:
    return build_settings(IngestionSettings, values)


def load_storage_settings(
    values: Mapping[str, str] | None = None,
) -> StorageSettings:
    return build_settings(StorageSettings, values)


def load_ahl_settings(values: Mapping[str, str] | None = None) -> AhlFeedSettings:
    return build_settings(AhlFeedSettings, values)


def load_ml_path_settings(values: Mapping[str, str] | None = None) -> MlPathSettings:
    return build_settings(MlPathSettings, values)
