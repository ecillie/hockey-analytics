"""Let source_records point at raw files.

Revision ID: 20261228_0001
Revises: 20261220_0001
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261228_0001"
down_revision: Union[str, Sequence[str], None] = "20261220_0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

VERSION_KEY_COLUMNS = ["source_id", "entity_type", "external_key", "payload_hash"]


def upgrade() -> None:
    op.add_column("source_records", sa.Column("raw_uri", sa.Text(), nullable=True))
    op.add_column("source_records", sa.Column("status", sa.Text(), nullable=True))
    op.alter_column(
        "source_records",
        "payload",
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        nullable=True,
    )
    op.drop_constraint("source_records_version_key", "source_records", type_="unique")
    op.create_unique_constraint(
        "source_records_version_key",
        "source_records",
        [*VERSION_KEY_COLUMNS, "ingestion_run_id"],
        postgresql_nulls_not_distinct=True,
    )


def downgrade() -> None:
    # Rows without a payload, or a hash repeated across runs, make the two
    # constraints below fail; the transaction rolls back and keeps every row.
    op.drop_constraint("source_records_version_key", "source_records", type_="unique")
    op.create_unique_constraint(
        "source_records_version_key", "source_records", VERSION_KEY_COLUMNS
    )
    op.alter_column(
        "source_records",
        "payload",
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
    )
    op.drop_column("source_records", "status")
    op.drop_column("source_records", "raw_uri")
