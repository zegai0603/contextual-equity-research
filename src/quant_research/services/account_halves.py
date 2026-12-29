"""How each half of the strategy account has done, from the broker's fills.

The stored rows keep Drift's positions but not the overlay's orders, and neither keeps the minute
of a fill. So the equity job stores the broker's fills and dividends (``account_activities``),
each fill with SPY's price at its minute, and the console's read works from those rows and the
market feed alone: a fund the overlay may hold is the overlay's, every other symbol is Drift's.

A line is one stretch in a symbol from flat to flat. Its profit is what its sales brought, less
what its buys cost, plus what is still held at its mark, plus dividends. "Same dollars in SPY"
buys SPY with each buy's dollars at that minute and sells the same fraction of those SPY shares
at each sale's minute; what is left is marked like the holding.
"""

from __future__ import annotations

import asyncio
import re
from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal, Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import AccountActivity, AccountEquitySession
from quant_research.services.market_calendar import (
    NEW_YORK,
    latest_completed_us_equity_session,
)
from quant_research.services.strategy_layers import (
    LIVE_MARK_TIMEOUT_SECONDS,
    OVERLAY_FUNDS,
    OVERLAY_SHARE,
)

ACCOUNT = "strategy"
BENCHMARK = "SPY"
# The broker dates a dividend by its day and can list an activity late, so each capture reads
# this far back from the newest stored row and skips what it already has.
# shortcut: an activity listed more than five days after its own date is never stored; read
# from the start again (the ids already dedupe) if a dividend is found missing.
CAPTURE_OVERLAP = timedelta(days=5)
MINUTE_WINDOW = timedelta(minutes=15)
# Each half's share of the account's starting equity.
HALVES: dict[Literal["drift", "overlay"], float] = {
    "drift": 1 - OVERLAY_SHARE,
    "overlay": OVERLAY_SHARE,
}


class ActivityBroker(Protocol):
    async def get_account_activities(
        self, after: datetime | None = None
    ) -> list[dict[str, Any]]: ...

    async def get_minute_bars(
        self, symbol: str, start: datetime, end: datetime, *, newest_first: bool = False
    ) -> list[dict[str, Any]]: ...


class HalvesMarketData(Protocol):
    async def get_latest_trades(self, symbols: list[str]) -> dict[str, tuple[float, datetime]]: ...

    async def get_bars(
        self,
        symbols: list[str],
        start: datetime,
        end: datetime,
        timeframe: str = "1Day",
        *,
        adjustment: Literal["raw", "split", "dividend", "all"] = "all",
    ) -> list[Any]: ...


def _instant(text: str) -> datetime:
    # Alpaca stamps nanoseconds; datetime holds microseconds.
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", text).replace("Z", "+00:00"))


async def minute_price(broker: ActivityBroker, symbol: str, minute: datetime) -> Decimal | None:
    """The symbol's price at a minute: the open of its first bar within fifteen minutes from it.

    A closing-auction fill has no bar after it, so it takes the close of the day's last bar.
    """

    # shortcut: where IEX has an after-hours bar, a fill after 16:00 takes that bar's open, cents
    # from the close; end the window at the session's close if the account starts trading it.

    bars = await broker.get_minute_bars(symbol, minute, minute + MINUTE_WINDOW)
    if bars:
        return Decimal(str(bars[0]["o"]))
    day = datetime.combine(minute.astimezone(NEW_YORK).date(), time(), NEW_YORK)
    bars = await broker.get_minute_bars(symbol, day, minute, newest_first=True)
    return Decimal(str(bars[0]["c"])) if bars else None


