from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.backtesting.earnings_drift import PriceHistory
from quant_research.clock import SimulationClock, use_clock, utc_now
from quant_research.config import Settings
from quant_research.db.models import AccountEquitySession, PaperPathKillEvent
from quant_research.services.market_calendar import NEW_YORK
from quant_research.services.overlay_layer import (
    _peak_equity,
    overlay_reading,
    run_overlay,
    trade_overlay,
)
from tests.test_strategy_layers import _ending, _history

SIGNAL_DAY = date(2025, 3, 3)
TRADE_DAY = date(2025, 3, 4)
# The first session of a month, and the session before it.
MONTH_START, MONTH_END = date(2025, 4, 1), date(2025, 3, 31)
CALM_UPTREND = [100.0 + day for day in range(220)]
# Above its average, but swinging 3% a day: about 48% a year.
WILD_UPTREND = [(200.0 + day) * (1.03 if day % 2 else 1.0) for day in range(220)]
DOWNTREND = [400.0 - day for day in range(220)]
PRICES = {"SPY": 100.0, "UPRO": 80.0, "IEF": 96.0, "GLDM": 70.0, "SSO": 50.5}
TWO_X = {"UPRO": 2 / 3, "IEF": 1 / 6, "GLDM": 1 / 6}
ONE_X = {"SPY": 1 / 2, "UPRO": 1 / 6, "IEF": 1 / 6, "GLDM": 1 / 6}


class _Inputs:
    """SPY's bars, and IEF's when given: a pass that asked for another fund's would fail."""

    def __init__(
        self, spy: list[float], last: date = SIGNAL_DAY, ief: list[float] | None = None
    ) -> None:
        self.histories = {"SPY": _history(_ending(last, len(spy)), spy)}
        if ief:
            self.histories["IEF"] = _history(_ending(last, len(ief)), ief)

    async def bars(self, symbols: Iterable[str], start: date, end: date) -> dict[str, PriceHistory]:
        # Month-end sessions ask for IEF as well and must do without it.
        return {
            symbol: self.histories[symbol]
            for symbol in symbols
            if symbol != "IEF" or "IEF" in self.histories
        }


class _Broker:
    """A $100,000 account holding ``held`` dollars of each fund, the rest drift's."""

    def __init__(self, cash: float = 100_000, **held: float) -> None:
        self.cash = cash
        self.held = held
        self.orders: dict[str, dict[str, Any]] = {}

    async def get_account(self) -> dict[str, Any]:
        return {"equity": "100000", "cash": str(self.cash)}

    async def get_positions(self) -> list[dict[str, Any]]:
        return [
            {
                "symbol": symbol,
                "qty": f"{value / PRICES[symbol]:g}",
                "market_value": str(value),
                "current_price": str(PRICES[symbol]),
                "avg_entry_price": "48.25",
            }
            for symbol, value in self.held.items()
        ]

    async def get_latest_trade(self, symbol: str) -> dict[str, Any]:
        return {"trade": {"p": PRICES[symbol], "t": utc_now().isoformat()}}

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        return self.orders.get(client_order_id)

    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        assert payload["client_order_id"] not in self.orders
        self.orders[payload["client_order_id"]] = payload | {"status": "accepted"}
        return self.orders[payload["client_order_id"]]

    def fill(self, **prices: float) -> None:
        """Fill every open order, at the fund's current price unless one is given."""

        for order in self.orders.values():
            if order["status"] == "filled":
                continue
            symbol, shares = order["symbol"], float(order["qty"])
            price = prices.get(symbol, PRICES[symbol])
            order |= {"status": "filled", "filled_qty": order["qty"], "filled_avg_price": price}
            sign = 1 if order["side"] == "buy" else -1
            self.cash -= sign * shares * price
            self.held[symbol] = self.held.get(symbol, 0.0) + sign * shares * PRICES[symbol]
            if self.held[symbol] < 0.01:
                del self.held[symbol]

    def sent(self) -> dict[str, str]:
        """Each order's quantity under its client id less the ``overlay-<day>-`` prefix."""

        return {key[19:]: order["qty"] for key, order in self.orders.items()}


