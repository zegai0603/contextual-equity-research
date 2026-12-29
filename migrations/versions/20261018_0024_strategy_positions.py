"""Track the rule-based strategy layers' signals and paper positions.

Revision ID: 20261018_0024
Revises: 20261017_0023
"""

import sqlalchemy as sa
from alembic import op

revision = "20261018_0024"
down_revision = "20261017_0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("strategy_positions"):
        return
    op.create_table(
        "strategy_positions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("layer", sa.String(length=32), nullable=False),
        sa.Column("ticker", sa.String(length=16), nullable=False),
        sa.Column("sector_ticker", sa.String(length=16), nullable=False),
        sa.Column("accession", sa.String(length=32), nullable=False, unique=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("signal_date", sa.Date(), nullable=False),
        sa.Column("entry_date", sa.Date(), nullable=False),
        sa.Column("exit_date", sa.Date(), nullable=True),
        sa.Column("exit_reason", sa.String(length=32), nullable=True),
        sa.Column("weight", sa.Float(), nullable=False),
        sa.Column("net_return", sa.Float(), nullable=True),
        sa.Column("benchmark_return", sa.Float(), nullable=True),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_strategy_position_status", "strategy_positions", ["status"])


def downgrade() -> None:
    op.drop_table("strategy_positions")
