"""Alembic-owned bootstrap; success returns control to the framework."""

from app.util.cli import ExitCode
from app.db.tooling.migrations.services import main


if (exit_code := main()) != ExitCode.SUCCESS:
    raise SystemExit(exit_code)
