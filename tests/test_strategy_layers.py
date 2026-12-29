from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.market_data_validation import MarketDataValidationError
from quant_research.api.health import build_health_response
from quant_research.backtesting import earnings_drift
from quant_research.backtesting.earnings_drift import (
    DriftSecurity,
    EarningsRelease,
    PriceHistory,
    Reaction,
)
from quant_research.clock import SimulationClock, use_clock, utc_now
from quant_research.config import Settings
from quant_research.db.models import (
    EarningsCalendarSnapshot,
    PaperExecutionControlEvent,
    PaperPathKillEvent,
    PriceBar,
    Security,
    StrategyPosition,
    WorkflowRun,
)
from quant_research.domain.source_schemas import MarketBar
from quant_research.services import strategy_layers
from quant_research.services.market_calendar import (
    NEW_YORK,
    is_us_equity_session,
    nth_us_equity_session_after,
)
from quant_research.services.strategy_layers import (
    DRIFT_RULES,
    LAYER_SLOTS,
    OVERLAY_FUNDS,
    StrategyLayerRunner,
    drift_universe,
    layer_scorecards,
    market_regime,
    strategy_layers_view,
)

SETTINGS = Settings(_env_file=None)
SIGNAL_DAY = date(2025, 3, 3)
ENTRY_DAY = date(2025, 3, 4)
EXIT_DAY = nth_us_equity_session_after(ENTRY_DAY, DRIFT_RULES.hold_sessions)
# Bars open at 50 (stock) and 100 (sector) and close the hold's last session here.
STOCK_EXIT, SECTOR_EXIT = 55.0, 101.0
STOCK_RETURN, SECTOR_RETURN = 0.10, 0.01


def _history(days: list[date], closes: list[float]) -> PriceHistory:
    return PriceHistory(
        dates=days,
        open=list(closes),
        high=[close * 1.01 for close in closes],
        low=[close * 0.99 for close in closes],
        close=list(closes),
        volume=[1_000_000.0] * len(closes),
        raw_close=list(closes),
    )


def _ending(day: date, count: int) -> list[date]:
    days = [day]
    while len(days) < count:
        previous = days[0] - timedelta(days=1)
        while not is_us_equity_session(previous):
            previous -= timedelta(days=1)
        days.insert(0, previous)
    return days


def _at(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, NEW_YORK)


class _Inputs:
    def __init__(self, histories: dict[str, PriceHistory]) -> None:
        self.histories = histories

    async def releases(
        self, universe: Sequence[DriftSecurity], start: date
    ) -> list[EarningsRelease]:
        return []

    async def bars(self, symbols: Iterable[str], start: date, end: date) -> dict[str, PriceHistory]:
        return {symbol: self.histories[symbol] for symbol in symbols if symbol in self.histories}


class _Broker:
    def __init__(self, cash: str = "100000") -> None:
        self.cash = cash
        self.orders: dict[str, dict[str, Any]] = {}
        # Every submission's role, in order, so a repeated one shows.
        self.submitted: list[str] = []
        # The overlay's half of a $200,000 account, leaving drift $100,000: each of its funds
        # counts, the 2x fund from before the sleeve included.
        self.overlay = [
            {"symbol": fund, "qty": "200", "market_value": "20000"} for fund in OVERLAY_FUNDS
        ]
        # Shares held before the test's own orders; a test changes these as a split would.
        self.shares: dict[str, float] = {}
        # The latest IEX trade by ticker (50 unless set) and its age; the quote is as old.
        self.prices: dict[str, float] = {}
        self.price_age = timedelta(0)

    async def get_account(self) -> dict[str, Any]:
        return {"equity": "200000", "cash": self.cash}

    async def get_positions(self) -> list[dict[str, Any]]:
        shares = dict(self.shares)
        for order in self.orders.values():
            filled = float(order.get("filled_qty") or 0)
            symbol = order["symbol"]
            shares[symbol] = shares.get(symbol, 0.0) + (
                filled if order["side"] == "buy" else -filled
            )
        return self.overlay + [
            {"symbol": symbol, "qty": str(held)} for symbol, held in shares.items() if held
        ]

    async def get_latest_trade(self, symbol: str) -> dict[str, Any]:
        stamp = (utc_now() - self.price_age).isoformat()
        return {"trade": {"p": self.prices.get(symbol, 50.0), "t": stamp}}

    async def get_latest_quote(self, symbol: str) -> dict[str, Any]:
        price = self.prices.get(symbol, 50.0)
        stamp = (utc_now() - self.price_age).isoformat()
        return {"quote": {"bp": price - 0.01, "ap": price + 0.01, "t": stamp}}

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        return self.orders.get(client_order_id)

    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.submitted.append(payload["client_order_id"].rsplit("-", 1)[-1])
        order = payload | {"id": payload["client_order_id"], "status": "new"}
        self.orders[payload["client_order_id"]] = order
        return order

    async def cancel_order(self, broker_order_id: str) -> bool:
        self.orders[broker_order_id]["status"] = "canceled"
        return True

    def seed(self, position: StrategyPosition, role: str, **fields: str) -> dict[str, Any]:
        client_order_id = f"layer-{position.id}-{role}"
        self.orders[client_order_id] = {
            "id": client_order_id,
            "status": "new",
            "symbol": position.ticker,
        } | fields
        # A position seeded as held was bought before the test began.
        if "quantity" in position.details:
            self.shares.setdefault(position.ticker, position.details["quantity"])
        return self.orders[client_order_id]

    def order(self, role: str) -> dict[str, Any]:
        (order,) = (item for key, item in self.orders.items() if key.endswith(f"-{role}"))
        return order

    def fill(self, role: str, price: float, day: date) -> None:
        order = self.order(role)
        order |= {
            "status": "filled",
            "filled_qty": order["qty"],
            "filled_avg_price": str(price),
            "filled_at": f"{day.isoformat()}T15:00:00Z",
        }

    def expire(self, role: str, filled: int = 0, price: float = 0.0) -> None:
        """End an order unfilled, as Alpaca Paper does with auction orders, or partly filled."""

        self.order(role).update(
            status="expired",
            filled_qty=str(filled),
            filled_avg_price=str(price) if filled else None,
            filled_at=None,
        )


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The runner's one-second order polls, recorded instead of slept."""

    slept: list[float] = []

    async def _sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(strategy_layers.asyncio, "sleep", _sleep)
    return slept


def _run(
    session: Session,
    inputs: _Inputs,
    at: datetime,
    broker: _Broker | None = None,
    step: str = "manage",
) -> dict[str, Any]:
    with use_clock(SimulationClock(at)):
        runner = StrategyLayerRunner(session, SETTINGS, inputs, broker)
        result: dict[str, Any] = asyncio.run(getattr(runner, step)())
        return result


def _reaction(ticker: str, rank: float, day: date = SIGNAL_DAY, **overrides: Any) -> Reaction:
    values: dict[str, Any] = {
        "ticker": ticker,
        "accession": f"{ticker}-{day}",
        "day": day,
        "index": 209,
        "day_one_return": 0.06,
        "day_one_excess": 0.05,
        "volume_z": 4.0,
        "price": 50.0,
        "atr": 1.0,
        "next_report": None,
        "rank": rank,
    }
    return Reaction(**(values | overrides))


def _signal_inputs(spy_trend: float) -> _Inputs:
    days = _ending(SIGNAL_DAY, 210)
    flat = _history(days, [50.0] * 210)
    spy = _history(days, [400.0 + spy_trend * day for day in range(210)])
    return _Inputs({"TEST": flat, "OTHR": flat, "XLK": flat, "XLF": flat, "SPY": spy})


def _record_signals(session: Session, spy_trend: float) -> dict[str, Any]:
    return _run(
        session, _signal_inputs(spy_trend), _at(ENTRY_DAY, time(8, 45)), step="record_signals"
    )


def _calendar(session: Session, reports: dict[str, str]) -> None:
    session.add(
        EarningsCalendarSnapshot(
            created_at=_at(SIGNAL_DAY, time(17, 5)),
            provider_row_count=len(reports),
            next_report_dates=reports,
        )
    )
    session.flush()


@pytest.fixture
def signals(monkeypatch: pytest.MonkeyPatch) -> None:
    reactions = [
        _reaction("TEST", 0.95, atr=2.0),
        _reaction("OTHR", 0.90),
        _reaction("WEAK", 0.50),
        _reaction("OLD", 0.99, day=date(2025, 2, 28)),
    ]
    monkeypatch.setattr(strategy_layers, "build_reactions", lambda *_: list(reactions))
    monkeypatch.setattr(
        strategy_layers,
        "eligible_drift_universe",
        lambda *_: [
            DriftSecurity("OTHR", "0000000002", "XLF"),
            DriftSecurity("TEST", "0000000001", "XLK"),
        ],
    )


def _positions(session: Session) -> dict[str, StrategyPosition]:
    return {position.ticker: position for position in session.scalars(select(StrategyPosition))}


