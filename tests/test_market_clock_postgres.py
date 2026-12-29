"""The same clock expression against disposable PostgreSQL and ordinary SQLite."""

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import PriceBar, Security
from quant_research.domain.source_schemas import MarketBar
from quant_research.services.daily_bars import available_price_bar_predicate
from quant_research.services.market_calendar import daily_observation_available_at
from quant_research.services.market_data import persist_price_bars


def exercise_clocks(session, security_id):
    timestamps = (
        [datetime(2026, 10, 13, hour, tzinfo=UTC) for hour in (0, 4, 20, 23)]
        + [datetime(2026, 11, 2, hour, tzinfo=UTC) for hour in (0, 5, 21)]
        + [datetime(2026, 10, 30, 4, tzinfo=UTC), datetime(2026, 3, 6, 5, tzinfo=UTC)]
    )
    expected = set()
    for timestamp in timestamps:
        for delay in (0, 900, 3600, 172800, -1):
            available = (
                daily_observation_available_at(timestamp, delay_seconds=delay)
                if delay >= 0
                else timestamp
            )
            for offset in (-1, 0, 1):
                identity = uuid4()
                session.add(
                    PriceBar(
                        id=identity,
                        security_id=security_id,
                        timestamp=timestamp,
                        open=1,
                        high=1,
                        low=1,
                        close=1,
                        volume=1,
                        feed=f"clock-{delay}-{offset}",
                        delay_seconds=delay,
                        created_at=available + timedelta(seconds=offset),
                    )
                )
                if delay >= 0 and offset >= 0:
                    expected.add(identity)
    session.flush()
    cutoff = datetime(2027, 1, 1, tzinfo=UTC)
    actual = set(
        session.scalars(select(PriceBar.id).where(available_price_bar_predicate(session, cutoff)))
    )
    assert actual == expected
    session.execute(PriceBar.__table__.delete())
    timestamp = datetime(2026, 10, 13, 4, tzinfo=UTC)
    for minute in (19, 20, 25, 35):
        session.add(
            PriceBar(
                security_id=security_id,
                timestamp=timestamp,
                open=1,
                high=1,
                low=1,
                close=Decimal(minute),
                volume=1,
                feed=f"sip-{minute}",
                delay_seconds=900,
                created_at=timestamp.replace(hour=20, minute=minute),
            )
        )
    session.flush()
    for minute in (19, 20, 25, 35):
        actual = set(
            session.scalars(
                select(PriceBar.close).where(
                    available_price_bar_predicate(
                        session, timestamp.replace(hour=20, minute=minute)
                    )
                )
            )
        )
        assert actual == {Decimal(value) for value in (20, 25, 35) if value <= minute}


def exercise_cache(session, security_id):
    timestamp = datetime(2026, 10, 13, 4, tzinfo=UTC)
    capture = timestamp.replace(hour=20, minute=25)
    row = PriceBar(
        security_id=security_id,
        timestamp=timestamp,
        created_at=timestamp.replace(hour=17),
        open=19,
        high=19,
        low=19,
        close=19,
        volume=1,
        feed="sip",
        delay_seconds=900,
    )
    session.add(row)
    session.flush()
    # Exercise a stored identity, including SQLite's naive datetime roundtrip.
    row_id = row.id
    session.expunge(row)
    row = session.scalar(select(PriceBar).where(PriceBar.id == row_id))
    original_id = row.id
    # Transient identity only: the fixture's minimal PostgreSQL Security table is not updated.
    security = Security(id=security_id, ticker="CLOCK_CACHE")
    final = MarketBar(
        ticker=security.ticker,
        timestamp=timestamp,
        open=20,
        high=20,
        low=20,
        close=20,
        volume=100,
        feed="sip",
        delay_seconds=900,
    )
    with use_clock(SimulationClock(capture)):
        assert persist_price_bars(session, [final], {security.ticker: security}) == 0
    session.expire(row)
    assert row.id == original_id and row.close == 20 and row.volume == 100
    assert (
        row.created_at.replace(tzinfo=UTC) == capture
        if row.created_at.tzinfo is None
        else row.created_at.astimezone(UTC) == capture
    )
    with use_clock(SimulationClock(capture + timedelta(hours=2))):
        assert (
            persist_price_bars(
                session,
                [final.model_copy(update={"close": Decimal("99"), "delay_seconds": 3600})],
                {security.ticker: security},
            )
            == 0
        )
    session.expire(row)
    assert row.close == 20 and row.delay_seconds == 900
    for offset, update in (
        (timedelta(hours=3), {"volume": 150}),
        (timedelta(days=1), {"volume": 150, "close": Decimal("20.10")}),
    ):
        observed = capture + offset
        incoming = final.model_copy(update=update)
        with use_clock(SimulationClock(observed)):
            persist_price_bars(session, [incoming], {security.ticker: security})
        assert (row.close, row.volume) == (incoming.close, incoming.volume)
        session.expire(row)
        assert (row.id, row.close, row.volume) == (original_id, incoming.close, incoming.volume)
        assert (
            row.created_at.replace(tzinfo=row.created_at.tzinfo or UTC).astimezone(UTC) == observed
        )
        for repeated, started in (
            (final, observed - timedelta(minutes=1)),
            (incoming, observed + timedelta(minutes=1)),
        ):
            with use_clock(SimulationClock(observed + timedelta(minutes=2))):
                persist_price_bars(
                    session, [repeated], {security.ticker: security}, observed_at=started
                )
            session.expire(row)
            assert (row.close, row.volume) == (incoming.close, incoming.volume)
            assert (
                row.created_at.replace(tzinfo=row.created_at.tzinfo or UTC).astimezone(UTC)
                == observed
            )


def test_sqlite_source_clock_matches_shared_calendar(session):

    security = session.scalar(select(Security))
    exercise_clocks(session, security.id)
    exercise_cache(session, security.id)


@pytest.mark.parametrize("timezone", ["UTC", "Asia/Tokyo", "America/Los_Angeles"])
def test_postgres_source_clock_matches_shared_calendar(timezone):
    raw_url = os.environ.get("CONTEXTUAL_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("requires the existing isolated PostgreSQL test database")
    url = make_url(raw_url)
    assert url.host in {"localhost", "127.0.0.1"} and url.port != 5432
    assert url.database == "health_observation_test"
    engine = create_engine(url)
    schema = "market_clock_" + uuid4().hex
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(text(f"SET LOCAL TIME ZONE '{timezone}'"))
            connection.execute(text("CREATE TABLE securities (id uuid PRIMARY KEY)"))
            PriceBar.__table__.create(connection)
            connection.execute(
                text("CREATE TABLE price_bars_default PARTITION OF price_bars DEFAULT")
            )
            identity = uuid4()
            connection.execute(text("INSERT INTO securities(id) VALUES (:id)"), {"id": identity})
            with Session(connection, join_transaction_mode="rollback_only") as session:
                assert session.get_bind().dialect.name == "postgresql"
                assert session.scalar(text("SHOW TimeZone")) == timezone
                exercise_clocks(session, identity)
                exercise_cache(session, identity)
        finally:
            if transaction.is_active:
                transaction.rollback()
    engine.dispose()
