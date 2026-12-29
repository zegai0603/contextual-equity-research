"""Rule-based strategy layers, each scored on its own.

The drift layer trades the post-earnings drift signal as plain longs, whether the S&P 500 closes
above or below its 200-session average; the regime is still recorded on each run. The layers
trade their own Alpaca Paper account, apart from the research pipeline's. Without that account's
keys the runner fills the same positions from daily bars and sends no orders.

A run before 09:25 New York records the previous session's signals and queues market entries
for the open; every run advances open positions. Positions take a resting stop after entry and
sell in the closing auction on their exit day. Entries are not opening-auction orders because
Alpaca Paper expired 16 of the first 17 unfilled (filling a sliver at most), which moved every
entry to the 09:45 retry, on average 0.8% above the open the replays buy at. An order that
still ends short gets one day-order retry for the rest at a later pass in the regular session.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from math import floor
from pathlib import Path
from statistics import fmean
from typing import Any, Literal, NamedTuple, Protocol

import httpx
import orjson
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.alpaca import AlpacaPaperExecutionClient
from quant_research.adapters.market_data_validation import MarketDataValidationError
from quant_research.backtesting.earnings_drift import (
    RANK_WINDOW,
    DriftInputs,
    DriftRules,
    DriftSecurity,
    EarningsRelease,
    PriceHistory,
    Trade,
    benchmark_return,
    build_reactions,
    eligible_drift_universe,
    first_exit,
    position_weight,
    summarize,
)
from quant_research.clock import aware_datetime, utc_now
from quant_research.config import Settings
from quant_research.db.models import (
    PaperExecutionControlEvent,
    PaperPathKillEvent,
    PriceBar,
    StrategyPosition,
    WorkflowRun,
)
from quant_research.db.session import SessionLocal
from quant_research.services.daily_bars import (
    available_price_bar_predicate,
    canonical_daily_bars,
)
from quant_research.services.earnings_calendar import (
    current_earnings_calendar,
    earnings_entry_blocker,
)
from quant_research.services.market_calendar import (
    NEW_YORK,
    REGULAR_SESSION_OPEN_TIME,
    is_us_equity_session,
    latest_completed_us_equity_session,
    nth_us_equity_session_after,
    previous_us_equity_session,
)
from quant_research.services.market_features import active_benchmarks_by_ticker
from quant_research.services.paper_execution import TERMINAL_STATUSES
from quant_research.services.paper_execution_ledger import PaperExecutionLedger
from quant_research.services.paper_market_price import StaleMarketPrice, current_market_price
from quant_research.services.paper_strategy import kill_rule, tripped_paths

logger = logging.getLogger(__name__)

Regime = Literal["risk_on", "risk_off"]
REGIME_BENCHMARK = "SPY"
REGIME_SESSIONS = 200
# The drift study's setting on 2018-2024 data (earnings-drift.v1), except the rank cutoff: ZK
# moved new signals from the top 30% to the top 25% on 2026-11-03 after a replay on 2018-2026
# signals (long-only, 15 slots: 2018-24 +129% vs +87%, 2024-26 +81% vs +62%, worst drop about the
# same). Positions already open keep their rules.
DRIFT_RULES = DriftRules(top_fraction=0.25, min_volume_z=3.0, hold_sessions=40, stop_atr=3.0)
# Open positions across the strategy account, each capped at 1/LAYER_SLOTS of equity. The study
# kept 10; ZK moved new entries to 15 on 2026-11-02 after a slot replay on 2018-2024 signals
# (+50% vs +43%, worst drop 31% vs 27%). Positions entered under 10 keep their size.
LAYER_SLOTS = 15
# New positions trade on the mix account, on the half the overlay (services/overlay_layer.py)
# leaves: the overlay holds a mix of these funds with its share of that account.
# shortcut: a position without this mark was opened on the old strategy account and is managed
# there; once the last of those closes (40 sessions at most), drop the mark and that broker.
MIX_ACCOUNT = "mix"
# 3x S&P 500: it carries the overlay's stock exposure in part of its money, which leaves a third
# for the bond and gold sleeve.
LEVERED = "UPRO"
# The funds the overlay buys, in the order it buys them: the stock funds, then 7-10 year
# Treasuries, then gold. GLDM is the tested GLD's metal at 0.10% a year against 0.40% and about
# $71 a share against $327, so whole shares fit a sixth of a $14,000 half.
OVERLAY_BUYS = (REGIME_BENCHMARK, LEVERED, "IEF", "GLDM")
# shortcut: SSO, the 2x fund the overlay held before the sleeve (2026-11-27), is never bought
# again but the account may still hold it, so it stays an overlay fund: sold by the overlay
# and not sized on by drift. Drop it once the account holds none.
OVERLAY_FUNDS = (*OVERLAY_BUYS, "SSO")
OVERLAY_SHARE = 0.5
ACTIVE = ("pending", "open", "closing")
# A position in error still holds its shares: it takes a slot and is reconciled, not traded.
HOLDING = (*ACTIVE, "error")
# Signals are recorded before the open; Alpaca takes closing-auction orders until 15:50.
ENTRY_CUTOFF = time(9, 25)
EXIT_CUTOFF = time(15, 45)
# Entries go out at the market from the 10:45 pass, not queued for the open: mean fill cost
# 0.06% against 0.45%, +0.46% net per pick (artifacts/alpha-2026-11-14/execution). An entry,
# and its one market retry if it ended short, is sent only before ENTRY_RETRY_CUTOFF; the 11:15
# pass retries what the 10:45 one could not settle.
ENTRY_TIME = time(10, 45)
ENTRY_RETRY_CUTOFF = time(12, 0)
_CANCEL_POLLS = 10
# A market retry in session fills in seconds; waiting briefly keeps the position from going
# an hour without its stop.
# 30, not 5: on 2026-11-19 a thin stock took 6 s to fill and waited 30 minutes for its stop.
_RETRY_POLLS = 30


@dataclass(frozen=True)
class Layer:
    name: str
    # The regimes in which the layer takes new signals.
    trades_in: tuple[Regime, ...]


LAYERS: tuple[Layer, ...] = (Layer("drift_long", trades_in=("risk_on", "risk_off")),)


def layer_for(regime: Regime) -> Layer:
    return next(layer for layer in LAYERS if regime in layer.trades_in)


class MarketInputs(Protocol):
    async def releases(
        self, universe: Sequence[DriftSecurity], start: date
    ) -> list[EarningsRelease]: ...

    async def bars(
        self, symbols: Iterable[str], start: date, end: date
    ) -> dict[str, PriceHistory]: ...


class Broker(Protocol):
    async def get_account(self) -> dict[str, Any]: ...

    async def get_positions(self) -> list[dict[str, Any]]: ...

    async def get_latest_trade(self, symbol: str) -> dict[str, Any]: ...

    async def get_latest_quote(self, symbol: str) -> dict[str, Any]: ...

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None: ...

    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    async def cancel_order(self, broker_order_id: str) -> bool: ...


def market_regime(history: PriceHistory | None, day: date) -> Regime | None:
    """Risk-on while the benchmark closes above its 200-session average."""

    if history is None:
        return None
    index = history.index(day)
    if index is None:
        return None
    reading = regime_at(history.close, index)
    return reading[0] if reading else None


def regime_at(closes: Sequence[float], index: int) -> tuple[Regime, float] | None:
    """The regime on one session of a run of consecutive closes, and the average it compared."""

    if index + 1 < REGIME_SESSIONS:
        return None
    average = fmean(closes[index + 1 - REGIME_SESSIONS : index + 1])
    return ("risk_on" if closes[index] > average else "risk_off"), average


def layer_kill_settings(settings: Settings) -> Settings:
    """The layers' kill rule: realized drawdown alone, at a wider limit than a research path's.

    Replayed on 2018-2026 signals over 120 histories, the research paths' rule stopped the drift
    layer for good in 117 (114 on the net-excess floor, most within a year) while the layer
    went on to profit; its worst realized drawdown was 38% of capital.
    """

    return settings.model_copy(
        update={
            "paper_path_kill_excess_floor": None,
            "paper_path_kill_max_drawdown": settings.strategy_layer_kill_max_drawdown,
        }
    )


def layer_scorecards(session: Session, settings: Settings) -> dict[str, dict[str, Any]]:
    """Each layer's closed mix-account positions scored with the paper gate and the kill rule.

    A weight is a share of the mix account's drift half, so the old account's lots, shares of
    another account, are left out. Positions still held count toward the peak invested capital
    the drawdown is measured against, as in the replays, which score a finished run's whole
    trade list.
    """

    settings = layer_kill_settings(settings)
    trades: dict[str, list[Trade]] = defaultdict(list)
    held: dict[str, list[tuple[date, float]]] = defaultdict(list)
    for position in session.scalars(
        select(StrategyPosition)
        # A position in error still holds the shares its exit failed to sell.
        .where(StrategyPosition.status.in_(("open", "closing", "error", "closed")))
        .order_by(StrategyPosition.exit_date)
    ):
        if position.details.get("account") != MIX_ACCOUNT:
            continue
        if position.status != "closed":
            # A stop that has filled is sold, though it books later.
            if not (position.status == "closing" and position.exit_reason == "stop"):
                held[position.layer].append((position.entry_date, position.weight))
            continue
        assert position.exit_date is not None and position.net_return is not None
        trades[position.layer].append(
            Trade(
                ticker=position.ticker,
                accession=position.accession,
                rank=float(position.details.get("rank") or 0.0),
                entry_date=position.entry_date,
                exit_date=position.exit_date,
                exit_reason=position.exit_reason or "",
                net_return=position.net_return,
                net_excess=position.net_return - (position.benchmark_return or 0.0),
                weight=position.weight,
            )
        )
    return {
        layer: summarize(trades[layer], settings, path=layer, held=held[layer])
        for layer in trades.keys() | held.keys()
    }


def record_layer_kill_trips(session: Session, settings: Settings) -> set[str]:
    """Record each layer whose kill rule trips; like a research path, it stays killed."""

    killed = tripped_paths(session)
    for layer, scorecard in layer_scorecards(session, settings).items():
        rule = scorecard["kill_rule"]
        if layer not in killed and rule["status"] == "tripped":
            session.add(
                PaperPathKillEvent(
                    path=layer,
                    reason=rule["reason"],
                    tripped_at=rule["tripped_at"],
                    evidence={key: value for key, value in scorecard.items() if key != "kill_rule"},
                )
            )
            killed.add(layer)
    return killed


def paper_stopped(session: Session) -> bool:
    """A person's stop on this host (console Stop, ``make server-stop``) halts new entries.

    Exits keep running.
    """

    # Automatic locks protect the research account's reconciliation, not these accounts.
    latest = session.scalar(
        select(PaperExecutionControlEvent.action)
        .where(PaperExecutionControlEvent.reviewer != "system")
        .order_by(PaperExecutionControlEvent.created_at.desc())
        .limit(1)
    )
    return latest == "disable"


def drift_universe(session: Session, settings: Settings, now: datetime) -> list[DriftSecurity]:
    """Today's eligible list, or on the strategy server the last one the Mac pushed."""

    if settings.strategy_universe_path is None:
        return eligible_drift_universe(session, now)
    # A missing or malformed file fails the run, so the server alerts rather than trading blind.
    payload = orjson.loads(settings.strategy_universe_path.read_bytes())
    return [
        DriftSecurity(str(ticker), str(cik), str(benchmark))
        for ticker, cik, benchmark in payload["securities"]
    ]