async def capture_account_activities(
    session: Session, account: str, broker: ActivityBroker, *, start: date | None
) -> int:
    """Store the account's new fills and dividends, each fill with SPY's price; returns how many."""

    newest = session.scalar(
        select(func.max(AccountActivity.at)).where(AccountActivity.account == account)
    )
    if newest is not None:
        after: datetime | None = aware_datetime(newest) - CAPTURE_OVERLAP
    else:
        after = datetime.combine(start, time(), NEW_YORK) if start else None
    known = set(
        session.scalars(
            select(AccountActivity.activity_id).where(AccountActivity.account == account)
        )
    )
    added = 0
    for activity in await broker.get_account_activities(after):
        kind, symbol = str(activity.get("activity_type")), activity.get("symbol")
        if activity["id"] in known or not symbol:
            continue
        if kind == "FILL":
            quantity = Decimal(str(activity["qty"]))
            row = AccountActivity(
                kind="sell" if str(activity["side"]).startswith("sell") else "buy",
                quantity=quantity,
                amount=quantity * Decimal(str(activity["price"])),
                at=_instant(activity["transaction_time"]),
            )
        elif kind.startswith("DIV"):
            row = AccountActivity(
                kind="dividend",
                quantity=Decimal(0),
                amount=Decimal(str(activity["net_amount"])),
                # In UTC like the fills: SQLite stores a time's wall clock and drops its zone.
                at=datetime.combine(
                    date.fromisoformat(activity["date"]), time(), NEW_YORK
                ).astimezone(UTC),
            )
        else:
            continue
        row.account, row.activity_id, row.symbol = account, activity["id"], symbol
        session.add(row)
        known.add(activity["id"])
        added += 1
    session.flush()
    # One lookup a minute. A fill the feed could not price yet stays null and is tried again by
    # the next capture; the console says the SPY figure is missing until then.
    prices: dict[datetime, Decimal | None] = {}
    for row in session.scalars(
        select(AccountActivity).where(
            AccountActivity.account == account,
            AccountActivity.kind != "dividend",
            AccountActivity.benchmark_price.is_(None),
        )
    ):
        minute = aware_datetime(row.at).replace(second=0, microsecond=0)
        if minute not in prices:
            prices[minute] = await minute_price(broker, BENCHMARK, minute)
        row.benchmark_price = prices[minute]
    session.commit()
    return added


@dataclass
class _Line:
    """One stretch in a symbol, from its first buy until it is flat again."""

    symbol: str
    opened: datetime
    closed: datetime | None = None
    shares: float = 0.0
    bought_shares: float = 0.0
    sold_shares: float = 0.0
    bought: float = 0.0
    sold: float = 0.0
    dividends: float = 0.0
    # What the shares still held cost, as the broker averages it: a sale takes its fraction away.
    cost: float = 0.0
    # The SPY match: its shares still held, and its sales less its buys.
    benchmark_shares: float = 0.0
    benchmark_cash: float = 0.0
    # False once a fill had no SPY price, which leaves the match unknown.
    matched: bool = True
    # After each activity: its session, the shares then held, sales and dividends less buys so
    # far, and the latest fill's price and session.
    steps: list[tuple[date, float, float, float, date]] = field(default_factory=list)

    def profit_on(self, day: date, closes: Mapping[str, _Closes]) -> float | None:
        """Its profit at a session's close, on the shares then held; None before it began."""

        step = bisect_right(self.steps, day, key=lambda item: item[0])
        if not step:
            return None
        _, shares, cash, fill, filled = self.steps[step - 1]
        if not shares:
            return cash
        days, prices = closes.get(self.symbol, ((), ()))
        at = bisect_right(days, day)
        # No close since its latest fill (a thin stock on IEX): held at that fill's price.
        return cash + shares * (prices[at - 1] if at and days[at - 1] >= filled else fill)


# A symbol's session days, oldest first, and its price on each.
_Closes = tuple[Sequence[date], Sequence[float]]


