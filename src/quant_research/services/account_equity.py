"""Each paper account's daily equity, kept so the console can chart it against SPY.

The same job stores the strategy account's fills and dividends (``services/account_halves.py``).

Alpaca returns an account's whole daily equity history on every read, so the first capture
backfills it and later captures rewrite the same sessions. During a session the newest row
holds the account's equity so far, from the account read, and the close replaces it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Protocol

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.alpaca import AlpacaPaperExecutionClient
from quant_research.adapters.market_data_validation import MarketDataValidationError
from quant_research.clock import aware_datetime, utc_now
from quant_research.config import Settings
from quant_research.db.models import AccountEquitySession, PriceBar
from quant_research.db.session import SessionLocal
from quant_research.services.account_halves import capture_account_activities
from quant_research.services.daily_bars import (
    available_price_bar_predicate,
    canonical_daily_bars,
)
from quant_research.services.market_calendar import (
    NEW_YORK,
    REGULAR_SESSION_OPEN_TIME,
    is_us_equity_session,
    latest_completed_us_equity_session,
)
from quant_research.services.market_features import active_benchmarks_by_ticker
from quant_research.services.strategy_layers import LIVE_MARK_TIMEOUT_SECONDS, LiveMarketData

logger = logging.getLogger(__name__)

ACCOUNTS = ("research", "strategy")
PERFORMANCE_BENCHMARK = "SPY"
# Alpaca's longest daily history, and the window the console charts.
HISTORY_PERIOD = "1A"
CHART_SESSIONS = 252


class EquityBroker(Protocol):
    async def get_account(self) -> dict[str, Any]: ...

    async def get_portfolio_history(self, *, period: str, timeframe: str) -> dict[str, Any]: ...


def _session_equity(history: Mapping[str, Any]) -> dict[date, Decimal]:
    """Alpaca's daily points by New York session, without the days before the account had money."""

    points: dict[date, Decimal] = {}
    stamps = history.get("timestamp") or []
    for stamp, equity in zip(stamps, history.get("equity") or [], strict=False):
        if stamp is None or equity is None:
            continue
        value = Decimal(str(equity))
        day = datetime.fromtimestamp(int(stamp), UTC).astimezone(NEW_YORK).date()
        if value > 0 and is_us_equity_session(day):
            points[day] = value
    return points


async def capture_account_equity(
    session: Session, account: str, broker: EquityBroker, *, now: datetime | None = None
) -> int:
    """Write the account's daily equity and today's so far; returns the sessions written."""

    now = (now or utc_now()).astimezone(UTC)
    history = await broker.get_portfolio_history(period=HISTORY_PERIOD, timeframe="1D")
    points = _session_equity(history)
    current = await broker.get_account()
    local = now.astimezone(NEW_YORK)
    if is_us_equity_session(local.date()) and local.time() >= REGULAR_SESSION_OPEN_TIME:
        points[local.date()] = Decimal(str(current["equity"]))
    if not points:
        return 0
    newest = max(points)
    rows = {
        row.session: row
        for row in session.scalars(
            select(AccountEquitySession).where(AccountEquitySession.account == account)
        )
    }
    for day, equity in points.items():
        row = rows.get(day)
        if row is None:
            row = AccountEquitySession(account=account, session=day, equity=equity)
            session.add(row)
        row.equity = equity
        row.cash = Decimal(str(current["cash"])) if day == newest else None
        row.captured_at = now
    session.commit()
    return len(points)


def _brokers(settings: Settings) -> dict[str, AlpacaPaperExecutionClient | None]:
    # The strategy account is the mix account: the overlay's fund and every new drift position.
    # The old strategy account only runs off the positions it still holds and is not charted.
    keys = {
        "strategy": (settings.alpaca_overlay_api_key, settings.alpaca_overlay_api_secret),
    }
    # The strategy server holds the research keys only for market data, and trades no research.
    if settings.paper_execution_enabled:
        keys["research"] = (settings.alpaca_api_key, settings.alpaca_api_secret)
    return {
        account: AlpacaPaperExecutionClient(key, secret) if key and secret else None
        for account, (key, secret) in keys.items()
    }


async def run_account_equity(settings: Settings) -> dict[str, Any]:
    """Capture every configured paper account; an account without keys is reported, not failed."""

    brokers = _brokers(settings)
    result: dict[str, Any] = {}
    try:
        with SessionLocal() as session:
            for account, broker in brokers.items():
                result[account] = (
                    await capture_account_equity(session, account, broker)
                    if broker is not None
                    else "not_configured"
                )
            # After the equity, so a failed read of the fills still leaves the day's equity stored
            # and fails the job, which alerts on the server.
            if (mix := brokers["strategy"]) is not None:
                result["strategy_activities"] = await capture_account_activities(
                    session, "strategy", mix, start=settings.strategy_account_metrics_start
                )
    finally:
        for broker in brokers.values():
            if broker is not None:
                await broker.close()
    return result


