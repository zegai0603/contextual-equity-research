from __future__ import annotations

import importlib
from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import DBAPIError


def test_eligibility_snapshot_migration_backfills_truthfully_and_is_append_only() -> None:
    migration = importlib.import_module(
        "migrations.versions.20260818_0018_security_eligibility_snapshots"
    )
    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    metadata = sa.MetaData()
    securities = sa.Table(
        "securities",
        metadata,
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("exchange", sa.String, nullable=False),
        sa.Column("sector", sa.String),
        sa.Column("security_type", sa.String, nullable=False),
        sa.Column("adr_ratio", sa.Numeric),
        sa.Column("adr_ratio_as_of", sa.DateTime(timezone=True)),
        sa.Column("adr_ratio_source", sa.String),
        sa.Column("active_to", sa.Date),
        sa.Column("market_cap", sa.Numeric),
        sa.Column("market_cap_as_of", sa.DateTime(timezone=True)),
        sa.Column("market_cap_source", sa.String),
        sa.Column("avg_daily_dollar_volume", sa.Numeric),
        sa.Column("liquidity_as_of", sa.DateTime(timezone=True)),
        sa.Column("liquidity_feed", sa.String),
        sa.Column("liquidity_observation_count", sa.Integer),
        sa.Column("eligibility_price", sa.Numeric),
        sa.Column("eligibility_price_as_of", sa.DateTime(timezone=True)),
    )
    metadata.create_all(engine)
    security_id = UUID("11111111-1111-1111-1111-111111111111")
    observed_at = datetime(2026, 8, 14, 20, tzinfo=UTC)

    with engine.begin() as connection:
        connection.execute(
            securities.insert(),
            {
                "id": security_id,
                "exchange": "NASDAQ",
                "sector": "Technology",
                "security_type": "common_stock",
                "market_cap": 900_000_000,
                "market_cap_as_of": observed_at,
                "market_cap_source": "fixture",
                "avg_daily_dollar_volume": 10_000_000,
                "liquidity_as_of": observed_at,
                "liquidity_feed": "sip",
                "liquidity_observation_count": 20,
                "eligibility_price": 9,
                "eligibility_price_as_of": observed_at,
            },
        )
        original_op = migration.op
        migration.op = Operations(MigrationContext.configure(connection))
        try:
            migration.upgrade()
            migration.upgrade()
        finally:
            migration.op = original_op

        snapshots = sa.Table(
            "security_eligibility_snapshots", sa.MetaData(), autoload_with=connection
        )
        row = connection.execute(sa.select(snapshots)).mappings().one()
        assert row["captured_at"] > observed_at.replace(tzinfo=None)
        assert connection.scalar(sa.select(sa.func.count()).select_from(snapshots)) == 1

        with pytest.raises(DBAPIError, match="append-only"):
            connection.execute(snapshots.update().values(sector="Financials"))
        with pytest.raises(DBAPIError, match="append-only"):
            connection.execute(snapshots.delete())

    engine.dispose()
