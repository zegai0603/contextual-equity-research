from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from quant_research.domain.source_schemas import MarketBar
from quant_research.services.market_calendar import NEW_YORK, is_us_equity_session
from quant_research.services.month_end_shadow import (
    RETURN_LOOK,
    START,
    decision_time,
    deviation,
    in_window,
    month_end_shadow,
    tilt,
)

CALM_UPTREND = [100.0 + day for day in range(220)]
DOWNTREND = [400.0 - day for day in range(220)]


def test_window_is_the_five_sessions_before_each_of_the_last_five() -> None:
    december = [date(2026, 12, day) for day in range(1, 32)]
    # 25 December is a holiday, so the last five sessions are 24, 28, 29, 30 and 31.
    assert [day.day for day in december if is_us_equity_session(day) and in_window(day)] == [
        23,
        24,
        28,
        29,
        30,
    ]
    assert not any(in_window(date(year, 7, 3)) for year in range(2026, 2040))


def test_decision_is_fifteen_minutes_before_the_close_on_half_days_too() -> None:
    assert decision_time(date(2026, 12, 23)).time() == time(15, 45)
    assert decision_time(date(2026, 12, 24)).time() == time(12, 45)
    # Thanksgiving 2027 is 25 November.
    assert decision_time(date(2027, 11, 26)).time() == time(12, 45)
    assert decision_time(date(2027, 11, 24)).time() == time(15, 45)


def test_tilt_fades_the_side_that_ran_ahead() -> None:
    # Stocks 4% ahead of bonds move a 60/40 mix to 60.94% stocks.
    assert tilt(1.04, 1.0) == -1
    assert tilt(1.02, 1.0) == 0
    assert tilt(0.96, 1.0) == 1
    assert tilt(1.0, 1.04) == 1


def test_exposure_stays_between_one_and_two() -> None:
    assert deviation(CALM_UPTREND, -1) == -1
    assert deviation(CALM_UPTREND, 1) == 0
    assert deviation(DOWNTREND, 1) == 1
    assert deviation(DOWNTREND, -1) == 0
    with pytest.raises(ValueError, match="200 closes"):
        deviation(CALM_UPTREND[:50], 1)


class _Market:
    """SPY up a steady 0.25% a session and IEF flat: a calm uptrend, stocks ahead by month-end."""

    def __init__(self, today: date, decision_discount: float = 1.0) -> None:
        self.today, self.discount = today, decision_discount
        self.close: dict[date, float] = {}
        day, price = START - timedelta(days=320), 100.0
        while day <= today:
            if is_us_equity_session(day):
                self.close[day] = price = price * 1.0025
            day += timedelta(days=1)

    def _bar(self, ticker: str, at: datetime, price: float) -> MarketBar:
        value = Decimal(str(price))
        return MarketBar(
            ticker=ticker,
            timestamp=at,
            open=value,
            high=value,
            low=value,
            close=value,
            volume=1,
            feed="sip",
            delay_seconds=900,
        )

    async def get_bars(
        self, symbols: list[str], start: datetime, end: datetime, timeframe: str = "1Day"
    ) -> list[MarketBar]:
        if timeframe == "15Min":
            # Alpaca also returns a bar that opens at `end`, which is past the decision.
            assert start == decision_time(start.astimezone(NEW_YORK).date()) - timedelta(minutes=15)
            assert end - start < timedelta(minutes=15)
            price = self.close[start.astimezone(NEW_YORK).date()] * self.discount
            return [self._bar("SPY", start, price), self._bar("IEF", start, 90.0)]
        return [
            self._bar(ticker, datetime.combine(day, time(), tzinfo=NEW_YORK), price)
            for day, close in self.close.items()
            for ticker, price in (("SPY", close), ("IEF", 90.0))
        ]


def test_before_the_return_look_the_report_holds_counts_only() -> None:
    report = asyncio.run(month_end_shadow(_Market(date(2027, 1, 5)), date(2027, 1, 5)))

    assert report == {
        "start": "2026-12-17",
        "through": "2026-12-30",
        "decision_days": 5,
        "tilts": {"up": 0, "down": 5},
        "exposure_changes": 5,
        "same_at_close": 5,
        "mean_gap_to_close_bps": 0.0,
        "return": "not read before 2027-12-01",
    }


def test_a_reading_that_differs_from_the_close_is_counted() -> None:
    # 3% under the close, stocks are no longer far enough ahead of bonds to tilt.
    market = _Market(date(2027, 1, 5), decision_discount=0.97)
    report = asyncio.run(month_end_shadow(market, date(2027, 1, 5)))

    assert report["tilts"] == {"up": 0, "down": 0}
    assert report["same_at_close"] == 0
    assert report["mean_gap_to_close_bps"] == 300.0


def test_the_return_is_read_from_the_look_date_and_covers_twelve_month_ends() -> None:
    today = RETURN_LOOK + timedelta(days=30)
    report = asyncio.run(month_end_shadow(_Market(today), today))

    assert report["decision_days"] == 60
    assert report["through"] == "2027-11-29"
    # Each month: one notch down for five sessions that each rose 0.25%, and 10 bps a side.
    assert report["return"] == {
        "effect_points": pytest.approx(12 * (5 * -0.25 - 0.2)),
        "months": 12,
        "months_helped": 0,
        "pass": False,
    }


def test_a_run_during_a_decision_day_waits_for_its_close() -> None:
    # The market serves today's unfinished bar; the decision 15 minutes before today's close
    # may still lie ahead, so today is scored only from the next day's run.
    today = date(2026, 12, 23)
    assert in_window(today)
    report = asyncio.run(month_end_shadow(_Market(today), today))

    assert (report["decision_days"], report["through"]) == (0, None)
    tomorrow = asyncio.run(month_end_shadow(_Market(today), today + timedelta(days=1)))
    assert (tomorrow["decision_days"], tomorrow["through"]) == (1, "2026-12-23")
