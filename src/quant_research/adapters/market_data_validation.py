from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, date, datetime, time
from decimal import Decimal

from quant_research.domain.source_schemas import MarketBar

logger = logging.getLogger(__name__)


class MarketDataValidationError(RuntimeError):
    """Raised when a provider bar batch does not satisfy the requested contract."""


def _boundary(value: date | datetime) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.combine(value, time.min, tzinfo=UTC)


def validate_market_bar_batch(
    bars: Iterable[MarketBar],
    *,
    requested_symbols: Iterable[str],
    start: date | datetime,
    end: date | datetime,
    max_rows: int,
) -> list[MarketBar]:
    """Bind every returned row to symbols, half-open range, session, and OHLCV rules."""

    allowed = {symbol.strip().upper() for symbol in requested_symbols if symbol.strip()}
    if not allowed:
        raise MarketDataValidationError("market-data request has no symbols")
    start_at = _boundary(start)
    end_at = _boundary(end)
    if start_at >= end_at:
        raise MarketDataValidationError("market-data request range is empty or reversed")

    output = list(bars)
    if not output:
        raise MarketDataValidationError("market-data response contained no bars")
    if len(output) > max_rows:
        raise MarketDataValidationError("market-data response exceeded the row budget")

    seen_sessions: set[tuple[str, date]] = set()
    kept: list[MarketBar] = []
    for bar in output:
        ticker = bar.ticker.strip().upper()
        if ticker not in allowed or ticker != bar.ticker:
            raise MarketDataValidationError("market-data response contained an unexpected symbol")
        observed = bar.timestamp.astimezone(UTC) if bar.timestamp.tzinfo else None
        if observed is None or not start_at <= observed < end_at:
            raise MarketDataValidationError(
                "market-data response contained an out-of-range timestamp"
            )
        session_key = (ticker, observed.date())
        if session_key in seen_sessions:
            raise MarketDataValidationError("market-data response contained a duplicate session")
        seen_sessions.add(session_key)

        prices: tuple[Decimal, ...] = (bar.open, bar.high, bar.low, bar.close)
        if any(not price.is_finite() for price in prices):
            raise MarketDataValidationError("market-data response contained a non-finite price")
        if any(price <= 0 for price in prices):
            # One provider glitch must not fail the whole batch and stall daily research;
            # the symbol simply has no bar for that session.
            logger.warning("Dropped non-positive market bar: %s at %s", ticker, observed)
            continue
        if bar.low > min(bar.open, bar.close) or bar.high < max(bar.open, bar.close):
            raise MarketDataValidationError("market-data response contained incoherent OHLC")
        if bar.low > bar.high:
            raise MarketDataValidationError("market-data response contained incoherent OHLC")
        if bar.volume < 0:
            raise MarketDataValidationError("market-data response contained negative volume")
        kept.append(bar)
    return kept