def _benchmark_closes(session: Session, since: date, now: datetime) -> list[dict[str, Any]]:
    benchmark = active_benchmarks_by_ticker(session, [PERFORMANCE_BENCHMARK]).get(
        PERFORMANCE_BENCHMARK
    )
    if benchmark is None:
        return []
    completed = latest_completed_us_equity_session(now)
    bars = session.scalars(
        select(PriceBar).where(
            PriceBar.security_id == benchmark.id,
            PriceBar.timestamp >= datetime.combine(since, time(0), tzinfo=UTC),
            available_price_bar_predicate(session, now),
        )
    )
    return [
        {"session": day, "close": float(bar.close)}
        for (_, day), bar in sorted(
            canonical_daily_bars(bars, completed_through=completed).items(),
            key=lambda item: item[0][1],
        )
    ]


def account_performance_view(
    session: Session,
    now: datetime | None = None,
    *,
    metrics_starts: Mapping[str, date | None] | None = None,
) -> dict[str, Any]:
    """Each account's recent daily equity and SPY's closes over the same window, oldest first.

    An account with a metrics start keeps only the sessions from that day on, plus the close
    before it as the base its return and drawdown are measured from.
    """

    now = now or utc_now()
    # Calendar days that comfortably cover the chart's sessions.
    since = now.astimezone(NEW_YORK).date() - timedelta(days=CHART_SESSIONS * 3 // 2)
    accounts: list[dict[str, Any]] = []
    starts: list[date] = []
    for account in ACCOUNTS:
        rows = list(
            session.scalars(
                select(AccountEquitySession)
                .where(
                    AccountEquitySession.account == account,
                    AccountEquitySession.session >= since,
                )
                .order_by(AccountEquitySession.session)
            )
        )[-CHART_SESSIONS:]
        latest = rows[-1] if rows else None
        previous = rows[-2] if len(rows) > 1 else None
        start = (metrics_starts or {}).get(account)
        if start is not None:
            base = max((index for index, row in enumerate(rows) if row.session < start), default=0)
            rows = rows[base:]
        if rows:
            starts.append(rows[0].session)
        accounts.append(
            {
                "account": account,
                "latest": None
                if latest is None
                else {
                    "session": latest.session,
                    "equity": str(latest.equity),
                    "cash": None if latest.cash is None else str(latest.cash),
                    "captured_at": aware_datetime(latest.captured_at),
                },
                "previous_equity": None if previous is None else str(previous.equity),
                "history": [{"session": row.session, "equity": str(row.equity)} for row in rows],
                "metrics_start": start,
            }
        )
    return {
        "generated_at": now,
        "benchmark": PERFORMANCE_BENCHMARK,
        "accounts": accounts,
        "benchmark_closes": _benchmark_closes(session, min(starts), now) if starts else [],
    }


async def with_live_benchmark(
    view: dict[str, Any], market: LiveMarketData, now: datetime | None = None
) -> dict[str, Any]:
    """Fill the benchmark from the market feed where the stored closes fall short.

    With no stored closes at all (the strategy server keeps no price bars), the completed
    sessions come from the feed's daily bars. Account equity is captured during the session
    while closes are only for completed ones, so the latest trade is added for a session an
    account has but the closes do not yet; it carries `at`, which the console shows as live.
    A failed or slow feed leaves the closes as they are.
    """

    now = now or utc_now()
    closes = view["benchmark_closes"]
    today = max(
        (account["latest"]["session"] for account in view["accounts"] if account["latest"]),
        default=None,
    )
    first = min(
        (account["history"][0]["session"] for account in view["accounts"] if account["history"]),
        default=None,
    )
    if today is None or first is None or (closes and today <= closes[-1]["session"]):
        return view
    try:
        if not closes:
            # shortcut: the feed's daily bars are dividend-adjusted, unlike stored closes; fine
            # for a return over the charted weeks, revisit if the window grows to years.
            bars = await asyncio.wait_for(
                market.get_bars(
                    [PERFORMANCE_BENCHMARK], datetime.combine(first, time(0), NEW_YORK), now
                ),
                LIVE_MARK_TIMEOUT_SECONDS,
            )
            completed = latest_completed_us_equity_session(now)
            closes = [
                {"session": day, "close": float(bar.close)}
                for bar in sorted(bars, key=lambda bar: bar.timestamp)
                if (day := bar.timestamp.astimezone(NEW_YORK).date()) <= completed
            ]
            view = view | {"benchmark_closes": closes}
            if closes and today <= closes[-1]["session"]:
                return view
        trades = await asyncio.wait_for(
            market.get_latest_trades([PERFORMANCE_BENCHMARK]), LIVE_MARK_TIMEOUT_SECONDS
        )
    except (httpx.HTTPError, MarketDataValidationError, TimeoutError) as error:
        logger.warning("benchmark prices from the feed unavailable: %s", error)
        return view
    trade = trades.get(PERFORMANCE_BENCHMARK)
    if not closes or trade is None or trade[1].astimezone(NEW_YORK).date() != today:
        return view
    price, at = trade
    return view | {"benchmark_closes": [*closes, {"session": today, "close": price, "at": at}]}