class StrategyLayerRunner:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        inputs: MarketInputs,
        broker: Broker | None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.inputs = inputs
        self.broker = broker
        self.today = self._now().date()
        self.cost = settings.backtest_round_trip_cost_bps / 10_000
        self._equity: float | None = None
        self._cash = 0.0
        self._replaced_stops: list[str] = []

    @staticmethod
    def _now() -> datetime:
        """Read afresh at each cutoff, so a long data fetch cannot slip an order past one."""

        return utc_now().astimezone(NEW_YORK)

    async def run(self) -> dict[str, Any]:
        """Settle exits first so they free their slots, then record and enter new signals."""

        result: dict[str, Any] = {"mode": "paper" if self.broker else "shadow"}
        result |= await self.manage()
        if is_us_equity_session(self.today) and self._now().time() < ENTRY_CUTOFF:
            result |= await self.record_signals()
            self.session.commit()
            result |= await self.manage()
        return result

    def _positions(self, statuses: tuple[str, ...] = ACTIVE) -> list[StrategyPosition]:
        return list(
            self.session.scalars(
                select(StrategyPosition)
                .where(StrategyPosition.status.in_(statuses))
                .order_by(StrategyPosition.created_at)
            )
        )

    async def record_signals(self) -> dict[str, Any]:
        """Record the previous session's drift signals, entering today at 10:45."""

        signal_day = latest_completed_us_equity_session(self._now())
        universe = drift_universe(self.session, self.settings, self._now())
        benchmark_of = {security.ticker: security.benchmark for security in universe}
        releases, histories = await asyncio.gather(
            self.inputs.releases(universe, signal_day - RANK_WINDOW - timedelta(days=14)),
            # The regime needs 200 sessions; volume and ATR need 20 before the oldest reaction.
            self.inputs.bars(
                {*benchmark_of, *benchmark_of.values(), REGIME_BENCHMARK},
                signal_day - timedelta(days=320),
                signal_day,
            ),
        )
        regime = market_regime(histories.get(REGIME_BENCHMARK), signal_day)
        if regime is None:
            return {"signals": "regime_unavailable"}
        layer = layer_for(regime)
        reactions = sorted(
            (
                reaction
                for reaction in build_reactions(releases, histories, benchmark_of)
                if reaction.day == signal_day
                and reaction.tradable
                and reaction.signals(DRIFT_RULES)
            ),
            key=lambda reaction: (-(reaction.rank or 0.0), reaction.ticker),
        )
        recorded = set(
            self.session.scalars(
                select(StrategyPosition.accession).where(
                    StrategyPosition.accession.in_([reaction.accession for reaction in reactions])
                )
            )
        )
        # A position whose stop has filled is sold and frees its slot, though it books later.
        held = {
            position.ticker
            for position in self._positions(HOLDING)
            if not (position.status == "closing" and position.exit_reason == "stop")
        }
        calendar = current_earnings_calendar(self.session, self._now())
        killed = layer.name in record_layer_kill_trips(self.session, self.settings)
        outcomes: Counter[str] = Counter()
        for reaction in reactions:
            if reaction.accession in recorded:
                continue
            if killed:
                reason: str | None = "layer_killed"
            else:
                reason = earnings_entry_blocker(
                    calendar,
                    reaction.ticker,
                    now=self._now(),
                    sessions=self.settings.paper_entry_earnings_block_sessions,
                )
            if reason is None and reaction.ticker in held:
                reason = "position_held"
            elif reason is None and len(held) >= LAYER_SLOTS:
                reason = "no_free_slot"
            history = histories[reaction.ticker]
            details: dict[str, Any] = {
                "account": MIX_ACCOUNT,
                "regime": regime,
                "rank": reaction.rank,
                "volume_z": reaction.volume_z,
                "day_one_excess": reaction.day_one_excess,
                "atr": reaction.atr,
            }
            self.session.add(
                StrategyPosition(
                    layer=layer.name,
                    ticker=reaction.ticker,
                    sector_ticker=benchmark_of[reaction.ticker],
                    accession=reaction.accession,
                    status="skipped" if reason else "pending",
                    signal_date=signal_day,
                    entry_date=self.today,
                    weight=position_weight(
                        history.close[reaction.index],
                        reaction.atr,
                        DRIFT_RULES.stop_atr,
                        max_positions=LAYER_SLOTS,
                    ),
                    details=details | ({"skip_reason": reason} if reason else {}),
                )
            )
            if reason is None:
                held.add(reaction.ticker)
            outcomes[reason or "pending"] += 1
        self.session.flush()
        return {
            "regime": regime,
            "signal_day": signal_day.isoformat(),
            "layer": layer.name,
            "signals": dict(outcomes),
        }

    async def manage(self) -> dict[str, Any]:
        """Advance every pending, open and closing position by one step."""

        holding = self._positions(HOLDING)
        active = [position for position in holding if position.status in ACTIVE]
        if not active:
            return {"active": 0}
        latest = latest_completed_us_equity_session(self._now())
        histories = await self.inputs.bars(
            {position.ticker for position in active}
            | {position.sector_ticker for position in active},
            min(position.entry_date for position in active) - timedelta(days=10),
            latest,
        )
        errors: dict[str, str] = {}
        # Each account's shares by ticker, read once a pass by the first position to need them.
        shares: dict[int, dict[str, float]] = {}
        for position in active:
            history = histories.get(position.ticker)
            sector = histories.get(position.sector_ticker)
            # Each step commits with the orders it sent, so a later failure cannot orphan them.
            broker = self.broker
            try:
                if broker is None and "quantity" in position.details:
                    # Its shares and stop are real: booking it from bars would orphan them.
                    raise RuntimeError("no broker keys for a position with real shares")
                # One filled from bars while the keys were missing has no shares to trade.
                if broker is None or (
                    "quantity" not in position.details and position.status != "pending"
                ):
                    self._fill_from_bars(position, history, sector)
                else:
                    await self._reconcile(broker, position, holding, shares)
                    await self._trade(broker, position, history, sector)
                _mark(position, history)
                self.session.commit()
            except Exception as error:  # One position's failure must not stall the others.
                self.session.rollback()
                errors[position.ticker] = f"{type(error).__name__}: {error}"[:300]
        result: dict[str, Any] = {"active": dict(Counter(position.status for position in active))}
        if errors:
            result |= {"status": "blocked_position_errors", "position_errors": errors}
        if self._replaced_stops:
            result |= {"stops_replaced": sorted(set(self._replaced_stops))}
        return result

    async def _reconcile(
        self,
        broker: Broker,
        position: StrategyPosition,
        holding: Sequence[StrategyPosition],
        shares: dict[int, dict[str, float]],
    ) -> None:
        """Refuse to trade a held position whose shares at the broker are not the stored ones.

        After a split or a manual change at the broker the stored quantity and entry price are
        wrong: an exit on them would leave shares with no stop and book a false return. Nothing
        is corrected here. The position is left as it is, and every run reports it, until a
        person has put the row or the account right.
        """

        if position.status == "pending" or "quantity" not in position.details:
            return
        if id(broker) not in shares:
            shares[id(broker)] = {
                str(held["symbol"]): float(held["qty"]) for held in await broker.get_positions()
            }
        held = shares[id(broker)].get(position.ticker, 0.0)
        # A stopped-out position can still be waiting to book beside the ticker's next entry.
        same = [other for other in holding if other.ticker == position.ticker]
        if held == sum(
            other.details.get("quantity", 0.0) for other in same if other.status != "pending"
        ):
            return
        # Only a difference costs the order lookups: shares the positions' own orders have sold
        # (a filled stop, a part-filled exit) or bought (an entry not yet opened) are expected.
        # shortcut: an order filling between the two reads shows as a mismatch for that one
        # pass; read the orders first if that alert ever fires falsely.
        expected = 0.0
        roles: tuple[str, ...]
        for other in same:
            orders = _PositionOrders(broker, other)
            if other.status == "pending":
                roles, sign = ("entry", "entry_retry"), 1
            else:
                roles, sign = ("stop", "stop_retry", "exit", "exit_retry"), -1
                expected += other.details.get("quantity", 0.0)
            for role in roles:
                order = await orders.get(role)
                if order is not None:
                    expected += sign * _fill(order)[0]
        if abs(held - expected) > 1e-6:
            raise RuntimeError(
                f"broker holds {held:g} shares, stored positions expect {expected:g}"
            )

    def _close(
        self,
        position: StrategyPosition,
        day: date,
        stock_return: float,
        sector_return: float,
        details: Mapping[str, Any],
    ) -> None:
        """Book the exit beside the sector's return over the same span."""

        position.status, position.exit_date = "closed", day
        position.net_return = stock_return - self.cost
        position.benchmark_return = sector_return
        position.details = position.details | dict(details)

    def _cancel(self, position: StrategyPosition, reason: str) -> None:
        position.status = "cancelled"
        position.details = position.details | {"cancel_reason": reason}

    def _fill_from_bars(
        self,
        position: StrategyPosition,
        history: PriceHistory | None,
        sector: PriceHistory | None,
    ) -> None:
        """Shadow fills: the open on entry day, then the stop and the clock on daily bars."""

        if history is None or sector is None:
            return  # Waits out a gap in the bars.
        entry = history.index(position.entry_date)
        if entry is None:
            if position.status == "pending" and history.dates[-1] >= position.entry_date:
                self._cancel(position, "no_entry_bar")
            return
        price = history.open[entry]
        position.status = "open"
        position.details = position.details | {"entry_price": price}
        exit_ = first_exit(
            history,
            entry,
            price - DRIFT_RULES.stop_atr * position.details["atr"],
            entry + DRIFT_RULES.hold_sessions,
        )
        if exit_ is None:
            return
        index, exit_price, at_open, reason = exit_
        sector_return = benchmark_return(history, sector, entry, index, at_open)
        if sector_return is None:
            return
        position.exit_reason = reason
        self._close(
            position,
            history.dates[index],
            exit_price / price - 1,
            sector_return,
            {"exit_price": exit_price},
        )

    async def _trade(
        self,
        broker: Broker,
        position: StrategyPosition,
        history: PriceHistory | None,
        sector: PriceHistory | None,
    ) -> None:
        orders = _PositionOrders(broker, position)
        if position.status == "pending":
            await self._enter(orders, position, history, sector)
        elif position.status == "open":
            await self._hold(orders, position)
        else:
            await self._settle(orders, position, sector)

    async def _enter(
        self,
        orders: _PositionOrders,
        position: StrategyPosition,
        history: PriceHistory | None,
        sector: PriceHistory | None,
    ) -> None:
        """Buy at the market from the 10:45 pass, then rest a stop.

        An entry left short is retried once at the market on the entry day, and the position
        opens on what both orders filled.
        """

        entry = await orders.get("entry")
        if entry is None:
            if self.today != position.entry_date or self._now().time() >= ENTRY_RETRY_CUTOFF:
                self._cancel(position, "entry_window_missed")
                return
            if self._now().time() < ENTRY_TIME:
                return  # The 08:45 and 09:45 passes leave it for the 10:45 one.
            if paper_stopped(self.session):
                self._cancel(position, "paper_stop")
                return
            try:
                market = await current_market_price(
                    orders.broker, position.ticker, side="buy", settings=self.settings
                )
            except StaleMarketPrice:
                market = None
            price = float(market.price) if market else None
            if history is None or sector is None or not price:
                self._cancel(position, "no_price")
                return
            if self._equity is None:
                account = await orders.broker.get_account()
                equity = float(account["equity"])
                overlay = sum(
                    float(held["market_value"])
                    for held in await orders.broker.get_positions()
                    if held["symbol"] in OVERLAY_FUNDS
                )
                # The overlay's half is not drift's to size on or spend. Until the overlay has
                # bought, its share of the account waits for it in cash.
                # shortcut: once it holds any fund, cash from an overlay sale whose buys have
                # not gone out (a failed 09:45 pass on a rebalance day) counts as drift's here.
                # Read the day's overlay orders if an entry is ever sized on it.
                waiting = 0.0 if overlay else equity * OVERLAY_SHARE
                self._equity = equity - overlay - waiting
                self._cash = float(account["cash"]) - waiting
            notional = self._equity * position.weight
            # The replays never borrow: an entry that does not fit in cash is skipped, not
            # shrunk. Entries go out best rank first, and each spends cash before the next.
            if notional > self._cash:
                self._cancel(position, "no_capital")
                return
            quantity = floor(notional / price)
            if quantity < 1:
                self._cancel(position, "below_one_share")
                return
            # What sized the entry, kept so it can be proved afterwards.
            position.details = position.details | {
                "sizing_equity": self._equity,
                "sizing_cash": self._cash,
                "sizing_price": price,
                "ordered_quantity": quantity,
            }
            # Spent before sending: a send that times out after Alpaca took it still bought.
            self._cash -= notional
            await orders.submit("entry", "buy", quantity)
            # In session it fills in seconds, so the stop rests in the same pass.
            entry = await orders.settled("entry", _RETRY_POLLS)
            if entry is None or entry["status"] not in TERMINAL_STATUSES:
                return
        elif entry["status"] not in TERMINAL_STATUSES:
            if self.today != position.entry_date or not self._in_session_before(ENTRY_RETRY_CUTOFF):
                return
            # Still working a pass later: cancel it so the rest goes to the market retry and
            # the position gets its stop today, not at the next morning's pass.
            entry = await orders.cancel("entry")
        # An entry that ended unfilled or short: a pass before the retry cutoff buys the rest at
        # the market, unless new entries are stopped.
        retry_today = (
            self.today == position.entry_date
            and self._now().time() < ENTRY_RETRY_CUTOFF
            and bool(_remainder(entry))
            and is_us_equity_session(self.today)
            and not paper_stopped(self.session)
        )
        fill = await self._leg_fill(
            orders,
            "entry",
            "buy",
            entry,
            retry_now=retry_today and self._in_session_before(ENTRY_RETRY_CUTOFF),
            retry_later=retry_today,
        )
        if fill is None:
            return
        if not fill.quantity:
            self._cancel(position, "entry_unfilled")
            return
        position.status = "open"
        stop = f"{max(fill.price - DRIFT_RULES.stop_atr * position.details['atr'], 0.01):.2f}"
        position.details = position.details | {
            "entry_price": fill.price,
            "quantity": fill.quantity,
            "stop_price": float(stop),
        }
        # Opened before the stop goes out, so a refused stop leaves the shares held, not pending.
        self.session.commit()
        await self._hold(orders, position)

    def _in_session_before(self, cutoff: time) -> bool:
        return (
            is_us_equity_session(self.today)
            and REGULAR_SESSION_OPEN_TIME <= self._now().time() < cutoff
        )

    async def _leg_fill(
        self,
        orders: _PositionOrders,
        role: str,
        side: str,
        order: dict[str, Any],
        *,
        retry_now: bool,
        retry_later: bool,
    ) -> _LegFill | None:
        """A terminal order's fill with its one market retry for any rest, or None while waiting.

        Without a retry yet, ``retry_now`` sends one and ``retry_later`` waits for a pass that
        can; with neither, the order stands as it filled.
        """

        filled = [order]
        remainder = _remainder(order)
        if remainder:
            retry_role = f"{role}_retry"
            retry = await orders.get(retry_role)
            if retry is None and not retry_now:
                return None if retry_later else _leg(filled)
            # Noted on every pass that sees the retry, so a rolled-back step cannot lose it.
            used = orders.position.details.get("fallback_orders", [])
            if retry_role not in used:
                orders.position.details = orders.position.details | {
                    "fallback_orders": [*used, retry_role]
                }
            if retry is None:
                await orders.submit(retry_role, side, remainder)
                retry = await orders.settled(retry_role, _RETRY_POLLS)
            if retry is None or retry["status"] not in TERMINAL_STATUSES:
                return None
            filled.append(retry)
        return _leg(filled)

    async def _hold(self, orders: _PositionOrders, position: StrategyPosition) -> None:
        """Hand a filled stop to settlement, or swap the stop for a closing-auction exit.

        A stop that ended cancelled, expired or rejected before exit day is replaced once, at
        its own price, for the shares it left; a replacement that ends the same way is an error.
        A replacement Alpaca refuses outright (as during a CUSIP change, which cancels the stop),
        or a first stop refused after the entry filled, is sent again on every later pass,
        flagged `stop_refused` until one is accepted.
        """

        stop = await orders.get("stop")
        exit_day = nth_us_equity_session_after(position.entry_date, DRIFT_RULES.hold_sessions)
        if stop is None:
            # Positions opened before the stop price was stored are left as they were.
            if "stop_price" not in position.details:
                return
            # The entry filled but its stop was refused: sent again like a lost one.
            quantity = position.details["quantity"]
            if self.today >= exit_day:
                if self._in_session_before(EXIT_CUTOFF):
                    position.status, position.exit_reason = "closing", "time"
                    await orders.submit("exit", "sell", quantity, time_in_force="cls")
                return
            price = f"{position.details['stop_price']:.2f}"
            if not await self._send_stop(orders, "stop", quantity, price):
                return
            stop = await orders.get("stop")
            if stop is None:
                return
        stops, role = [stop], "stop"
        if _lost(stop):
            retry = await orders.get("stop_retry")
            if retry is None and self.today < exit_day:
                if not await self._send_stop(
                    orders, "stop_retry", _remainder(stop), str(stop["stop_price"])
                ):
                    return
                self._replaced_stops.append(position.ticker)
                retry = await orders.get("stop_retry")
            if retry is not None:
                stops, role = [stop, retry], "stop_retry"
                # Noted on every pass that sees it, as _leg_fill notes the market retries.
                used = position.details.get("fallback_orders", [])
                if role not in used:
                    position.details = position.details | {"fallback_orders": [*used, role]}
            if self.today < exit_day and retry is not None and _lost(retry):
                # The shares have no stop and nothing here will give them one.
                position.status = "error"
                position.details = position.details | {"error": "stop_order_lost"}
                return
        stopped = _leg(stops)
        if not stopped.complete:
            if self.today < exit_day or not self._in_session_before(EXIT_CUTOFF):
                return
            # The stop must be gone before the exit goes out, or both could sell the shares.
            stops[-1] = await orders.cancel(role)
            stopped = _leg(stops)
        details = position.details
        position.status = "closing"
        if stopped.complete:
            position.exit_reason = "stop"
            return
        position.exit_reason = "time"
        # A stop that partly filled before its cancel leaves only the rest to sell.
        if stopped.quantity:
            position.details = details | {"stop_partial_fill": [stopped.quantity, stopped.price]}
        await orders.submit(
            "exit", "sell", details["quantity"] - stopped.quantity, time_in_force="cls"
        )

    async def _send_stop(
        self, orders: _PositionOrders, role: str, quantity: float, stop_price: str
    ) -> bool:
        """Rest a stop; one Alpaca refuses is flagged `stop_refused` and sent again next pass."""

        position = orders.position
        try:
            await orders.submit(
                role, "sell", quantity, type="stop", stop_price=stop_price, time_in_force="gtc"
            )
        except httpx.HTTPStatusError as error:
            # Alpaca refuses an order outright with 403 or 422; anything else may pass.
            if error.response.status_code not in (403, 422):
                raise
            if "stop_refused" not in position.details:
                position.details = position.details | {"stop_refused": self._now().isoformat()}
            return False
        position.details = {k: v for k, v in position.details.items() if k != "stop_refused"}
        return True

    async def _settle(
        self,
        orders: _PositionOrders,
        position: StrategyPosition,
        sector: PriceHistory | None,
    ) -> None:
        """Book the result once the exit has filled.

        An exit that ended short stays closing until the next pass in the regular session
        retries the rest at the market, rather than being given up; a short retry is an error.
        """

        # A stop only reaches settlement filled; a closing-auction exit waits for its retry.
        role = "stop" if position.exit_reason == "stop" else "exit"
        order = await orders.get(role)
        if order is None or order["status"] not in TERMINAL_STATUSES:
            return
        fill = await self._leg_fill(
            orders,
            role,
            "sell",
            order,
            retry_now=role == "exit" and self._in_session_before(EXIT_CUTOFF),
            retry_later=role == "exit",
        )
        if fill is None:
            return
        if not fill.complete:
            position.status = "error"
            position.details = position.details | {"error": "exit_order_unfilled"}
            return
        sold, exit_price = fill.quantity, fill.price
        if "stop_partial_fill" in position.details:
            stopped, stop_price = position.details["stop_partial_fill"]
            exit_price = (sold * exit_price + stopped * stop_price) / (sold + stopped)
        filled_at = PaperExecutionLedger.first_fill_time(dict(fill.last))
        assert filled_at is not None
        exit_day = filled_at.astimezone(NEW_YORK).date()
        start = sector.index(position.entry_date) if sector else None
        end = sector.index(exit_day) if sector else None
        if sector is None or start is None or end is None:
            return  # Waits for the exit session's sector bar.
        self._close(
            position,
            exit_day,
            exit_price / position.details["entry_price"] - 1,
            sector.close[end] / sector.open[start] - 1,
            {"exit_price": exit_price},
        )


