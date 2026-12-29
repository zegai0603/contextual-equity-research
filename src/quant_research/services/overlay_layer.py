"""The calm-uptrend overlay: half of the mix account, beside the drift layer.

Its reading is unchanged since 2026-11-10: "2x" while SPY closed above its 200-session average
with 20-session realized volatility under 25% a year, "1x" otherwise. That rule was chosen on
1926-2026 market data that includes the 2005-2015 window of its mix test, so that pass is
in-sample (status doc). Since 2026-11-27 (ZK's decision, on paper only) a third of its money sits
in a sleeve, half 7-10 year Treasuries (IEF) and half gold (GLDM), paid for by holding the same
stock exposure in a 3x fund (UPRO). Shares of the overlay's money:

    2x: 2/3 UPRO, 1/6 IEF, 1/6 GLDM              (2/3 x 3 = 2x)
    1x: 1/2 SPY, 1/6 UPRO, 1/6 IEF, 1/6 GLDM     (1/2 + 1/6 x 3 = 1x)

The sleeve passed the staged gate on 2010-2025 (21.8% a year against 20.8% for the overlay
alone) as a gold premium, not protection: the worst drop did not shrink (status doc).

Its stop: once the mix account's equity is more than ``overlay_kill_max_drawdown`` below its
peak since ``strategy_account_metrics_start``, the overlay holds SPY alone whatever its reading
until a person deletes the ``overlay`` kill event; the sleeve is financed by the 3x fund, so it
goes with the leverage. A human paper stop holds the overlay where it is, but does not block
the stop's sales.

One Alpaca Paper account runs the whole mix, as a live account would. The overlay starts with
half of it and is set back to half on the first session of each month; in between each half
keeps what it earns. The drift layer (``services/strategy_layers.py``) sizes on and spends the
rest.

The account's positions and the day's orders are the only state. A rebalance to the target
shares is due on a month's first session, when the funds held are not the funds wanted (a
change between 2x and 1x, a first buy, the stop), and while one is under way that day; between
rebalances the weights drift. A replay of this cadence in real funds gave 23.7% a year and a
-41.6% worst drop against 23.6% and -44.2% for the tested daily rebalance (status doc). A fund
trades once a day. Sales may queue for the open; buys wait for the session and for the day's
sales to fill, because Alpaca counts no buying power from an unfilled sale, wants UPRO paid in
full and refuses a buy worth more than the cash. Without the account's keys a run only reports
what it would hold.

Since 2026-12 (ZK's decision, on paper only) the month-end rule of ``services/month_end_shadow.py``
moves the stock exposure one notch for a month's last five sessions. A close pass, in the last
15 minutes of the five sessions before each of them, reads the overlay with the current price as
the day's close and trades to it under its own order ids: 1x while the rule says one notch down,
2x while it says one notch up. In the last 15 minutes of the month's last session it trades back
to the plain reading. These are ordinary market orders, sale first and buy on the next pass, not
closing-auction orders: the buy needs the sale's cash, and Alpaca Paper's auction has expired
orders. A morning pass on those sessions keeps a tilt that the previous close supports and never
sets one, because traded at the next open the rule was behind in its backtest; with no tilt held
it trades the plain reading as on any day, so a close pass that never ran costs only the tilt.
A close pass whose sale filled but whose buys missed the day is finished by the next morning
pass, with the sale's cash, to the plain reading. The close pass prices off the broker's latest
trade and the shadow off the 15-minute bar, so near the threshold the two can differ.
"""

from __future__ import annotations

import tempfile
from bisect import bisect_left
from collections.abc import Sequence
from datetime import date, timedelta
from itertools import pairwise
from math import floor, sqrt
from pathlib import Path
from statistics import stdev
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.adapters.alpaca import AlpacaPaperExecutionClient
from quant_research.adapters.market_data_validation import MarketDataValidationError
from quant_research.backtesting.earnings_drift import DriftInputs, PriceHistory
from quant_research.clock import utc_now
from quant_research.config import Settings
from quant_research.db.models import AccountEquitySession, PaperPathKillEvent
from quant_research.db.session import SessionLocal
from quant_research.services.market_calendar import (
    NEW_YORK,
    REGULAR_SESSION_OPEN_TIME,
    is_us_equity_session,
    latest_completed_us_equity_session,
)
from quant_research.services.paper_market_price import current_market_price
from quant_research.services.paper_strategy import tripped_paths
from quant_research.services.strategy_layers import (
    EXIT_CUTOFF,
    LEVERED,
    OVERLAY_FUNDS,
    OVERLAY_SHARE,
    REGIME_BENCHMARK,
    MarketInputs,
    paper_stopped,
    regime_at,
)

