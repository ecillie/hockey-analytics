"""Skater training command and public compatibility exports."""

from ml.training.services import (
    build_training_data as build_training_data,
    build_model as build_model,
    evaluate_training_split as evaluate_training_split,
    train_model as train_model,
    train_skater_model as train_skater_model,
)
from ml.training.domain import (
    TrainingResult as TrainingResult,
)
from ml.domain import (
    CATEGORICAL_FEATURES as CATEGORICAL_FEATURES,
    NUMERIC_FEATURES as NUMERIC_FEATURES,
)

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from app.util.config import ConfigurationError
from app.util.environment import load_logging_settings, load_ml_path_settings
from app.util.cli import ExitCode, handle_configuration_error
from app.util.observability.domain import (
    CommandOutcome,
)
from app.util.observability.services import (
    configure_logging,
    start_command,
    configure_command_exceptions,
    finish_command,
)

from ml.artifacts import ArtifactPaths
from ml.paths import resolve_artifact_directory


evaluate = evaluate_training_split
train = train_skater_model


logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(description="train skater value")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    try:
        settings = load_logging_settings()
        model_dir = load_ml_path_settings().model_dir
    except ConfigurationError as error:
        return handle_configuration_error(error, stream=sys.stderr)
    configure_logging(settings)
    context = start_command("ml.train_skater_value")
    configure_command_exceptions(context)
    try:
        directory = resolve_artifact_directory(model_dir, Path("models"))
        train_skater_model(
            context=context,
            paths=ArtifactPaths(
                model=directory.joinpath("skater_value_model.joblib"),
                metadata=directory.joinpath("skater_value_model_metadata.json"),
            ),
        )
    except Exception:
        logger.exception(
            "Command failed", extra=context.fields | {"event": "command.failed"}
        )
        finish_command(context, CommandOutcome.FAILED)
        return ExitCode.FAILURE
    finish_command(context, CommandOutcome.COMPLETED)
    return ExitCode.SUCCESS


if __name__ == "__main__":
    raise SystemExit(main())