def _run(
    inputs: _Inputs,
    broker: _Broker | None,
    clock: time = time(9, 45),
    day: date = TRADE_DAY,
    stopped: bool = False,
    **kill: Any,
) -> dict[str, Any]:
    with use_clock(SimulationClock(datetime.combine(day, clock, NEW_YORK))):
        return asyncio.run(
            trade_overlay(inputs, broker, Settings(_env_file=None), stopped=stopped, **kill)  # type: ignore[arg-type]
        )


def test_the_overlay_is_2x_only_in_a_calm_uptrend_and_a_third_is_always_the_sleeve() -> None:
    assert overlay_reading(CALM_UPTREND)["targets"] == TWO_X  # type: ignore[index]
    wild = overlay_reading(WILD_UPTREND)
    assert wild is not None and wild["close"] > wild["average"] and wild["volatility"] > 0.25
    assert wild["targets"] == ONE_X
    assert overlay_reading(DOWNTREND)["targets"] == ONE_X  # type: ignore[index]
    assert overlay_reading(CALM_UPTREND[:199]) is None
    # The stock exposure the 3x fund carries is the 2x and 1x of the rule before the sleeve.
    for targets, exposure in ((TWO_X, 2), (ONE_X, 1)):
        assert sum(targets.values()) == pytest.approx(1)
        assert targets.get("SPY", 0) + 3 * targets["UPRO"] == pytest.approx(exposure)


def test_a_first_buy_waits_for_the_session_and_takes_half_the_account() -> None:
    broker, short = _Broker(), _Broker(cash=20_000)

    _run(_Inputs(CALM_UPTREND), broker, time(8, 45))
    assert not broker.orders
    first = _run(_Inputs(CALM_UPTREND), broker)
    _run(_Inputs(CALM_UPTREND), broker, time(10, 45))  # The fake raises on a repeated order.
    _run(_Inputs(CALM_UPTREND), short)

    assert first["targets"] == TWO_X
    # 99% of two thirds, a sixth and a sixth of 50,000, at 80, 96 and 70 a share.
    assert broker.sent() == {"buy-UPRO": "412", "buy-IEF": "85", "buy-GLDM": "117"}
    # Each buy spends cash before the next: 247 UPRO leave 240, 2 IEF leave 48, under one GLDM.
    assert short.sent() == {"buy-UPRO": "247", "buy-IEF": "2"}
    # A later pass of that day is still a first buy: the fund left out takes its sixth of half.
    short.fill()
    short.cash += 10_000
    _run(_Inputs(CALM_UPTREND), short, time(10, 45))
    assert short.sent() == {"buy-UPRO": "247", "buy-IEF": "2", "buy-GLDM": "117"}


def test_the_move_from_spy_alone_sells_half_at_the_open_and_buys_the_rest_once_it_fills() -> None:
    # 18 SPY, as the account held before the sleeve, on a 1x reading; drift has 2,000 in cash.
    broker = _Broker(cash=2_000, SPY=1_800)
    sale = {"sell-SPY": "9"}

    _run(_Inputs(DOWNTREND), broker, time(8, 45))
    assert broker.sent() == sale
    _run(_Inputs(DOWNTREND), broker)  # The sale has not filled: still no buy.
    assert broker.sent() == sale
    broker.fill(SPY=99)
    _run(_Inputs(DOWNTREND), broker, time(10, 45))

    # A sixth each of the 900 still held plus the 891 the sale brought in, less 1%.
    assert broker.sent() == sale | {"buy-UPRO": "3", "buy-IEF": "3", "buy-GLDM": "4"}


