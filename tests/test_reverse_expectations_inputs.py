from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime
from quant_research.db.models import (
    CapitalStructureSnapshot,
    FundamentalSnapshot,
    PriceBar,
    Security,
)
from quant_research.domain.enums import DetectorMaturity
from quant_research.services.market_calendar import is_us_equity_session
from quant_research.services.reverse_expectations_inputs import preload_reverse_expectations_inputs


def test_preload_bounds_materialized_history_and_preserves_each_cutoff(session: Session) -> None:
    security = session.scalar(select(Security))
    assert security is not None
    start = datetime(2026, 1, 5, 23, tzinfo=UTC)
    expected = []
    dates = []
    at = start
    while len(dates) < 100:
        if is_us_equity_session(at.date()):
            dates.append(at)
        at += timedelta(days=1)
    for index, at in enumerate(dates):
        fundamental = FundamentalSnapshot(
            security_id=security.id,
            as_of=at,
            fiscal_period="FY",
            metrics={"payload": "x" * 8000},
            source_document_ids=[],
            calculation_version="test",
        )
        capital = CapitalStructureSnapshot(
            security_id=security.id,
            as_of=at,
            price=1,
            current_shares=1,
            market_cap=1,
            enterprise_value=1,
            source_document_ids=[],
            calculation_version="test",
        )
        price = PriceBar(
            security_id=security.id,
            timestamp=at.replace(hour=0),
            created_at=at,
            open=1,
            high=1,
            low=1,
            close=index + 1,
            volume=1,
            feed="sip",
            delay_seconds=0,
        )
        session.add_all([fundamental, capital, price])
        session.flush()
        expected.append((fundamental.id, capital.id, price.id))
    session.commit()
    session.expunge_all()
    loaded: list[object] = []
    statements: list[str] = []

    def capture_load(_session: Session, instance: object) -> None:
        loaded.append(instance)

    def capture_sql(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(session, "loaded_as_persistent", capture_load)
    event.listen(session.get_bind(), "before_cursor_execute", capture_sql)
    try:
        # Deliberately unordered, repeated issuer/cutoff, timezone-naive boundary, and prehistory.
        targets = [
            (security, dates[60]),
            (security, dates[10] + timedelta(hours=12)),
            (security, dates[60]),
            (security, start.replace(tzinfo=None)),
            (security, start - timedelta(seconds=1)),
        ]
        result = preload_reverse_expectations_inputs(
            session,
            targets,
            maturity=DetectorMaturity.EXPERIMENTAL,
        )
    finally:
        event.remove(session, "loaded_as_persistent", capture_load)
        event.remove(session.get_bind(), "before_cursor_execute", capture_sql)
    assert len(statements) == 3
    assert all("LIMIT" in sql and "requested_inputs" in sql for sql in statements)
    assert len(loaded) == 6  # Three snapshots per type, with price columns projected directly.
    for item, index in zip(result[:4], [60, 10, 60, 0], strict=True):
        assert item.fundamentals is not None and item.capital is not None and item.price is not None
        assert (item.fundamentals.id, item.capital.id, item.price[2]) == (
            expected[index][0],
            expected[index][1],
            str(expected[index][2]),
        )
    assert result[0].fundamentals is result[2].fundamentals
    assert result[4].fundamentals is None
    assert result[4].capital is None
    assert result[4].price is None


def test_preload_price_composite_identity_feed_priority_and_no_unproven_fallback(
    session: Session,
) -> None:
    security = session.scalar(select(Security))
    assert security is not None
    start = datetime(2026, 1, 5, 23, tzinfo=UTC)
    security.last_price = Decimal("7")
    security.market_data_as_of = start - timedelta(days=1)
    shared_id = uuid4()
    for days, feed, price in [
        (0, "sip", 10),
        (1, "databento_equs_summary_1d", 11),
        (1, "sip", 12),
        (2, "iex", 99),
    ]:
        session.add(
            PriceBar(
                id=shared_id if feed == "sip" else uuid4(),
                security_id=security.id,
                timestamp=(start + timedelta(days=days)).replace(hour=0),
                created_at=start + timedelta(days=days),
                open=price,
                high=price,
                low=price,
                close=price,
                volume=1,
                feed=feed,
                delay_seconds=0,
            )
        )
    session.commit()
    cutoffs = [
        start + timedelta(days=3),
        start,
        start - timedelta(hours=1),
        start - timedelta(days=2),
    ]
    result = preload_reverse_expectations_inputs(
        session,
        [(security, cutoff) for cutoff in cutoffs],
        maturity=DetectorMaturity.EXPERIMENTAL,
    )
    assert [item.price[0] if item.price else None for item in result] == [12, 10, None, None]
    assert result[0].price is not None and result[1].price is not None
    assert aware_datetime(result[0].price[1]) == (start + timedelta(days=1)).replace(hour=0)
    assert aware_datetime(result[1].price[1]) == start.replace(hour=0)
    assert result[2].price is None
    security.last_price = None
    assert (
        preload_reverse_expectations_inputs(
            session,
            [(security, cutoffs[2])],
            maturity=DetectorMaturity.EXPERIMENTAL,
        )[0].price
        is None
    )
    security.last_price = Decimal("7")
    security.market_data_as_of = None
    assert (
        preload_reverse_expectations_inputs(
            session,
            [(security, cutoffs[2])],
            maturity=DetectorMaturity.EXPERIMENTAL,
        )[0].price
        is None
    )
    assert preload_reverse_expectations_inputs(session, []) == []


def test_preload_snapshot_timestamp_ties_remain_in_top_timestamp_set(session: Session) -> None:
    security = session.scalar(select(Security))
    assert security is not None
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    fundamentals = []
    capitals = []
    for period in ("Q1", "FY"):
        fundamental = FundamentalSnapshot(
            security_id=security.id,
            as_of=cutoff,
            fiscal_period=period,
            metrics={},
            source_document_ids=[],
            calculation_version="test",
        )
        capital = CapitalStructureSnapshot(
            security_id=security.id,
            as_of=cutoff,
            price=1,
            current_shares=1,
            market_cap=1,
            enterprise_value=1,
            source_document_ids=[],
            calculation_version="test",
        )
        session.add_all([fundamental, capital])
        session.flush()
        fundamentals.append(fundamental.id)
        capitals.append(capital.id)
    session.commit()
    result = preload_reverse_expectations_inputs(
        session,
        [(security, cutoff)],
        maturity=DetectorMaturity.EXPERIMENTAL,
    )[0]
    assert result.fundamentals is not None and result.fundamentals.id in fundamentals
    assert result.capital is not None and result.capital.id in capitals
