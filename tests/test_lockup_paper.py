from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time, timedelta
from typing import Any

import httpx
import pytest

from quant_research.config import Settings
from quant_research.services.market_calendar import NEW_YORK
from tests.test_lockup_shadow import ASSETS, ENTRY, EVENT, FILINGS, _Market
from trials.ipo_lockup_expiry_short import paper as paper_module
from trials.ipo_lockup_expiry_short.paper import keys, paper, signals

DAY, COVER = date(2027, 1, 5), date(2027, 3, 3)  # sessions


def _signal(symbol: str = "NEWCO", dollars: float = 50e6, entry: date = DAY) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "entry": entry,
        "cover": COVER,
        "dollars": dollars,
        "close": 20.0,
        "spy_close": 500.0,
    }


class _Broker:
    """Orders fill at once when ``fills``; a fill moves the position."""

    def __init__(self, fills: bool = False, assets: dict[str, dict[str, Any]] | None = None):
        self.fills, self.assets = fills, assets or {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.positions: dict[str, float] = {}
        self.cancelled: list[str] = []
        self.refuses = self.times_out = ""
        self.price = 20.0  # every position's price, for its market value

    async def get_account(self) -> dict[str, Any]:
        return {"equity": "100000"}

    async def get_positions(self) -> list[dict[str, Any]]:
        return [
            {"symbol": s, "qty": str(q), "market_value": str(q * self.price)}
            for s, q in self.positions.items()
            if q
        ]

    async def get_asset(self, symbol: str) -> dict[str, Any]:
        return self.assets.get(symbol, {"shortable": True, "borrow_status": "easy_to_borrow"})

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        return self.orders.get(client_order_id)

    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["symbol"] == self.refuses:
            request = httpx.Request("POST", "https://paper-api.alpaca.markets/v2/orders")
            response = httpx.Response(403, text="insufficient buying power", request=request)
            raise httpx.HTTPStatusError("403", request=request, response=response)
        if payload["symbol"] == self.times_out:
            raise httpx.ReadTimeout("timed out")
        filled = payload["qty"] if self.fills else "0"
        order = payload | {
            "id": payload["client_order_id"],
            "status": "filled" if self.fills else "accepted",
            "filled_qty": filled,
        }
        self.orders[payload["client_order_id"]] = order
        sign = 1 if payload["side"] == "buy" else -1
        self.positions[payload["symbol"]] = self.positions.get(payload["symbol"], 0) + sign * float(
            filled
        )
        return order

    async def cancel_order(self, broker_order_id: str) -> bool:
        self.orders[broker_order_id]["status"] = "canceled"
        self.cancelled.append(broker_order_id)
        return True


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=NEW_YORK)


def _pass(sigs: list[dict[str, Any]], broker: _Broker, now: datetime, stop: str | None = None):
    return asyncio.run(paper(sigs, broker, now, stop))


def test_signals_are_the_shadows_and_include_todays_entry() -> None:
    assert asyncio.run(signals(FILINGS, ASSETS, _Market(), ENTRY - timedelta(days=1))) == []
    (found,) = asyncio.run(signals(FILINGS, ASSETS, _Market(), ENTRY))
    assert found == {
        "symbol": "NEWCO",
        "entry": ENTRY,
        "cover": EVENT,
        "dollars": 100e6,
        "close": 100.0,
        "spy_close": 100.0,
    }


