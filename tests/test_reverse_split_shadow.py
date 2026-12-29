from __future__ import annotations

import asyncio
import json
import plistlib
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from quant_research.domain.source_schemas import MarketBar
from quant_research.services.market_calendar import NEW_YORK, is_us_equity_session
from trials.ipo_lockup_expiry_short.shadow import COST, FEE, SLIP
from trials.reverse_split_short.shadow import (
    LABEL,
    LOOKS,
    START,
    capture,
    common_stock,
    flag_on,
    plist,
    saved_captures,
    shadow,
)

EX = date(2027, 1, 4)
SESSIONS = [
    day for day in (EX + timedelta(days=d) for d in range(120)) if is_us_equity_session(day)
]
ENTRY, COVER = SESSIONS[1], SESSIONS[61]  # the cover is 60 sessions after the entry
# every stock closes the ex-date at $10 after a 1-for-10 split, on $20 million a day
SPLITS = [
    ("GOOD", EX, 10.0),
    ("GOOD", EX, 10.0),  # a repeated record
    ("TINY", EX, 1.5),  # under 2 old shares per new share
    ("SPUN", EX, 2.0),  # a spin-off recorded as a split: the unadjusted close did not rise
    ("CHEAP", EX, 10.0),  # $4 on the ex-date
    ("THIN", EX, 10.0),  # $5 million a day
    ("NEW", EX, 10.0),  # listed 30 days before
    ("FELL", EX, 10.0),  # the low of the ex-date 11% under the previous close
    ("NOFILL", EX, 10.0),  # opens the entry day under the limit and never trades through it
    ("FUND", EX, 10.0),
    ("OLD", START - timedelta(days=3), 10.0),  # before the start
    ("PREF.A", EX, 10.0),
]


class _Market:
    """SPY is 100 and closes the entry day at 101. GOOD is flat at 10 through the entry day's
    open, closes that day at 9 and the cover day at 8."""

    def __init__(self, extra: tuple[str, ...] = ()) -> None:
        self.extra = extra

    async def get_bars(
        self,
        symbols: list[str],
        start: datetime,
        end: datetime,
        timeframe: str = "1Day",
        *,
        adjustment: str = "all",
    ) -> list[MarketBar]:
        asked = {  # no factor under 2, no suffix; adjusted bars only for liquid common stocks
            "raw": ["SPY", "CHEAP", "FELL", "FUND", "GOOD", "NEW", "NOFILL", "SPUN", "THIN"],
            "all": ["SPY", "FELL", "GOOD", "NOFILL"],
        }[adjustment]
        assert symbols == sorted([*asked, *self.extra], key=lambda s: (s != "SPY", s))
        bars = []
        day = start.date()
        while day < end.date():
            for symbol in symbols * is_us_equity_session(day):
                if symbol == "NEW" and day < EX - timedelta(days=30):
                    continue
                o = h = low = c = 10.0
                volume = 500_000 if symbol == "THIN" else 2_000_000
                if symbol == "SPY":
                    o = 100.0 if day <= ENTRY else 101.0
                    c = h = low = 100.0 if day < ENTRY else 101.0
                elif adjustment == "raw":
                    after = 4.0 if symbol == "CHEAP" else 10.0
                    before = 10.0 if symbol == "SPUN" else after / 10
                    o = h = low = c = after if day >= EX else before
                    volume = volume if day >= EX else volume * 10
                elif symbol == "FELL" and day == EX:
                    low = 8.9
                elif symbol == "NOFILL" and day == ENTRY:
                    o, h, low, c = 9.0, 9.5, 9.0, 9.0
                elif day >= ENTRY:
                    low = c = 8.0 if day == COVER else 9.0
                    o = h = 10.0 if day == ENTRY else 9.0
                bars.append(
                    MarketBar(
                        ticker=symbol,
                        timestamp=datetime.combine(day, time(16), tzinfo=NEW_YORK),
                        open=Decimal(str(o)),
                        high=Decimal(str(h)),
                        low=Decimal(str(low)),
                        close=Decimal(str(c)),
                        volume=volume,
                        feed="sip",
                        delay_seconds=0,
                    )
                )
            day += timedelta(days=1)
        return bars


