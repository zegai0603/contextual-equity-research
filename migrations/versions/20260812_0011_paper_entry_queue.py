"""Add append-only paper-entry queue publications.

Revision ID: 20260812_0011
Revises: 20260810_0010
"""

import sqlalchemy as sa
from alembic import op

revision = "20260812_0011"
down_revision = "20260810_0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("paper_entry_queue_publications"):
        return
    op.create_table(
        "paper_entry_queue_publications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("strategy_version", sa.String(length=64), nullable=False),
        sa.Column("priority_mode", sa.String(length=32), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("payload_sha256"),
    )
    op.create_index(
        "ix_paper_entry_queue_generated",
        "paper_entry_queue_publications",
        ["generated_at"],
        unique=False,
    )


def downgrade() -> None:
    raise RuntimeError("Paper entry queue audit publications cannot be safely downgraded")
