"""Compare a target database with a scratch database built from the baseline revision."""

import argparse
import logging
import os
import subprocess
import sys
from collections.abc import Sequence
from functools import partial
from dataclasses import dataclass, fields
from pathlib import Path

from app.util.cleanup import complete_cleanup
from app.util.cli import ExitCode, run_command
from app.util.environment import (
    child_environment,
    load_logging_settings,
    resolve_database_url,
    snapshot_environment,
)
from app.util.observability.domain import (
    CommandOutcome,
    InvocationContext,
)
from app.util.observability.services import (
    configure_logging,
    configure_command_exceptions,
    finish_command,
    start_command,
)
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, DBAPIError

ROOT = Path(__file__).parents[2]
ALEMBIC_CONFIG = ROOT.joinpath("backend", "alembic.ini")
SCRATCH_PREFIX = "tradevalue_test"
# Must equal `revision` in backend/src/app/db/migrations/versions/20261220_0001_baseline.py.
BASELINE_REVISION = "20261220_0001"

type Row = tuple[str, ...]

CATALOG_QUERIES = {
    "tables": """
        SELECT c.relname
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
          AND c.relname <> 'alembic_version'
    """,
    "columns": """
        SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
               a.attnotnull::text, pg_get_expr(d.adbin, d.adrelid),
               a.attidentity::text, a.attgenerated::text
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
          AND c.relname <> 'alembic_version'
          AND a.attnum > 0 AND NOT a.attisdropped
    """,
    "constraints": """
        SELECT c.relname, con.conname, con.contype::text,
               pg_get_constraintdef(con.oid, true)
        FROM pg_constraint con
        JOIN pg_class c ON c.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname <> 'alembic_version'
    """,
    "indexes": """
        SELECT tablename, indexname, indexdef
        FROM pg_indexes
        WHERE schemaname = 'public' AND tablename <> 'alembic_version'
    """,
    "enums": """
        SELECT t.typname,
               (row_number() OVER (PARTITION BY t.typname
                                   ORDER BY e.enumsortorder))::text,
               e.enumlabel
        FROM pg_type t
        JOIN pg_enum e ON e.enumtypid = t.oid
        JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE n.nspname = 'public'
    """,
    "views": """
        SELECT viewname, definition
        FROM pg_views
        WHERE schemaname = 'public'
    """,
    "functions": """
        SELECT p.proname, pg_get_function_identity_arguments(p.oid),
               pg_get_functiondef(p.oid)
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.prokind IN ('f', 'p')
          AND NOT EXISTS (
              SELECT 1 FROM pg_depend d
              WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid
                AND d.deptype = 'e'
          )
    """,
    "triggers": """
        SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid, true)
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND NOT t.tgisinternal
          AND c.relname <> 'alembic_version'
    """,
    "sequences": """
        SELECT c.relname, format_type(s.seqtypid, NULL), s.seqstart::text,
               s.seqincrement::text,
               (SELECT o.relname || '.' || a.attname
                FROM pg_depend d
                JOIN pg_class o ON o.oid = d.refobjid
                JOIN pg_attribute a
                  ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
                WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
                  AND d.refclassid = 'pg_class'::regclass
                  AND d.deptype IN ('a', 'i')
                LIMIT 1)
        FROM pg_sequence s
        JOIN pg_class c ON c.oid = s.seqrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
    """,
    "comments": """
        SELECT 'table', c.relname, '', obj_description(c.oid, 'pg_class')
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
          AND c.relname <> 'alembic_version'
          AND obj_description(c.oid, 'pg_class') IS NOT NULL
        UNION ALL
        SELECT 'column', c.relname, a.attname, col_description(c.oid, a.attnum)
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
          AND c.relname <> 'alembic_version'
          AND a.attnum > 0 AND NOT a.attisdropped
          AND col_description(c.oid, a.attnum) IS NOT NULL
    """,
    "data_sources": """
        SELECT id, code, display_name, base_url FROM data_sources
    """,
    "seasons": """
        SELECT start_year, end_year, label, regular_start_date,
               regular_end_date, salary_cap_cents
        FROM seasons
    """,
}