VOLATILITY_SESSIONS = 20
# The kill event's path name; a trip never releases itself (paper_strategy.tripped_paths).
OVERLAY_PATH = "overlay"
MAX_VOLATILITY = 0.25
# Each fund's share of the overlay's money. The stock exposure is 2x in a calm uptrend and 1x
# otherwise, as before the sleeve.
SLEEVE = {"IEF": 1 / 6, "GLDM": 1 / 6}
CALM_UPTREND_TARGETS = {LEVERED: 2 / 3, **SLEEVE}
OTHERWISE_TARGETS = {REGIME_BENCHMARK: 1 / 2, LEVERED: 1 / 6, **SLEEVE}
# A buy is sized on the current price; this share of it stays in cash to cover the move before
# it fills.
CASH_BUFFER = 0.01
# How long after the month-end rule's decision time a close pass may still trade.
CLOSE_PASS = timedelta(minutes=15)


class OverlayBroker(Protocol):
    async def get_account(self) -> dict[str, Any]: ...

    async def get_positions(self) -> list[dict[str, Any]]: ...

    async def get_latest_trade(self, symbol: str) -> dict[str, Any]: ...

    async def get_latest_quote(self, symbol: str) -> dict[str, Any]: ...

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None: ...

    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]: ...


def overlay_reading(closes: Sequence[float]) -> dict[str, Any] | None:
    """The targets after the last of a run of consecutive closes, and what decided them."""

    regime = regime_at(closes, len(closes) - 1)
    if regime is None:
        return None
    volatility = stdev(
        close / previous - 1 for previous, close in pairwise(closes[-VOLATILITY_SESSIONS - 1 :])
    ) * sqrt(252)
    calm_uptrend = regime[0] == "risk_on" and volatility < MAX_VOLATILITY
    return {
        "targets": CALM_UPTREND_TARGETS if calm_uptrend else OTHERWISE_TARGETS,
        "close": closes[-1],
        "average": regime[1],
        "volatility": volatility,
    }


def _client_order_id(day: date, side: str, symbol: str, tag: str = "") -> str:
    """``tag`` is "close-" for the close pass, whose orders are apart from the morning's."""

    return f"overlay-{day.isoformat()}-{tag}{side}-{symbol}"


def _since_month_end(history: PriceHistory, price: float, day: date) -> float:
    """Growth to ``price`` from the last close before ``day``'s month."""

    return price / history.close[bisect_left(history.dates, day.replace(day=1)) - 1]


def _view(order: dict[str, Any]) -> dict[str, Any]:
    return {key: order[key] for key in ("side", "qty", "status")}


async def _todays_orders(broker: OverlayBroker, day: date, tag: str) -> dict[str, dict[str, Any]]:
    """The pass's order of the day in each fund that has one."""

    orders = {}
    for symbol in OVERLAY_FUNDS:
        for side in ("sell", "buy"):
            order = await broker.get_order_by_client_id(_client_order_id(day, side, symbol, tag))
            if order:
                orders[symbol] = order
                break
    return orders


async def _send(
    broker: OverlayBroker, day: date, symbol: str, side: str, quantity: str, tag: str
) -> dict[str, Any]:
    return await broker.submit_order(
        {
            "symbol": symbol,
            "qty": quantity,
            "side": side,
            "type": "market",
            "time_in_force": "day",
            "client_order_id": _client_order_id(day, side, symbol, tag),
        }
    )