def _mark(position: StrategyPosition, history: PriceHistory | None) -> None:
    """Store the last close of a held position, so reads can value it without the broker."""

    if position.status not in ("open", "closing") or history is None or not history.dates:
        return
    entry = history.index(position.entry_date)
    # Kept from the first run that has the entry session's bar: the fill is judged against
    # this open, and a later dividend would shift the adjusted price.
    if entry is not None and "entry_open" not in position.details:
        position.details = position.details | {"entry_open": history.open[entry]}
    position.details = position.details | {
        "mark_close": history.close[-1],
        "mark_date": history.dates[-1].isoformat(),
        # Each close since entry, so the console can chart the holding day by day without bars.
        "closes": [
            [day.isoformat(), close]
            for day, close in zip(history.dates, history.close, strict=True)
            if day >= position.entry_date
        ],
    }


def _fill(order: Mapping[str, Any]) -> tuple[float, float]:
    return float(order.get("filled_qty") or 0), float(order.get("filled_avg_price") or 0)


def _lost(order: Mapping[str, Any]) -> bool:
    """A resting order that ended (cancelled, expired or rejected) with shares still unsold."""

    return order["status"] in TERMINAL_STATUSES and bool(_remainder(order))


def _remainder(order: Mapping[str, Any]) -> int:
    """Whole shares a terminal order left unfilled; none once it filled."""

    if order["status"] == "filled":
        return 0
    return max(int(float(order.get("qty") or 0) - _fill(order)[0]), 0)