def _position(ticker: str, layer: str, **overrides: Any) -> StrategyPosition:
    values: dict[str, Any] = {
        "layer": layer,
        "ticker": ticker,
        "sector_ticker": "XLK",
        "accession": f"{ticker}-{layer}",
        "status": "open",
        "signal_date": SIGNAL_DAY,
        "entry_date": ENTRY_DAY,
        "weight": 0.1,
        "details": {"atr": 1.0, "rank": 0.9, "account": "mix"},
    }
    # A held broker position has its shares; one filled from bars has none.
    if overrides.get("status", "open") != "pending":
        values["details"] |= {"quantity": 200.0}
    return StrategyPosition(**(values | overrides))


def _held_bars() -> _Inputs:
    days = [nth_us_equity_session_after(ENTRY_DAY, n) for n in range(DRIFT_RULES.hold_sessions + 3)]
    stock = [50.0] * len(days)
    sector = [100.0] * len(days)
    stock[DRIFT_RULES.hold_sessions] = STOCK_EXIT
    sector[DRIFT_RULES.hold_sessions] = SECTOR_EXIT
    return _Inputs({"TEST": _history(days, stock), "XLK": _history(days, sector)})


def test_regime_is_risk_on_only_above_the_200_session_average() -> None:
    days = _ending(SIGNAL_DAY, 200)

    rising = _history(days, [100.0 + day for day in range(200)])
    falling = _history(days, [300.0 - day for day in range(200)])

    assert market_regime(rising, SIGNAL_DAY) == "risk_on"
    assert market_regime(falling, SIGNAL_DAY) == "risk_off"
    assert market_regime(_history(days[1:], [100.0] * 199), SIGNAL_DAY) is None
    assert market_regime(None, SIGNAL_DAY) is None


def test_the_server_reads_the_pushed_universe_instead_of_the_database(
    session: Session, tmp_path: Path
) -> None:
    pushed = tmp_path / "universe.json"
    pushed.write_text('{"as_of": "2025-03-03", "securities": [["TEST", "0000000001", "XLK"]]}')

    universe = drift_universe(
        session, Settings(_env_file=None, strategy_universe_path=pushed), _at(ENTRY_DAY, time(8))
    )

    assert universe == [DriftSecurity("TEST", "0000000001", "XLK")]
    with pytest.raises(FileNotFoundError):
        drift_universe(
            session,
            Settings(_env_file=None, strategy_universe_path=tmp_path / "missing.json"),
            _at(ENTRY_DAY, time(8)),
        )


def test_signals_take_only_the_top_quarter_of_ranked_reactions() -> None:
    assert DRIFT_RULES.top_fraction == 0.25
    assert _reaction("TOP", 0.76).signals(DRIFT_RULES)
    # Inside the study's top 30%, outside the live top 25%.
    assert not _reaction("EDGE", 0.72).signals(DRIFT_RULES)


@pytest.mark.usefixtures("signals")
def test_signals_trade_long_in_a_risk_off_regime_and_record_blocked_entries(
    session: Session,
) -> None:
    _calendar(session, {"OTHR": nth_us_equity_session_after(ENTRY_DAY, 2).isoformat()})

    result = _record_signals(session, spy_trend=-1.0)
    _record_signals(session, spy_trend=-1.0)

    positions = _positions(session)
    assert result == {
        "regime": "risk_off",
        "signal_day": SIGNAL_DAY.isoformat(),
        "layer": "drift_long",
        "signals": {"pending": 1, "earnings_report_within_3_sessions:2025-03-06": 1},
    }
    assert set(positions) == {"TEST", "OTHR"}
    test = positions["TEST"]
    # Below the average a signal is still a plain long.
    assert (test.layer, test.status, test.sector_ticker) == ("drift_long", "pending", "XLK")
    assert (test.signal_date, test.entry_date) == (SIGNAL_DAY, ENTRY_DAY)
    # A 3-ATR stop-out would risk 1% at 8.3% of the layer, above the 1/15 slot cap.
    assert 1 / LAYER_SLOTS < 0.01 * 50 / (3 * 2.0)
    assert test.weight == pytest.approx(1 / LAYER_SLOTS)
    assert positions["OTHR"].status == "skipped"


@pytest.mark.usefixtures("signals")
def test_signals_need_a_calendar_and_a_free_slot(session: Session) -> None:
    _record_signals(session, spy_trend=1.0)
    assert {p.details["skip_reason"] for p in _positions(session).values()} == {
        "earnings_calendar_unavailable"
    }

    for position in _positions(session).values():
        session.delete(position)
    _calendar(session, {})
    session.add_all(_position(f"H{number}", "drift_long") for number in range(LAYER_SLOTS - 1))
    # Stopped out and awaiting booking: its slot is already free.
    session.add(_position("STOP", "drift_long", status="closing", exit_reason="stop"))
    session.flush()
    _record_signals(session, spy_trend=1.0)

    positions = _positions(session)
    assert (positions["TEST"].status, positions["OTHR"].status) == ("pending", "skipped")
    assert positions["OTHR"].details["skip_reason"] == "no_free_slot"


@pytest.mark.usefixtures("signals")
def test_a_tripped_layer_is_recorded_and_takes_no_entries(session: Session) -> None:
    _calendar(session, {})
    start = date(2024, 1, 2)
    for number in range(SETTINGS.paper_path_kill_min_lots):
        entry = nth_us_equity_session_after(start, number * 2)
        session.add(
            _position(
                f"L{number}",
                "drift_long",
                status="closed",
                entry_date=entry,
                exit_date=nth_us_equity_session_after(entry, 1),
                exit_reason="stop",
                net_return=-0.05,
                benchmark_return=0.0,
            )
        )
    session.flush()

    _record_signals(session, spy_trend=1.0)

    assert _positions(session)["TEST"].details["skip_reason"] == "layer_killed"
    (event,) = session.scalars(select(PaperPathKillEvent))
    assert (event.path, event.reason) == ("drift_long", "drawdown_above_limit")


@pytest.mark.usefixtures("signals")
def test_a_layer_far_behind_its_sector_but_not_in_drawdown_keeps_trading(session: Session) -> None:
    _calendar(session, {})
    start = date(2024, 1, 2)
    for number in range(SETTINGS.paper_path_kill_min_lots):
        entry = nth_us_equity_session_after(start, number * 2)
        session.add(
            _position(
                f"L{number}",
                "drift_long",
                status="closed",
                entry_date=entry,
                exit_date=nth_us_equity_session_after(entry, 1),
                exit_reason="time",
                net_return=0.01,
                # Twenty lots each 5% behind the sector would trip a research path's floor.
                benchmark_return=0.06,
            )
        )
    session.flush()

    _record_signals(session, spy_trend=1.0)

    assert _positions(session)["TEST"].status == "pending"
    assert session.scalars(select(PaperPathKillEvent)).first() is None


def _stop_outs(account: str | None) -> list[StrategyPosition]:
    """Twenty one-session stop-outs in a row, each a full slot losing 14%."""

    start = date(2024, 1, 2)
    details = {"atr": 1.0, "rank": 0.9} | ({"account": account} if account else {})
    return [
        _position(
            f"L{number}",
            "drift_long",
            status="closed",
            weight=1 / LAYER_SLOTS,
            entry_date=(entry := nth_us_equity_session_after(start, number * 2)),
            exit_date=nth_us_equity_session_after(entry, 1),
            exit_reason="stop",
            net_return=-0.14,
            benchmark_return=0.0,
            details=details,
        )
        for number in range(SETTINGS.paper_path_kill_min_lots)
    ]


def test_the_kill_measures_drawdown_against_capital_still_held(session: Session) -> None:
    session.add_all(_stop_outs("mix"))
    session.flush()
    # Alone, the losers were the only capital ever invested: 20 x 14% of one slot against one slot.
    alone = layer_scorecards(session, SETTINGS)["drift_long"]
    assert alone["kill_rule"]["status"] == "tripped"

    # Beside a book of winners still open, the same losses are 18.7% of the capital invested.
    session.add_all(
        _position(f"H{number}", "drift_long", weight=1 / LAYER_SLOTS, entry_date=date(2024, 1, 2))
        for number in range(LAYER_SLOTS - 1)
    )
    # Not invested: an entry not yet filled, and a stop that has filled but is not booked.
    session.add(_position("WAIT", "drift_long", status="pending", weight=1 / LAYER_SLOTS))
    session.add(_position("SOLD", "drift_long", status="closing", exit_reason="stop"))
    session.flush()
    scorecard = layer_scorecards(session, SETTINGS)["drift_long"]

    assert scorecard["kill_rule"]["status"] == "clear"
    assert float(scorecard["capital_base"]) == pytest.approx(1.0)
    assert float(scorecard["drawdown_to_capital"]) == pytest.approx(20 * 0.14 / LAYER_SLOTS)


