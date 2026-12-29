"""Allow policy-approved paper entries and exits.

Revision ID: 20260807_0008
Revises: 20260806_0007
"""

import sqlalchemy as sa
from alembic import op

revision = "20260807_0008"
down_revision = "20260806_0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    columns = {
        column["name"]
        for column in sa.inspect(connection).get_columns("paper_executions")
    }
    if "submission_mode" in columns:
        return
    # SQLite persists SQLAlchemy enums as strings, so only PostgreSQL needs the
    # native enum expansion before policy approvals can be written.
    if connection.dialect.name == "postgresql":
        op.execute("ALTER TYPE approvalmode ADD VALUE IF NOT EXISTS 'POLICY'")
    with op.batch_alter_table("paper_executions") as batch:
        batch.drop_constraint("ck_paper_execution_buy_only", type_="check")
        batch.drop_constraint("paper_executions_trade_intent_id_key", type_="unique")
        batch.alter_column("challenge_id", existing_type=sa.Uuid(), nullable=True)
        batch.add_column(
            sa.Column(
                "submission_mode", sa.String(32), nullable=False, server_default="manual"
            )
        )
        batch.add_column(sa.Column("policy_reason", sa.String(64), nullable=True))
        batch.add_column(
            sa.Column(
                "baseline_quantity", sa.Numeric(24, 8), nullable=False, server_default="0"
            )
        )
        batch.create_check_constraint("ck_paper_execution_side", "side in ('buy', 'sell')")
        batch.create_check_constraint(
            "ck_paper_execution_submission_mode",
            "submission_mode in ('manual', 'autonomous_policy')",
        )
        batch.create_unique_constraint(
            "uq_paper_execution_intent_side", ["trade_intent_id", "side"]
        )


def downgrade() -> None:
    raise RuntimeError("Autonomous paper audit history cannot be safely downgraded")