def test_a_switch_to_2x_sells_spy_and_buys_the_3x_fund_with_what_the_sale_brought_in() -> None:
    broker = _Broker(cash=2_000, SPY=24_000, UPRO=8_000, IEF=8_000, GLDM=8_000)

    _run(_Inputs(CALM_UPTREND), broker, time(8, 45))
    assert broker.sent() == {"sell-SPY": "240"}
    broker.fill(SPY=99)
    # The funds held are now the funds wanted, but the day's rebalance is not done.
    _run(_Inputs(CALM_UPTREND), broker)
    broker.fill()
    _run(_Inputs(CALM_UPTREND), broker, time(10, 45))  # The fake raises on a repeated order.

    # Two thirds of 47,760 (24,000 held and 23,760 from the sale), less the 8,000 held and 1%.
    assert broker.sent() == {"sell-SPY": "240", "buy-UPRO": "295"}


def test_a_switch_to_1x_sells_the_3x_fund_down_and_buys_spy() -> None:
    broker = _Broker(cash=2_000, UPRO=32_010, IEF=8_000, GLDM=8_000)

    _run(_Inputs(DOWNTREND), broker, time(8, 45))
    # 24,008 over a sixth of 48,010, at 80 a share.
    assert broker.sent() == {"sell-UPRO": "300"}
    broker.fill(UPRO=79)
    _run(_Inputs(DOWNTREND), broker)

    # Half of 47,710 (24,010 held and 23,700 from the sale), less 1%.
    assert broker.sent() == {"sell-UPRO": "300", "buy-SPY": "236"}


def test_weights_drift_inside_a_month_and_its_first_session_sets_the_overlay_back_to_half() -> None:
    inputs = _Inputs(CALM_UPTREND, MONTH_END)
    broker = _Broker(cash=10_000, UPRO=40_000, IEF=7_200, GLDM=9_100)

    kept = _run(_Inputs(CALM_UPTREND), broker)  # Mid-month it keeps what it earned.
    assert not broker.orders and kept["orders"] == {}
    # The run records the broker's average cost beside the shares, for the console's open P&L.
    assert kept["held"] == {"UPRO": "500", "IEF": "75", "GLDM": "130"}
    assert kept["entry_prices"] == {"UPRO": "48.25", "IEF": "48.25", "GLDM": "48.25"}
    _run(inputs, broker, day=MONTH_START)
    # 6,667 and 767 over two thirds and a sixth of 50,000; the buy waits for the sales.
    assert broker.sent() == {"sell-UPRO": "83", "sell-GLDM": "10"}
    broker.fill()
    _run(inputs, broker, time(10, 45), day=MONTH_START)

    # 1,133 under a sixth of 50,000, less 1%.
    assert broker.sent() == {"sell-UPRO": "83", "sell-GLDM": "10", "buy-IEF": "11"}


def test_the_2x_fund_held_before_the_sleeve_is_sold_and_its_money_buys_the_mix() -> None:
    broker = _Broker(cash=0, SSO=50_500)

    _run(_Inputs(CALM_UPTREND), broker, time(8, 45))
    assert broker.sent() == {"sell-SSO": "1000"}
    broker.fill(SSO=50.1)
    _run(_Inputs(CALM_UPTREND), broker)

    # 99% of two thirds, a sixth and a sixth of the 50,100 the sale brought in.
    assert broker.sent() == {
        "sell-SSO": "1000",
        "buy-UPRO": "413",
        "buy-IEF": "86",
        "buy-GLDM": "118",
    }


def test_a_stopped_account_sends_nothing() -> None:
    broker = _Broker(SPY=50_000)

    result = _run(_Inputs(CALM_UPTREND), broker, stopped=True)

    assert not broker.orders
    assert result["status"] == "paper_stop"
    assert result["held"] == {"SPY": "500"}


def test_a_closed_day_or_a_pass_after_the_cutoff_reports_the_holding_and_sends_nothing() -> None:
    # 50,000 in SPY on a 2x reading: a session pass before the cutoff would sell it.
    broker = _Broker(SPY=50_000)
    thanksgiving = date(2024, 11, 28)

    holiday = _run(_Inputs(CALM_UPTREND, date(2024, 11, 27)), broker, day=thanksgiving)
    late = _run(_Inputs(CALM_UPTREND), broker, time(15, 50))

    assert not broker.orders
    for result in (holiday, late):
        assert result["targets"] == TWO_X and "orders" not in result
        assert result["held"] == {"SPY": "500"}
        assert result["entry_prices"] == {"SPY": "48.25"}


