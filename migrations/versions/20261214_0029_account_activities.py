"""Store each paper account's fills and dividends for the console's view of each half.

Revision ID: 20261214_0029
Revises: 20261214_0028
"""

import sqlalchemy as sa
from alembic import op

revision = "20261214_0029"
down_revision = "20261214_0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("account_activities"):
        return
    op.create_table(
        "account_activities",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("account", sa.String(length=16), nullable=False),
        sa.Column("activity_id", sa.String(length=96), nullable=False),
        sa.Column("symbol", sa.String(length=16), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("quantity", sa.Numeric(24, 9), nullable=False),
        sa.Column("amount", sa.Numeric(24, 6), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("benchmark_price", sa.Numeric(24, 6), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("account", "activity_id", name="uq_account_activity"),
    )


def downgrade() -> None:
    op.drop_table("account_activities")
