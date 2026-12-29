"""Allow audited non-expiry candidate status transitions.

Revision ID: 20260813_0013
Revises: 20260813_0012
"""

import sqlalchemy as sa
from alembic import op

revision = "20260813_0013"
down_revision = "20260813_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("candidate_status_transitions"):
        return
    constraints = {
        constraint["name"]
        for constraint in inspector.get_check_constraints("candidate_status_transitions")
    }
    with op.batch_alter_table("candidate_status_transitions") as batch:
        batch.alter_column(
            "expiry_cutoff",
            existing_type=sa.DateTime(timezone=True),
            nullable=True,
        )
        if "ck_candidate_status_transition_expiry_cutoff" not in constraints:
            batch.create_check_constraint(
                "ck_candidate_status_transition_expiry_cutoff",
                "new_status <> 'expired' OR expiry_cutoff IS NOT NULL",
            )


def downgrade() -> None:
    raise RuntimeError("Candidate status transition audit records cannot be safely downgraded")
