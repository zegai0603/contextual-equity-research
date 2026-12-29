"""Allow audited retry attempts for terminal policy orders.

Revision ID: 20260810_0010
Revises: 20260807_0009
"""

import sqlalchemy as sa
from alembic import op

revision = "20260810_0010"
down_revision = "20260807_0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns("paper_executions")
    }
    if "attempt_number" in columns:
        return
    with op.batch_alter_table("paper_executions") as batch:
        batch.add_column(
            sa.Column("attempt_number", sa.Integer(), nullable=False, server_default="1")
        )
        batch.drop_constraint("uq_paper_execution_intent_side", type_="unique")
        batch.create_unique_constraint(
            "uq_paper_execution_intent_side_attempt",
            ["trade_intent_id", "side", "attempt_number"],
        )


def downgrade() -> None:
    raise RuntimeError("Paper execution attempt history cannot be safely downgraded")