def account_lines(activities: Iterable[AccountActivity]) -> list[_Line]:
    """Every line the activities make, oldest first."""

    lines: list[_Line] = []
    held: dict[str, _Line] = {}
    latest: dict[str, _Line] = {}
    for activity in sorted(activities, key=lambda row: aware_datetime(row.at)):
        at = aware_datetime(activity.at)
        day = at.astimezone(NEW_YORK).date()
        quantity, amount = float(activity.quantity), float(activity.amount)
        spy = float(activity.benchmark_price) if activity.benchmark_price else None
        if activity.kind == "dividend":
            # Paid after the last share was sold, it still belongs to that stretch.
            line = latest.get(activity.symbol)
            if line is None:
                continue
            line.dividends += amount
            # A dividend is no fill: the holding keeps the price and day of its latest one.
            fill, filled = line.steps[-1][3:]
        elif activity.kind == "buy":
            line = held.get(activity.symbol)
            if line is None:
                line = held[activity.symbol] = latest[activity.symbol] = _Line(activity.symbol, at)
                lines.append(line)
            line.shares += quantity
            line.bought_shares += quantity
            line.bought += amount
            line.cost += amount
            fill, filled = amount / quantity, day
            if spy:
                line.benchmark_shares += amount / spy
                line.benchmark_cash -= amount
        else:
            line = held.get(activity.symbol)
            if line is None:
                # The account only sells what it bought; a sale with nothing held has no line.
                continue
            if quantity > line.shares + 1e-9:
                # Shares held from before the first stored fill were sold with it: only the
                # line's own shares, and their part of the dollars, are its sale.
                quantity, amount = line.shares, amount * line.shares / quantity
            part = min(1.0, quantity / line.shares)
            line.shares -= quantity
            line.sold_shares += quantity
            line.sold += amount
            line.cost -= part * line.cost
            fill, filled = amount / quantity, day
            if spy:
                line.benchmark_cash += part * line.benchmark_shares * spy
                line.benchmark_shares -= part * line.benchmark_shares
            if line.shares < 1e-9:
                line.shares, line.closed = 0.0, at
                del held[activity.symbol]
        if activity.kind != "dividend" and not spy:
            line.matched = False
        line.steps.append(
            (day, line.shares, line.sold + line.dividends - line.bought, fill, filled)
        )
    return lines


def halves_view(
    activities: Sequence[AccountActivity],
    *,
    start: AccountEquitySession | None,
    closes: Mapping[str, Mapping[date, float]],
    marks: Mapping[str, tuple[float, datetime]],
) -> dict[str, Any]:
    """Each half's profit, its SPY match, its profit at each close and its lines.

    ``closes`` are each symbol's completed sessions; a latest trade from that session or later
    is the symbol's newest price, so the last point is live while the market trades.
    """

    series: dict[str, dict[date, float]] = {symbol: dict(days) for symbol, days in closes.items()}
    marked_at = None
    for symbol, (price, at) in marks.items():
        days = series.setdefault(symbol, {})
        day = at.astimezone(NEW_YORK).date()
        if not days or day >= max(days):
            days[day] = price
            marked_at = max(marked_at or at, at)
    prices: dict[str, _Closes] = {
        symbol: (sorted(days), [days[day] for day in sorted(days)])
        for symbol, days in series.items()
    }
    lines = account_lines(activities)
    first = min((line.steps[0][0] for line in lines), default=None)
    sessions = sorted({day for days in series.values() for day in days if first and day >= first})
    # Without a single price the lines stand at their fills, on the day of the newest one.
    last = sessions[-1] if sessions else max((line.steps[-1][0] for line in lines), default=None)
    spy_now = prices[BENCHMARK][1][-1] if prices.get(BENCHMARK, ((), ()))[1] else None
    base = float(start.equity) if start else None

    halves = []
    for half, share in HALVES.items():
        own = [line for line in lines if (line.symbol in OVERLAY_FUNDS) == (half == "overlay")]
        if not own or last is None:
            continue
        rows: list[dict[str, Any]] = []
        for line in own:
            # To its newest activity: a dividend can be dated after the newest price's session.
            profit = line.profit_on(max(last, line.steps[-1][0]), prices)
            assert profit is not None
            matched = line.matched and spy_now is not None
            rows.append(
                {
                    "symbol": line.symbol,
                    "opened": line.opened.astimezone(NEW_YORK).date(),
                    "closed": line.closed.astimezone(NEW_YORK).date() if line.closed else None,
                    "bought_shares": line.bought_shares,
                    "sold_shares": line.sold_shares,
                    "bought": round(line.bought, 2),
                    "sold": round(line.sold, 2),
                    "dividends": round(line.dividends, 2),
                    "cost": round(line.cost, 2) if line.shares else 0.0,
                    # What is still held, at its newest price.
                    "value": round(profit - line.sold - line.dividends + line.bought, 2),
                    "profit": round(profit, 2),
                    "benchmark_profit": round(
                        line.benchmark_cash + line.benchmark_shares * (spy_now or 0.0), 2
                    )
                    if matched
                    else None,
                }
            )
        began = min(line.steps[0][0] for line in own)
        halves.append(
            {
                "half": half,
                "share": share,
                "base": None if base is None else round(base * share, 2),
                "first_fill": began,
                "profit": round(sum(row["profit"] for row in rows), 2),
                "bought": round(sum(row["bought"] for row in rows), 2),
                "benchmark_profit": None
                if any(row["benchmark_profit"] is None for row in rows)
                else round(sum(row["benchmark_profit"] for row in rows), 2),
                "daily": [
                    {
                        "session": day,
                        "profit": round(sum(line.profit_on(day, prices) or 0.0 for line in own), 2),
                    }
                    for day in sessions or [last]
                    if day >= began
                ],
                "lines": sorted(rows, key=lambda row: (-row["profit"], row["symbol"])),
            }
        )
    return {
        "benchmark": BENCHMARK,
        "start_session": start.session if start else None,
        "start_equity": str(start.equity) if start else None,
        # The newest latest trade among the prices; None when every price is a close.
        "marked_at": marked_at,
        "marked_on": last,
        "halves": halves,
    }