def test_no_order_goes_out_after_the_close_on_stale_bars_or_without_keys() -> None:
    broker = _Broker()

    _run(_Inputs(CALM_UPTREND), broker, time(15, 50))
    stale = _run(_Inputs(CALM_UPTREND, date(2025, 2, 28)), broker)
    shadow = _run(_Inputs(DOWNTREND), None)

    assert not broker.orders
    assert stale == {"status": "bars_unavailable"}
    assert (shadow["mode"], shadow["targets"]) == ("shadow", ONE_X)


def test_a_drop_past_the_stop_sells_all_but_spy_even_under_a_human_stop() -> None:
    broker = _Broker(UPRO=32_000, IEF=9_600, GLDM=7_000)
    sales = {"sell-UPRO": "400", "sell-IEF": "100", "sell-GLDM": "100"}

    # 100,000 against a peak of 250,000 is a 60% drop, past the 55% stop.
    result = _run(_Inputs(CALM_UPTREND), broker, time(8, 45), stopped=True, peak_equity=250_000)

    assert (result["status"], result["targets"]) == ("killed", {"SPY": 1.0})
    assert result["trip"] == {"equity": 100_000, "peak_equity": 250_000, "drawdown": 0.6}
    assert broker.sent() == sales
    broker.fill()
    _run(_Inputs(CALM_UPTREND), broker, stopped=True, killed=True)
    assert broker.sent() == sales  # The buy waits for the human stop to lift.
    _run(_Inputs(CALM_UPTREND), broker, killed=True)

    # 99% of the 48,600 the sales brought in.
    assert broker.sent() == sales | {"buy-SPY": "481"}


def test_a_recorded_stop_holds_spy_and_a_human_stop_holds_back_its_buy_and_reset() -> None:
    held_back, over_half, broker = _Broker(), _Broker(SPY=60_000), _Broker()

    _run(_Inputs(CALM_UPTREND), held_back, stopped=True, killed=True)
    # A month's first session would trim 60,000 of SPY to half; that is not the stop's exit.
    _run(_Inputs(CALM_UPTREND, MONTH_END), over_half, day=MONTH_START, stopped=True, killed=True)
    result = _run(_Inputs(CALM_UPTREND), broker, killed=True)

    assert not held_back.orders and not over_half.orders
    assert result["status"] == "killed" and "trip" not in result
    assert broker.sent() == {"buy-SPY": "495"}


class _Closing:
    def __init__(self, inner: Any) -> None:
        self.inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def close(self) -> None:
        pass


