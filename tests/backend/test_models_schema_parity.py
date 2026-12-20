import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import CheckConstraint, PrimaryKeyConstraint, UniqueConstraint
from sqlalchemy import create_engine, text

from app.db.models import Base
from app.shared.tests.migrations import (
    ROOT,
    open_migration_database,
    run_command,
)

# Alembic cannot match an index built on an expression: it reports the reflected
# and the declared index as a remove plus an add. Their names are still compared
# below, and the unique COALESCE definition is checked against the database.
EXPRESSION_INDEXES = {"player_team_stints_identity_idx"}
ALEMBIC_CONFIG = ROOT.joinpath("backend", "alembic.ini")


@pytest.mark.unit
def test_models_register_every_table_on_base():
    assert len(Base.metadata.tables) == 19


@pytest.mark.integration
def test_models_match_the_migrated_schema(disposable_database_url):
    with open_migration_database(disposable_database_url) as database_url:
        run_command(
            database_url, "-m", "alembic", "-c", str(ALEMBIC_CONFIG), "upgrade", "head"
        )
        engine = create_engine(database_url)
        try:
            with engine.connect() as connection:
                context = MigrationContext.configure(
                    connection,
                    opts={"compare_type": True, "compare_server_default": True},
                )
                diff = compare_metadata(context, Base.metadata)
                database_checks = set(
                    connection.execute(
                        text(
                            "SELECT conname FROM pg_constraint "
                            "WHERE contype = 'c' AND connamespace = 'public'::regnamespace"
                        )
                    ).scalars()
                )
                expression_definitions = set(
                    connection.execute(
                        text(
                            "SELECT indexdef FROM pg_indexes "
                            "WHERE indexname = ANY(:names)"
                        ),
                        {"names": list(EXPRESSION_INDEXES)},
                    ).scalars()
                )
                database_indexes = set(
                    connection.execute(
                        text(
                            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
                        )
                    ).scalars()
                )
        finally:
            engine.dispose()

    unexplained = [
        operation for operation in diff if operation[1].name not in EXPRESSION_INDEXES
    ]
    assert unexplained == []
    tables = Base.metadata.tables.values()
    model_checks = {
        constraint.name
        for table in tables
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    model_indexes = {index.name for table in tables for index in table.indexes} | {
        constraint.name
        for table in tables
        for constraint in table.constraints
        if isinstance(constraint, PrimaryKeyConstraint | UniqueConstraint)
    }
    assert database_checks == model_checks
    assert database_indexes - {"alembic_version_pkc"} == model_indexes
    assert len(expression_definitions) == len(EXPRESSION_INDEXES)
    assert all(
        definition.startswith("CREATE UNIQUE INDEX")
        and "COALESCE(joined_on" in definition
        for definition in expression_definitions
    )