class _LegFill(NamedTuple):
    """An entry's or exit's shares and average price across its order and any retry."""

    quantity: float
    price: float
    # Every share asked for filled, in the order or the retry.
    complete: bool
    # The latest order with a fill, which dates the exit.
    last: Mapping[str, Any]


def _leg(orders: Sequence[Mapping[str, Any]]) -> _LegFill:
    """Combine an order with its retry, the last of which is the final word."""

    fills = [_fill(order) for order in orders]
    quantity = sum(shares for shares, _ in fills)
    price = sum(shares * price for shares, price in fills) / quantity if quantity else 0.0
    last = next((order for order in reversed(orders) if _fill(order)[0]), orders[-1])
    return _LegFill(quantity, price, bool(quantity) and not _remainder(orders[-1]), last)


class _PositionOrders:
    """One position's broker orders, keyed by role so every submission is idempotent."""

    def __init__(self, broker: Broker, position: StrategyPosition) -> None:
        self.broker = broker
        self.position = position

    def _client_order_id(self, role: str) -> str:
        return f"layer-{self.position.id}-{role}"

    async def get(self, role: str) -> dict[str, Any] | None:
        return await self.broker.get_order_by_client_id(self._client_order_id(role))

    async def submit(self, role: str, side: str, quantity: float, **terms: str) -> None:
        if await self.get(role) is not None:
            return
        await self.broker.submit_order(
            {
                "symbol": self.position.ticker,
                "qty": str(int(quantity)),
                "side": side,
                "type": "market",
                "time_in_force": "day",
                "client_order_id": self._client_order_id(role),
            }
            | terms
        )

    async def cancel(self, role: str) -> dict[str, Any]:
        """Cancel and wait until the order is final; it may have filled meanwhile."""

        order = await self.get(role)
        assert order is not None
        if order["status"] in TERMINAL_STATUSES:
            return order
        try:
            await self.broker.cancel_order(str(order["id"]))
        except httpx.HTTPStatusError as error:
            # Alpaca answers 422 for an order that is already filling.
            if error.response.status_code != 422:
                raise
        order = await self.settled(role, _CANCEL_POLLS)
        if order is None or order["status"] not in TERMINAL_STATUSES:
            raise RuntimeError(f"{self._client_order_id(role)} did not settle after its cancel")
        return order

    async def settled(self, role: str, polls: int) -> dict[str, Any] | None:
        """The order once it is final, or as last seen after ``polls`` one-second waits."""

        order = await self.get(role)
        for _ in range(polls):
            if order is None or order["status"] in TERMINAL_STATUSES:
                return order
            await asyncio.sleep(1)
            order = await self.get(role)
        return order


