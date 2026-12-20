"""Stamp a database onto the baseline revision when its catalog matches the baseline."""

import argparse
import logging
import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from alembic.config import Config
from alembic.script import ScriptDirectory
from app.shared.cleanup import complete_cleanup
from app.shared.cli import ExitCode
from app.shared.environment import resolve_database_url
from app.shared.observability.domain import (
    CommandOutcome,
    InvocationContext,
    read_logging_settings,
)
from app.shared.observability.errors import LoggingSettingsError
from app.shared.observability.services import (
    configure_logging,
    configure_command_exceptions,
    finish_command,
    start_command,
)
from sqlalchemy import create_engine, text

try:
    from backend.database.catalog_diff import (
        ALEMBIC_CONFIG,
        ROOT,
        CommandOptions,
        build_parser as build_catalog_diff_parser,
        build_scratch_catalog,
        diff_catalogs,
        find_option_error,
        identify_database,
        read_catalog,
    )
except ModuleNotFoundError:  # run as a script, where only this directory is importable
    from catalog_diff import (
        ALEMBIC_CONFIG,
        ROOT,
        CommandOptions,
        build_parser as build_catalog_diff_parser,
        build_scratch_catalog,
        diff_catalogs,
        find_option_error,
        identify_database,
        read_catalog,
    )


class StampError(RuntimeError):
    def __init__(self, *, returncode: int, stderr: str) -> None:
        super().__init__(f"alembic stamp exited {returncode}: {stderr[-2000:]}")
        self.returncode = returncode


@dataclass(slots=True, kw_only=True, frozen=True)
class StampOptions:
    catalog: CommandOptions
    dry_run: bool


logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = build_catalog_diff_parser()
    parser.description = __doc__
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="diff the target and report the revision it would be stamped to",
    )
    return parser


def read_baseline_revision() -> str:
    head = ScriptDirectory.from_config(Config(str(ALEMBIC_CONFIG))).get_current_head()
    if head is None:
        raise RuntimeError("the migration scripts have no baseline revision")
    return head


def read_stamped_revisions(database_url: str) -> list[str]:
    engine = create_engine(database_url, pool_pre_ping=True)
    primary: BaseException | None = None
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            if connection.scalar(text("SELECT to_regclass('public.alembic_version')")):
                rows = connection.execute(
                    text("SELECT version_num FROM public.alembic_version")
                )
                return [str(row[0]) for row in rows]
            return []
    except BaseException as failure:
        primary = failure
        raise
    finally:
        complete_cleanup((engine.dispose,), primary)


def stamp_database(target_url: str, revision: str) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ALEMBIC_CONFIG),
            "stamp",
            revision,
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "DATABASE_URL": target_url,
            "DEV_DATABASE_URL": target_url,
            "TEST_DATABASE_URL": target_url,
            "ENV": "dev",
            "TRADEVALUE_ENV_FILE": os.devnull,
        },
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        raise StampError(returncode=result.returncode, stderr=result.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    values = vars(parser.parse_args(argv))
    dry_run = values.pop("dry_run")
    options = StampOptions(catalog=CommandOptions(**values), dry_run=dry_run)
    option_error = find_option_error(options.catalog)
    if option_error is not None:
        parser.error(option_error)
    try:
        settings = read_logging_settings(os.environ)
    except LoggingSettingsError as error:
        parser.error(str(error))
    configure_logging(settings)
    context = start_command("stamp_baseline")
    configure_command_exceptions(context)
    try:
        result = execute_command(options, context=context)
    except Exception:
        logger.exception(
            "Command failed", extra=context.fields | {"event": "command.failed"}
        )
        finish_command(context, CommandOutcome.FAILED)
        return ExitCode.FAILURE
    finish_command(
        context,
        CommandOutcome.COMPLETED
        if result == ExitCode.SUCCESS
        else CommandOutcome.FAILED,
    )
    return result


def execute_command(
    options: StampOptions, *, context: InvocationContext | None = None
) -> int:
    target_url = options.catalog.target_url or resolve_database_url()
    fields = {} if context is None else context.fields
    if identify_database(target_url) == identify_database(options.catalog.scratch_url):
        logger.error(
            "the scratch database must differ from the target database",
            extra=fields | {"event": "command.verification_failed"},
        )
        return ExitCode.INCOMPLETE
    expected = build_scratch_catalog(options.catalog.scratch_url)
    differences = diff_catalogs(expected, read_catalog(target_url))
    if differences:
        print("\n".join(differences))
        print("not stamped: the target differs from the baseline")
        return ExitCode.FAILURE
    stamped = read_stamped_revisions(target_url)
    if stamped:
        print(
            "not stamped: the target already holds an alembic_version row "
            f"({', '.join(stamped)})"
        )
        return ExitCode.FAILURE
    revision = read_baseline_revision()
    if options.dry_run:
        print(f"dry run: would stamp {revision}")
        return ExitCode.SUCCESS
    stamp_database(target_url, revision)
    print(f"stamped {revision}")
    return ExitCode.SUCCESS


if __name__ == "__main__":
    raise SystemExit(main())