def test_a_run_records_the_trip_once_and_later_runs_read_it(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(_env_file=None, alpaca_overlay_api_key="k", alpaca_overlay_api_secret="s")
    start = settings.strategy_account_metrics_start
    assert start is not None
    session.add(
        AccountEquitySession(
            account="strategy", session=start, equity=Decimal("250000"), captured_at=utc_now()
        )
    )
    session.commit()
    broker = _Broker(UPRO=32_000)
    layer = "quant_research.services.overlay_layer."
    monkeypatch.setattr(layer + "SessionLocal", lambda: session)
    monkeypatch.setattr(layer + "AlpacaPaperExecutionClient", lambda key, secret: _Closing(broker))
    monkeypatch.setattr(layer + "DriftInputs", lambda *_: _Closing(_Inputs(CALM_UPTREND)))

    with use_clock(SimulationClock(datetime.combine(TRADE_DAY, time(8, 45), NEW_YORK))):
        first = asyncio.run(run_overlay(settings))
        second = asyncio.run(run_overlay(settings))

    event = session.scalars(select(PaperPathKillEvent)).one()
    assert (event.path, event.reason) == ("overlay", "drawdown_above_limit")
    assert event.evidence == {
        "equity": 100_000,
        "peak_equity": 250_000,
        "drawdown": 0.6,
        "limit": 0.55,
    }
    assert first["status"] == second["status"] == "killed"
    assert "trip" in first and "trip" not in second
    assert broker.sent() == {"sell-UPRO": "400"}


def test_a_drop_inside_the_stop_trades_as_usual() -> None:
    broker = _Broker()

    # 100,000 against 200,000 is a 50% drop.
    result = _run(_Inputs(CALM_UPTREND), broker, peak_equity=200_000)

    assert "status" not in result and "trip" not in result
    assert broker.sent() == {"buy-UPRO": "412", "buy-IEF": "85", "buy-GLDM": "117"}


def test_the_stop_measures_from_the_mix_account_peak_since_its_start(session: Session) -> None:
    settings = Settings(_env_file=None)
    start = settings.strategy_account_metrics_start
    assert start is not None
    assert _peak_equity(session, settings) is None
    for account, day, equity in (
        ("strategy", start - timedelta(days=1), "90000"),  # The old account, before the mix.
        ("strategy", start, "30000"),
        ("strategy", start + timedelta(days=1), "31000"),
        ("research", start, "99000"),
    ):
        session.add(
            AccountEquitySession(
                account=account, session=day, equity=Decimal(equity), captured_at=utc_now()
            )
        )
    session.flush()

    assert _peak_equity(session, settings) == 31_000


# March 2025's last five sessions are the 25th to the 31st, so the rule decides on the 24th to
# the 28th. SPY ends at its $100 quote after rising about 5% in the month; IEF is flat at its $96.
LEVEL = [close * 100 / CALM_UPTREND[-1] for close in CALM_UPTREND]
FLAT = [96.0] * 220
DECISION_DAY, LAST_SESSION = date(2025, 3, 24), date(2025, 3, 31)
HELD_2X = {"UPRO": 33_600.0, "IEF": 8_160.0, "GLDM": 8_400.0}
HELD_1X = {"SPY": 25_000.0, "UPRO": 8_400.0, "IEF": 8_160.0, "GLDM": 8_400.0}


def _close(
    inputs: _Inputs, broker: _Broker | None, clock: time, day: date, stopped: bool = False
) -> dict[str, Any]:
    with use_clock(SimulationClock(datetime.combine(day, clock, NEW_YORK))):
        return asyncio.run(
            trade_overlay(inputs, broker, Settings(_env_file=None), stopped=stopped, closing=True)  # type: ignore[arg-type]
        )


def test_the_close_pass_steps_down_after_stocks_ran_ahead_sale_first() -> None:
    inputs = _Inputs(LEVEL, date(2025, 3, 21), ief=FLAT)
    broker = _Broker(cash=50_000, **HELD_2X)

    first = _close(inputs, broker, time(15, 45), DECISION_DAY)
    assert first["month_end_tilt"] == -1 and first["targets"] == ONE_X
    # The buys need the sale's cash.
    assert broker.sent() == {"close-sell-UPRO": "315"}

    broker.fill()
    _close(inputs, broker, time(15, 50), DECISION_DAY)
    assert broker.sent() == {"close-sell-UPRO": "315", "close-buy-SPY": "248", "close-buy-IEF": "2"}


def test_the_close_pass_trades_only_in_the_last_minutes_of_a_month_end_session() -> None:
    inputs = _Inputs(LEVEL, date(2025, 3, 21), ief=FLAT)
    broker = _Broker(cash=50_000, **HELD_2X)

    assert _close(inputs, broker, time(15, 44), DECISION_DAY)["status"] == (
        "outside_the_closing_minutes"
    )
    assert _close(inputs, broker, time(16), DECISION_DAY)["status"] == "outside_the_closing_minutes"
    assert _close(_Inputs(LEVEL), broker, time(15, 45), TRADE_DAY)["status"] == (
        "not_a_month_end_close"
    )
    assert _close(inputs, None, time(15, 45), DECISION_DAY)["status"] == "no_account_keys"
    # Without the bond fund's bars the rule cannot be read, and nothing trades.
    no_bond = _Inputs(LEVEL, date(2025, 3, 21))
    assert _close(no_bond, broker, time(15, 45), DECISION_DAY)["status"] == "bars_unavailable"
    assert not broker.orders


def test_the_close_pass_undoes_the_tilt_on_the_months_last_session() -> None:
    broker = _Broker(cash=50_000, **HELD_1X)

    result = _close(_Inputs(LEVEL, date(2025, 3, 28)), broker, time(15, 45), LAST_SESSION)

    assert result["month_end_tilt"] == 0 and result["targets"] == TWO_X
    # A full rebalance: GLDM is a share over its sixth.
    assert broker.sent() == {"close-sell-SPY": "250", "close-sell-GLDM": "1"}


def test_a_morning_pass_keeps_a_tilt_the_close_supports_and_never_sets_one() -> None:
    morning = date(2025, 3, 25)
    tilted, plain = _Broker(cash=50_000, **HELD_1X), _Broker(cash=50_000, **HELD_2X)
    unsupported = _Broker(cash=50_000, **HELD_1X)

    kept = _run(_Inputs(LEVEL, DECISION_DAY, ief=FLAT), tilted, day=morning)
    not_set = _run(_Inputs(LEVEL, DECISION_DAY, ief=FLAT), plain, day=morning)
    # Bonds rose as much as stocks, so the close supports no tilt: back to the plain reading.
    _run(_Inputs(LEVEL, DECISION_DAY, ief=LEVEL), unsupported, day=morning)

    assert kept["targets"] == ONE_X and kept["orders"] == {} and kept["month_end_tilt"] == -1
    assert not_set["targets"] == TWO_X and not_set["orders"] == {}
    assert not tilted.orders and not plain.orders
    assert unsupported.sent() == {"sell-SPY": "250", "sell-GLDM": "1"}


def test_the_close_pass_steps_up_after_stocks_lagged_and_holds_under_a_stop() -> None:
    # SPY fell about 8% in the month to its $100 quote: a downtrend, so the plain reading is 1x.
    falling = [close * 100 / DOWNTREND[-1] for close in DOWNTREND]
    inputs = _Inputs(falling, date(2025, 3, 21), ief=FLAT)
    broker, stopped = _Broker(cash=50_000, **HELD_1X), _Broker(cash=50_000, **HELD_1X)

    first = _close(inputs, broker, time(15, 45), DECISION_DAY)
    assert first["month_end_tilt"] == 1 and first["targets"] == TWO_X
    assert broker.sent() == {"close-sell-SPY": "250", "close-sell-GLDM": "1"}
    broker.fill()
    _close(inputs, broker, time(15, 50), DECISION_DAY)
    assert broker.sent() == {
        "close-sell-SPY": "250",
        "close-sell-GLDM": "1",
        "close-buy-UPRO": "308",
        "close-buy-IEF": "1",
    }

    assert _close(inputs, stopped, time(15, 45), DECISION_DAY, stopped=True)["status"] == (
        "paper_stop"
    )
    assert not stopped.orders


def test_a_morning_pass_finishes_a_close_sale_whose_buys_missed_the_day() -> None:
    # The step-down's UPRO sale filled; its SPY buy never went out.
    broker = _Broker(cash=75_200, UPRO=8_400, IEF=8_160, GLDM=8_400)
    broker.orders["overlay-2025-03-24-close-sell-UPRO"] = {
        "symbol": "UPRO",
        "side": "sell",
        "qty": "315",
        "status": "filled",
        "filled_qty": "315",
        "filled_avg_price": 80.0,
    }

    result = _run(_Inputs(LEVEL, DECISION_DAY, ief=FLAT), broker, day=date(2025, 3, 25))

    # Back to the plain 2x reading with the sale's cash: the tilt is lost, not set at the open.
    assert result["targets"] == TWO_X and result["month_end_tilt"] == 0
    assert broker.sent() == {"close-sell-UPRO": "315", "buy-UPRO": "309", "buy-IEF": "2"}
