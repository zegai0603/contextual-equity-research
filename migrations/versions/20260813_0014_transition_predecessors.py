"""Add cycle-safe candidate transition predecessor identity.

Revision ID: 20260813_0014
Revises: 20260813_0013
"""

import sqlalchemy as sa
from alembic import op

revision = "20260813_0014"
down_revision = "20260813_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("candidate_status_transitions"):
        return
    columns = {
        column["name"] for column in inspector.get_columns("candidate_status_transitions")
    }
    if "predecessor_transition_id" not in columns:
        with op.batch_alter_table("candidate_status_transitions") as batch:
            batch.add_column(
                sa.Column("predecessor_transition_id", sa.Uuid(), nullable=True)
            )
            batch.create_foreign_key(
                "fk_candidate_status_transition_predecessor",
                "candidate_status_transitions",
                ["predecessor_transition_id"],
                ["id"],
            )
            batch.create_index(
                "ix_candidate_status_transition_predecessor",
                ["predecessor_transition_id"],
                unique=False,
            )


def downgrade() -> None:
    raise RuntimeError("Candidate status transition audit records cannot be safely downgraded")