@dataclass(slots=True, kw_only=True, frozen=True)
class Catalog:
    tables: tuple[Row, ...]
    columns: tuple[Row, ...]
    constraints: tuple[Row, ...]
    indexes: tuple[Row, ...]
    enums: tuple[Row, ...]
    views: tuple[Row, ...]
    functions: tuple[Row, ...]
    triggers: tuple[Row, ...]
    sequences: tuple[Row, ...]
    comments: tuple[Row, ...]
    data_sources: tuple[Row, ...]
    seasons: tuple[Row, ...]


class ScratchMigrationError(RuntimeError):
    def __init__(self, *, returncode: int, stderr: str) -> None:
        super().__init__(
            f"baseline migration of the scratch database exited {returncode}: "
            f"{stderr[-2000:]}"
        )
        self.returncode = returncode


def render_row(row: Sequence[object]) -> Row:
    return tuple("NULL" if value is None else str(value) for value in row)


def capture_catalog(connection: Connection) -> Catalog:
    connection.execute(text("SET TRANSACTION READ ONLY"))
    return Catalog(
        **{
            name: tuple(
                sorted(render_row(row) for row in connection.execute(text(query)))
            )
            for name, query in CATALOG_QUERIES.items()
        }
    )


def diff_catalogs(expected: Catalog, actual: Catalog) -> list[str]:
    differences: list[str] = []
    for field in fields(Catalog):
        wanted = set(getattr(expected, field.name))
        found = set(getattr(actual, field.name))
        differences.extend(
            f"{field.name}: missing from target: {row}"
            for row in sorted(wanted - found)
        )
        differences.extend(
            f"{field.name}: unexpected in target: {row}"
            for row in sorted(found - wanted)
        )
    return differences


def read_catalog(database_url: str) -> Catalog:
    engine = create_engine(database_url, pool_pre_ping=True)
    primary: BaseException | None = None
    try:
        with engine.connect() as connection:
            return capture_catalog(connection)
    except BaseException as failure:
        primary = failure
        raise
    finally:
        complete_cleanup((engine.dispose,), primary)


def reset_scratch_schema(scratch_url: str) -> None:
    engine = create_engine(scratch_url, isolation_level="AUTOCOMMIT")
    primary: BaseException | None = None
    try:
        with engine.connect() as connection:
            connection.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            connection.execute(text("CREATE SCHEMA public"))
    except BaseException as failure:
        primary = failure
        raise
    finally:
        complete_cleanup((engine.dispose,), primary)


def migrate_scratch(scratch_url: str) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ALEMBIC_CONFIG),
            "upgrade",
            BASELINE_REVISION,
        ],
        cwd=ROOT,
        env=child_environment(
            {
                "DATABASE_URL": scratch_url,
                "DEV_DATABASE_URL": scratch_url,
                "TEST_DATABASE_URL": scratch_url,
                "ENV": "dev",
                "TRADEVALUE_ENV_FILE": os.devnull,
            }
        ),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        raise ScratchMigrationError(returncode=result.returncode, stderr=result.stderr)


def build_scratch_catalog(scratch_url: str) -> Catalog:
    reset_scratch_schema(scratch_url)
    migrate_scratch(scratch_url)
    return read_catalog(scratch_url)


@dataclass(slots=True, kw_only=True, frozen=True)
class CommandOptions:
    target_url: str | None
    scratch_url: str
    scratch_ok_to_drop: bool


logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--target-url",
        help="database to compare (default: DATABASE_URL or TEST_DATABASE_URL)",
    )
    parser.add_argument(
        "--scratch-url",
        required=True,
        help=(
            "database rebuilt from the baseline revision; its public schema is "
            f"dropped, so its name must start with {SCRATCH_PREFIX}"
        ),
    )
    parser.add_argument(
        "--scratch-ok-to-drop",
        action="store_true",
        help=f"allow a scratch database whose name does not start with {SCRATCH_PREFIX}",
    )
    return parser