def layer_broker(settings: Settings) -> AlpacaPaperExecutionClient | None:
    """The mix account's client; None without its keys."""

    key, secret = settings.alpaca_overlay_api_key, settings.alpaca_overlay_api_secret
    return AlpacaPaperExecutionClient(key, secret) if key and secret else None


async def run_strategy_layers(settings: Settings) -> dict[str, Any]:
    """One runner pass: new positions on the mix account, or in shadow without its keys."""

    broker = layer_broker(settings)
    with tempfile.TemporaryDirectory(prefix="strategy-layers-") as cache:
        inputs = DriftInputs(settings, Path(cache))
        try:
            with SessionLocal() as session:
                return await StrategyLayerRunner(session, settings, inputs, broker).run()
        finally:
            await inputs.close()
            if broker is not None:
                await broker.close()


def entry_fills(session: Session) -> dict[str, Any]:
    """How far above the open the mix account's entries filled, the replays' main assumption."""

    fills = [
        (
            details["entry_price"] / details["entry_open"] - 1,
            details["quantity"] * (details["entry_price"] - details["entry_open"]),
        )
        for details in session.scalars(select(StrategyPosition.details))
        # A share count marks a broker fill; a shadow fill is the open itself.
        if details.get("account") == MIX_ACCOUNT
        and details.get("quantity")
        and details.get("entry_open")
    ]
    return {
        "count": len(fills),
        # The replays assumed entries fill 0.3% to 0.7% above the open.
        "mean_above_open": fmean(gap for gap, _ in fills) if fills else None,
        # Dollars paid over the open: what the account would hold more of, filled there.
        "cost_above_open": sum(cost for _, cost in fills),
    }


