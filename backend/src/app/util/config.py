"""Validated settings and explicit, non-mutating environment loading."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum, auto
import os
from pathlib import Path
import re
from typing import ClassVar
from urllib.parse import quote, urlsplit

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)


class LogLevel(IntEnum):
    DEBUG = 10
    INFO = 20
    WARNING = 30
    ERROR = 40
    CRITICAL = 50


class LogFormat(StrEnum):
    JSON = auto()
    TEXT = auto()


@dataclass(slots=True, kw_only=True, frozen=True)
class RecordLimits:
    record_bytes: int = 8192
    string_characters: int = 256
    stack_frames: int = 12
    exception_depth: int = 4


class ConfigurationError(RuntimeError):
    def __init__(self, *, field: str, reason: str) -> None:
        super().__init__(f"{field} {reason}")
        self.field = field
        self.reason = reason


class AppEnvironment(StrEnum):
    DEV = auto()
    NONPROD = auto()
    PROD = auto()


def configuration_failure(*, field: str, reason: str) -> PydanticCustomError:
    return PydanticCustomError(
        "configuration", "{field} {reason}", {"field": field, "reason": reason}
    )


def configuration_error(error: ValidationError) -> ConfigurationError:
    first = error.errors(include_input=False, include_url=False)[0]
    context = first.get("ctx", {})
    if first["type"] == "configuration":
        return ConfigurationError(field=context["field"], reason=context["reason"])
    reason = str(context["error"]) if "error" in context else first["msg"]
    field = str(first["loc"][0]) if first["loc"] else "settings"
    return ConfigurationError(field=field, reason=reason)


class SettingsModel(BaseSettings):
    """Frozen settings built only from the mapping they are given."""

    model_config = SettingsConfigDict(
        frozen=True,
        extra="ignore",
        populate_by_name=True,
        hide_input_in_errors=True,
    )
    verbatim_keys: ClassVar[frozenset[str]] = frozenset()

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)

    @model_validator(mode="before")
    @classmethod
    def drop_empty_values(cls, data: object) -> object:
        if not isinstance(data, Mapping):
            return data
        cleaned: dict[str, object] = {}
        for key, value in data.items():
            if isinstance(value, str):
                stripped = value.strip()
                if stripped == "":
                    continue
                value = value if key in cls.verbatim_keys else stripped
            cleaned[key] = value
        return cls.resolve_inputs(cleaned)

    @classmethod
    def resolve_inputs(cls, values: dict[str, object]) -> dict[str, object]:
        return values


class DatabaseSettings(SettingsModel):
    verbatim_keys: ClassVar[frozenset[str]] = frozenset({"DB_PASSWORD"})

    environment: AppEnvironment = Field(validation_alias="ENV")
    database_url: SecretStr = Field(validation_alias="DATABASE_URL", repr=False)
    connect_timeout_seconds: int = Field(
        default=10, ge=1, validation_alias="DB_CONNECT_TIMEOUT"
    )
    pool_size: int = Field(default=2, ge=1, validation_alias="DB_POOL_SIZE")
    max_overflow: int = Field(default=3, ge=0, validation_alias="DB_MAX_OVERFLOW")
    pool_recycle_seconds: int = Field(
        default=300, ge=1, validation_alias="DB_POOL_RECYCLE_SECONDS"
    )
    cleanup_timeout_seconds: float = 10.0

    @field_validator("environment", mode="before")
    @classmethod
    def normalize_environment(cls, value: object) -> object:
        return value.lower() if isinstance(value, str) else value

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        from sqlalchemy.engine import make_url
        from sqlalchemy.exc import ArgumentError

        try:
            make_url(value.get_secret_value())
        except (ArgumentError, ValueError):
            raise ValueError("must be a valid database URL") from None
        return value

    @classmethod
    def resolve_inputs(cls, values: dict[str, object]) -> dict[str, object]:
        try:
            environment = AppEnvironment(
                str(values.get("ENV", values.get("environment", ""))).lower()
            )
        except ValueError:
            return values
        scoped_name = f"{environment.value.upper()}_DATABASE_URL"
        configured = (
            values.get(scoped_name)
            or values.get("DATABASE_URL")
            or values.get("database_url")
        )
        if configured is None:
            if environment is not AppEnvironment.DEV:
                raise configuration_failure(
                    field=scoped_name,
                    reason=f"or DATABASE_URL is required for ENV={environment.value}",
                )
            configured = cls.assemble_development_url(values)
        resolved = {
            key: value for key, value in values.items() if key != "database_url"
        }
        resolved["DATABASE_URL"] = configured
        return resolved

    @classmethod
    def assemble_development_url(cls, values: dict[str, object]) -> str:
        user = values.get("DB_USER")
        database = values.get("DB_NAME")
        if user is None or database is None:
            raise configuration_failure(
                field="DATABASE_URL",
                reason="requires DEV_DATABASE_URL, DATABASE_URL, or both DB_USER and DB_NAME for ENV=dev",
            )
        try:
            port = int(str(values.get("DB_PORT", 5432)))
        except ValueError:
            raise configuration_failure(
                field="DB_PORT", reason="must be an integer"
            ) from None
        if not 1 <= port <= 65535:
            raise configuration_failure(
                field="DB_PORT", reason="must be between 1 and 65535"
            )
        credentials = quote(str(user), safe="")
        if (password := values.get("DB_PASSWORD")) is not None:
            credentials += f":{quote(str(password), safe='')}"
        host = values.get("DB_HOST", "localhost")
        return (
            f"postgresql://{credentials}@{host}:{port}/{quote(str(database), safe='')}"
        )


class ApiSettings(SettingsModel):
    cors_origins: tuple[str, ...] = Field(
        default=("http://localhost:5173", "http://127.0.0.1:5173"),
        validation_alias="CORS_ORIGINS",
    )
    cors_origin_regex: str | None = Field(
        default=None, validation_alias="CORS_ORIGIN_REGEX"
    )

    @field_validator("cors_origins", mode="before")
    @classmethod
    def split_origins(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        origins = tuple(
            origin.strip() for origin in value.split(",") if origin.strip() != ""
        )
        if len(origins) == 0:
            raise ValueError("must contain at least one origin")
        return origins

    @field_validator("cors_origin_regex")
    @classmethod
    def validate_regex(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                re.compile(value)
            except re.error:
                raise ValueError("must be a valid regular expression") from None
        return value


class LoggingSettings(SettingsModel):
    level: LogLevel = Field(default=LogLevel.INFO, validation_alias="LOG_LEVEL")
    format: LogFormat = Field(default=LogFormat.JSON, validation_alias="LOG_FORMAT")
    environment: AppEnvironment | None = Field(default=None, validation_alias="ENV")
    release: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{40}$", validation_alias="GIT_COMMIT_SHA"
    )
    limits: RecordLimits = Field(default_factory=RecordLimits)

    @property
    def enabled(self) -> bool:
        return self.environment not in (AppEnvironment.NONPROD, AppEnvironment.PROD)

    @field_validator("level", mode="before")
    @classmethod
    def parse_level(cls, value: object) -> object:
        if isinstance(value, str):
            if value.upper() not in LogLevel.__members__:
                choices = ", ".join(LogLevel.__members__)
                raise ValueError(f"must be one of {choices}")
            return LogLevel[value.upper()]
        return value

    @field_validator("format", "environment", mode="before")
    @classmethod
    def lowercase_choice(cls, value: object) -> object:
        return value.lower() if isinstance(value, str) else value


class TelemetrySettings(SettingsModel):
    connection_string: SecretStr | None = Field(
        default=None,
        repr=False,
        validation_alias="APPLICATIONINSIGHTS_CONNECTION_STRING",
    )

    @field_validator("connection_string")
    @classmethod
    def validate_connection_string(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            keys = {
                part.split("=", 1)[0].strip().lower()
                for part in value.get_secret_value().split(";")
                if "=" in part
            }
            if "instrumentationkey" not in keys:
                raise ValueError("must contain an InstrumentationKey")
        return value

    @property
    def enabled(self) -> bool:
        return self.connection_string is not None


class IngestionSettings(SettingsModel):
    data_dir: Path | None = Field(default=None, validation_alias="TRADEVALUE_DATA_DIR")
    blob_url: SecretStr | None = Field(
        default=None, repr=False, validation_alias="TRADEVALUE_DATA_BLOB_URL"
    )

    @field_validator("blob_url")
    @classmethod
    def validate_blob_url(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            parts = urlsplit(value.get_secret_value())
            if (
                parts.scheme != "https"
                or parts.netloc == ""
                or parts.path.strip("/") == ""
            ):
                raise ValueError("must be an https blob container URL")
        return value


class AhlFeedSettings(SettingsModel):
    feed_key: SecretStr | None = Field(
        default=None, repr=False, validation_alias="AHL_FEED_KEY"
    )
    season_id: str | None = Field(default=None, validation_alias="AHL_SEASON_ID")


class MlPathSettings(SettingsModel):
    model_dir: Path | None = Field(
        default=None, validation_alias="TRADEVALUE_MODEL_DIR"
    )
    evaluation_dir: Path | None = Field(
        default=None, validation_alias="TRADEVALUE_EVALUATION_DIR"
    )


type EnvironmentSnapshot = tuple[tuple[str, str], ...]


@dataclass(slots=True, kw_only=True, frozen=True)
class DatabaseEnvironment:
    values: EnvironmentSnapshot = field(repr=False)


def load_environment(*, env_file: Path | None = None) -> dict[str, str]:
    from dotenv.main import DotEnv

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


def get_api_settings(values: Mapping[str, str] | None = None) -> ApiSettings:
    values = load_environment() if values is None else values
    try:
        return ApiSettings.model_validate(values)
    except ValidationError as error:
        raise configuration_error(error) from None


def get_database_settings(values: Mapping[str, str] | None = None) -> DatabaseSettings:
    values = load_environment() if values is None else values
    try:
        return DatabaseSettings.model_validate(values)
    except ValidationError as error:
        raise configuration_error(error) from None
