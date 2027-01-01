"""Frozen pydantic settings models built only from the mapping they are given."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import IntEnum, StrEnum, auto
from pathlib import Path
import re
from typing import ClassVar, Self
from urllib.parse import quote, urlsplit

from pydantic import (
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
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


class StorageBackend(StrEnum):
    LOCAL = auto()
    BLOB = auto()


@dataclass(slots=True, kw_only=True, frozen=True)
class RecordLimits:
    record_bytes: int = 8192
    string_characters: int = 256
    stack_frames: int = 12
    exception_depth: int = 4


class ConfigurationError(RuntimeError):
    def __init__(
        self,
        *,
        field: str,
        reason: str,
        others: tuple[tuple[str, str], ...] = (),
    ) -> None:
        failures = ((field, reason), *others)
        super().__init__("; ".join(f"{name} {why}" for name, why in failures))
        self.field = field
        self.reason = reason
        self.others = others


class AppEnvironment(StrEnum):
    DEV = auto()
    NONPROD = auto()
    PROD = auto()


def configuration_failure(*, field: str, reason: str) -> PydanticCustomError:
    return PydanticCustomError(
        "configuration", "{field} {reason}", {"field": field, "reason": reason}
    )


def configuration_error(error: ValidationError) -> ConfigurationError:
    failures: list[tuple[str, str]] = []
    for entry in error.errors(include_input=False, include_url=False):
        context = entry.get("ctx", {})
        if entry["type"] == "configuration":
            failures.append((context["field"], context["reason"]))
            continue
        reason = str(context["error"]) if "error" in context else entry["msg"]
        names = [part for part in reversed(entry["loc"]) if isinstance(part, str)]
        field = names[0] if names else "settings"
        failures.append((field, reason))
    (first_field, first_reason), *others = failures
    return ConfigurationError(
        field=first_field, reason=first_reason, others=tuple(others)
    )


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


class DatabaseParts(SettingsModel):
    verbatim_keys: ClassVar[frozenset[str]] = frozenset({"DB_PASSWORD"})

    user: str = Field(validation_alias="DB_USER")
    name: str = Field(validation_alias="DB_NAME")
    host: str = Field(default="localhost", validation_alias="DB_HOST")
    port: int = Field(default=5432, ge=1, le=65535, validation_alias="DB_PORT")
    password: SecretStr | None = Field(
        default=None, repr=False, validation_alias="DB_PASSWORD"
    )


def assemble_database_url(parts: DatabaseParts) -> SecretStr:
    credentials = quote(parts.user, safe="")
    if parts.password is not None:
        credentials += f":{quote(parts.password.get_secret_value(), safe='')}"
    database = quote(parts.name, safe="")
    return SecretStr(f"postgresql://{credentials}@{parts.host}:{parts.port}/{database}")


NO_DATABASE_URL = SecretStr("")
DATABASE_PART_KEYS = frozenset(
    {"DB_USER", "DB_NAME", "DB_HOST", "DB_PORT", "DB_PASSWORD"}
)
SCOPED_URL_KEYS = {
    "dev": "DEV_DATABASE_URL",
    "nonprod": "NONPROD_DATABASE_URL",
    "prod": "PROD_DATABASE_URL",
}


class DatabaseSettings(SettingsModel):
    verbatim_keys: ClassVar[frozenset[str]] = frozenset({"DB_PASSWORD"})

    environment: AppEnvironment = Field(validation_alias="ENV")
    dev_database_url: SecretStr | None = Field(
        default=None, repr=False, exclude=True, validation_alias="DEV_DATABASE_URL"
    )
    nonprod_database_url: SecretStr | None = Field(
        default=None,
        repr=False,
        exclude=True,
        validation_alias="NONPROD_DATABASE_URL",
    )
    prod_database_url: SecretStr | None = Field(
        default=None, repr=False, exclude=True, validation_alias="PROD_DATABASE_URL"
    )
    part_inputs: tuple[tuple[str, object], ...] = Field(
        default=(), repr=False, exclude=True
    )
    database_url: SecretStr = Field(
        default=NO_DATABASE_URL,
        validate_default=True,
        validation_alias="DATABASE_URL",
        repr=False,
    )
    connect_timeout_seconds: int = Field(
        default=10, ge=1, validation_alias="DB_CONNECT_TIMEOUT"
    )
    pool_size: int = Field(default=2, ge=1, validation_alias="DB_POOL_SIZE")
    max_overflow: int = Field(default=3, ge=0, validation_alias="DB_MAX_OVERFLOW")
    pool_recycle_seconds: int = Field(
        default=300, ge=1, validation_alias="DB_POOL_RECYCLE_SECONDS"
    )
    cleanup_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        allow_inf_nan=False,
        validation_alias="DB_CLEANUP_TIMEOUT_SECONDS",
    )

    @field_validator("environment", mode="before")
    @classmethod
    def normalize_environment(cls, value: object) -> object:
        return value.lower() if isinstance(value, str) else value

    @classmethod
    def resolve_inputs(cls, values: dict[str, object]) -> dict[str, object]:
        if cls.url_supplied(values):
            return values
        parts = tuple(
            (key, cls.guard_secret(key, values[key]))
            for key in sorted(DATABASE_PART_KEYS & values.keys())
        )
        return {**values, "part_inputs": parts}

    @classmethod
    def guard_secret(cls, key: str, value: object) -> object:
        if key == "DB_PASSWORD" and isinstance(value, str):
            return SecretStr(value)
        return value

    @classmethod
    def url_supplied(cls, values: dict[str, object]) -> bool:
        if values.get("DATABASE_URL") not in (None, ""):
            return True
        environment = values.get("ENV")
        if not isinstance(environment, str):
            return False
        scoped = SCOPED_URL_KEYS.get(environment.lower())
        return scoped is not None and values.get(scoped) is not None

    @field_validator("database_url", mode="before")
    @classmethod
    def select_database_url(cls, value: object, info: ValidationInfo) -> object:
        environment = info.data.get("environment")
        if environment is None:
            return value
        scoped_urls = {
            AppEnvironment.DEV: info.data.get("dev_database_url"),
            AppEnvironment.NONPROD: info.data.get("nonprod_database_url"),
            AppEnvironment.PROD: info.data.get("prod_database_url"),
        }
        if (scoped := scoped_urls[environment]) is not None:
            return scoped
        if value != NO_DATABASE_URL:
            return value
        if environment is not AppEnvironment.DEV:
            scoped_name = f"{environment.value.upper()}_DATABASE_URL"
            raise configuration_failure(
                field=scoped_name,
                reason=f"or DATABASE_URL is required for ENV={environment.value}",
            )
        return assemble_database_url(
            DatabaseParts.model_validate(dict(info.data["part_inputs"]))
        )

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr, info: ValidationInfo) -> SecretStr:
        from sqlalchemy.engine import make_url
        from sqlalchemy.exc import ArgumentError

        if value == NO_DATABASE_URL:
            return value
        try:
            make_url(value.get_secret_value())
        except (ArgumentError, ValueError):
            environment = info.data.get("environment")
            scoped = (
                SCOPED_URL_KEYS[environment.value]
                if environment is not None
                and info.data.get(f"{environment.value}_database_url") is not None
                else "DATABASE_URL"
            )
            raise configuration_failure(
                field=scoped, reason="must be a valid database URL"
            ) from None
        return value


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


class StorageSettings(SettingsModel):
    backend: StorageBackend = Field(
        default=StorageBackend.LOCAL, validation_alias="TRADEVALUE_STORAGE_BACKEND"
    )
    local_root: Path | None = Field(
        default=None, validation_alias="TRADEVALUE_STORAGE_ROOT"
    )
    account_url: str | None = Field(
        default=None, validation_alias="TRADEVALUE_STORAGE_ACCOUNT_URL"
    )
    connection_string: SecretStr | None = Field(
        default=None,
        repr=False,
        validation_alias="TRADEVALUE_STORAGE_CONNECTION_STRING",
    )
    ingestion_container: str = Field(
        default="ingestion-data",
        validation_alias="TRADEVALUE_STORAGE_INGESTION_CONTAINER",
    )
    ml_container: str = Field(
        default="ml-artifacts", validation_alias="TRADEVALUE_STORAGE_ML_CONTAINER"
    )

    @field_validator("account_url")
    @classmethod
    def validate_account_url(cls, value: str | None) -> str | None:
        if value is None:
            return value
        message = "must be an https storage account URL"
        try:
            parts = urlsplit(value)
        except ValueError:
            raise ValueError(message) from None
        if (
            parts.scheme != "https"
            or parts.hostname is None
            or "@" in parts.netloc
            or parts.query != ""
            or parts.fragment != ""
        ):
            raise ValueError(message)
        return value

    @model_validator(mode="after")
    def require_backend_settings(self) -> Self:
        if self.backend is StorageBackend.LOCAL:
            if self.local_root is None:
                raise configuration_failure(
                    field="TRADEVALUE_STORAGE_ROOT",
                    reason="is required for the local storage backend",
                )
        elif (self.account_url is None) == (self.connection_string is None):
            raise configuration_failure(
                field=(
                    "TRADEVALUE_STORAGE_ACCOUNT_URL or "
                    "TRADEVALUE_STORAGE_CONNECTION_STRING"
                ),
                reason="must be set, and only one of them, for the blob backend",
            )
        return self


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