async def _common(symbol: str) -> bool:
    return symbol != "FUND"


def _row(symbol: str, **fields: Any) -> dict[str, Any]:
    """A captured stock: active, shortable and easy to borrow unless ``fields`` say otherwise."""
    row = {"symbol": symbol, "ex_date": EX.isoformat(), "status": "active", "shortable": True}
    return row | {"borrow_status": "easy_to_borrow"} | fields


def _report(
    captures: dict, today: date, splits: list = SPLITS, market: _Market | None = None
) -> dict:
    return asyncio.run(shadow(splits, market or _Market(), _common, captures, today))


def test_before_the_look_the_report_holds_counts_only() -> None:
    # a capture on the ex-date does not stand in for the entry day, nor for a stock it lacks
    later = (COVER + timedelta(days=9)).isoformat()
    rows = [_row("GOOD", borrow_status="hard_to_borrow"), _row("GONE"), _row("X", ex_date=later)]
    captures = {EX: {"0820": rows}}
    report = _report(captures, COVER + timedelta(days=1))

    assert (report["reverse_splits"], report["liquid"], report["common_stocks"]) == (8, 4, 3)
    assert (report["signals"], report["filled"], report["covered"]) == (2, 1, 1)  # not FELL
    assert report["flag_on_ex_date"] == {"easy": 0, "hard": 1, "none": 0, "unknown": 1}
    assert report["flag_on_entry_day"] == {"easy": 0, "hard": 0, "none": 0, "unknown": 2}
    assert report["entry_day_flag_captured_at"] == {}
    # GONE was captured on its ex-date and is in no record now; X's ex-date has not come
    assert report["captured_not_in_sample"] == 1
    assert report["return"] == f"not read before {LOOKS[0].isoformat()}"
    # the entry day's bar is unfinished on the entry day itself, and the short is open until
    # the cover day is over
    assert _report(captures, ENTRY)["signals"] == 0
    assert _report(captures, COVER)["covered"] == 0


def test_the_look_scores_the_short_net_of_costs_and_splits_off_the_entry_day() -> None:
    # the day's last capture is the one read
    last = [_row("GOOD"), {"symbol": "NOFILL", "ex_date": EX.isoformat(), "missing": True}]
    captures = {ENTRY: {"0820": [_row("GOOD", shortable=False)], "0920": last}}
    report = _report(captures, LOOKS[0])

    sale, bought = 10 * (1 - SLIP), 8 * (1 + SLIP)  # the sale is above the 9.70 limit
    net = (101 / 100 - 1) - (bought / sale - 1) - 4 * COST - FEE / 252 * (9 * 60 + 8) / sale
    entry_day = 101 / 100 - 9 / sale
    assert report["flag_on_entry_day"] == {"easy": 1, "hard": 0, "none": 1, "unknown": 0}
    assert report["entry_day_flag_captured_at"] == {"0920": 2}
    assert report["captured_not_in_sample"] == 0
    assert report["return"]["easy"] == {
        "signals": 1,
        "mean_percent": pytest.approx(round(100 * net, 2)),
        "above_zero": 1,
        "entry_day_percent": pytest.approx(round(100 * entry_day, 2)),
        "remainder_percent": pytest.approx(round(100 * (net - entry_day), 2)),
    }
    assert report["return"]["none"]["signals"] == 0  # the unfilled order has no return
    assert report["return"]["pass"] is False  # fewer than 15 easy-to-borrow signals


def test_fifteen_easy_signals_pass_at_the_first_look() -> None:
    more = tuple(f"GOOD{letter}" for letter in "ABCDEFGHIJKLMN")
    splits = [*SPLITS, *((symbol, EX, 10.0) for symbol in more)]
    captures = {ENTRY: {"0920": [_row(symbol) for symbol in ("GOOD", *more)]}}
    report = _report(captures, LOOKS[1], splits, _Market(more))

    assert report["return"]["look"] == LOOKS[0].isoformat()
    assert report["return"]["easy"]["signals"] == 15
    assert report["return"]["pass"] is True


