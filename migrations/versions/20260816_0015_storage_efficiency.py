"""Partition price history and remove its redundant point-in-time index.

Revision ID: 20260816_0015
Revises: 20260813_0014
"""

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "20260816_0015"
down_revision = "20260813_0014"
branch_labels = None
depends_on = None


def _next_month(value: datetime) -> datetime:
    if value.month == 12:
        return datetime(value.year + 1, 1, 1, tzinfo=UTC)
    return datetime(value.year, value.month + 1, 1, tzinfo=UTC)


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if not inspector.has_table("price_bars"):
        return
    if connection.dialect.name != "postgresql":
        indexes = {item["name"] for item in inspector.get_indexes("price_bars")}
        if "ix_price_bar_point_in_time" in indexes:
            op.drop_index("ix_price_bar_point_in_time", table_name="price_bars")
        return

    already_partitioned = bool(
        connection.scalar(
            sa.text(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM pg_partitioned_table partitioned
                    JOIN pg_class relation ON relation.oid = partitioned.partrelid
                    JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
                    WHERE namespace.nspname = current_schema()
                      AND relation.relname = 'price_bars'
                )
                """
            )
        )
    )
    if already_partitioned:
        return

    connection.execute(sa.text("LOCK TABLE price_bars IN ACCESS EXCLUSIVE MODE"))
    bounds = connection.execute(
        sa.text('SELECT min("timestamp"), max("timestamp") FROM price_bars')
    ).one()
    minimum = bounds[0] or datetime.now(UTC)
    maximum = bounds[1] or minimum
    if minimum.tzinfo is None:
        minimum = minimum.replace(tzinfo=UTC)
    if maximum.tzinfo is None:
        maximum = maximum.replace(tzinfo=UTC)

    connection.execute(
        sa.text(
            """
            CREATE TABLE price_bars_partitioned (
                id UUID NOT NULL,
                security_id UUID NOT NULL REFERENCES securities(id),
                "timestamp" TIMESTAMPTZ NOT NULL,
                open NUMERIC(20, 8) NOT NULL,
                high NUMERIC(20, 8) NOT NULL,
                low NUMERIC(20, 8) NOT NULL,
                close NUMERIC(20, 8) NOT NULL,
                volume BIGINT NOT NULL,
                feed VARCHAR(32) NOT NULL,
                delay_seconds INTEGER NOT NULL,
                created_at TIMESTAMPTZ NOT NULL,
                CONSTRAINT price_bars_partitioned_pkey PRIMARY KEY (id, "timestamp"),
                CONSTRAINT uq_price_bar_partitioned_observation
                    UNIQUE (security_id, "timestamp", feed)
            ) PARTITION BY RANGE ("timestamp")
            """
        )
    )

    month = datetime(minimum.year, minimum.month, 1, tzinfo=UTC)
    final_month = datetime(maximum.year, maximum.month, 1, tzinfo=UTC)
    for _ in range(18):
        final_month = _next_month(final_month)
    while month <= final_month:
        following = _next_month(month)
        name = f"price_bars_y{month.year:04d}m{month.month:02d}"
        connection.execute(
            sa.text(
                f'CREATE TABLE "{name}" PARTITION OF price_bars_partitioned '
                f"FOR VALUES FROM ('{month.isoformat()}') "
                f"TO ('{following.isoformat()}')"
            )
        )
        month = following
    connection.execute(
        sa.text(
            "CREATE TABLE price_bars_default PARTITION OF price_bars_partitioned DEFAULT"
        )
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO price_bars_partitioned
            SELECT id, security_id, "timestamp", open, high, low, close,
                   volume, feed, delay_seconds, created_at
            FROM price_bars
            """
        )
    )
    mismatch = bool(
        connection.scalar(
            sa.text(
                """
                SELECT EXISTS (
                    (SELECT id, security_id, "timestamp", open, high, low, close,
                            volume, feed, delay_seconds, created_at
                     FROM price_bars
                     EXCEPT
                     SELECT id, security_id, "timestamp", open, high, low, close,
                            volume, feed, delay_seconds, created_at
                     FROM price_bars_partitioned)
                    UNION ALL
                    (SELECT id, security_id, "timestamp", open, high, low, close,
                            volume, feed, delay_seconds, created_at
                     FROM price_bars_partitioned
                     EXCEPT
                     SELECT id, security_id, "timestamp", open, high, low, close,
                            volume, feed, delay_seconds, created_at
                     FROM price_bars)
                )
                """
            )
        )
    )
    if mismatch:
        raise RuntimeError("partitioned price-bar copy failed full-row verification")

    connection.execute(sa.text("DROP TABLE price_bars"))
    connection.execute(sa.text("ALTER TABLE price_bars_partitioned RENAME TO price_bars"))


def downgrade() -> None:
    raise RuntimeError("Partitioned price history cannot be safely downgraded automatically")
