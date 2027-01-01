"""Shared command exit meanings and argument validation errors."""

from collections.abc import Callable
from enum import IntEnum
import sys
from typing import TextIO

from app.util.config import ConfigurationError


class ExitCode(IntEnum):
    SUCCESS = 0
    FAILURE = 1
    INCOMPLETE = 2
    FRAMEWORK_FAILURE = 255


class CommandOptionError(ValueError):
    def __init__(self, *, option: str, requirement: str) -> None:
        super().__init__(f"{option} {requirement}")
        self.option = option
        self.requirement = requirement


def handle_configuration_error(
    error: ConfigurationError, *, stream: TextIO
) -> ExitCode:
    stream.write(f"{error}\n")
    return ExitCode.INCOMPLETE


def run_command(command: Callable[[], int], *, stream: TextIO | None = None) -> int:
    try:
        return command()
    except ConfigurationError as error:
        return handle_configuration_error(
            error, stream=sys.stderr if stream is None else stream
        )