def test_the_flag_comes_from_the_capture_of_the_day_itself() -> None:
    rows = [
        {"symbol": "A", "ex_date": EX.isoformat(), "missing": True},
        _row("B", status="inactive"),
        _row("C", shortable=False),
        _row("D", borrow_status="hard_to_borrow"),
        _row("E"),
        # the older field, read when Alpaca sends no borrow_status
        {"symbol": "F", "ex_date": EX.isoformat(), "status": "active", "shortable": True}
        | {"easy_to_borrow": True},
    ]
    captures = {EX: {"0820": rows}}
    flags = [flag_on(captures, symbol, EX)[0] for symbol in "ABCDEF"]
    assert flags == ["none", "none", "none", "hard", "easy", "easy"]
    assert flag_on(captures, "G", EX) == ("unknown", "0820")  # captured, but not this stock
    bare = {"symbol": "H", "ex_date": EX.isoformat(), "status": "active", "shortable": True}
    assert flag_on({EX: {"0820": [bare]}}, "H", EX) == ("unknown", "0820")  # no borrow field
    assert flag_on(captures, "E", ENTRY) == ("unknown", None)  # no capture that day


NOW = datetime(2027, 1, 5, 8, 20, tzinfo=NEW_YORK)  # a Tuesday


class _Alpaca:
    def __init__(self, splits: list[tuple[str, date, str]], assets: dict[str, dict]) -> None:
        self.assets, self.client = assets, self
        self.actions = [
            SimpleNamespace(
                action_type="reverse_splits",
                initiating_symbol=symbol,
                effective_date=ex,
                old_rate=Decimal(old),
                new_rate=Decimal(1),
            )
            for symbol, ex, old in splits
        ]

    async def get_corporate_actions(self, start: date, end: date) -> list[SimpleNamespace]:
        assert start <= NOW.date() - timedelta(days=4) and end > NOW.date() + timedelta(days=1)
        return self.actions

    async def get(self, url: str) -> httpx.Response:
        request = httpx.Request("GET", url)
        asset = self.assets.get(url.rsplit("/", 1)[1])
        if asset is None:
            response = httpx.Response(404, request=request)
            raise httpx.HTTPStatusError("not found", request=request, response=response)
        return httpx.Response(200, json=asset, request=request)


def test_capture_saves_the_borrow_fields_of_the_reverse_splits_around_today(
    tmp_path: Path,
) -> None:
    today = NOW.date()
    splits = [
        ("SPLIT", today, "10"),
        ("GONE", today - timedelta(days=1), "10"),  # Alpaca does not know the symbol
        ("EDGE", today - timedelta(days=4), "2"),
        ("NEXT", today + timedelta(days=1), "2"),
        ("OLD", today - timedelta(days=5), "10"),
        ("FAR", today + timedelta(days=2), "10"),
        ("SMALL", today, "1.5"),
        ("PREF.A", today, "10"),
    ]
    asset = {"status": "active", "tradable": True, "shortable": True, "name": "Split Inc"}
    assets = {
        "SPLIT": asset | {"borrow_status": "easy_to_borrow", "easy_to_borrow": True},
        "EDGE": asset | {"status": "inactive", "shortable": False, "easy_to_borrow": False},
        "NEXT": asset | {"borrow_status": "hard_to_borrow"},
    }
    said = asyncio.run(capture(_Alpaca(splits, assets), NOW, tmp_path))

    out = tmp_path / "2027-01-05" / "0820.json"
    assert said == f"saved {out}: 4 stocks"
    rows = json.loads(out.read_text())
    assert all(row.pop("fetched").endswith("+00:00") for row in rows)
    kept = {"status": "active", "tradable": True, "shortable": True, "name": "Split Inc"}
    assert rows == [
        {"symbol": "EDGE", "ex_date": "2027-01-01", "tradable": True, "name": "Split Inc"}
        | {"status": "inactive", "shortable": False, "easy_to_borrow": False},
        {"symbol": "GONE", "ex_date": "2027-01-04", "missing": True},
        {"symbol": "NEXT", "ex_date": "2027-01-06", **kept, "borrow_status": "hard_to_borrow"},
        {"symbol": "SPLIT", "ex_date": "2027-01-05", **kept}
        | {"borrow_status": "easy_to_borrow", "easy_to_borrow": True},
    ]
    captures = saved_captures(tmp_path)
    flags = [flag_on(captures, symbol, today) for symbol in ("SPLIT", "NEXT", "GONE", "EDGE")]
    assert flags == [("easy", "0820"), ("hard", "0820"), ("none", "0820"), ("none", "0820")]

    # a second run in the same minute leaves the file as it is
    again = asyncio.run(capture(_Alpaca([], {}), NOW, tmp_path))
    assert again == f"no capture: {out} exists"
    assert len(json.loads(out.read_text())) == 4


