"""Tag team stints with their source and whether they were derived.

Revision ID: 20261231_0001
Revises: 20261228_0001
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "20261231_0001"
down_revision: Union[str, Sequence[str], None] = "20261228_0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "player_team_stints", sa.Column("source_id", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "player_team_stints",
        sa.Column(
            "is_derived", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.create_foreign_key(
        "player_team_stints_source_id_fkey",
        "player_team_stints",
        "data_sources",
        ["source_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    # Only the NHL roster save writes ACTIVE on a stint. Tagging is not an update
    # of the stint itself, so updated_at stays.
    op.execute(
        "UPDATE player_team_stints "
        "SET source_id = (SELECT id FROM data_sources WHERE code = 'nhl') "
        "WHERE roster_status = 'ACTIVE'"
    )


def downgrade() -> None:
    # Dropping source_id also drops its foreign key.
    op.drop_column("player_team_stints", "source_id")
    op.drop_column("player_team_stints", "is_derived")
