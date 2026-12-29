"""Add immutable candidate publication audit packets.

Revision ID: 20260806_0005
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260806_0005"
down_revision: str | None = "20260806_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if sa.inspect(connection).has_table("candidate_publications"):
        return
    op.create_table(
        "candidate_publications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("candidate_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("source_object_keys", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["candidate_id"], ["candidates.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "candidate_id", "payload_sha256", name="uq_candidate_publication_payload"
        ),
    )
    op.create_index(
        "ix_candidate_publication_candidate_version",
        "candidate_publications",
        ["candidate_id", "version"],
        unique=False,
    )
    op.create_index(
        "ix_candidate_publications_published_at",
        "candidate_publications",
        ["published_at"],
        unique=False,
    )


def downgrade() -> None:
    # Publication packets are audit records and are never dropped automatically.
    pass