def test_capture_with_nothing_to_watch_still_saves_a_file(tmp_path: Path) -> None:
    asyncio.run(capture(_Alpaca([], {}), NOW.replace(hour=9), tmp_path))

    assert saved_captures(tmp_path) == {NOW.date(): {"0920": []}}


@pytest.mark.parametrize(
    "now",
    [
        NOW.replace(hour=7, minute=59),
        NOW.replace(hour=9, minute=30),  # the open
        NOW.replace(day=9),  # a Saturday
    ],
)
def test_capture_does_nothing_outside_its_window(now: datetime, tmp_path: Path) -> None:
    said = asyncio.run(capture(None, now, tmp_path))  # Alpaca is not asked

    assert said == "no capture: it is not 08:00 to 09:30 on a New York weekday"
    assert list(tmp_path.iterdir()) == []


def test_the_launch_agent_runs_capture_at_minute_twenty_of_every_hour() -> None:
    agent = plistlib.loads(plist().encode())  # written only by ``install``, never loaded here

    assert agent["Label"] == LABEL == "dev.contextual.reverse-split-flags"
    assert agent["ProgramArguments"][1:] == ["-m", "trials.reverse_split_short.shadow", "capture"]
    assert agent["StartCalendarInterval"] == {"Minute": 20}
    assert "RunAtLoad" not in agent


@pytest.mark.parametrize(
    ("symbol", "exchange", "name", "expected"),
    [
        ("ALIT", "NYSE", "Alight, Inc.", True),
        ("SVC", "NASDAQ", "Service Properties Trust Common Shares of Beneficial Interest", True),
        ("SQQQ", "NASDAQ", "ProShares UltraPro Short QQQ", False),  # Nasdaq's fund flag alone
        ("QID", "ARCA", "ProShares UltraShort QQQ", False),  # delisted: the exchange alone
        ("RKLZ", "NASDAQ", "Tidal Trust II Defiance Daily Target 2x Short RKLB ETF", False),
        ("FAX", "AMEX", "abrdn Asia-Pacific Income Fund, Inc", False),
        ("VXX", "NYSE", "iPath Series B S&P 500 VIX Short-Term Futures ETN", False),
        ("BIPH", "NYSE", "Brookfield Infrastructure Finance ULC 5.000% Notes due 2081", False),
        ("AIRTP", "NASDAQ", "Air T Funding Alpha Income Trust Preferred Securities", False),
        ("UXIN", "NASDAQ", "Uxin Limited ADS", False),
        ("BABA", "NYSE", "Alibaba Group Holding Limited American Depositary Shares", False),
        ("ABCW", "NASDAQ", "Abc Corp Warrant", False),
        ("ABCR", "NASDAQ", "Abc Corp Right", False),
        ("ABCU", "NASDAQ", "Abc Corp Unit", False),
        ("ET", "NYSE", "Energy Transfer LP Common Units", False),
        ("SPAC", "NASDAQ", "Abc Acquisition Corp. Class A Common Stock", False),
        ("FUNC", "NASDAQ", "First United Corporation Common Stock", True),  # not a unit
        ("RMV", "NYSE", "Rightmove Inc", True),  # not a right
        ("PFBC", "NASDAQ", "Preferred Bank Common Stock", True),
        ("TCBIP", "NASDAQ", "Texas Capital Bancshares Non Cumulative Preferred Perpetual", False),
    ],
)
def test_common_stock(symbol: str, exchange: str, name: str, expected: bool) -> None:
    asset = {"symbol": symbol, "exchange": exchange, "name": name}
    assert common_stock(asset, {"SQQQ"}) is expected