async def trade_overlay(
    inputs: MarketInputs,
    broker: OverlayBroker | None,
    settings: Settings,
    *,
    stopped: bool,
    killed: bool = False,
    peak_equity: float | None = None,
    closing: bool = False,
) -> dict[str, Any]:
    """One pass. ``killed`` is a recorded trip; a new trip comes back as ``result["trip"]``.

    ``closing`` is the month-end close pass (module docstring); every other pass is a morning one.
    """

    # Imported here because month_end_shadow imports this module.
    from quant_research.services.month_end_shadow import BOND, decision_time, in_window, tilt

    now = utc_now().astimezone(NEW_YORK)
    today = now.date()
    signal_day = latest_completed_us_equity_session(now)
    if closing:
        if broker is None:
            return {"status": "no_account_keys"}
        if not is_us_equity_session(today) or not (in_window(today) or in_window(signal_day)):
            return {"status": "not_a_month_end_close"}
        if not timedelta() <= now - decision_time(today) < CLOSE_PASS:
            return {"status": "outside_the_closing_minutes"}
    # The session whose reading sets the exposure: today in its last minutes, or the last close.
    decided = today if closing else signal_day
    tilting = in_window(decided)
    start = signal_day - timedelta(days=320)
    history = (await inputs.bars([REGIME_BENCHMARK], start, signal_day)).get(REGIME_BENCHMARK)
    # A missing last session would decide on a stale close.
    if history is None or history.dates[-1] != signal_day:
        return {"status": "bars_unavailable"}
    # The plain reading needs SPY alone, so the bond fund's bars are asked for apart and no
    # fault in them can stop a morning pass; a close pass without them trades nothing.
    bond = None
    if tilting:
        try:
            bond = (await inputs.bars([BOND], start, signal_day)).get(BOND)
        except MarketDataValidationError:
            bond = None
    # The month-end close is looked up by position, so the two histories must be the same days.
    if bond is not None and bond.dates != history.dates:
        bond = None
    closes = list(history.close)
    stock_price, bond_price = closes[-1], bond.close[-1] if bond else None
    if closing and broker is not None:
        if tilting and bond is None:
            return {"status": "bars_unavailable"}
        stock_price = float(
            (
                await current_market_price(broker, REGIME_BENCHMARK, side="buy", settings=settings)
            ).price
        )
        closes.append(stock_price)
        if tilting:
            bond_price = float(
                (await current_market_price(broker, BOND, side="buy", settings=settings)).price
            )
    reading = overlay_reading(closes)
    if reading is None:
        return {"status": "bars_unavailable"}
    notch = 0
    if tilting and bond is not None and bond_price is not None:
        notch = tilt(
            _since_month_end(history, stock_price, decided),
            _since_month_end(bond, bond_price, decided),
        )
    tilted = {-1: OTHERWISE_TARGETS, 1: CALM_UPTREND_TARGETS}.get(notch, reading["targets"])
    if closing:
        reading["targets"] = tilted
    result = {
        "mode": "paper" if broker else "shadow",
        "signal_day": signal_day.isoformat(),
        **reading,
    }
    if tilting or closing:
        result["month_end_tilt"] = notch
    if broker is None:
        return result
    account = await broker.get_account()
    equity = float(account["equity"])
    peak = max(peak_equity or 0.0, equity)
    drawdown = 1 - equity / peak if peak > 0 else 0.0
    # Read before any return below, so a stopped, closed-day or after-cutoff pass still reports
    # what the account holds.
    held = {
        position["symbol"]: position
        for position in await broker.get_positions()
        if position["symbol"] in OVERLAY_FUNDS
    }
    result |= {
        "held": {symbol: position["qty"] for symbol, position in held.items()},
        # Reporting only: the console prices a fund's open P&L against the broker's average cost.
        "entry_prices": {
            symbol: position["avg_entry_price"]
            for symbol, position in held.items()
            if position.get("avg_entry_price")
        },
    }
    result |= {"drawdown": drawdown}
    # What a close pass sold the session before without buying: its buys missed their day. A
    # morning pass counts that cash as the overlay's and rebalances to the plain reading.
    carried = 0.0
    if not closing and tilting:
        left = (await _todays_orders(broker, signal_day, "close-")).values()
        sold, bought = (
            sum(
                float(order.get("filled_qty") or 0) * float(order.get("filled_avg_price") or 0)
                for order in left
                if order["side"] == side
            )
            for side in ("sell", "buy")
        )
        carried = 0.0 if bought else sold
    # A morning pass keeps a tilt the last close supports and never sets one.
    if not closing:
        kept = not carried and set(held) == set(tilted)
        if kept:
            result["targets"] = tilted
        elif tilting:
            result["month_end_tilt"] = 0
    if not killed and drawdown > settings.overlay_kill_max_drawdown:
        killed = True
        result |= {"trip": {"equity": equity, "peak_equity": peak, "drawdown": drawdown}}
    if killed:
        # Leverage off, market exposure kept: on the 2005-2015 mix histories a stop to cash
        # ended at a median +21% to +44% where it fired, a stop to SPY at +119% to +123%.
        result |= {"status": "killed", "targets": {REGIME_BENCHMARK: 1.0}}
    elif stopped:
        return result | {"status": "paper_stop"}
    # An order sent after the close would queue for the next open, where that day's run,
    # under a new order id, would send it again.
    if not is_us_equity_session(today) or (not closing and now.time() >= EXIT_CUTOFF):
        return result
    targets: dict[str, float] = result["targets"]
    tag = "close-" if closing else ""
    # One order in a fund a day and pass, so a later pass cannot trade a rebalance twice.
    orders = await _todays_orders(broker, today, tag)
    month_start = signal_day.month != today.month
    # Due when the funds held are not the funds wanted, on a month's first session, and while
    # the day's rebalance is under way (its sales can leave the right funds held, short of
    # their buys). Otherwise the weights drift.
    if not (month_start or set(held) != set(targets) or orders or carried):
        return result | {"orders": {}}
    sold, bought = (
        sum(
            float(order.get("filled_qty") or 0) * float(order.get("filled_avg_price") or 0)
            for order in orders.values()
            if order["side"] == side
        )
        for side in ("sell", "buy")
    )
    # A first buy, on each pass of its day: nothing sold, and no fund held but today's buys.
    first_buy = not sold and all(orders.get(symbol, {}).get("side") == "buy" for symbol in held)
    if month_start or first_buy:
        money = equity * OVERLAY_SHARE
    else:
        # Each half keeps what it earns: the overlay rebalances what its funds are worth, plus
        # what the day's sales brought in, less what the day's buys cost.
        # shortcut: only orders dated today count, so the cash of a sale whose buy missed the
        # day (every later pass failed, or a person's stop held back the stop's buy) stays
        # with drift until the next month's reset. The next day rebalances what the funds are
        # then worth if a wanted fund is missing, and sends nothing if all are held. Read
        # earlier days' orders if a buy ever misses its day.
        money = (
            sum(float(position["market_value"]) for position in held.values())
            + sold
            - bought
            + carried
        )
    # How far each fund without an order today is under its target; over it, below zero.
    # shortcut: whole shares leave up to a share of each fund in cash (SPY at about $717 is the
    # coarse one, up to about 5% of the overlay in 1x), and drift counts that cash as its own.
    # Send fractional orders if that ever matters.
    gaps = {
        symbol: targets.get(symbol, 0.0) * money
        - (float(held[symbol]["market_value"]) if symbol in held else 0.0)
        for symbol in OVERLAY_FUNDS
        if symbol not in orders
    }
    for symbol, gap in gaps.items():
        if gap >= 0 or symbol not in held:
            continue
        quantity = held[symbol]["qty"]
        if symbol in targets:
            # Under a human stop only the tripped stop's exits go out, not a reset's trim.
            shares = 0 if stopped else floor(-gap / float(held[symbol]["current_price"]))
            if shares < 1:
                continue
            quantity = str(shares)
        orders[symbol] = await _send(broker, today, symbol, "sell", quantity, tag)
    views = {symbol: _view(order) for symbol, order in orders.items()}
    # Only a tripped stop gets here under a human stop: its sales above are exits, its buy waits.
    if (
        stopped
        or now.time() < REGULAR_SESSION_OPEN_TIME
        or any(order["side"] == "sell" and order["status"] != "filled" for order in orders.values())
    ):
        return result | {"orders": views}
    # Never more than the account's cash. Drift's entries of the day go out from 10:45, after
    # these buys at 09:45, on the cash that is left.
    # shortcut: on a later pass a drift entry still unfilled is not counted, so its fill
    # would leave a small debit. Subtract open buy orders if that ever shows.
    cash = float(account["cash"])
    for symbol, gap in gaps.items():
        if gap <= 0:
            continue
        if symbol in held:
            price = float(held[symbol]["current_price"])
        else:
            quote = await current_market_price(broker, symbol, side="buy", settings=settings)
            price = float(quote.price)
        shares = floor(min(gap, cash) * (1 - CASH_BUFFER) / price)
        if shares < 1:
            continue
        views[symbol] = _view(await _send(broker, today, symbol, "buy", str(shares), tag))
        cash -= shares * price
    return result | {"orders": views}