def test_before_the_open_both_legs_go_once_as_opening_auction_orders() -> None:
    broker = _Broker()
    report = _pass([_signal()], broker, _at(DAY, 9))
    short, spy = (
        broker.orders["lockup-NEWCO-20270105-short"],
        broker.orders["lockup-NEWCO-20270105-spy"],
    )
    assert (short["side"], short["qty"], short["time_in_force"]) == ("sell", "250", "opg")  # 5%
    assert (short["type"], short["limit_price"]) == ("limit", "19.40")  # 0.97 x the close
    assert (spy["side"], spy["qty"], spy["time_in_force"]) == ("buy", "10", "opg")  # same dollars
    assert [e["event"] for e in report["events"]] == ["sent", "sent"]
    assert report["slots_used"] == 1
    again = _pass([_signal()], broker, _at(DAY, 9, 10))
    assert again["events"] == [] and len(broker.orders) == 2
    # between 9:28 and the open nothing can go
    assert _pass([_signal("LATE")], _Broker(), _at(DAY, 9, 29))["waiting"] == ["LATE"]


def test_a_hard_to_borrow_or_unshortable_name_sends_nothing() -> None:
    broker = _Broker(
        assets={
            "HARD": {"shortable": True, "borrow_status": "hard_to_borrow"},
            "NONE": {"shortable": False, "borrow_status": "hard_to_borrow"},
        }
    )
    report = _pass([_signal("HARD"), _signal("NONE")], broker, _at(DAY, 9))
    assert not broker.orders
    assert {(e["event"], e["symbol"], e["shortable"]) for e in report["events"]} == {
        ("refused_by_flag", "HARD", True),
        ("refused_by_flag", "NONE", False),
    }


def test_at_most_ten_slots_highest_dollar_volume_first() -> None:
    broker = _Broker()
    sigs = [_signal(f"S{i:02d}", dollars=(20 + i) * 1e6) for i in range(11)]
    report = _pass(sigs, broker, _at(DAY, 9))
    assert report["slots_used"] == 10
    assert "lockup-S00-20270105-short" not in broker.orders
    assert report["events"][-1] == {"event": "no_free_slot", "symbol": "S00", "entry": "2027-01-05"}


def test_late_and_missed_entries() -> None:
    broker = _Broker()
    report = _pass([_signal()], broker, _at(DAY, 11))
    assert broker.orders["lockup-NEWCO-20270105-short"]["time_in_force"] == "day"
    assert report["events"][0]["late"] is True
    after = _pass([_signal("GONE")], broker, _at(DAY, 16, 30))
    assert after["events"] == [{"event": "missed_entry", "symbol": "GONE", "entry": "2027-01-05"}]
    yesterday = _signal("OLD", entry=date(2027, 1, 4))
    nextday = _pass([yesterday], broker, _at(DAY, 9))
    assert nextday["events"] == [{"event": "missed_entry", "symbol": "OLD", "entry": "2027-01-04"}]
    assert "lockup-GONE-20270105-short" not in broker.orders


def test_a_broker_refusal_is_recorded_and_sends_no_spy() -> None:
    broker = _Broker()
    broker.refuses = "NEWCO"
    report = _pass([_signal()], broker, _at(DAY, 9))
    assert not broker.orders
    assert report["events"] == [
        {
            "event": "refused_by_broker",
            "order": "lockup-NEWCO-20270105-short",
            "text": "insufficient buying power",
        }
    ]


def test_the_stop_blocks_entries_but_not_covers() -> None:
    broker = _Broker(fills=True)
    _pass([_signal()], broker, _at(DAY, 9))
    broker.orders["lockup-NEWCO-20270105-spy"]["filled_qty"] = "7"  # a partial SPY fill
    broker.positions["SPY"] = 7
    broker.fills = False
    sigs = [_signal(), _signal("NEW", entry=COVER)]
    report = _pass(sigs, broker, _at(COVER, 10), stop="halt\n")
    cover = broker.orders["lockup-NEWCO-20270105-cover"]
    spyout = broker.orders["lockup-NEWCO-20270105-spyout"]
    assert (cover["side"], cover["qty"], cover["time_in_force"]) == ("buy", "250", "cls")
    assert (spyout["side"], spyout["qty"], spyout["time_in_force"]) == ("sell", "7", "cls")
    assert "lockup-NEW-20270303-short" not in broker.orders
    assert report["events"][-1] == {
        "event": "blocked_by_stop",
        "symbol": "NEW",
        "entry": "2027-03-03",
    }
    # an unfilled entry is cancelled by the stop
    pending = _Broker()
    _pass([_signal()], pending, _at(DAY, 9))
    _pass([_signal()], pending, _at(DAY, 9, 5), stop="halt\n")
    assert pending.cancelled == ["lockup-NEWCO-20270105-short", "lockup-NEWCO-20270105-spy"]


