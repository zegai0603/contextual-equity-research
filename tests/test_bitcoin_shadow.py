from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from quant_research.domain.source_schemas import MarketBar
from quant_research.services.bitcoin_shadow import (
    AVERAGE,
    BENCHMARK,
    FUND,
    RETURN_LOOK,
    START,
    bitcoin_shadow,
)
from quant_research.services.market_calendar import NEW_YORK, is_us_equity_session


class _Market:
    """IBIT flat at 50 before the start, then the given closes; SPY flat at 100."""

    def __init__(self, after: list[float], before: int = 60) -> None:
        days: list[date] = []
        day = START - timedelta(days=1)
        while len(days) < before:
            if is_us_equity_session(day):
                days.insert(0, day)
            day -= timedelta(days=1)
        day = START
        while len(days) < before + len(after):
            if is_us_equity_session(day):
                days.append(day)
            day += timedelta(days=1)
        self.fund = dict(zip(days, [50.0] * before + after, strict=True))

    async def get_bars(
        self, symbols: list[str], start: datetime, end: datetime, timeframe: str = "1Day"
    ) -> list[MarketBar]:
        assert symbols == [FUND, BENCHMARK] and timeframe == "1Day"
        return [
            MarketBar(
                ticker=symbol,
                timestamp=datetime.combine(day, time(16), tzinfo=NEW_YORK),
                open=Decimal(str(price)),
                high=Decimal(str(price)),
                low=Decimal(str(price)),
                close=Decimal(str(price)),
                volume=1,
                feed="sip",
                delay_seconds=0,
            )
            for day, close in self.fund.items()
            if start <= datetime.combine(day, time(16), tzinfo=NEW_YORK) < end
            for symbol, price in ((FUND, close), (BENCHMARK, 100.0))
        ]


def test_before_the_look_the_report_holds_counts_only() -> None:
    market = _Market([60.0, 66.0, 72.6, 40.0, 40.0])
    # Run during the last session, its unfinished bar is not yet a close.
    during = asyncio.run(bitcoin_shadow(market, max(market.fund)))
    assert during["signals"] == 4
    report = asyncio.run(bitcoin_shadow(market, max(market.fund) + timedelta(days=1)))

    assert report["signals"] == 5 and report["signals_to_hold"] == 3 and report["switches"] == 1
    assert report["return"] == f"not read before {RETURN_LOOK.isoformat()}"


def test_at_the_look_a_signal_is_traded_one_close_later_and_costs_are_charged() -> None:
    # Above the average after the first three closes, below it after the fall to 40.
    market = _Market([60.0, 66.0, 72.6, 40.0, 40.0, 40.0])
    report = asyncio.run(bitcoin_shadow(market, RETURN_LOOK))["return"]

    # Signals: hold, hold, hold, cash, ... The first is bought at the second close, so the rule
    # earns the third and fourth sessions' moves (+10% less 10 bps, then the fall to 40), is told
    # to hold once more for the fifth (flat) and is in cash, 10 bps poorer, for the sixth.
    held = (1.1 - 0.001) * (40 / 72.6) * (1 - 0.001) - 1
    assert report["sessions"] == 4
    assert report["rule_percent"] == round(100 * held, 2)
    assert report["fund_held_percent"] == round(100 * (40 / 66 - 1), 2)
    assert report["spy_percent"] == 0.0 and report["pass"] is False


def test_it_refuses_to_run_without_its_average() -> None:
    with pytest.raises(ValueError, match=f"{AVERAGE} closes"):
        asyncio.run(bitcoin_shadow(_Market([60.0], before=10), START))
