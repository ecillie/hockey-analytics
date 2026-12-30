"""Command that gap-fills historical NHL contracts from CapSpace.

It previews by default, applies the backfill with ``--apply`` and prints current
coverage with ``--coverage``. The historical and current-contract ingestion
stages live in ``client.py``.
"""

import argparse
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum, auto
from functools import partial

from app.db.database import init_db
from app.ingestor.pipeline.contracts.domain import HistoricalContractOptions
from app.ingestor.pipeline.contracts.policy import find_option_violation
from app.ingestor.pipeline.contracts.repository import (
    load_coverage_report as coverage_report,
)
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import build_ingestion_context
from app.ingestor.sources.capspace.client import (
    run_historical_contracts,
    track_historical_contracts,
)
from app.util.cli import ExitCode, run_command
from app.util.config import ConfigurationError
from app.util.environment import load_logging_settings, load_storage_settings
from app.util.observability.domain import CommandOutcome
from app.util.observability.services import (
    configure_command_exceptions,
    configure_logging,
    finish_command,
    start_command,
)


class HistoricalCommandMode(StrEnum):
    PREVIEW = auto()
    APPLY = auto()
    COVERAGE = auto()


@dataclass(slots=True, kw_only=True, frozen=True)
class HistoricalCommandOptions:
    ingestion: HistoricalContractOptions
    mode: HistoricalCommandMode = HistoricalCommandMode.PREVIEW


logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    defaults = HistoricalContractOptions()
    parser = argparse.ArgumentParser(
        description="Gap-fill historical NHL contracts from CapSpace and CapWages"
    )
    mode = parser.add_mutually_exclusive_group()
    parser.set_defaults(mode=HistoricalCommandMode.PREVIEW)
    mode.add_argument(
        "--dry-run",
        action="store_const",
        dest="mode",
        const=HistoricalCommandMode.PREVIEW,
        help="preview without contract/source-record mutations",
    )
    mode.add_argument(
        "--apply",
        action="store_const",
        dest="mode",
        const=HistoricalCommandMode.APPLY,
        help="persist the backfill",
    )
    mode.add_argument(
        "--coverage",
        action="store_const",
        dest="mode",
        const=HistoricalCommandMode.COVERAGE,
        help="print current historical contract coverage and exit",
    )
    parser.add_argument("--nhl-id")
    parser.add_argument("--player-id", type=int)
    parser.add_argument("--first-season", type=int, default=defaults.first_season)
    parser.add_argument("--last-season", type=int, default=defaults.last_season)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=defaults.workers)
    parser.add_argument(
        "--batch-size",
        type=int,
        default=defaults.batch_size,
        help=f"players fetched and committed per batch (1-{defaults.limits.maximum_batch_size})",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="include players with no missing season and reload unchanged pages",
    )
    return parser


def run(argv: Sequence[str] | None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    options = HistoricalCommandOptions(
        ingestion=HistoricalContractOptions(
            first_season=args.first_season,
            last_season=args.last_season,
            limit=args.limit,
            workers=args.workers,
            batch_size=args.batch_size,
            player_id=args.player_id,
            nhl_id=args.nhl_id,
            force=args.force,
        ),
        mode=args.mode,
    )
    if violation := find_option_violation(options.ingestion):
        parser.error(str(violation))
    settings = load_logging_settings()
    configure_logging(settings)
    context = start_command("historical_contracts")
    configure_command_exceptions(context)
    try:
        summary = execute_historical_command(
            options,
            context=build_ingestion_context(
                context, source="capspace", stage="populate_historical_contracts"
            ),
        )
    except ConfigurationError:
        logger.exception(
            "Historical contract command has a bad setting",
            extra=context.fields | {"event": "command.failed"},
        )
        # run_command prints which setting, and returns the exit code for it.
        finish_command(context, CommandOutcome.FAILED)
        raise
    except Exception:
        logger.exception(
            "Historical contract command failed",
            extra=context.fields | {"event": "command.failed"},
        )
        finish_command(context, CommandOutcome.FAILED)
        return ExitCode.FAILURE
    print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    finish_command(context, CommandOutcome.COMPLETED)
    return ExitCode.SUCCESS


def main(argv: Sequence[str] | None = None) -> int:
    return run_command(partial(run, argv))


def execute_historical_command(
    options: HistoricalCommandOptions,
    *,
    context: IngestionContext | None = None,
) -> Mapping[str, object]:
    if options.mode is HistoricalCommandMode.APPLY:
        # A batch lands its pages after fetching them, so a missing location
        # stops the run here instead.
        load_storage_settings()
    init_db()
    if options.mode is HistoricalCommandMode.COVERAGE:
        return coverage_report(
            first_season=options.ingestion.first_season,
            last_season=options.ingestion.last_season,
        )
    if options.mode is HistoricalCommandMode.APPLY:
        return track_historical_contracts(None, options.ingestion, context=context)
    return run_historical_contracts(
        None, options=options.ingestion, dry_run=True, context=context
    )


if __name__ == "__main__":
    raise SystemExit(main())