def strategy_layer_report(session: Session, settings: Settings) -> dict[str, Any]:
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for layer, status in session.execute(select(StrategyPosition.layer, StrategyPosition.status)):
        counts[layer][status] += 1
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "positions": {layer: dict(statuses) for layer, statuses in counts.items()},
        "scorecards": layer_scorecards(session, settings),
        "entry_fills": entry_fills(session),
        # What the overlay held or traded at the latest run that reached it.
        "overlay": next(
            (
                metrics["overlay"]
                for metrics in session.scalars(
                    select(WorkflowRun.metrics)
                    .where(WorkflowRun.workflow_name == "strategy_layers")
                    .order_by(WorkflowRun.started_at.desc())
                    .limit(_REGIME_RUNS)
                )
                if metrics.get("overlay")
            ),
            None,
        ),
    }


# Closed positions shown per layer.
RECENT_CLOSED = 20
# Sessions on the regime ribbon, about a year.
RIBBON_SESSIONS = 252
# Runs scanned for the latest recorded regime; the 08:45 run records it on each session.
_REGIME_RUNS = 50


def _position_view(position: StrategyPosition) -> dict[str, Any]:
    details = position.details
    entry_price, mark = details.get("entry_price"), details.get("mark_close")
    mark_date = details.get("mark_date")
    # A close from before the entry session (an entry filled after the last stored close) is
    # not a mark of the holding; comparing the fill with it shows a gain or loss never made.
    if mark_date is not None and mark_date < position.entry_date.isoformat():
        mark = mark_date = None
    open_return = None
    if position.status in ("open", "closing") and entry_price and mark is not None:
        open_return = mark / entry_price - 1
    atr = details.get("atr")
    return {
        "id": position.id,
        "layer": position.layer,
        "ticker": position.ticker,
        "sector_ticker": position.sector_ticker,
        "accession": position.accession,
        "status": position.status,
        "signal_date": position.signal_date,
        "entry_date": position.entry_date,
        "scheduled_exit_date": nth_us_equity_session_after(
            position.entry_date, DRIFT_RULES.hold_sessions
        ),
        "exit_date": position.exit_date,
        "exit_reason": position.exit_reason,
        "weight": position.weight,
        "rank": details.get("rank"),
        "volume_z": details.get("volume_z"),
        "day_one_excess": details.get("day_one_excess"),
        "regime": details.get("regime"),
        # Opened on the old strategy account (deleted 2026-12-22): shown, never in the totals.
        "old_account": details.get("account") != MIX_ACCOUNT,
        "entry_open": details.get("entry_open"),
        "entry_price": entry_price,
        "quantity": details.get("quantity"),
        "stop_price": (
            max(entry_price - DRIFT_RULES.stop_atr * atr, 0.01) if entry_price and atr else None
        ),
        "mark_close": mark,
        "mark_date": mark_date,
        "closes": [{"session": day, "close": close} for day, close in details.get("closes", [])],
        "open_return": open_return,
        # Set by with_live_marks when the mark is a live trade rather than a stored close.
        "mark_at": None,
        "sector_return": None,
        "exit_price": details.get("exit_price"),
        "net_return": position.net_return,
        "benchmark_return": position.benchmark_return,
        "skip_reason": details.get("skip_reason"),
        "cancel_reason": details.get("cancel_reason"),
        "error": details.get("error"),
    }


