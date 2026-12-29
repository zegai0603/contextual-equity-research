"""Create the greenfield Contextual schema.

Revision ID: 20260805_0001
"""

from collections.abc import Sequence

from alembic import op

from quant_research.db.models import Base

revision: str = "20260805_0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("CREATE SCHEMA IF NOT EXISTS dagster")
    Base.metadata.create_all(bind=connection)


def downgrade() -> None:
    # The ledgers include signed human decisions; automated destructive downgrades are disabled.
    pass