def test_old_account_lots_and_holdings_are_not_scored(session: Session) -> None:
    # Their weights are shares of another account's equity.
    session.add_all(_stop_outs(None))
    session.add(_position("AGED", "drift_long", details={"atr": 1.0}, weight=0.1))
    session.flush()

    assert layer_scorecards(session, SETTINGS) == {}

    # A mix holding is scored before any of its lots has closed.
    session.add(_position("HELD", "drift_long", weight=0.05))
    session.flush()
    scorecard = layer_scorecards(session, SETTINGS)["drift_long"]
    assert (scorecard["realized_exit_lots"], float(scorecard["capital_base"])) == (0, 0.05)


def test_shadow_fills_at_the_open_and_exits_on_the_clock(session: Session) -> None:
    session.add(_position("TEST", "drift_long", status="pending"))
    session.flush()

    _run(session, _held_bars(), _at(nth_us_equity_session_after(EXIT_DAY, 2), time(9, 45)))

    position = _positions(session)["TEST"]
    assert (position.status, position.exit_reason, position.exit_date) == (
        "closed",
        "time",
        EXIT_DAY,
    )
    assert position.net_return == pytest.approx(STOCK_RETURN - 0.002)
    assert position.benchmark_return == pytest.approx(SECTOR_RETURN)


def test_entries_that_do_not_fit_in_cash_are_skipped_best_rank_first(session: Session) -> None:
    # Both want 10% of $100,000; $15,000 of cash fits only the first.
    session.add(_position("TEST", "drift_long", status="pending", weight=0.1))
    session.flush()
    session.add(_position("NEXT", "drift_long", status="pending", weight=0.1))
    session.flush()
    inputs = _held_bars()
    inputs.histories["NEXT"] = inputs.histories["TEST"]
    broker = _Broker(cash="15000")

    _run(session, inputs, _at(ENTRY_DAY, time(10, 45)), broker)

    positions = _positions(session)
    assert broker.submitted == ["entry"]
    assert positions["TEST"].status == "pending"
    assert (positions["NEXT"].status, positions["NEXT"].details["cancel_reason"]) == (
        "cancelled",
        "no_capital",
    )


def test_drift_sizes_on_and_spends_only_what_the_overlay_leaves(session: Session) -> None:
    # $200,000 with none of the overlay's funds bought yet: half waits for the overlay, so
    # drift sizes 10% of $100,000 and has $15,000 of the $115,000 cash, enough for one entry.
    session.add(_position("TEST", "drift_long", status="pending", weight=0.1))
    session.flush()
    session.add(_position("NEXT", "drift_long", status="pending", weight=0.1))
    session.flush()
    inputs = _held_bars()
    inputs.histories["NEXT"] = inputs.histories["TEST"]
    broker = _Broker(cash="115000")
    broker.overlay = []

    _run(session, inputs, _at(ENTRY_DAY, time(10, 45)), broker)

    positions = _positions(session)
    assert broker.submitted == ["entry"]
    assert positions["TEST"].status == "pending"
    assert positions["NEXT"].details["cancel_reason"] == "no_capital"


def test_a_position_with_real_shares_is_not_booked_from_bars_without_broker_keys(
    session: Session,
) -> None:
    shares = {"atr": 1.0, "entry_price": 50.0, "quantity": 200.0}
    held = _position("HELD", "drift_long", details=shares)
    session.add(held)
    session.flush()
    inputs = _held_bars()
    inputs.histories["HELD"] = inputs.histories["TEST"]

    blocked = _run(session, inputs, _at(EXIT_DAY, time(9, 50)))

    assert blocked["position_errors"] == {
        "HELD": "RuntimeError: no broker keys for a position with real shares"
    }
    assert held.status == "open"


def test_paper_layer_enters_at_10_45_rests_a_stop_and_exits_in_the_closing_auction(
    session: Session,
) -> None:
    session.add(_position("TEST", "drift_long", status="pending"))
    session.flush()
    broker = _Broker()
    inputs = _held_bars()

    # The pre-open and 09:45 passes send nothing; the entry waits for 10:45.
    for clock in (time(8, 50), time(9, 45), time(10, 44)):
        _run(session, inputs, _at(ENTRY_DAY, clock), broker)
        assert broker.submitted == []
    position = _positions(session)["TEST"]
    assert position.status == "pending"

    broker.prices["TEST"] = 40.0  # The price at send time sizes the entry.
    _run(session, inputs, _at(ENTRY_DAY, time(10, 45)), broker)
    assert _terms(broker.order("entry")) == ("TEST", "buy", "250", "market", "day")
    assert broker.submitted == ["entry"]
    # What sized the entry: 10% of the $100,000 drift half at the latest trade of 40.
    sizing = {
        "sizing_equity": 100_000.0,
        "sizing_cash": 100_000.0,
        "sizing_price": 40.0,
        "ordered_quantity": 250,
    }
    assert sizing.items() <= position.details.items()

    broker.fill("entry", 50.0, ENTRY_DAY)
    _run(session, inputs, _at(ENTRY_DAY, time(10, 50)), broker)
    stop = broker.order("stop")
    assert position.status == "open"
    assert position.details["stop_price"] == 47.0
    assert (stop["type"], stop["stop_price"], stop["time_in_force"]) == ("stop", "47.00", "gtc")

    _run(session, inputs, _at(EXIT_DAY, time(8, 50)), broker)
    assert position.status == "open"  # Exits wait for the session to open.

    _run(session, inputs, _at(EXIT_DAY, time(9, 45)), broker)
    assert stop["status"] == "canceled"
    assert (position.status, position.exit_reason) == ("closing", "time")
    assert _terms(broker.order("exit")) == ("TEST", "sell", "250", "market", "cls")

    broker.fill("exit", STOCK_EXIT, EXIT_DAY)
    _run(session, inputs, _at(EXIT_DAY, time(9, 50)), broker)

    assert (position.status, position.exit_date) == ("closed", EXIT_DAY)
    assert position.net_return == pytest.approx(STOCK_RETURN - 0.002)
    assert position.benchmark_return == pytest.approx(SECTOR_RETURN)
    assert broker.submitted == ["entry", "stop", "exit"]


def test_a_held_position_keeps_its_stop_through_the_next_report(session: Session) -> None:
    position = _position("TEST", "drift_long")
    session.add(position)
    session.flush()
    broker = _Broker()
    broker.seed(position, "stop", side="sell", qty="200", type="stop", stop_price="47.00")
    report = nth_us_equity_session_after(ENTRY_DAY, 10)
    day_before = nth_us_equity_session_after(ENTRY_DAY, 9)
    session.add(
        EarningsCalendarSnapshot(
            created_at=_at(day_before, time(9, 5)),
            provider_row_count=1,
            next_report_dates={"TEST": report.isoformat()},
        )
    )
    session.flush()

    for day in (day_before, report):
        _run(session, _held_bars(), _at(day, time(10, 45)), broker)
        assert position.status == "open"
    assert broker.order("stop")["status"] == "new"
    assert broker.submitted == []


def test_a_filled_stop_is_booked_at_its_fill(session: Session) -> None:
    position = _position(
        "TEST", "drift_long", details={"atr": 1.0, "entry_price": 50.0, "quantity": 200.0}
    )
    session.add(position)
    session.flush()
    broker = _Broker()
    broker.seed(position, "stop", qty="200", side="sell")
    stop_day = nth_us_equity_session_after(ENTRY_DAY, 5)
    broker.fill("stop", 47.0, stop_day)
    after_close = _at(stop_day, time(16, 30))

    _run(session, _held_bars(), after_close, broker)
    assert (position.status, position.exit_reason) == ("closing", "stop")

    _run(session, _held_bars(), after_close, broker)

    assert (position.status, position.exit_date) == ("closed", stop_day)
    assert position.net_return == pytest.approx(-0.06 - 0.002)
    assert broker.submitted == []


@pytest.mark.parametrize(
    ("reviewer", "submitted"),
    [
        ("operator", []),
        # Automatic locks protect the research account, not the strategy account.
        ("system", ["entry"]),
    ],
)
def test_only_a_human_paper_stop_halts_new_entries(
    session: Session, reviewer: str, submitted: list[str]
) -> None:
    session.add(_position("TEST", "drift_long", status="pending"))
    session.add(
        PaperExecutionControlEvent(
            action="disable", reason="stop", reviewer=reviewer, confirmation_hash="0" * 64
        )
    )
    session.flush()
    broker = _Broker()

    _run(session, _held_bars(), _at(ENTRY_DAY, time(10, 45)), broker)

    assert [key.rsplit("-", 1)[-1] for key in broker.orders] == submitted
    if not submitted:
        position = _positions(session)["TEST"]
        assert (position.status, position.details["cancel_reason"]) == ("cancelled", "paper_stop")


