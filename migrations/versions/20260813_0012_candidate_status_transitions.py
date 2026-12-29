"""Add the append-only candidate status transition ledger.

Revision ID: 20260813_0012
Revises: 20260812_0011
"""

import sqlalchemy as sa
from alembic import op

revision = "20260813_0012"
down_revision = "20260812_0011"
branch_labels = None
depends_on = None

_CANDIDATE_STATUSES = (
    "discovered",
    "extracted",
    "validated",
    "scored",
    "daily_queue",
    "approved_for_diligence",
    "evidence_gathering",
    "valuation_ready",
    "risk_ready",
    "ready_for_review",
    "approved_trade_intent",
    "rejected",
    "deferred",
    "expired",
)


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("candidate_status_transitions"):
        return
    allowed_statuses = ", ".join(repr(status) for status in _CANDIDATE_STATUSES)
    op.create_table(
        "candidate_status_transitions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("candidate_id", sa.Uuid(), nullable=False),
        sa.Column("previous_status", sa.String(length=32), nullable=False),
        sa.Column("new_status", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.String(length=128), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("workflow_name", sa.String(length=128), nullable=False),
        sa.Column("workflow_run_id", sa.String(length=255), nullable=True),
        sa.Column("batch_id", sa.String(length=64), nullable=False),
        sa.Column("transition_key", sa.String(length=64), nullable=False),
        sa.Column("expiry_cutoff", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            f"previous_status IN ({allowed_statuses})",
            name="ck_candidate_status_transition_previous_status",
        ),
        sa.CheckConstraint(
            f"new_status IN ({allowed_statuses})",
            name="ck_candidate_status_transition_new_status",
        ),
        sa.CheckConstraint(
            "previous_status <> new_status",
            name="ck_candidate_status_transition_changes_status",
        ),
        sa.ForeignKeyConstraint(["candidate_id"], ["candidates.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("transition_key", name="uq_candidate_status_transition_key"),
    )
    op.create_index(
        "ix_candidate_status_transition_candidate",
        "candidate_status_transitions",
        ["candidate_id", "effective_at"],
        unique=False,
    )
    op.create_index(
        "ix_candidate_status_transition_batch",
        "candidate_status_transitions",
        ["batch_id"],
        unique=False,
    )
    op.create_index(
        "ix_candidate_status_transition_workflow_run",
        "candidate_status_transitions",
        ["workflow_run_id"],
        unique=False,
    )


def downgrade() -> None:
    raise RuntimeError("Candidate status transition audit records cannot be safely downgraded")
