"""Drop the never-written document embedding column and the pgvector extension.

Revision ID: 20261018_0025
Revises: 20261018_0024
"""

import sqlalchemy as sa
from alembic import op

revision = "20261018_0025"
down_revision = "20261018_0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    op.execute("ALTER TABLE documents DROP COLUMN IF EXISTS embedding")
    # The bootstrap admin created the extension, and only its owner or a superuser can drop
    # it. The migration role usually cannot, so the operations doc gives the admin command.
    may_drop = connection.scalar(
        sa.text(
            "SELECT r.rolsuper OR e.extowner = r.oid FROM pg_extension e "
            "JOIN pg_roles r ON r.rolname = current_user WHERE e.extname = 'vector'"
        )
    )
    if may_drop:
        op.execute("DROP EXTENSION IF EXISTS vector")


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # The previous release maps this column, so a rollback must restore it (always NULL).
    # This needs a server with the pgvector library, such as the earlier pgvector image.
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS embedding vector(1536)")
