"""Store daily earnings calendar captures for the pre-report entry block.

Revision ID: 20261017_0023
Revises: 20261017_0022
"""

import sqlalchemy as sa
from alembic import op

revision = "20261017_0023"
down_revision = "20261017_0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("earnings_calendar_snapshots"):
        return
    op.create_table(
        "earnings_calendar_snapshots",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("provider_row_count", sa.Integer(), nullable=False),
        sa.Column("next_report_dates", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_earnings_calendar_created", "earnings_calendar_snapshots", ["created_at"])


def downgrade() -> None:
    op.drop_table("earnings_calendar_snapshots")