def test_a_missed_cover_goes_on_the_next_pass_and_cover_now_covers_at_once() -> None:
    broker = _Broker(fills=True)
    _pass([_signal()], broker, _at(DAY, 9))
    assert _pass([_signal()], broker, _at(COVER, 17))["waiting"] == ["NEWCO", "SPY for NEWCO"]
    _pass([_signal()], broker, _at(COVER + timedelta(days=1), 9))
    assert broker.orders["lockup-NEWCO-20270105-cover"]["time_in_force"] == "opg"
    assert broker.positions == {"NEWCO": 0, "SPY": 0}

    now = _Broker(fills=True)
    _pass([_signal()], now, _at(DAY, 9))
    _pass([_signal()], now, _at(DAY + timedelta(days=1), 11), stop="cover-now\n")
    assert now.orders["lockup-NEWCO-cover-20270106"]["time_in_force"] == "day"
    assert now.positions == {"NEWCO": 0, "SPY": 0}


def test_a_dead_short_with_a_filled_spy_leg_sells_the_spy() -> None:
    broker = _Broker(fills=True)
    _pass([_signal()], broker, _at(DAY, 9))
    short = broker.orders["lockup-NEWCO-20270105-short"]
    short |= {"status": "canceled", "filled_qty": "0"}
    broker.positions["NEWCO"] = 0
    report = _pass([_signal()], broker, _at(DAY, 10))
    assert broker.orders["lockup-NEWCO-20270105-spyout"]["qty"] == "10"
    assert broker.positions["SPY"] == 0 and report["slots_used"] == 0


def test_the_key_guard_refuses_a_key_shared_with_another_account() -> None:
    with pytest.raises(ValueError, match="not set"):
        keys(Settings(alpaca_lockup_api_key=None))
    shared = Settings(
        alpaca_lockup_api_key="K1", alpaca_lockup_api_secret="S9", alpaca_overlay_api_key="K1"
    )
    with pytest.raises(ValueError, match="another account"):
        keys(shared)
    as_prices = Settings(
        alpaca_lockup_api_key="K9", alpaca_lockup_api_secret="S1", alpaca_data_api_secret="S1"
    )
    with pytest.raises(ValueError, match="another account"):
        keys(as_prices)
    own = Settings(alpaca_lockup_api_key="K9", alpaca_lockup_api_secret="S9", alpaca_api_key="K1")
    assert keys(own) == ("K9", "S9")


def test_the_log_keeps_each_event_once(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paper_module, "OUT", tmp_path)
    monkeypatch.setattr(paper_module, "LOG", tmp_path / "paper.jsonl")
    missed = {"event": "missed_entry", "symbol": "OLD", "entry": "2027-01-04"}
    paper_module.log({"at": "1", "events": []})
    assert not (tmp_path / "paper.jsonl").exists()
    paper_module.log({"at": "2", "events": [missed]})
    paper_module.log({"at": "3", "events": [missed, missed | {"symbol": "NEW"}]})
    lines = (tmp_path / "paper.jsonl").read_text().splitlines()
    assert [json.loads(line)["events"] for line in lines] == [
        [missed],
        [missed | {"symbol": "NEW"}],
    ]