def _peak_equity(session: Session, settings: Settings) -> float | None:
    """The mix account's highest recorded equity since its metrics start."""

    if settings.strategy_account_metrics_start is None:
        return None
    peak = session.scalar(
        select(func.max(AccountEquitySession.equity)).where(
            AccountEquitySession.account == "strategy",
            AccountEquitySession.session >= settings.strategy_account_metrics_start,
        )
    )
    return float(peak) if peak is not None else None


async def run_overlay(settings: Settings, *, closing: bool = False) -> dict[str, Any]:
    """One overlay pass against its account, or only its reading without the account's keys."""

    broker = (
        AlpacaPaperExecutionClient(
            settings.alpaca_overlay_api_key, settings.alpaca_overlay_api_secret
        )
        if settings.alpaca_overlay_api_key and settings.alpaca_overlay_api_secret
        else None
    )
    with tempfile.TemporaryDirectory(prefix="overlay-") as cache:
        inputs = DriftInputs(settings, Path(cache))
        try:
            with SessionLocal() as session:
                stopped = paper_stopped(session)
                killed = OVERLAY_PATH in tripped_paths(session)
                peak = _peak_equity(session, settings)
            result = await trade_overlay(
                inputs,
                broker,
                settings,
                stopped=stopped,
                killed=killed,
                peak_equity=peak,
                closing=closing,
            )
            if trip := result.get("trip"):
                with SessionLocal() as session:
                    session.add(
                        PaperPathKillEvent(
                            path=OVERLAY_PATH,
                            reason="drawdown_above_limit",
                            tripped_at=utc_now(),
                            evidence=trip | {"limit": settings.overlay_kill_max_drawdown},
                        )
                    )
                    session.commit()
            return result
        finally:
            await inputs.close()
            if broker is not None:
                await broker.close()