def identify_database(url: str) -> tuple[str | None, int | None, str | None]:
    parsed = make_url(url)
    return parsed.host, parsed.port, parsed.database


class IdentityUnreadableError(Exception):
    """The cluster system identifier of a database could not be read."""


def read_database_identity(database_url: str) -> tuple[str | None, ...]:
    engine = create_engine(database_url, pool_pre_ping=True)
    primary: BaseException | None = None
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            name = connection.execute(text("SELECT current_database()")).scalar()
            try:
                cluster = connection.execute(
                    text("SELECT system_identifier::text FROM pg_control_system()")
                ).scalar()
            except DBAPIError as error:
                raise IdentityUnreadableError(
                    "cannot read the cluster system identifier"
                ) from error
            if cluster is None:
                raise IdentityUnreadableError("the cluster system identifier is empty")
            return ("cluster", cluster, name)
    except BaseException as failure:
        primary = failure
        raise
    finally:
        complete_cleanup((engine.dispose,), primary)


def scratch_is_target(target_url: str, scratch_url: str) -> bool:
    """Whether both URLs may name one database; call before any write to the scratch.

    A pair whose identity cannot be proven different counts as the same database.
    """
    if identify_database(target_url) == identify_database(scratch_url):
        return True
    try:
        return read_database_identity(target_url) == read_database_identity(scratch_url)
    except (IdentityUnreadableError, DBAPIError):
        logger.error(
            "cannot prove the scratch database is not the target",
            extra={"event": "command.verification_failed"},
        )
        return True


def find_option_error(options: CommandOptions) -> str | None:
    try:
        scratch_database = make_url(options.scratch_url).database
    except (ArgumentError, ValueError):
        return "--scratch-url is not a valid database URL"
    if scratch_database is None:
        return "--scratch-url must name a database"
    if not (scratch_database.startswith(SCRATCH_PREFIX) or options.scratch_ok_to_drop):
        return (
            f"--scratch-url database must start with {SCRATCH_PREFIX} "
            "or be confirmed with --scratch-ok-to-drop"
        )
    return None


def find_target_error(target_url: str) -> str | None:
    try:
        make_url(target_url)
    except (ArgumentError, ValueError):
        return "the target database URL is not a valid database URL"
    return None


def run(argv: Sequence[str] | None) -> int:
    parser = build_parser()
    options = CommandOptions(**vars(parser.parse_args(argv)))
    option_error = find_option_error(options)
    if option_error is not None:
        parser.error(option_error)
    values = snapshot_environment()
    target_url = options.target_url or resolve_database_url(values)
    target_error = find_target_error(target_url)
    if target_error is not None:
        parser.error(target_error)
    settings = load_logging_settings(values)
    configure_logging(settings)
    context = start_command("catalog_diff")
    configure_command_exceptions(context)
    try:
        result = execute_command(options, target_url, context=context)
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
    options: CommandOptions,
    target_url: str,
    *,
    context: InvocationContext | None = None,
) -> int:
    if scratch_is_target(target_url, options.scratch_url):
        logger.error(
            "the scratch database must differ from the target database",
            extra=({} if context is None else context.fields)
            | {"event": "command.verification_failed"},
        )
        return ExitCode.INCOMPLETE
    expected = build_scratch_catalog(options.scratch_url)
    differences = diff_catalogs(expected, read_catalog(target_url))
    if not differences:
        print("no differences")
        return ExitCode.SUCCESS
    print("\n".join(differences))
    return ExitCode.FAILURE


def main(argv: Sequence[str] | None = None) -> int:
    return run_command(partial(run, argv))


if __name__ == "__main__":
    raise SystemExit(main())
