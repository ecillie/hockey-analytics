"""Immutable diagnostic settings independent of database and environment loading."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum, auto
from time import monotonic_ns
from typing import Literal, Protocol, runtime_checkable
from pydantic import ValidationError

from app.util.config import (
    LogFormat,
    LoggingSettings,
    LogLevel,
    RecordLimits,
    TelemetrySettings,
)
from app.util.observability.errors import (
    LoggingSettingsError,
    TelemetrySettingsError,
)


@runtime_checkable
class DiagnosticContext(Protocol):
    @property
    def fields(self) -> dict[str, object]: ...


class TransactionOutcome(StrEnum):
    STARTED = auto()
    COMMITTED = auto()
    ROLLED_BACK = auto()
    ROLLBACK_FAILED = auto()

    @property
    def level(self) -> LogLevel:
        if self is TransactionOutcome.STARTED:
            return LogLevel.DEBUG
        if self is TransactionOutcome.ROLLBACK_FAILED:
            return LogLevel.WARNING
        return LogLevel.INFO

    @property
    def event(self) -> str:
        return f"transaction.{self.value}"


class RequestOutcome(StrEnum):
    COMPLETED = auto()
    INCOMPLETE = auto()
    FAILED = auto()
    CANCELLED = auto()


class CommandOutcome(StrEnum):
    COMPLETED = auto()
    FAILED = auto()
    INCOMPLETE = auto()
    CANCELLED = auto()


@dataclass(slots=True, kw_only=True, frozen=True)
class InvocationContext:
    invocation_id: str
    source: str
    started_ns: int

    @property
    def fields(self) -> dict[str, object]:
        return {"invocation_id": self.invocation_id, "source": self.source}

    @property
    def duration_ms(self) -> float:
        return (monotonic_ns() - self.started_ns) / 1_000_000


@dataclass(slots=True, kw_only=True, frozen=True)
class RequestContext:
    request_id: str
    started_ns: int

    @property
    def duration_ms(self) -> float:
        return (monotonic_ns() - self.started_ns) / 1_000_000


type FailedRequestOutcome = Literal[RequestOutcome.FAILED, RequestOutcome.CANCELLED]


@dataclass(slots=True, kw_only=True, frozen=True)
class RequestFailure:
    request_id: str
    method: str
    route: str | None
    status: int | None
    duration_ms: float
    outcome: FailedRequestOutcome
    reported: bool = False

    @property
    def level(self) -> LogLevel:
        return (
            LogLevel.DEBUG
            if self.outcome is RequestOutcome.CANCELLED
            else LogLevel.ERROR
        )

    @property
    def event(self) -> str:
        return (
            "request.cancelled"
            if self.outcome is RequestOutcome.CANCELLED
            else "request.failed"
        )

    @property
    def fields(self) -> dict[str, object]:
        values: dict[str, object] = {
            "request_id": self.request_id,
            "method": self.method,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "outcome": self.outcome.value,
        }
        if self.route is not None:
            values["route"] = self.route
        return values


def read_telemetry_settings(values: Mapping[str, str]) -> TelemetrySettings:
    try:
        return TelemetrySettings.model_validate(values)
    except ValidationError:
        raise TelemetrySettingsError(
            field="APPLICATIONINSIGHTS_CONNECTION_STRING"
        ) from None


def read_logging_settings(values: Mapping[str, str]) -> LoggingSettings:
    try:
        return LoggingSettings.model_validate(values)
    except ValidationError as error:
        field = str(error.errors()[0]["loc"][0])
        choices = {
            "LOG_LEVEL": ", ".join(LogLevel.__members__),
            "LOG_FORMAT": "json, text",
            "ENV": "dev, nonprod, prod",
            "GIT_COMMIT_SHA": "a 40-character lowercase hexadecimal commit SHA",
        }
        raise LoggingSettingsError(
            field=field, choices=choices.get(field, "valid values")
        ) from None


__all__ = (
    "LogFormat",
    "LogLevel",
    "LoggingSettings",
    "RecordLimits",
    "TelemetrySettings",
)