def test_the_signals_are_worked_out_once_a_day(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    async def prospectuses(settings: Any, today: date) -> list[Any]:
        calls.append(today)
        return []

    async def none(*args: Any) -> list[Any]:
        return []

    async def found(*args: Any) -> list[dict[str, Any]]:
        return [_signal()]

    monkeypatch.setattr(paper_module, "OUT", tmp_path)
    monkeypatch.setattr(paper_module, "SIGNALS", tmp_path / "signals.json")
    monkeypatch.setattr(paper_module, "prospectuses", prospectuses)
    monkeypatch.setattr(paper_module, "listed_assets", none)
    monkeypatch.setattr(paper_module, "signals", found)
    first = asyncio.run(paper_module.day_signals(Settings(), None, DAY))
    again = asyncio.run(paper_module.day_signals(Settings(), None, DAY))
    assert first == again == [_signal()] and calls == [DAY]  # dates survive the file
    asyncio.run(paper_module.day_signals(Settings(), None, DAY + timedelta(days=1)))
    assert calls == [DAY, DAY + timedelta(days=1)]


def test_a_part_filled_short_that_died_keeps_its_slot() -> None:
    broker = _Broker()
    name = f"lockup-NEWCO-{DAY:%Y%m%d}-short"
    broker.orders[name] = {
        "id": "1",
        "client_order_id": name,
        "status": "canceled",
        "qty": "10",
        "filled_qty": "4",
    }
    broker.positions = {"NEWCO": -4.0}
    report = _pass([_signal()], broker, _at(DAY + timedelta(days=1), 8))
    assert report["slots_used"] == 1


def test_a_retry_sent_on_the_entry_day_is_counted() -> None:
    broker = _Broker(fills=True)
    _pass([_signal()], broker, _at(DAY, 9))
    broker.orders["lockup-NEWCO-20270105-short"] |= {"status": "canceled", "filled_qty": "0"}
    broker.positions["NEWCO"] = 0
    broker.fills = False
    _pass([_signal()], broker, _at(DAY, 10))  # the dead short's SPY goes out, and dies
    broker.orders["lockup-NEWCO-20270105-spyout"]["status"] = "canceled"
    broker.fills = True
    _pass([_signal()], broker, _at(DAY, 11))  # its same-day retry fills
    assert broker.orders["lockup-NEWCO-20270105-spyout-0105"]["filled_qty"] == "10"
    report = _pass([_signal()], broker, _at(DAY + timedelta(days=1), 10))
    assert report["events"] == [] and broker.positions["SPY"] == 0


def test_a_spy_leg_that_timed_out_goes_on_a_later_pass_sized_from_the_fill() -> None:
    broker = _Broker(fills=True)
    broker.times_out = "SPY"
    report = _pass([_signal()], broker, _at(DAY, 9))
    assert [e["event"] for e in report["events"]] == ["sent", "send_failed"]
    broker.times_out = ""
    broker.orders["lockup-NEWCO-20270105-short"]["filled_qty"] = "100"  # a part fill
    _pass([_signal()], broker, _at(DAY + timedelta(days=1), 10))
    spy = broker.orders["lockup-NEWCO-20270105-spy"]
    assert (spy["side"], spy["qty"], spy["time_in_force"]) == ("buy", "4", "day")


def test_covers_are_sized_from_the_positions() -> None:
    broker = _Broker(fills=True)
    _pass([_signal()], broker, _at(DAY, 9))
    broker.positions["NEWCO"] = -500  # a 2-for-1 split: the order history still says 250
    _pass([_signal()], broker, _at(COVER, 10))
    assert broker.orders["lockup-NEWCO-20270105-cover"]["qty"] == "500"
    assert broker.positions == {"NEWCO": 0, "SPY": 0}

    now = _Broker(fills=True)
    _pass([_signal()], now, _at(DAY, 9))
    now.positions |= {"NEWCO": -500, "ODD": -30, "SPY": 12}
    _pass([_signal()], now, _at(DAY + timedelta(days=1), 11), stop="cover-now\n")
    assert {s: o["qty"] for s, o in now.orders.items() if "20270106" in s} == {
        "lockup-NEWCO-cover-20270106": "500",
        "lockup-ODD-cover-20270106": "30",
        "lockup-SPY-sell-20270106": "12",
    }
    assert set(now.positions.values()) == {0}
    again = _pass([_signal()], now, _at(DAY + timedelta(days=1), 11, 30), stop="cover-now\n")
    assert again["events"] == []


def test_no_new_short_past_half_the_account() -> None:
    broker = _Broker()
    broker.positions = {"OLD": -2300.0}  # $46,000 short of $100,000: a $5,000 slot would pass half
    report = _pass([_signal()], broker, _at(DAY, 9))
    assert "lockup-NEWCO-20270105-short" not in broker.orders
    assert report["events"] == [{"event": "half_account", "symbol": "NEWCO", "entry": "2027-01-05"}]
    broker.positions = {"OLD": -2250.0}  # $45,000: exactly half with the slot, allowed
    _pass([_signal()], broker, _at(DAY, 9))
    assert "lockup-NEWCO-20270105-short" in broker.orders


def test_the_log_skips_a_line_cut_short(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paper_module, "OUT", tmp_path)
    monkeypatch.setattr(paper_module, "LOG", tmp_path / "paper.jsonl")
    (tmp_path / "paper.jsonl").write_text(
        '{"at": "1", "events": [{"event": "x"}]}\n{"at": "2", "ev'
    )
    paper_module.log({"at": "3", "events": [{"event": "x"}, {"event": "y"}]})
    last = (tmp_path / "paper.jsonl").read_text().splitlines()[-1]
    assert json.loads(last)["events"] == [{"event": "y"}]


def _run(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, broker: _Broker, failing: Any) -> Any:
    class _Closing:
        async def close(self) -> None:
            pass

    class _MarketSource:
        client = _Closing()

    async def no_close() -> None:
        pass

    broker.close = no_close  # type: ignore[attr-defined]
    for name, value in {
        "OUT": tmp_path,
        "STOP": tmp_path / "STOP",
        "LOG": tmp_path / "paper.jsonl",
        "SIGNALS": tmp_path / "signals.json",
        "get_settings": Settings,
        "keys": lambda settings: ("K", "S"),
        "market_source": lambda settings: _MarketSource(),
        "AlpacaPaperExecutionClient": lambda key, secret: broker,
        "utc_now": lambda: _at(DAY + timedelta(days=1), 11),
        "prospectuses": failing,
    }.items():
        monkeypatch.setattr(paper_module, name, value)
    return asyncio.run(paper_module.run())


def test_the_stop_and_covers_run_when_the_signals_cannot_be_worked_out(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(settings: Any, today: date) -> list[Any]:
        raise httpx.ConnectError("SEC 503")

    broker = _Broker(fills=True)
    _pass([_signal()], broker, _at(DAY, 9))
    (tmp_path / "signals.json").write_text(
        json.dumps({"day": str(DAY), "signals": [_signal()]}, default=str)
    )
    (tmp_path / "STOP").write_text("cover-now\n")
    report = _run(tmp_path, monkeypatch, broker, down)
    assert report["events"][0]["event"] == "signals_failed"
    assert report["events"][0]["used"] == str(DAY)
    assert set(broker.positions.values()) == {0}  # covered all the same
    # an unreadable signals file is stale, not fatal: it is worked out again
    (tmp_path / "signals.json").write_text('{"day": "2027-01-06", "sig')
    calls = []

    async def found(settings: Any, today: date) -> list[Any]:
        calls.append(today)
        return []

    monkeypatch.setattr(paper_module, "listed_assets", lambda market: found(None, DAY))
    monkeypatch.setattr(paper_module, "signals", lambda *args: found(None, DAY))
    _run(tmp_path, monkeypatch, _Broker(), found)
    assert len(calls) == 3
    assert json.loads((tmp_path / "signals.json").read_text())["day"] == "2027-01-06"
