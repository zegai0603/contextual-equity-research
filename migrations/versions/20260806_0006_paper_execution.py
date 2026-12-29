"""Add paper-only execution controls, challenges, orders, and lifecycle events.

Revision ID: 20260806_0006
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260806_0006"
down_revision: str | None = "20260806_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if sa.inspect(connection).has_table("paper_executions"):
        return
    op.create_table(
        "paper_execution_control_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(length=8), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("reviewer", sa.String(length=128), nullable=False),
        sa.Column("confirmation_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("action in ('enable', 'disable')", name="ck_paper_control_action"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_paper_control_created", "paper_execution_control_events", ["created_at"]
    )
    op.create_table(
        "paper_execution_challenges",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trade_intent_id", sa.Uuid(), nullable=False),
        sa.Column("portfolio_snapshot_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("terms_hash", sa.String(length=64), nullable=False),
        sa.Column("reviewer", sa.String(length=128), nullable=False),
        sa.Column("ticker", sa.String(length=20), nullable=False),
        sa.Column("quantity", sa.Numeric(24, 8), nullable=False),
        sa.Column("limit_price", sa.Numeric(20, 8), nullable=False),
        sa.Column("observed_price", sa.Numeric(20, 8), nullable=False),
        sa.Column("quote_as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("preflight", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("limit_price > 0", name="ck_paper_challenge_positive_limit"),
        sa.CheckConstraint("quantity > 0", name="ck_paper_challenge_positive_quantity"),
        sa.ForeignKeyConstraint(["portfolio_snapshot_id"], ["portfolio_snapshots.id"]),
        sa.ForeignKeyConstraint(["trade_intent_id"], ["approved_trade_intents.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index(
        "ix_paper_challenge_intent_created",
        "paper_execution_challenges",
        ["trade_intent_id", "created_at"],
    )
    op.create_table(
        "paper_execution_challenge_uses",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("challenge_id", sa.Uuid(), nullable=False),
        sa.Column("reviewer", sa.String(length=128), nullable=False),
        sa.Column("confirmation_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["challenge_id"], ["paper_execution_challenges.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("challenge_id"),
    )
    op.create_table(
        "paper_executions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trade_intent_id", sa.Uuid(), nullable=False),
        sa.Column("challenge_id", sa.Uuid(), nullable=False),
        sa.Column("client_order_id", sa.String(length=48), nullable=False),
        sa.Column("broker_order_id", sa.String(length=64), nullable=True),
        sa.Column("environment", sa.String(length=8), nullable=False),
        sa.Column("symbol", sa.String(length=20), nullable=False),
        sa.Column("side", sa.String(length=8), nullable=False),
        sa.Column("quantity", sa.Numeric(24, 8), nullable=False),
        sa.Column("limit_price", sa.Numeric(20, 8), nullable=False),
        sa.Column("worst_case_notional", sa.Numeric(24, 2), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reconciliation_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("environment = 'paper'", name="ck_paper_execution_environment"),
        sa.CheckConstraint("limit_price > 0", name="ck_paper_execution_positive_limit"),
        sa.CheckConstraint("quantity > 0", name="ck_paper_execution_positive_quantity"),
        sa.CheckConstraint("side = 'buy'", name="ck_paper_execution_buy_only"),
        sa.CheckConstraint(
            "worst_case_notional > 0", name="ck_paper_execution_positive_notional"
        ),
        sa.ForeignKeyConstraint(["challenge_id"], ["paper_execution_challenges.id"]),
        sa.ForeignKeyConstraint(["trade_intent_id"], ["approved_trade_intents.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("broker_order_id"),
        sa.UniqueConstraint("challenge_id"),
        sa.UniqueConstraint("client_order_id"),
        sa.UniqueConstraint("trade_intent_id"),
    )
    op.create_index(
        "ix_paper_execution_status_reconciled",
        "paper_executions",
        ["status", "last_reconciled_at"],
    )
    op.create_table(
        "paper_execution_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("event_hash", sa.String(length=64), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("broker_status", sa.String(length=32), nullable=True),
        sa.Column("event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["execution_id"], ["paper_executions.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "execution_id", "event_hash", name="uq_paper_execution_event_hash"
        ),
    )
    op.create_index(
        "ix_paper_execution_event_time",
        "paper_execution_events",
        ["execution_id", "event_at"],
    )


def downgrade() -> None:
    # Financial execution audit records are retained; downgrade is intentionally non-destructive.
    pass
