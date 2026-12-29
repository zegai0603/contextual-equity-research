"""Drop the report-reading forward trial's table; the trial ended before it stored a reading.

Revision ID: 20261214_0028
Revises: 20261210_0027
"""

import sqlalchemy as sa
from alembic import op

revision = "20261214_0028"
down_revision = "20261210_0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("report_readings"):
        op.drop_table("report_readings")


def downgrade() -> None:
    # The previous release maps this table, so a deploy rollback must restore it (empty).
    op.create_table(
        "report_readings",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "accession",
            sa.String(length=32),
            sa.ForeignKey("strategy_positions.accession"),
            nullable=False,
            unique=True,
        ),
        sa.Column("ticker", sa.String(length=16), nullable=False),
        sa.Column("signal_date", sa.Date(), nullable=False),
        sa.Column("entry_date", sa.Date(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("prompt_sha256", sa.String(length=64), nullable=False),
        sa.Column("source_document", sa.String(length=512), nullable=True),
        sa.Column("guidance", sa.String(length=16), nullable=True),
        sa.Column("surprise_score", sa.Integer(), nullable=True),
        sa.Column("quality_flags", sa.JSON(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("raw", sa.JSON(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
