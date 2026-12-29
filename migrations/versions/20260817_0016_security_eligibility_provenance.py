"""Add explicit ADR, market-cap, and consolidated-liquidity/price provenance.

Revision ID: 20260817_0016
Revises: 20260816_0015

Existing values are intentionally not labeled retroactively. Until the next supported
reference/market-data refresh supplies provenance, they are treated as unavailable rather
than as policy-ineligible observations.
"""

import sqlalchemy as sa
from alembic import op

revision = "20260817_0016"
down_revision = "20260816_0015"
branch_labels = None
depends_on = None


_COLUMNS: tuple[sa.Column[object], ...] = (
    sa.Column("adr_ratio_as_of", sa.DateTime(timezone=True), nullable=True),
    sa.Column("adr_ratio_source", sa.String(length=128), nullable=True),
    sa.Column("market_cap_as_of", sa.DateTime(timezone=True), nullable=True),
    sa.Column("market_cap_source", sa.String(length=128), nullable=True),
    sa.Column("liquidity_as_of", sa.DateTime(timezone=True), nullable=True),
    sa.Column("liquidity_feed", sa.String(length=32), nullable=True),
    sa.Column("liquidity_observation_count", sa.Integer(), nullable=True),
    sa.Column("eligibility_price", sa.Numeric(18, 6), nullable=True),
    sa.Column("eligibility_price_as_of", sa.DateTime(timezone=True), nullable=True),
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("securities"):
        return
    existing = {column["name"] for column in inspector.get_columns("securities")}
    with op.batch_alter_table("securities") as batch:
        for column in _COLUMNS:
            if column.name not in existing:
                batch.add_column(column)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("securities"):
        return
    existing = {column["name"] for column in inspector.get_columns("securities")}
    with op.batch_alter_table("securities") as batch:
        for column in reversed(_COLUMNS):
            if column.name in existing:
                batch.drop_column(column.name)