def test_one_failing_position_does_not_stall_the_others(session: Session) -> None:
    class _Rejecting(_Broker):
        async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]:
            if payload["symbol"] == "BAD":
                raise RuntimeError("rejected")
            return await super().submit_order(payload)

    session.add_all(_position(ticker, "drift_long", status="pending") for ticker in ("BAD", "TEST"))
    session.commit()
    inputs = _held_bars()
    inputs.histories["BAD"] = inputs.histories["TEST"]
    broker = _Rejecting()

    result = _run(session, inputs, _at(ENTRY_DAY, time(10, 45)), broker)

    assert result["status"] == "blocked_position_errors"
    assert result["position_errors"] == {"BAD": "RuntimeError: rejected"}
    assert [order["symbol"] for order in broker.orders.values()] == ["TEST"]
    assert _positions(session)["BAD"].status == "pending"


def test_a_partly_filled_stop_leaves_only_the_rest_for_the_closing_auction(
    session: Session,
) -> None:
    position = _position(
        "TEST", "drift_long", details={"atr": 1.0, "entry_price": 50.0, "quantity": 200.0}
    )
    session.add(position)
    session.flush()
    broker = _Broker()
    broker.seed(
        position,
        "stop",
        qty="200",
        side="sell",
        status="partially_filled",
        filled_qty="60",
        filled_avg_price="47.0",
    )

    _run(session, _held_bars(), _at(EXIT_DAY, time(9, 45)), broker)
    exit_order = broker.order("exit")
    assert (exit_order["qty"], exit_order["time_in_force"]) == ("140", "cls")

    broker.fill("exit", STOCK_EXIT, EXIT_DAY)
    _run(session, _held_bars(), _at(EXIT_DAY, time(9, 50)), broker)

    assert position.status == "closed"
    assert position.net_return == pytest.approx((140 * 55 + 60 * 47) / 200 / 50 - 1 - 0.002)
    assert position.benchmark_return == pytest.approx(SECTOR_RETURN)


def _held(session: Session, **stop: str) -> tuple[StrategyPosition, _Broker]:
    """An open position of 200 shares bought at 50 with its stop resting at 47."""

    position = _position(
        "TEST",
        "drift_long",
        details={"atr": 1.0, "account": "mix", "entry_price": 50.0, "quantity": 200.0},
    )
    session.add(position)
    session.commit()
    broker = _Broker()
    broker.seed(position, "stop", qty="200", side="sell", type="stop", stop_price="47.00", **stop)
    return position, broker


@pytest.mark.parametrize("at_broker", [400.0, 150.0, 0.0])
def test_a_position_whose_shares_differ_at_the_broker_is_not_traded(
    session: Session, at_broker: float
) -> None:
    # A two-for-one split, a manual sale of 50 shares, and a position closed by hand.
    position, broker = _held(session)
    broker.shares["TEST"] = at_broker
    before = dict(position.details)

    # Exit day, in session: without the check the stop is cancelled and 200 shares are sold.
    result = _run(session, _held_bars(), _at(EXIT_DAY, time(9, 45)), broker)

    assert result["status"] == "blocked_position_errors"
    assert result["position_errors"] == {
        "TEST": f"RuntimeError: broker holds {at_broker:g} shares, stored positions expect 200"
    }
    assert (broker.submitted, broker.order("stop")["status"]) == ([], "new")
    assert (position.status, position.details) == ("open", before)


def test_shares_sold_by_the_stop_are_not_a_mismatch(session: Session) -> None:
    position, broker = _held(session)
    stop_day = nth_us_equity_session_after(ENTRY_DAY, 5)
    broker.fill("stop", 47.0, stop_day)
    # The broker no longer holds TEST.
    assert [held["symbol"] for held in asyncio.run(broker.get_positions())] == [*OVERLAY_FUNDS]

    for _ in range(2):
        result = _run(session, _held_bars(), _at(stop_day, time(16, 30)), broker)
        assert "position_errors" not in result

    assert (position.status, position.exit_reason, position.exit_date) == (
        "closed",
        "stop",
        stop_day,
    )
    assert position.net_return == pytest.approx(-0.06 - 0.002)


def test_a_stopped_position_beside_the_same_tickers_next_entry_is_not_a_mismatch(
    session: Session,
) -> None:
    stopped, broker = _held(session)
    day = nth_us_equity_session_after(ENTRY_DAY, 5)
    broker.fill("stop", 47.0, day)
    entered = _position("TEST", "drift_long", status="pending", accession="TEST-2", entry_date=day)
    session.add(entered)
    session.commit()
    broker.seed(entered, "entry", qty="100", side="buy")
    broker.fill("entry", 50.0, day)

    # The broker holds the new entry's 100 shares, not the stopped position's 200.
    result = _run(session, _held_bars(), _at(day, time(16, 30)), broker)

    assert "position_errors" not in result
    assert (stopped.status, stopped.exit_reason, entered.status) == ("closing", "stop", "open")


def test_a_stop_that_ended_unfilled_is_replaced_once(session: Session) -> None:
    position, broker = _held(session)
    day = nth_us_equity_session_after(ENTRY_DAY, 5)
    broker.order("stop")["status"] = "canceled"

    first = _run(session, _held_bars(), _at(day, time(9, 45)), broker)
    second = _run(session, _held_bars(), _at(day, time(10, 45)), broker)

    assert broker.submitted == ["stop_retry"]
    assert first["stops_replaced"] == ["TEST"]
    assert "stops_replaced" not in second
    replacement = broker.order("stop_retry")
    assert _terms(replacement) == ("TEST", "sell", "200", "stop", "gtc")
    assert replacement["stop_price"] == "47.00"
    assert (position.status, position.details["fallback_orders"]) == ("open", ["stop_retry"])

    # The replacement is the position's stop from here on: it fills and books, or it is the
    # order cancelled for the closing-auction exit.
    broker.fill("stop_retry", 47.0, day)
    for _ in range(2):
        _run(session, _held_bars(), _at(day, time(16, 30)), broker)
    assert (position.status, position.exit_reason) == ("closed", "stop")
    assert position.net_return == pytest.approx(-0.06 - 0.002)


def test_a_replaced_stop_is_cancelled_for_the_closing_auction_exit(session: Session) -> None:
    position, broker = _held(session, filled_qty="60", filled_avg_price="47.0")
    broker.order("stop")["status"] = "expired"
    _run(session, _held_bars(), _at(nth_us_equity_session_after(ENTRY_DAY, 5), time(9, 45)), broker)
    assert broker.order("stop_retry")["qty"] == "140"

    _run(session, _held_bars(), _at(EXIT_DAY, time(9, 45)), broker)

    assert broker.order("stop_retry")["status"] == "canceled"
    assert (position.status, position.exit_reason) == ("closing", "time")
    assert broker.order("exit")["qty"] == "140"
    assert broker.submitted == ["stop_retry", "exit"]


def test_a_replacement_stop_that_is_rejected_is_an_error_in_health(session: Session) -> None:
    position, broker = _held(session)
    day = nth_us_equity_session_after(ENTRY_DAY, 5)
    broker.order("stop")["status"] = "rejected"
    _run(session, _held_bars(), _at(day, time(9, 45)), broker)
    assert position.status == "open"
    broker.order("stop_retry")["status"] = "rejected"

    for at in (time(10, 45), time(11, 45)):
        _run(session, _held_bars(), _at(day, at), broker)

    assert (position.status, position.details["error"]) == ("error", "stop_order_lost")
    assert broker.submitted == ["stop_retry"]
    assert "strategy_position_error" in build_health_response(session, SETTINGS).attention


def test_a_refused_replacement_stop_is_sent_again_on_the_next_pass(session: Session) -> None:
    # A CUSIP change (WFRD, 2026-11-13) cancels the stop and Alpaca refuses the replacement.
    position, broker = _held(session)
    day = nth_us_equity_session_after(ENTRY_DAY, 5)
    broker.order("stop")["status"] = "canceled"
    accept = broker.submit_order

    async def _refuse(payload: dict[str, Any]) -> dict[str, Any]:
        request = httpx.Request("POST", "https://paper-api.alpaca.markets/v2/orders")
        raise httpx.HTTPStatusError(
            "refused", request=request, response=httpx.Response(422, request=request)
        )

    broker.submit_order = _refuse  # type: ignore[method-assign]
    _run(session, _held_bars(), _at(day, time(9, 45)), broker)

    assert position.status == "open"
    assert "stop_refused" in position.details
    assert "strategy_position_error" in build_health_response(session, SETTINGS).attention

    broker.submit_order = accept  # type: ignore[method-assign]
    result = _run(session, _held_bars(), _at(day, time(10, 45)), broker)

    assert result["stops_replaced"] == ["TEST"]
    assert broker.submitted == ["stop_retry"]
    assert broker.order("stop_retry")["stop_price"] == "47.00"
    assert position.status == "open"
    assert "stop_refused" not in position.details
    assert "strategy_position_error" not in build_health_response(session, SETTINGS).attention


