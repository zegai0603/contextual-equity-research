from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from quant_research.domain.source_schemas import MarketBar
from quant_research.services.market_calendar import NEW_YORK, is_us_equity_session
from trials.ipo_lockup_expiry_short.shadow import COST, FEE, LOOKS, SLIP, flags_of, shadow

LISTED = date(2026, 9, 1)  # day 180 is Sunday 2027-02-28, so the event day is 2027-03-01
ENTRY, EVENT = date(2026, 12, 30), date(2027, 3, 1)  # 40 sessions apart (three holidays)
ASSETS = [
    {"symbol": "NEWCO", "name": "Newco Robotics, Inc. Class A Common Stock"},
    {"symbol": "OLDCO", "name": "Oldco Holdings Inc. Common Stock"},
    {"symbol": "NEWCO.WS", "name": "Newco Robotics, Inc. Warrant"},
    {"symbol": "NEWCO.PRA", "name": "Newco Robotics, Inc. 6% Preferred"},
    {"symbol": "NEWCF", "name": "Newco Robotics, Inc.", "exchange": "OTC"},
]
FILINGS = [("NEWCO ROBOTICS, INC.", LISTED), ("OLDCO HOLDINGS INC", date(2026, 10, 1))]


class _Market:
    """NEWCO lists on LISTED at 100 and closes the event day at 80; OLDCO and SPY are flat."""

    async def get_bars(
        self, symbols: list[str], start: datetime, end: datetime, timeframe: str = "1Day"
    ) -> list[MarketBar]:
        assert symbols == ["SPY", "NEWCO", "OLDCO"]  # no warrant, preferred or OTC line
        bars = []
        day = start.date()
        while day < end.date():
            for symbol in symbols * is_us_equity_session(day):
                if symbol != "NEWCO" or day >= LISTED:
                    close = "80" if (symbol, day) == ("NEWCO", EVENT) else "100"
                    bars.append(
                        MarketBar(
                            ticker=symbol,
                            timestamp=datetime.combine(day, time(16), tzinfo=NEW_YORK),
                            open=Decimal("100"),
                            high=Decimal("100"),
                            low=Decimal("80"),
                            close=Decimal(close),
                            volume=1_000_000,
                            feed="sip",
                            delay_seconds=0,
                        )
                    )
            day += timedelta(days=1)
        return bars


def test_before_the_look_the_report_holds_counts_only() -> None:
    flags = {ENTRY - timedelta(days=1): {"none": [], "hard": ["NEWCO"]}}
    report = asyncio.run(shadow(FILINGS, ASSETS, _Market(), flags, EVENT + timedelta(days=1)))

    assert report["signals"] == {"easy": 0, "hard": 1, "none": 0, "unknown": 0}  # not the follow-on
    assert report["covered"] == 1
    assert report["return"] == f"not read before {LOOKS[0].isoformat()}"
    assert report["easy_not_listed"] == 0
    # the entry day's bar is unfinished on the entry day itself
    assert sum(asyncio.run(shadow(FILINGS, ASSETS, _Market(), {}, ENTRY))["signals"].values()) == 0


def test_the_look_scores_the_short_net_of_costs_and_waits_for_twenty_signals() -> None:
    report = asyncio.run(shadow(FILINGS, ASSETS, _Market(), {}, LOOKS[0]))

    sale, bought = 100 * (1 - SLIP), 80 * (1 + SLIP)
    held = sum(is_us_equity_session(ENTRY + timedelta(days=d)) for d in range((EVENT - ENTRY).days))
    net = (
        ((1 - COST) / (1 + COST) - 1)
        - (bought * (1 + COST) / (sale * (1 - COST)) - 1)
        - FEE / 252 * (100 * held + 80) / sale
    )
    assert held == 40
    assert report["return"]["unknown"] == {
        "signals": 1,
        "mean_percent": pytest.approx(round(100 * net, 2)),
        "above_zero": 1,
    }
    assert report["return"]["pass"] is False  # fewer than 20 easy-to-borrow signals


def test_an_easy_signal_missing_from_the_days_lists_is_counted_and_still_easy() -> None:
    def report(day: dict[str, list[str]]) -> dict[str, object]:
        today = EVENT + timedelta(days=1)
        return asyncio.run(shadow(FILINGS, ASSETS, _Market(), {ENTRY: day}, today))

    missing = report({"none": [], "hard": [], "easy": ["OTHER"]})
    assert (missing["signals"]["easy"], missing["easy_not_listed"]) == (1, 1)
    assert report({"none": [], "hard": [], "easy": ["NEWCO"]})["easy_not_listed"] == 0
    # a day saved before the easy list was kept cannot tell
    assert report({"none": [], "hard": []})["easy_not_listed"] == 0


def test_flags_put_each_listed_symbol_under_its_reading() -> None:
    assets = [
        {"symbol": "A", "shortable": True, "easy_to_borrow": True},
        {"symbol": "B", "shortable": True, "easy_to_borrow": False},
        {"symbol": "C", "shortable": False, "easy_to_borrow": False},
        # borrow_status replaced the easy_to_borrow flag and wins when both are present
        {
            "symbol": "D",
            "shortable": True,
            "borrow_status": "hard_to_borrow",
            "easy_to_borrow": True,
        },
        {"symbol": "E", "shortable": True, "borrow_status": "easy_to_borrow"},
    ]
    assert flags_of(assets) == {"none": ["C"], "hard": ["B", "D"], "easy": ["A", "E"]}
    with pytest.raises(ValueError, match="no borrow field"):
        flags_of([{"symbol": "A", "shortable": True}])
