"""Index workflow runs by research session for the 5-minute paper and recovery lookups.

Revision ID: 20261015_0021
Revises: 20261012_0020
"""

from alembic import op

revision = "20261015_0021"
down_revision = "20261012_0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # Must match SQLAlchemy's CAST((metrics ->> key) AS VARCHAR) so the planner can use it.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_workflow_run_name_session ON workflow_runs "
        "(workflow_name, (CAST((metrics ->> 'research_session') AS VARCHAR)))"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_workflow_run_name_session")
