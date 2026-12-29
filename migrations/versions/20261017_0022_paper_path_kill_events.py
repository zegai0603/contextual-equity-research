"""Record tripped paper-profit kill rules per entry path, append-only.

Revision ID: 20261017_0022
Revises: 20261015_0021
"""

import sqlalchemy as sa
from alembic import op

revision = "20261017_0022"
down_revision = "20261015_0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("paper_path_kill_events"):
        op.create_table(
            "paper_path_kill_events",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("path", sa.String(length=64), nullable=False, unique=True),
            sa.Column("reason", sa.String(length=64), nullable=False),
            sa.Column("tripped_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("evidence", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(
            sa.text(
                "DROP TRIGGER IF EXISTS contextual_paper_path_kill_events_immutable "
                "ON paper_path_kill_events"
            )
        )
        op.execute(
            sa.text("""
            CREATE TRIGGER contextual_paper_path_kill_events_immutable
            BEFORE UPDATE OR DELETE ON paper_path_kill_events
            FOR EACH ROW EXECUTE FUNCTION contextual_reject_immutable_mutation()
        """)
        )
    elif dialect == "sqlite":
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                sa.text(f"""
                CREATE TRIGGER IF NOT EXISTS
                    contextual_paper_path_kill_events_immutable_{operation.lower()}
                BEFORE {operation} ON paper_path_kill_events
                BEGIN SELECT RAISE(ABORT, 'paper path kill events are append-only'); END
            """)
            )


def downgrade() -> None:
    op.drop_table("paper_path_kill_events")
