"""Separate issuer acquisition observations from immutable financial inputs.

Revision ID: 20261012_0020
Revises: 20260909_0019
"""

import sqlalchemy as sa
from alembic import op

revision = "20261012_0020"
down_revision = "20260909_0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("filing_coverage_observations"):
        op.create_table(
            "filing_coverage_observations",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("security_id", sa.Uuid(), sa.ForeignKey("securities.id"), nullable=False),
            sa.Column(
                "fundamental_snapshot_id",
                sa.Uuid(),
                sa.ForeignKey("fundamental_snapshots.id"),
                nullable=False,
            ),
            sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
            sa.Column("proof", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint(
                "fundamental_snapshot_id", "as_of", name="uq_filing_coverage_observation"
            ),
        )
    if "ix_filing_coverage_fundamental_as_of" not in {
        item["name"]
        for item in sa.inspect(op.get_bind()).get_indexes("filing_coverage_observations")
    }:
        op.create_index(
            "ix_filing_coverage_fundamental_as_of",
            "filing_coverage_observations",
            ["fundamental_snapshot_id", "as_of"],
        )
    if "source_observation_proofs" not in {
        item["name"] for item in inspector.get_columns("research_approvals")
    }:
        op.add_column("research_approvals", sa.Column("source_observation_proofs", sa.JSON()))
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            sa.text(
                "DROP TRIGGER IF EXISTS contextual_filing_coverage_observations_immutable "
                "ON filing_coverage_observations"
            )
        )
        op.execute(
            sa.text("""
            CREATE TRIGGER contextual_filing_coverage_observations_immutable
            BEFORE UPDATE ON filing_coverage_observations
            FOR EACH ROW EXECUTE FUNCTION contextual_reject_immutable_mutation()
        """)
        )
    elif op.get_bind().dialect.name == "sqlite":
        op.execute(
            sa.text("""
            CREATE TRIGGER IF NOT EXISTS contextual_filing_coverage_observations_immutable_update
            BEFORE UPDATE ON filing_coverage_observations
            BEGIN SELECT RAISE(ABORT, 'filing coverage observation is immutable'); END
        """)
        )
    else:
        raise RuntimeError("filing coverage immutability requires PostgreSQL or SQLite")


def downgrade() -> None:
    raise RuntimeError("Filing coverage authority cannot be removed without losing audit history")