def stored_activities(
    session: Session,
) -> tuple[list[AccountActivity], AccountEquitySession | None]:
    """The strategy account's stored activities, and its equity at the close before the first."""

    activities = list(
        session.scalars(
            select(AccountActivity)
            .where(AccountActivity.account == ACCOUNT)
            .order_by(AccountActivity.at)
        )
    )
    if not activities:
        return [], None
    first = aware_datetime(activities[0].at).astimezone(NEW_YORK).date()
    start = session.scalar(
        select(AccountEquitySession)
        .where(AccountEquitySession.account == ACCOUNT, AccountEquitySession.session < first)
        .order_by(AccountEquitySession.session.desc())
        .limit(1)
    )
    return activities, start


# Completed sessions do not change, so one read of the daily closes serves every request until
# the next close or a new symbol: the key is the symbols, the first day and the last session.
_CLOSES: dict[tuple[Any, ...], dict[str, dict[date, float]]] = {}


async def daily_closes(
    market: HalvesMarketData, symbols: Sequence[str], first: date, now: datetime
) -> dict[str, dict[date, float]]:
    """Each symbol's close on every completed session from ``first``, in one bars call."""

    completed = latest_completed_us_equity_session(now)
    key = (tuple(symbols), first, completed)
    if key not in _CLOSES:
        # shortcut: raw closes times the shares the fills left misprice a holding across a
        # split; read the broker's split activities once a held symbol splits (the runner
        # already stops trading a position whose shares differ from the stored ones).
        bars = await market.get_bars(
            list(symbols), datetime.combine(first, time(), NEW_YORK), now, adjustment="raw"
        )
        closes: dict[str, dict[date, float]] = {}
        for bar in bars:
            day = bar.timestamp.astimezone(NEW_YORK).date()
            if day <= completed:
                closes.setdefault(bar.ticker, {})[day] = float(bar.close)
        _CLOSES.clear()
        _CLOSES[key] = closes
    return _CLOSES[key]


async def strategy_halves(
    activities: Sequence[AccountActivity],
    start: AccountEquitySession | None,
    market: HalvesMarketData,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The halves from stored activities, priced by the feed: daily closes and latest trades.

    A failed or slow feed raises; the console then says the read failed rather than showing
    the lines at stale prices.
    """

    now = now or utc_now()
    lines = account_lines(activities)
    if not lines:
        # Only rows that make no line (a dividend or a sale of shares bought before the first
        # stored fill): nothing to price.
        return halves_view(activities, start=start, closes={}, marks={})
    symbols = sorted({line.symbol for line in lines} | {BENCHMARK})
    held = sorted({line.symbol for line in lines if line.shares} | {BENCHMARK})
    first = min(line.steps[0][0] for line in lines)
    # shortcut: the SPY match is priced without SPY's dividends (about 0.3% a quarter), while a
    # held fund's own dividends count; add SPY's dividend per matched share when the account
    # is judged on this gap over more than a few months.
    # The closes are read once a session and kept, so that read runs to its own end (the
    # client's timeouts) and a slow one is not thrown away and started again by every request.
    # shortcut: it asks for every symbol ever traded since the first fill; after a year of
    # fills, ask for each symbol over its own lines' days or store the closes.
    closes = await daily_closes(market, symbols, first, now)
    marks = await asyncio.wait_for(market.get_latest_trades(held), LIVE_MARK_TIMEOUT_SECONDS)
    return halves_view(activities, start=start, closes=closes, marks=marks)