def test_a_stop_lost_on_exit_day_goes_straight_to_the_exit(session: Session) -> None:
    position, broker = _held(session)
    broker.order("stop")["status"] = "canceled"

    _run(session, _held_bars(), _at(EXIT_DAY, time(9, 45)), broker)

    assert broker.submitted == ["exit"]
    assert (position.status, broker.order("exit")["qty"]) == ("closing", "200")


def _refused(payload: dict[str, Any]) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://paper-api.alpaca.markets/v2/orders")
    return httpx.HTTPStatusError(
        "refused", request=request, response=httpx.Response(403, request=request)
    )


def test_an_entry_whose_send_times_out_still_spends_its_cash(session: Session) -> None:
    # Two $6,000 picks and $10,000 of cash; Alpaca took the first though its send timed out.
    session.add(_position("TEST", "drift_long", status="pending", weight=0.06))
    session.flush()
    session.add(_position("NEXT", "drift_long", status="pending", weight=0.06))
    session.commit()
    inputs = _held_bars()
    inputs.histories["NEXT"] = inputs.histories["TEST"]
    broker = _Broker(cash="10000")
    accept = broker.submit_order

    async def _timeout(payload: dict[str, Any]) -> dict[str, Any]:
        await accept(payload)
        raise httpx.ReadTimeout("timed out")

    broker.submit_order = _timeout  # type: ignore[method-assign]
    _run(session, inputs, _at(ENTRY_DAY, time(10, 45)), broker)

    assert broker.submitted == ["entry"]
    assert _positions(session)["NEXT"].details["cancel_reason"] == "no_capital"


@pytest.mark.usefixtures("signals")
def test_a_position_in_error_still_holds_its_ticker(session: Session) -> None:
    _calendar(session, {})
    session.add(_position("TEST", "drift_long", status="error", accession="TEST-stuck"))
    session.flush()

    _record_signals(session, spy_trend=1.0)

    signal = session.scalar(
        select(StrategyPosition).where(StrategyPosition.accession == f"TEST-{SIGNAL_DAY}")
    )
    assert signal is not None
    assert (signal.status, signal.details["skip_reason"]) == ("skipped", "position_held")


def test_shares_of_a_position_in_error_are_not_a_mismatch(session: Session) -> None:
    position, broker = _held(session)
    session.add(_position("TEST", "drift_long", status="error", accession="TEST-stuck"))
    session.commit()
    # The stuck position's 200 shares beside the open one's 200.
    broker.shares["TEST"] = 400.0

    result = _run(
        session, _held_bars(), _at(nth_us_equity_session_after(ENTRY_DAY, 5), time(9, 45)), broker
    )

    assert "position_errors" not in result
    assert position.status == "open"


def test_an_entry_on_a_stale_price_is_cancelled(session: Session) -> None:
    session.add(_position("TEST", "drift_long", status="pending"))
    session.flush()
    broker = _Broker()
    # Neither the last IEX trade nor the quote is fresh.
    broker.price_age = timedelta(hours=1)

    _run(session, _held_bars(), _at(ENTRY_DAY, time(10, 45)), broker)

    position = _positions(session)["TEST"]
    assert (position.status, position.details["cancel_reason"]) == ("cancelled", "no_price")
    assert broker.submitted == []


def test_a_position_filled_from_bars_exits_on_bars_once_the_keys_return(session: Session) -> None:
    session.add(
        _position("TEST", "drift_long", details={"atr": 1.0, "account": "mix", "entry_price": 50.0})
    )
    session.flush()
    broker = _Broker()

    _run(session, _held_bars(), _at(nth_us_equity_session_after(EXIT_DAY, 2), time(9, 45)), broker)

    position = _positions(session)["TEST"]
    assert (position.status, position.exit_reason, position.exit_date) == (
        "closed",
        "time",
        EXIT_DAY,
    )
    assert broker.submitted == []


