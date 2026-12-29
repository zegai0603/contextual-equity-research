"""Add immutable reviewer-owned research case revisions.

Revision ID: 20260806_0004
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20260806_0004"
down_revision: str | None = "20260805_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if sa.inspect(connection).has_table("research_case_revisions"):
        return
    enum_values = (
        "UNTESTED",
        "EVIDENCE_GATHERING",
        "VALUATION_REQUIRED",
        "READY_FOR_HUMAN_JUDGMENT",
        "ACCEPTED",
        "REJECTED",
        "WATCH",
    )
    case_status = (
        postgresql.ENUM(*enum_values, name="casestatus", create_type=False)
        if connection.dialect.name == "postgresql"
        else sa.Enum(*enum_values, name="casestatus")
    )
    op.create_table(
        "research_case_revisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("research_case_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", case_status, nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("reviewer", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["research_case_id"], ["research_cases.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("research_case_id", "version", name="uq_research_case_revision"),
    )
    op.create_index(
        "ix_research_case_revision_case_version",
        "research_case_revisions",
        ["research_case_id", "version"],
        unique=False,
    )


def downgrade() -> None:
    # Reviewer-authored research is append-only and is never dropped automatically.
    pass
