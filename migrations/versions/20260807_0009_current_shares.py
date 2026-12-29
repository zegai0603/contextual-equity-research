"""Name point-in-time capital shares by their actual definition.

Revision ID: 20260807_0009
Revises: 20260807_0008
"""

import sqlalchemy as sa
from alembic import op

revision = "20260807_0009"
down_revision = "20260807_0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns("capital_structure_snapshots")
    }
    if "current_shares" in columns:
        return
    with op.batch_alter_table("capital_structure_snapshots") as batch:
        batch.alter_column(
            "diluted_shares",
            new_column_name="current_shares",
            existing_type=sa.Numeric(24, 8),
            existing_nullable=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("capital_structure_snapshots") as batch:
        batch.alter_column(
            "current_shares",
            new_column_name="diluted_shares",
            existing_type=sa.Numeric(24, 8),
            existing_nullable=False,
        )
