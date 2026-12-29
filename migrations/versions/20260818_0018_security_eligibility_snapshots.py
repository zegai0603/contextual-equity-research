"""Add append-only point-in-time security eligibility snapshots.

Revision ID: 20260818_0018
Revises: 20260818_0017

The migration captures only active rows whose current eligibility inputs carry complete
provenance. Backfilled rows are captured at migration time, not retroactively at their
source timestamps, so older scan cutoffs intentionally fail closed.
"""

from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "20260818_0018"
down_revision = "20260818_0017"
branch_labels = None
depends_on = None


def _create_table() -> None:
    op.create_table(
        "security_eligibility_snapshots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("security_id", sa.Uuid(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("sector", sa.String(length=128), nullable=True),
        sa.Column("security_type", sa.String(length=32), nullable=False),
        sa.Column("adr_ratio", sa.Numeric(20, 8), nullable=True),
        sa.Column("adr_ratio_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("adr_ratio_source", sa.String(length=128), nullable=True),
        sa.Column("market_cap", sa.Numeric(24, 2), nullable=True),
        sa.Column("market_cap_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("market_cap_source", sa.String(length=128), nullable=True),
        sa.Column("avg_daily_dollar_volume", sa.Numeric(24, 2), nullable=True),
        sa.Column("liquidity_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("liquidity_feed", sa.String(length=32), nullable=True),
        sa.Column("liquidity_observation_count", sa.Integer(), nullable=True),
        sa.Column("eligibility_price", sa.Numeric(18, 6), nullable=True),
        sa.Column("eligibility_price_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["security_id"], ["securities.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_security_eligibility_snapshot_cutoff",
        "security_eligibility_snapshots",
        ["security_id", "captured_at"],
        unique=False,
    )
    op.create_index(
        "ix_security_eligibility_snapshots_captured_at",
        "security_eligibility_snapshots",
        ["captured_at"],
        unique=False,
    )
    op.create_index(
        "ix_security_eligibility_snapshots_security_id",
        "security_eligibility_snapshots",
        ["security_id"],
        unique=False,
    )


def _backfill_current_provenance() -> None:
    connection = op.get_bind()
    metadata = sa.MetaData()
    securities = sa.Table("securities", metadata, autoload_with=connection)
    snapshots = sa.Table("security_eligibility_snapshots", metadata, autoload_with=connection)
    rows = connection.execute(
        sa.select(
            securities.c.id,
            securities.c.exchange,
            securities.c.sector,
            securities.c.security_type,
            securities.c.adr_ratio,
            securities.c.adr_ratio_as_of,
            securities.c.adr_ratio_source,
            securities.c.market_cap,
            securities.c.market_cap_as_of,
            securities.c.market_cap_source,
            securities.c.avg_daily_dollar_volume,
            securities.c.liquidity_as_of,
            securities.c.liquidity_feed,
            securities.c.liquidity_observation_count,
            securities.c.eligibility_price,
            securities.c.eligibility_price_as_of,
        ).where(
            securities.c.active_to.is_(None),
            securities.c.sector.is_not(None),
            securities.c.market_cap.is_not(None),
            securities.c.market_cap_as_of.is_not(None),
            securities.c.market_cap_source.is_not(None),
            securities.c.avg_daily_dollar_volume.is_not(None),
            securities.c.liquidity_as_of.is_not(None),
            securities.c.liquidity_feed.is_not(None),
            securities.c.liquidity_observation_count.is_not(None),
            securities.c.eligibility_price.is_not(None),
            securities.c.eligibility_price_as_of.is_not(None),
            sa.or_(
                sa.func.lower(securities.c.security_type) != "adr",
                sa.and_(
                    securities.c.adr_ratio.is_not(None),
                    securities.c.adr_ratio_as_of.is_not(None),
                    securities.c.adr_ratio_source.is_not(None),
                ),
            ),
        )
    ).mappings()
    captured_at = datetime.now(UTC)
    payloads = [
        {
            "id": str(uuid4()) if connection.dialect.name == "sqlite" else uuid4(),
            "security_id": row["id"],
            "captured_at": captured_at,
            "created_at": captured_at,
            **{key: value for key, value in row.items() if key != "id"},
        }
        for row in rows
    ]
    if payloads:
        connection.execute(snapshots.insert(), payloads)


def _create_append_only_trigger() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                sa.text(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS
                        contextual_security_eligibility_snapshots_immutable_{operation.lower()}
                    BEFORE {operation} ON security_eligibility_snapshots
                    BEGIN
                        SELECT RAISE(ABORT, 'security_eligibility_snapshots is append-only');
                    END
                    """
                )
            )
        return
    if connection.dialect.name == "postgresql":
        op.execute(
            sa.text(
                """
                CREATE OR REPLACE FUNCTION contextual_reject_immutable_mutation()
                RETURNS trigger AS $$
                BEGIN
                    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
                END;
                $$ LANGUAGE plpgsql
                """
            )
        )
        op.execute(
            sa.text(
                "DROP TRIGGER IF EXISTS contextual_security_eligibility_snapshots_immutable "
                "ON security_eligibility_snapshots"
            )
        )
        op.execute(
            sa.text(
                """
                CREATE TRIGGER contextual_security_eligibility_snapshots_immutable
                BEFORE UPDATE OR DELETE ON security_eligibility_snapshots
                FOR EACH ROW EXECUTE FUNCTION contextual_reject_immutable_mutation()
                """
            )
        )
        return
    raise RuntimeError(
        f"eligibility snapshot immutability is unsupported for {connection.dialect.name}"
    )


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("securities"):
        return
    if not inspector.has_table("security_eligibility_snapshots"):
        _create_table()
        _backfill_current_provenance()
    _create_append_only_trigger()


def downgrade() -> None:
    raise RuntimeError("Point-in-time eligibility history cannot be downgraded")
