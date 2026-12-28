"""Run the complete schema-native ingestion pipeline."""

import argparse
import json
import logging
from collections.abc import Sequence
from functools import partial

from app.db.database import init_db
from app.ingestor.ingestion import run_all
from app.ingestor.derived.roster_status.populate_roster_status import (
    sync_roster_status,
)
from app.ingestor.derived.roster_status.errors import (
    IncompleteRosterFeedError,
)
from app.ingestor.pipeline.errors import MoneyPuckRefreshFailed
from app.util.cli import ExitCode, run_command
from app.util.environment import (
    load_logging_settings,
    load_telemetry_settings,
    snapshot_environment,
)
from app.util.observability.domain import CommandOutcome
from app.util.observability.services import (
    configure_logging,
    start_command,
    configure_command_exceptions,
    finish_command,
)
from app.util.observability.telemetry import configure_telemetry
from app.ingestor.pipeline.tracking.services import build_ingestion_context

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(description=__doc__)


def run(argv: Sequence[str] | None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    environment = snapshot_environment()
    settings = load_logging_settings(environment)
    telemetry_settings = load_telemetry_settings(environment)
    configure_logging(settings)
    # stderr delivery is off in nonprod and prod, so Application Insights is the
    # only place a deployed run's logs land. Shut it down to flush the last batch.
    telemetry = configure_telemetry(
        settings, telemetry_settings, service_name="tradevalue-ingestion"
    )
    try:
        return run_ingestion()
    finally:
        if telemetry is not None:
            telemetry.shutdown()


def run_ingestion() -> int:
    context = start_command("ingestion")
    configure_command_exceptions(context)
    moneypuck_failure: MoneyPuckRefreshFailed | None = None
    try:
        try:
            summary = run_all(context=context)
        except MoneyPuckRefreshFailed as error:
            moneypuck_failure = error
            summary = error.results
        init_db()
        sync_roster_status(
            context=build_ingestion_context(
                context, source="nhl", stage="populate_roster_status"
            )
        )
    except Exception as error:
        incomplete = isinstance(error, IncompleteRosterFeedError)
        logger.exception(
            "Ingestion refused an incomplete roster feed"
            if incomplete
            else "Ingestion failed",
            extra=context.fields | {"event": "command.failed"},
        )
        finish_command(
            context, CommandOutcome.INCOMPLETE if incomplete else CommandOutcome.FAILED
        )
        return ExitCode.INCOMPLETE if incomplete else ExitCode.FAILURE

    print(json.dumps(summary, indent=2, sort_keys=True))
    if moneypuck_failure is not None:
        logger.error(
            "Ingestion failed",
            exc_info=moneypuck_failure,
            extra=context.fields | {"event": "command.failed"},
        )
        finish_command(context, CommandOutcome.FAILED)
        return ExitCode.FAILURE
    finish_command(context, CommandOutcome.COMPLETED)
    return ExitCode.SUCCESS


def main(argv: Sequence[str] | None = None) -> int:
    return run_command(partial(run, argv))


if __name__ == "__main__":
    raise SystemExit(main())
