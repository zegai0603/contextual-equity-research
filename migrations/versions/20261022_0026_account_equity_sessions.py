"""Store each paper account's daily equity for the console's performance chart.

Revision ID: 20261022_0026
Revises: 20261018_0025
"""

import sqlalchemy as sa
from alembic import op

revision = "20261022_0026"
down_revision = "20261018_0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("account_equity_sessions"):
        return
    op.create_table(
        "account_equity_sessions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("account", sa.String(length=16), nullable=False),
        sa.Column("session", sa.Date(), nullable=False),
        sa.Column("equity", sa.Numeric(24, 2), nullable=False),
        sa.Column("cash", sa.Numeric(24, 2), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("account", "session", name="uq_account_equity_session"),
    )


def downgrade() -> None:
    op.drop_table("account_equity_sessions")
