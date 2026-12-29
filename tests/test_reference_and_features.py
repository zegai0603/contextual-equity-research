from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import event, select

from quant_research.adapters.reference_csv import CsvReferenceDataSource
from quant_research.db.models import Security
from quant_research.services.universe import (
    active_security_inputs,
    infer_security_type,
    reference_inputs_or_fallback,
    refresh_point_in_time_universe,
)


def test_security_type_rejects_equity_unit_without_rejecting_generic_unit_name() -> None:
    assert infer_security_type("BTSG Equity Unit") == "other"
    assert infer_security_type("BTSG Equity Unit, Class A") == "other"
    assert infer_security_type("Unit Corporation Common Stock") == "common_stock"
    assert infer_security_type("Equity United Holdings Common Stock") == "common_stock"
    assert infer_security_type("Equity Unitized Trust Common Stock") == "common_stock"


async def test_csv_reference_data_is_point_in_time(session, tmp_path: Path) -> None:
    csv_path = tmp_path / "universe.csv"
    csv_path.write_text(
        "ticker,name,exchange,sector,security_type,market_cap,"
        "avg_daily_dollar_volume,last_price\n"
        "NEW,New Company,NYSE,Industrials,common_stock,600000000,6000000,6.00\n"
    )
    as_of = date(2026, 8, 4)
    rows = await CsvReferenceDataSource(csv_path).get_universe(as_of)
    assert (
        refresh_point_in_time_universe(
            session,
            rows,
            as_of,
            captured_at=datetime(2026, 8, 4, 20, tzinfo=UTC),
        )
        == 1
    )
    inserted = session.scalar(select(Security).where(Security.ticker == "NEW"))
    assert inserted is not None and inserted.active_from == as_of

    next_day = date(2026, 8, 5)
    refreshed = [row.model_copy(update={"active_from": next_day}) for row in rows]
    assert (
        refresh_point_in_time_universe(
            session,
            refreshed,
            next_day,
            captured_at=datetime(2026, 8, 5, 20, tzinfo=UTC),
        )
        == 0
    )
    assert session.query(Security).filter_by(ticker="NEW").count() == 1


def test_active_security_inputs_preserve_last_valid_reference_for_fallback(session) -> None:
    rows = active_security_inputs(session, date(2026, 8, 11))

    assert len(rows) == 1
    assert rows[0].ticker == "TEST"
    assert rows[0].cik == "0000123456"
    assert rows[0].active_from == date(2026, 8, 11)
    assert rows[0].last_price == Decimal("8.50")


def test_reference_refresh_uses_cached_universe_after_transport_failure(session) -> None:
    cached = active_security_inputs(session, date(2026, 8, 11))

    selected, error = reference_inputs_or_fallback(
        ConnectionError("partial SEC response"), cached, minimum_coverage=1
    )

    assert selected == cached
    assert error == "ConnectionError"


def test_reference_refresh_preloads_active_tickers_and_preserves_close_missing(session) -> None:
    as_of = date(2026, 8, 18)
    captured_at = datetime(2026, 8, 18, 22, tzinfo=UTC)
    template = active_security_inputs(session, as_of)[0]
    inputs = [template] + [
        template.model_copy(
            update={
                "ticker": f"BATCH{index}",
                "name": f"Batch Company {index}",
                "cik": f"{index + 1:010d}",
            }
        )
        for index in range(25)
    ]
    select_count = 0

    def count_selects(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: object,
    ) -> None:
        nonlocal select_count
        if statement.lstrip().upper().startswith("SELECT"):
            select_count += 1

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", count_selects)
    try:
        assert (
            refresh_point_in_time_universe(
                session,
                inputs,
                as_of,
                captured_at=captured_at,
                close_missing=True,
            )
            == 25
        )
    finally:
        event.remove(engine, "before_cursor_execute", count_selects)

    assert select_count == 1
    assert session.scalar(select(Security).where(Security.ticker == "TEST")).active_to is None

    refresh_point_in_time_universe(
        session,
        [],
        as_of + timedelta(days=1),
        captured_at=captured_at + timedelta(days=1),
        close_missing=True,
    )
    assert session.scalar(select(Security).where(Security.ticker == "TEST")).active_to == as_of
