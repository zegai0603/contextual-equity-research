"""Add durable monotonic paper fill state.

Revision ID: 20260806_0007
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260806_0007"
down_revision: str | None = "20260806_0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    columns = {column["name"] for column in sa.inspect(connection).get_columns("paper_executions")}
    if "filled_quantity" not in columns:
        op.add_column(
            "paper_executions",
            sa.Column(
                "filled_quantity",
                sa.Numeric(24, 8),
                nullable=False,
                server_default="0",
            ),
        )
        op.add_column(
            "paper_executions",
            sa.Column("filled_avg_price", sa.Numeric(20, 8), nullable=True),
        )
        op.add_column(
            "paper_executions",
            sa.Column("last_broker_event_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_check_constraint(
            "ck_paper_execution_nonnegative_fill",
            "paper_executions",
            "filled_quantity >= 0",
        )
        op.create_check_constraint(
            "ck_paper_execution_fill_within_quantity",
            "paper_executions",
            "filled_quantity <= quantity",
        )


def downgrade() -> None:
    # Execution audit fields are retained; downgrade is intentionally non-destructive.
    pass
