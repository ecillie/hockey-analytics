"""The shared handler maps configuration errors to exit code 2 naming the field."""

from io import StringIO

import pytest

from app.util.cli import ExitCode, handle_configuration_error, run_command
from app.util.config import ConfigurationError


def _succeed() -> int:
    return 7


def _bad_config() -> int:
    raise ConfigurationError(field="DATABASE_URL", reason="is required")


def _other_failure() -> int:
    raise ValueError("boom")


def test_handler_writes_field_and_reason_and_returns_two() -> None:
    stream = StringIO()
    code = handle_configuration_error(
        ConfigurationError(field="LOG_LEVEL", reason="must be a log level"),
        stream=stream,
    )
    assert code == 2
    assert code is ExitCode.INCOMPLETE
    assert stream.getvalue() == "LOG_LEVEL must be a log level\n"


def test_run_command_returns_command_exit_code() -> None:
    stream = StringIO()
    assert run_command(_succeed, stream=stream) == 7
    assert stream.getvalue() == ""


def test_run_command_converts_configuration_error() -> None:
    stream = StringIO()
    assert run_command(_bad_config, stream=stream) == 2
    assert "DATABASE_URL is required" in stream.getvalue()


def test_run_command_defaults_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_command(_bad_config) == 2
    assert "DATABASE_URL is required" in capsys.readouterr().err


def test_run_command_does_not_catch_other_exceptions() -> None:
    with pytest.raises(ValueError, match="boom"):
        run_command(_other_failure, stream=StringIO())