def regime_history(session: Session, now: datetime) -> tuple[list[dict[str, Any]], int]:
    """The regime on each recent session, rebuilt from stored daily SPY bars.

    The runner reads its own bars from Alpaca, so a session very near the average can differ;
    the regime a run recorded is the one that traded. Only the unbroken run of sessions up to
    the newest stored close counts, so a missing day never stretches an average or merges two
    runs. Also returns that run's length, so a short history can say why the ribbon is short.
    """

    benchmark = active_benchmarks_by_ticker(session, [REGIME_BENCHMARK]).get(REGIME_BENCHMARK)
    if benchmark is None:
        return [], 0
    completed = latest_completed_us_equity_session(now)
    # Calendar days that comfortably cover the ribbon plus the 200 sessions behind its first day.
    start = completed - timedelta(days=(RIBBON_SESSIONS + REGIME_SESSIONS) * 3 // 2)
    bars = session.scalars(
        select(PriceBar).where(
            PriceBar.security_id == benchmark.id,
            PriceBar.timestamp >= datetime.combine(start, time(0), tzinfo=UTC),
            available_price_bar_predicate(session, now),
        )
    )
    daily = sorted(
        (day, float(bar.close))
        for (_, day), bar in canonical_daily_bars(bars, completed_through=completed).items()
    )
    # The after-close refresh refetches its whole window, so a gap is rare and heals itself.
    first = len(daily) - 1
    while first > 0 and previous_us_equity_session(daily[first][0]) == daily[first - 1][0]:
        first -= 1
    daily = daily[max(first, 0) :]
    closes = [close for _, close in daily]
    history = []
    for index in range(len(daily)):
        reading = regime_at(closes, index)
        if reading:
            history.append(
                {
                    "session": daily[index][0],
                    "regime": reading[0],
                    "close": closes[index],
                    "average": reading[1],
                }
            )
    return history[-RIBBON_SESSIONS:], len(daily)


def strategy_layers_view(session: Session, settings: Settings) -> dict[str, Any]:
    """Everything the console shows about the strategy account, read without the broker."""

    runs = list(
        session.scalars(
            select(WorkflowRun)
            .where(WorkflowRun.workflow_name == "strategy_layers")
            .order_by(WorkflowRun.started_at.desc())
            .limit(_REGIME_RUNS)
        )
    )
    latest = runs[0] if runs else None
    mode = next((run.metrics["mode"] for run in runs if run.metrics.get("mode")), None)
    signal_run = next((run.metrics for run in runs if run.metrics.get("regime")), None)
    overlay = next(
        (
            o
            for run in runs
            if (o := run.metrics.get("overlay") or {}).get("targets") or o.get("holding")
        ),
        None,
    )
    scorecards = layer_scorecards(session, settings)
    settings = layer_kill_settings(settings)
    events = {event.path: event for event in session.scalars(select(PaperPathKillEvent))}
    layers = []
    for layer in LAYERS:
        scorecard = scorecards.get(layer.name) or summarize([], settings, path=layer.name)
        # A recorded trip is the one that blocks entries and never releases. Until the next
        # signal run records it, a replayed trip still shows, since that run will block on it.
        if (event := events.get(layer.name)) is not None:
            scorecard["kill_rule"] = kill_rule(
                settings, event.reason, aware_datetime(event.tripped_at)
            )
        exit_reasons = scorecard.pop("exit_reasons")
        layers.append(
            {
                "layer": layer.name,
                "trades_in": list(layer.trades_in),
                "scorecard": scorecard,
                "exit_reasons": exit_reasons,
            }
        )
    history, benchmark_sessions = regime_history(session, utc_now())
    latest_signal_day = session.scalar(
        select(StrategyPosition.signal_date).order_by(StrategyPosition.signal_date.desc()).limit(1)
    )

    def positions(*conditions: Any, order: Any, limit: int | None = None) -> list[dict[str, Any]]:
        query = select(StrategyPosition).where(*conditions).order_by(*order).limit(limit)
        return [_position_view(position) for position in session.scalars(query)]

    return {
        "mode": mode,
        "regime": signal_run.get("regime") if signal_run else None,
        "regime_as_of": signal_run.get("signal_day") if signal_run else None,
        "regime_history": history,
        "ribbon_sessions": RIBBON_SESSIONS,
        "benchmark_sessions": benchmark_sessions,
        "hold_sessions": DRIFT_RULES.hold_sessions,
        "stop_atr": DRIFT_RULES.stop_atr,
        "slots": LAYER_SLOTS,
        "last_run": (
            {
                "status": latest.status,
                "started_at": latest.started_at,
                "finished_at": latest.finished_at,
                "error": (latest.error_message or latest.error_type or "")[:300] or None,
                "position_errors": latest.metrics.get("position_errors") or {},
            }
            if latest
            else None
        ),
        "layers": layers,
        "overlay": overlay
        and {
            # shortcut: a run stored before the sleeve (2026-11-27) recorded one `holding` and no
            # targets, and reads as all of that fund. Drop this fallback, and the `holding` in
            # the search above, once a run on this code has been stored.
            "targets": overlay.get("targets") or {overlay["holding"]: 1.0},
            **{key: overlay[key] for key in ("signal_day", "close", "average", "volatility")},
            # Shares of each fund at that run; absent before a run reaches the broker.
            "held": {symbol: float(qty) for symbol, qty in overlay.get("held", {}).items()},
            # The broker's average cost of each held fund; absent from runs before it was recorded.
            "entry_prices": {
                symbol: float(price) for symbol, price in overlay.get("entry_prices", {}).items()
            },
            # Filled by with_live_marks with each held fund's latest trade.
            "prices": {},
            # Filled with it: each fund's close on the session before that trade's own.
            "previous_closes": {},
            "status": overlay.get("status"),
        },
        "entry_fills": entry_fills(session),
        "active_positions": positions(
            StrategyPosition.status.in_((*ACTIVE, "error")),
            order=(StrategyPosition.entry_date, StrategyPosition.ticker),
        ),
        "latest_signals": sorted(
            positions(StrategyPosition.signal_date == latest_signal_day, order=()),
            key=lambda position: (-(position["rank"] or 0.0), position["ticker"]),
        )
        if latest_signal_day
        else [],
        # Each layer keeps its own latest closes, so a busy layer cannot crowd out a quiet one.
        "recent_closed": [
            position
            for layer in LAYERS
            for position in positions(
                StrategyPosition.status == "closed",
                StrategyPosition.layer == layer.name,
                order=(StrategyPosition.exit_date.desc(), StrategyPosition.ticker),
                limit=RECENT_CLOSED,
            )
        ],
    }


class LiveMarketData(Protocol):
    async def get_latest_trades(self, symbols: list[str]) -> dict[str, tuple[float, datetime]]: ...

    async def get_bars(self, symbols: list[str], start: datetime, end: datetime) -> list[Any]: ...


# The console waits this long for live prices before showing the stored closes.
LIVE_MARK_TIMEOUT_SECONDS = 5.0
# Calendar days of daily bars read for a held fund: enough to reach the session before its
# latest trade across a weekend with a holiday on either side.
FUND_CLOSE_DAYS = 10


async def with_live_marks(view: dict[str, Any], market: LiveMarketData) -> dict[str, Any]:
    """Mark each held position at its latest trade, with its sector's return since entry.

    The sector is measured from its open on the entry session to its latest trade, as a closed
    position's benchmark is. Each fund the overlay holds gets its latest trade too, and its close on
    the session before that trade's own: yesterday's while the market trades, and the close
    before the last session's once it has shut, so the two are always one session apart. If the
    feed fails or is slow, the view keeps the stored closes, so the console still loads.
    """

    held = [
        position
        for position in view["active_positions"]
        if position["status"] in ("open", "closing") and position["entry_price"]
    ]
    overlay = view["overlay"] or {"held": {}}
    sectors = sorted({position["sector_ticker"] for position in held})
    funds = set(overlay["held"])
    symbols = sorted({p["ticker"] for p in held} | set(sectors) | funds)
    if not symbols:
        return view
    first = min((position["entry_date"] for position in held), default=utc_now().date())
    if funds:
        first = min(first, utc_now().date() - timedelta(days=FUND_CLOSE_DAYS))
    start = datetime.combine(first, time(), NEW_YORK)

    async def daily_bars() -> list[Any]:
        # A failed bars read costs the sector returns and the fund's earlier close, not the
        # marks: the fund's price never depended on bars while no pick was held.
        try:
            # No request goes out for an empty list.
            return await market.get_bars(sorted(funds | set(sectors)), start, utc_now())
        except (httpx.HTTPError, MarketDataValidationError) as error:
            logger.warning("live strategy bars unavailable: %s", error)
            return []

    try:
        trades, bars = await asyncio.wait_for(
            asyncio.gather(market.get_latest_trades(symbols), daily_bars()),
            LIVE_MARK_TIMEOUT_SECONDS,
        )
    except (httpx.HTTPError, MarketDataValidationError, TimeoutError) as error:
        logger.warning("live strategy marks unavailable: %s", error)
        return view
    days = {(bar.ticker, bar.timestamp.astimezone(NEW_YORK).date()): bar for bar in bars}
    opens = {key: float(bar.open) for key, bar in days.items()}
    for symbol in funds & set(trades):
        price, at = trades[symbol]
        overlay["prices"][symbol] = price
        traded = at.astimezone(NEW_YORK).date()
        earlier = [day for ticker, day in days if ticker == symbol and day < traded]
        if earlier:
            overlay["previous_closes"][symbol] = float(days[symbol, max(earlier)].close)
    for position in held:
        if (trade := trades.get(position["ticker"])) is not None:
            price, at = trade
            position |= {
                "mark_close": price,
                "mark_date": at.astimezone(NEW_YORK).date(),
                "mark_at": at,
                "open_return": price / position["entry_price"] - 1,
            }
        sector_now = trades.get(position["sector_ticker"])
        sector_open = opens.get((position["sector_ticker"], position["entry_date"]))
        if sector_now is not None and sector_open:
            position["sector_return"] = sector_now[0] / sector_open - 1
    return view