def test_a_stop_refused_after_the_entry_fills_leaves_it_open_and_is_sent_again(
    session: Session,
) -> None:
    session.add(_position("TEST", "drift_long", status="pending"))
    session.commit()
    broker = _Broker()
    accept = broker.submit_order

    async def _filling(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["client_order_id"].endswith("-stop"):
            raise _refused(payload)
        order = await accept(payload)
        broker.fill("entry", 50.0, ENTRY_DAY)
        return order

    broker.submit_order = _filling  # type: ignore[method-assign]
    result = _run(session, _held_bars(), _at(ENTRY_DAY, time(10, 45)), broker)

    position = _positions(session)["TEST"]
    assert "position_errors" not in result
    assert (position.status, position.details["quantity"]) == ("open", 200.0)
    assert "stop_refused" in position.details
    assert "strategy_position_error" in build_health_response(session, SETTINGS).attention

    broker.submit_order = accept  # type: ignore[method-assign]
    _run(session, _held_bars(), _at(ENTRY_DAY, time(11, 15)), broker)

    assert broker.submitted == ["entry", "stop"]
    assert _terms(broker.order("stop")) == ("TEST", "sell", "200", "stop", "gtc")
    assert broker.order("stop")["stop_price"] == "47.00"
    assert "stop_refused" not in position.details


def test_a_held_position_without_a_stored_stop_price_sends_nothing(session: Session) -> None:
    # Opened before the stop price was stored, with no stop order this account can find.
    position = _position(
        "TEST",
        "drift_long",
        details={"atr": 1.0, "account": "mix", "entry_price": 50.0, "quantity": 200.0},
    )
    session.add(position)
    session.commit()
    broker = _Broker()
    broker.shares["TEST"] = 200.0

    result = _run(
        session, _held_bars(), _at(nth_us_equity_session_after(ENTRY_DAY, 5), time(9, 45)), broker
    )

    assert "position_errors" not in result
    assert (position.status, broker.submitted) == ("open", [])


def _terms(order: dict[str, Any]) -> tuple[str, str, str, str, str]:
    return (order["symbol"], order["side"], order["qty"], order["type"], order["time_in_force"])


def _sent_entry(
    session: Session, layer: str, waits: list[float]
) -> tuple[StrategyPosition, _Broker, _Inputs]:
    """A pending position whose market entry went out at 10:45 and is still working."""

    session.add(_position("TEST", layer, status="pending"))
    session.flush()
    broker, inputs = _Broker(), _held_bars()
    _run(session, inputs, _at(ENTRY_DAY, time(10, 45)), broker)
    assert waits == [1] * strategy_layers._RETRY_POLLS
    waits.clear()
    return _positions(session)["TEST"], broker, inputs


def test_an_entry_that_fills_at_once_rests_its_stop_in_the_10_45_pass(session: Session) -> None:
    session.add(_position("TEST", "drift_long", status="pending"))
    session.flush()
    broker = _Broker()
    submit = broker.submit_order

    async def _filling(payload: dict[str, Any]) -> dict[str, Any]:
        order = await submit(payload)
        if payload["client_order_id"].endswith("-entry"):
            broker.fill("entry", 50.0, ENTRY_DAY)
        return order

    broker.submit_order = _filling  # type: ignore[method-assign]
    _run(session, _held_bars(), _at(ENTRY_DAY, time(10, 45)), broker)

    position = _positions(session)["TEST"]
    assert (position.status, position.details["stop_price"]) == ("open", 47.0)
    assert broker.submitted == ["entry", "stop"]


def test_an_entry_that_fills_on_the_seventh_poll_rests_its_stop_in_the_10_45_pass(
    session: Session, waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    # BRBR, 2026-11-19: the fill took 6 seconds, so a 5-second wait left the stop to 11:15.
    session.add(_position("TEST", "drift_long", status="pending"))
    session.flush()
    broker = _Broker()

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 7:
            broker.fill("entry", 50.0, ENTRY_DAY)

    monkeypatch.setattr(strategy_layers.asyncio, "sleep", _sleep)
    _run(session, _held_bars(), _at(ENTRY_DAY, time(10, 45)), broker)

    position = _positions(session)["TEST"]
    assert (position.status, position.details["stop_price"]) == ("open", 47.0)
    assert broker.submitted == ["entry", "stop"]
    assert waits == [1] * 7


def test_an_entry_not_sent_by_the_retry_cutoff_is_cancelled(session: Session) -> None:
    session.add(_position("TEST", "drift_long", status="pending"))
    session.flush()
    broker = _Broker()

    _run(session, _held_bars(), _at(ENTRY_DAY, time(12, 0)), broker)

    position = _positions(session)["TEST"]
    assert (position.status, position.details["cancel_reason"]) == (
        "cancelled",
        "entry_window_missed",
    )
    assert broker.submitted == []


@pytest.mark.parametrize(
    ("first_fill", "entry_price"),
    [(0, 51.0), (120, (120 * 50.0 + 80 * 51.0) / 200)],
)
def test_an_entry_that_ended_short_is_retried_once_at_the_market(
    session: Session, waits: list[float], first_fill: int, entry_price: float
) -> None:
    position, broker, inputs = _sent_entry(session, "drift_long", waits)
    broker.expire("entry", first_fill, 50.0)

    _run(session, inputs, _at(ENTRY_DAY, time(11, 15)), broker)
    assert _terms(broker.order("entry_retry")) == (
        "TEST",
        "buy",
        str(200 - first_fill),
        "market",
        "day",
    )
    assert position.status == "pending"
    assert position.details["fallback_orders"] == ["entry_retry"]

    # A second pass while the retry works sends nothing more.
    _run(session, inputs, _at(ENTRY_DAY, time(11, 20)), broker)
    assert broker.submitted == ["entry", "entry_retry"]

    broker.fill("entry_retry", 51.0, ENTRY_DAY)
    _run(session, inputs, _at(ENTRY_DAY, time(11, 30)), broker)
    assert position.status == "open"
    assert (position.details["entry_price"], position.details["quantity"]) == (
        pytest.approx(entry_price),
        200.0,
    )
    stop = broker.order("stop")
    assert (stop["qty"], stop["stop_price"]) == ("200", f"{entry_price - 3.0:.2f}")
    assert broker.submitted == ["entry", "entry_retry", "stop"]


def test_an_entry_still_working_at_11_15_is_cancelled_and_its_rest_retried(
    session: Session, waits: list[float]
) -> None:
    position, broker, inputs = _sent_entry(session, "drift_long", waits)
    broker.order("entry").update(filled_qty="120", filled_avg_price="50.0")
    submit = broker.submit_order

    async def _filling(payload: dict[str, Any]) -> dict[str, Any]:
        order = await submit(payload)
        if payload["client_order_id"].endswith("-entry_retry"):
            broker.fill("entry_retry", 51.0, ENTRY_DAY)
        return order

    broker.submit_order = _filling  # type: ignore[method-assign]
    _run(session, inputs, _at(ENTRY_DAY, time(11, 15)), broker)

    assert broker.order("entry")["status"] == "canceled"
    assert broker.order("entry_retry")["qty"] == "80"
    assert (position.status, position.details["quantity"]) == ("open", 200.0)
    assert broker.submitted == ["entry", "entry_retry", "stop"]


def test_a_retry_that_fills_at_once_rests_its_stop_in_the_same_pass(
    session: Session, waits: list[float]
) -> None:
    position, broker, inputs = _sent_entry(session, "drift_long", waits)
    broker.expire("entry", 120, 50.0)
    submit = broker.submit_order

    async def _filling(payload: dict[str, Any]) -> dict[str, Any]:
        order = await submit(payload)
        if payload["client_order_id"].endswith("-entry_retry"):
            broker.fill("entry_retry", 51.0, ENTRY_DAY)
        return order

    broker.submit_order = _filling  # type: ignore[method-assign]
    _run(session, inputs, _at(ENTRY_DAY, time(11, 15)), broker)

    assert position.status == "open"
    assert position.details["quantity"] == 200.0
    assert broker.submitted == ["entry", "entry_retry", "stop"]
    assert waits == []


def test_a_retry_still_working_waits_briefly_then_for_the_next_pass(
    session: Session, waits: list[float]
) -> None:
    position, broker, inputs = _sent_entry(session, "drift_long", waits)
    broker.expire("entry")

    _run(session, inputs, _at(ENTRY_DAY, time(11, 15)), broker)

    assert position.status == "pending"
    assert broker.submitted == ["entry", "entry_retry"]
    assert waits == [1] * strategy_layers._RETRY_POLLS


def test_an_entry_whose_retry_also_expires_is_cancelled(
    session: Session, waits: list[float]
) -> None:
    position, broker, inputs = _sent_entry(session, "drift_long", waits)
    broker.expire("entry")
    _run(session, inputs, _at(ENTRY_DAY, time(11, 15)), broker)
    broker.expire("entry_retry")

    _run(session, inputs, _at(ENTRY_DAY, time(11, 30)), broker)

    assert (position.status, position.details["cancel_reason"]) == ("cancelled", "entry_unfilled")
    assert broker.submitted == ["entry", "entry_retry"]


@pytest.mark.parametrize("blocker", ["after_cutoff", "paper_stop", "later_session"])
def test_an_expired_entry_is_not_retried_late_or_under_a_paper_stop(
    session: Session, waits: list[float], blocker: str
) -> None:
    position, broker, inputs = _sent_entry(session, "drift_long", waits)
    broker.expire("entry")
    at = _at(ENTRY_DAY, time(11, 15))
    if blocker == "after_cutoff":
        at = _at(ENTRY_DAY, time(12, 0))
    elif blocker == "later_session":
        at = _at(nth_us_equity_session_after(ENTRY_DAY, 1), time(10, 45))
    else:
        session.add(
            PaperExecutionControlEvent(
                action="disable", reason="stop", reviewer="operator", confirmation_hash="0" * 64
            )
        )
        session.flush()

    _run(session, inputs, at, broker)

    assert (position.status, position.details["cancel_reason"]) == ("cancelled", "entry_unfilled")
    assert broker.submitted == ["entry"]


def _closing(session: Session, layer: str) -> tuple[StrategyPosition, _Broker]:
    """An open position whose closing-auction exit went out on its exit day."""

    position = _position(
        "TEST", layer, details={"atr": 1.0, "entry_price": 50.0, "quantity": 200.0}
    )
    session.add(position)
    session.flush()
    broker = _Broker()
    broker.seed(position, "stop", qty="200", side="sell")
    _run(session, _held_bars(), _at(EXIT_DAY, time(9, 45)), broker)
    assert position.status == "closing"
    assert broker.order("exit")["time_in_force"] == "cls"
    return position, broker


def test_an_expired_closing_auction_exit_is_retried_at_the_next_session(
    session: Session,
) -> None:
    position, broker = _closing(session, "drift_long")
    broker.expire("exit", 50, 55.0)
    next_day = nth_us_equity_session_after(EXIT_DAY, 1)

    # Outside the regular session the position waits, still closing, for a pass that can sell.
    for at in (_at(EXIT_DAY, time(16, 30)), _at(next_day, time(8, 45))):
        _run(session, _held_bars(), at, broker)
        assert position.status == "closing"
    assert "exit_retry" not in broker.submitted

    _run(session, _held_bars(), _at(next_day, time(9, 45)), broker)
    _run(session, _held_bars(), _at(next_day, time(9, 50)), broker)
    assert broker.submitted.count("exit_retry") == 1
    assert _terms(broker.order("exit_retry")) == ("TEST", "sell", "150", "market", "day")
    assert position.details["fallback_orders"] == ["exit_retry"]

    broker.fill("exit_retry", 54.0, next_day)
    _run(session, _held_bars(), _at(next_day, time(10, 45)), broker)

    exit_price = (50 * 55.0 + 150 * 54.0) / 200
    assert (position.status, position.exit_date) == ("closed", next_day)
    assert position.details["exit_price"] == pytest.approx(exit_price)
    assert position.net_return == pytest.approx(exit_price / 50 - 1 - 0.002)


def test_an_exit_that_filled_in_full_before_ending_cancelled_needs_no_retry(
    session: Session,
) -> None:
    position, broker = _closing(session, "drift_long")
    broker.fill("exit", STOCK_EXIT, EXIT_DAY)
    broker.order("exit")["status"] = "canceled"

    _run(session, _held_bars(), _at(nth_us_equity_session_after(EXIT_DAY, 1), time(9, 45)), broker)

    assert (position.status, position.exit_date) == ("closed", EXIT_DAY)
    assert "exit_retry" not in broker.submitted


def test_an_exit_whose_retry_also_expires_is_an_error_in_health(session: Session) -> None:
    position, broker = _closing(session, "drift_long")
    broker.expire("exit")
    next_day = nth_us_equity_session_after(EXIT_DAY, 1)
    _run(session, _held_bars(), _at(next_day, time(9, 45)), broker)
    broker.expire("exit_retry")

    _run(session, _held_bars(), _at(next_day, time(10, 45)), broker)

    assert (position.status, position.details["error"]) == ("error", "exit_order_unfilled")
    assert "strategy_position_error" in build_health_response(session, SETTINGS).attention


def test_an_entry_fill_is_kept_beside_that_session_open(session: Session) -> None:
    filled = {"atr": 1.0, "account": "mix", "entry_price": 50.25, "quantity": 20.0}
    position = _position("TEST", "drift_long", details=filled)
    # A shadow fill and an old-account fill are left out of the measure.
    session.add_all(
        [
            position,
            _position("SHDW", "drift_long", details={"account": "mix", "entry_open": 50.0}),
            _position("AGED", "drift_long", details=filled | {"account": None, "entry_open": 1.0}),
        ]
    )
    session.flush()
    broker = _Broker()
    broker.seed(position, "stop", qty="20", side="sell")
    inputs = _Inputs({"TEST": _held_bars().histories["TEST"], "XLK": _held_bars().histories["XLK"]})

    _run(session, inputs, _at(nth_us_equity_session_after(ENTRY_DAY, 1), time(8, 50)), broker)
    assert position.details["entry_open"] == 50.0
    # A later run, after a dividend has shifted the adjusted bars, keeps the first reading.
    inputs.histories["TEST"].open[0] = 49.0
    _run(session, inputs, _at(nth_us_equity_session_after(ENTRY_DAY, 2), time(8, 50)), broker)

    assert position.details["entry_open"] == 50.0
    assert strategy_layers.strategy_layer_report(session, SETTINGS)["entry_fills"] == {
        "count": 1,
        "mean_above_open": pytest.approx(0.005),
        # 20 shares at 50.25 against an open of 50.00.
        "cost_above_open": pytest.approx(5.0),
    }


def test_held_positions_keep_the_last_close_as_their_mark(session: Session) -> None:
    session.add(_position("TEST", "drift_long", status="pending"))
    session.flush()
    days = [nth_us_equity_session_after(ENTRY_DAY, n) for n in range(6)]
    inputs = _Inputs(
        {"TEST": _history(days, [50.0] * 5 + [52.0]), "XLK": _history(days, [100.0] * 5 + [99.0])}
    )

    _run(session, inputs, _at(nth_us_equity_session_after(days[-1], 1), time(9, 45)))

    position = _positions(session)["TEST"]
    assert position.status == "open"
    assert (position.details["mark_close"], position.details["mark_date"]) == (
        52.0,
        days[-1].isoformat(),
    )
    assert position.details["closes"][-1] == [days[-1].isoformat(), 52.0]
    assert position.details["closes"][0][0] >= position.entry_date.isoformat()


_OVERLAY = {
    "mode": "paper",
    "signal_day": SIGNAL_DAY.isoformat(),
    "targets": {"UPRO": 2 / 3, "IEF": 1 / 6, "GLDM": 1 / 6},
    "close": 748.0,
    "average": 690.1,
    "volatility": 0.11,
    "held": {"UPRO": "221", "IEF": "24"},
    "entry_prices": {"UPRO": "90.5"},
}


def test_the_view_reads_the_regime_layers_and_positions_without_the_broker(
    session: Session,
) -> None:
    session.add_all(
        [
            WorkflowRun(
                workflow_name="strategy_layers",
                started_at=_at(ENTRY_DAY, time(8, 45)),
                status="succeeded",
                metrics={
                    "mode": "paper",
                    "regime": "risk_on",
                    "signal_day": SIGNAL_DAY.isoformat(),
                    "signals": {"pending": 1},
                    "overlay": _OVERLAY | {"orders": {}},
                },
            ),
            # A later run that only managed positions records no regime.
            WorkflowRun(
                workflow_name="strategy_layers",
                started_at=_at(ENTRY_DAY, time(9, 45)),
                status="blocked",
                metrics={
                    "mode": "paper",
                    "status": "blocked_position_errors",
                    "position_errors": {"TOP": "HTTPStatusError: 500"},
                    # A run without bars records no targets, so the earlier reading stands.
                    "overlay": {"status": "bars_unavailable"},
                },
            ),
            _position(
                "LONG",
                "drift_long",
                details={"atr": 1.0, "rank": 0.7, "entry_price": 50.0, "mark_close": 55.0},
            ),
            _position(
                "TOP",
                "drift_long",
                details={
                    "account": "mix",
                    "atr": 2.0,
                    "rank": 0.9,
                    "quantity": 10,
                    "entry_open": 49.75,
                    "entry_price": 50.0,
                    "mark_close": 56.0,
                    "mark_date": "2025-03-10",
                },
            ),
            # Filled after the last stored close: the signal-day close is no mark of it.
            _position(
                "NEW",
                "drift_long",
                details={
                    "atr": 1.0,
                    "rank": 0.8,
                    "entry_price": 50.0,
                    "mark_close": 47.0,
                    "mark_date": SIGNAL_DAY.isoformat(),
                },
            ),
            _position(
                "SKIP",
                "drift_long",
                status="skipped",
                details={"rank": 0.8, "skip_reason": "no_free_slot"},
            ),
            _position(
                "DONE",
                "drift_long",
                status="closed",
                signal_date=date(2025, 1, 2),
                entry_date=date(2025, 1, 3),
                exit_date=date(2025, 2, 3),
                exit_reason="time",
                net_return=0.04,
                benchmark_return=0.01,
            ),
            PaperPathKillEvent(
                path="drift_long",
                reason="drawdown_above_limit",
                tripped_at=_at(ENTRY_DAY, time(15, 0)),
                evidence={},
            ),
        ]
    )
    session.flush()

    view = strategy_layers_view(session, SETTINGS)

    assert (view["mode"], view["regime"], view["regime_as_of"]) == (
        "paper",
        "risk_on",
        SIGNAL_DAY.isoformat(),
    )
    assert view["last_run"]["position_errors"] == {"TOP": "HTTPStatusError: 500"}
    layers = {layer["layer"]: layer for layer in view["layers"]}
    assert set(layers) == {"drift_long"}
    assert layers["drift_long"]["trades_in"] == ["risk_on", "risk_off"]
    long = layers["drift_long"]["scorecard"]
    assert long["realized_exit_lots"] == 1
    assert layers["drift_long"]["exit_reasons"] == {"time": 1}
    # The recorded trip is the layer's kill.
    assert (long["kill_rule"]["status"], long["kill_rule"]["reason"]) == (
        "tripped",
        "drawdown_above_limit",
    )
    # Layers are killed on drawdown alone, at their own limit.
    assert (
        long["kill_rule"]["maximum_drawdown_to_capital"],
        long["kill_rule"]["net_excess_floor"],
    ) == (SETTINGS.strategy_layer_kill_max_drawdown, None)

    active = {position["ticker"]: position for position in view["active_positions"]}
    assert set(active) == {"LONG", "TOP", "NEW"}
    assert active["LONG"]["open_return"] == pytest.approx(0.10)
    assert (active["NEW"]["mark_close"], active["NEW"]["open_return"]) == (None, None)
    assert active["LONG"]["stop_price"] == pytest.approx(50.0 - DRIFT_RULES.stop_atr * 1.0)
    assert active["TOP"]["open_return"] == pytest.approx(0.12)
    assert active["TOP"]["scheduled_exit_date"] == EXIT_DAY
    # Only a position opened on the mix account carries its mark.
    assert (active["TOP"]["old_account"], active["TOP"]["entry_open"]) == (False, 49.75)
    assert (active["LONG"]["old_account"], active["LONG"]["entry_open"]) == (True, None)
    assert view["entry_fills"] == {
        "count": 1,
        "mean_above_open": pytest.approx(50 / 49.75 - 1),
        "cost_above_open": pytest.approx(2.5),
    }
    assert view["slots"] == LAYER_SLOTS
    assert view["overlay"] == {
        "targets": {"UPRO": 2 / 3, "IEF": 1 / 6, "GLDM": 1 / 6},
        "signal_day": SIGNAL_DAY.isoformat(),
        "close": 748.0,
        "average": 690.1,
        "volatility": 0.11,
        "held": {"UPRO": 221.0, "IEF": 24.0},
        "entry_prices": {"UPRO": 90.5},
        "prices": {},
        "previous_closes": {},
        "status": None,
    }
    assert [position["ticker"] for position in view["latest_signals"]] == [
        "TOP",
        "NEW",
        "SKIP",
        "LONG",
    ]
    assert view["latest_signals"][2]["skip_reason"] == "no_free_slot"
    assert [position["ticker"] for position in view["recent_closed"]] == ["DONE"]


def test_the_view_is_empty_before_the_first_run(session: Session) -> None:
    view = strategy_layers_view(session, SETTINGS)

    assert (view["mode"], view["regime"], view["last_run"]) == (None, None, None)
    assert [layer["layer"] for layer in view["layers"]] == ["drift_long"]
    assert view["active_positions"] == view["latest_signals"] == view["recent_closed"] == []
    assert (view["overlay"], view["entry_fills"]["count"]) == (None, 0)


def test_a_run_stored_before_the_sleeve_reads_as_all_of_the_one_fund_it_named(
    session: Session,
) -> None:
    stored = {key: value for key, value in _OVERLAY.items() if key != "targets"}
    session.add(
        WorkflowRun(
            workflow_name="strategy_layers",
            started_at=_at(ENTRY_DAY, time(8, 45)),
            status="succeeded",
            metrics={"overlay": stored | {"holding": "SSO", "held": {"SSO": "221"}}},
        )
    )
    session.flush()

    overlay = strategy_layers_view(session, SETTINGS)["overlay"]

    assert (overlay["targets"], overlay["held"]) == ({"SSO": 1.0}, {"SSO": 221.0})


def test_the_view_shows_a_replayed_trip_before_the_signal_run_records_it(
    session: Session,
) -> None:
    start = date(2024, 1, 2)
    for number in range(SETTINGS.paper_path_kill_min_lots):
        entry = nth_us_equity_session_after(start, number * 2)
        session.add(
            _position(
                f"L{number}",
                "drift_long",
                status="closed",
                entry_date=entry,
                exit_date=nth_us_equity_session_after(entry, 1),
                exit_reason="stop",
                net_return=-0.05,
                benchmark_return=0.0,
            )
        )
    session.flush()

    (layer,) = (
        layer
        for layer in strategy_layers_view(session, SETTINGS)["layers"]
        if layer["layer"] == "drift_long"
    )

    assert session.scalars(select(PaperPathKillEvent)).first() is None
    assert layer["scorecard"]["kill_rule"]["status"] == "tripped"
    assert len(strategy_layers_view(session, SETTINGS)["recent_closed"]) == 20


def _spy_bars(session: Session, closes: list[float], last: date) -> None:
    spy = Security(
        ticker="SPY", name="SPDR S&P 500", exchange="NYSEARCA", active_from=date(2020, 1, 1)
    )
    session.add(spy)
    session.flush()
    days: list[date] = []
    day = last
    while len(days) < len(closes):
        if is_us_equity_session(day):
            days.append(day)
        day -= timedelta(days=1)
    for day, close in zip(reversed(days), closes, strict=True):
        observed = datetime.combine(day, time(21), tzinfo=UTC)
        price = Decimal(str(close))
        session.add(
            PriceBar(
                security_id=spy.id,
                timestamp=observed,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=1_000,
                feed="sip",
                delay_seconds=0,
                created_at=observed + timedelta(hours=6),
            )
        )
    session.flush()


def test_the_ribbon_rebuilds_each_sessions_regime_from_stored_spy_bars(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 220 rising closes, then 10 far below the 200-session average.
    _spy_bars(session, [100 + index * 0.1 for index in range(220)] + [50.0] * 10, ENTRY_DAY)
    now = datetime.combine(ENTRY_DAY + timedelta(days=3), time(14), tzinfo=UTC)

    history, stored = strategy_layers.regime_history(session, now)

    assert stored == 230
    # The first session with 200 closes behind it is the 200th.
    assert len(history) == 31
    assert [day["regime"] for day in history] == ["risk_on"] * 21 + ["risk_off"] * 10
    assert history[-1]["session"] == ENTRY_DAY
    assert history[0]["average"] == pytest.approx(100 + 199 * 0.1 / 2)

    monkeypatch.setattr(strategy_layers, "RIBBON_SESSIONS", 5)
    assert len(strategy_layers.regime_history(session, now)[0]) == 5


def test_the_ribbon_is_empty_without_spy(session: Session) -> None:
    assert strategy_layers.regime_history(session, datetime.now(UTC)) == ([], 0)


def test_the_ribbon_counts_only_the_unbroken_run_of_stored_closes(session: Session) -> None:
    _spy_bars(session, [100.0] * 230, ENTRY_DAY)
    bars = list(session.scalars(select(PriceBar).order_by(PriceBar.timestamp)))
    session.delete(bars[100])
    session.flush()
    now = datetime.combine(ENTRY_DAY + timedelta(days=3), time(14), tzinfo=UTC)

    # 129 closes follow the gap: too few for a 200-session average, and none reach across it.
    assert strategy_layers.regime_history(session, now) == ([], 129)
    assert strategy_layers.strategy_layers_view(session, SETTINGS)["ribbon_sessions"] == 252


class _LiveMarket:
    def __init__(
        self, fail: bool = False, traded: date = date(2025, 3, 6), bars_fail: bool = False
    ) -> None:
        self.fail = fail
        self.traded = traded
        self.bars_fail = bars_fail

    async def get_latest_trades(self, symbols: list[str]) -> dict[str, tuple[float, datetime]]:
        if self.fail:
            raise httpx.ConnectError("feed down")
        at = datetime.combine(self.traded, time(15), UTC)
        return {"LONG": (55.0, at), "XLK": (102.0, at), "UPRO": (95.0, at)}

    async def get_bars(self, symbols: list[str], start: datetime, end: datetime) -> list[Any]:
        if self.bars_fail:
            raise MarketDataValidationError("market-data response contained no bars")

        def bar(ticker: str, day: date, close: str) -> MarketBar:
            return MarketBar(
                ticker=ticker,
                timestamp=datetime.combine(day, time(), NEW_YORK),
                open=Decimal("100"),
                high=Decimal("101"),
                low=Decimal("90"),
                close=Decimal(close),
                volume=1,
                feed="iex",
                delay_seconds=0,
            )

        # The fund closed at 92 and 94, and is at 95 on the session still trading.
        fund = [(ENTRY_DAY, "92"), (date(2025, 3, 5), "94"), (date(2025, 3, 6), "95")]
        return [bar("XLK", ENTRY_DAY, "100"), *(bar("UPRO", day, close) for day, close in fund)]


def test_live_marks_price_plain_longs_and_their_sector_and_fall_back_when_the_feed_fails(
    session: Session,
) -> None:
    session.add_all(
        [
            # The stored close predates entry, so only the live trade can mark it.
            _position(
                "LONG",
                "drift_long",
                details={
                    "atr": 1.0,
                    "entry_price": 50.0,
                    "mark_close": 47.0,
                    "mark_date": "2025-03-03",
                },
            ),
        ]
    )
    session.flush()

    live = asyncio.run(
        strategy_layers.with_live_marks(strategy_layers_view(session, SETTINGS), _LiveMarket())
    )
    held = {position["ticker"]: position for position in live["active_positions"]}
    assert held["LONG"]["mark_close"] == 55.0
    assert held["LONG"]["mark_at"] == datetime(2025, 3, 6, 15, 0, tzinfo=UTC)
    assert held["LONG"]["open_return"] == pytest.approx(0.10)
    assert held["LONG"]["sector_return"] == pytest.approx(0.02)

    stored = asyncio.run(
        strategy_layers.with_live_marks(strategy_layers_view(session, SETTINGS), _LiveMarket(True))
    )
    long = next(p for p in stored["active_positions"] if p["ticker"] == "LONG")
    assert (long["mark_close"], long["open_return"], long["mark_at"]) == (None, None, None)


def test_live_marks_price_the_overlay_fund_with_no_drift_position_held(session: Session) -> None:
    run = WorkflowRun(
        workflow_name="strategy_layers",
        started_at=_at(ENTRY_DAY, time(9, 45)),
        status="succeeded",
        metrics={"overlay": _OVERLAY},
    )
    session.add(run)
    session.flush()

    live = asyncio.run(
        strategy_layers.with_live_marks(strategy_layers_view(session, SETTINGS), _LiveMarket())
    )
    assert live["overlay"]["prices"] == {"UPRO": 95.0}
    # The close before the trade's own session, not that session's bar or an older one.
    assert live["overlay"]["previous_closes"] == {"UPRO": 94.0}

    def previous_closes(traded: date) -> dict[str, float]:
        market = _LiveMarket(traded=traded)
        view = asyncio.run(
            strategy_layers.with_live_marks(strategy_layers_view(session, SETTINGS), market)
        )
        assert view["overlay"]["prices"] == {"UPRO": 95.0}
        return view["overlay"]["previous_closes"]

    # With the market shut the latest trade is the last session's, so the close is the one
    # before that session: the change shown is that session's, not zero.
    assert previous_closes(date(2025, 3, 5)) == {"UPRO": 92.0}
    # No bar from before the trade's session: the fund is left out.
    assert previous_closes(ENTRY_DAY) == {}
    # A failed bars read costs the earlier close only: the fund keeps its price.
    priced = asyncio.run(
        strategy_layers.with_live_marks(
            strategy_layers_view(session, SETTINGS), _LiveMarket(bars_fail=True)
        )
    )["overlay"]
    assert (priced["prices"], priced["previous_closes"]) == ({"UPRO": 95.0}, {})

    stored = asyncio.run(
        strategy_layers.with_live_marks(strategy_layers_view(session, SETTINGS), _LiveMarket(True))
    )
    assert (stored["overlay"]["prices"], stored["overlay"]["previous_closes"]) == ({}, {})


def test_price_reads_use_the_data_keys_and_the_research_keys_without_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    research = {"alpaca_api_key": "k", "alpaca_api_secret": "s"}
    assert Settings(_env_file=None).market_data_keys is None
    assert Settings(_env_file=None, **research).market_data_keys == ("k", "s")
    # Half a pair is no pair.
    half = Settings(_env_file=None, **research, alpaca_data_api_key="k2")
    assert half.market_data_keys == ("k", "s")

    data = {"alpaca_data_api_key": "k2", "alpaca_data_api_secret": "s2"}
    settings = Settings(_env_file=None, sec_user_agent="Test a@b.co", **research, **data)
    built: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        earnings_drift, "AlpacaMarketDataSource", lambda *keys, **_: built.append(keys)
    )
    earnings_drift.DriftInputs(settings, tmp_path)
    assert built == [("k2", "s2")]
