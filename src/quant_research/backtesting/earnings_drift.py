"""The post-earnings drift signal and its inputs.

A candidate is a primary 8-K Item 2.02 release whose reaction session ranks high among recent
reactions on heavy volume. ``services/strategy_layers`` trades it: bought at the next open, sold
on a clock or an ATR stop. The module keeps its path because research pickles of its reactions
and price histories are loaded by it.
"""

from __future__ import annotations

import asyncio
from array import array
from bisect import bisect_left, insort
from collections import Counter, defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from itertools import groupby
from pathlib import Path
from statistics import fmean, pstdev
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

import orjson
import polars as pl
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.alpaca import AlpacaMarketDataSource
from quant_research.adapters.sec import SecCompanyFactsSource
from quant_research.clock import utc_datetime
from quant_research.config import Settings
from quant_research.db.models import Security
from quant_research.services.market_calendar import (
    NEW_YORK,
    is_us_equity_session,
    nth_us_equity_session_after,
)
from quant_research.services.market_features import benchmark_ticker
from quant_research.services.paper_strategy import RealizedLot, path_scorecard
from quant_research.services.universe import assess_security_eligibility

# A reaction is ranked against every reaction in the trailing two earnings seasons.
RANK_WINDOW = timedelta(days=182)
MIN_RANK_POOL = 100
VOLUME_LOOKBACK = 20
ATR_LOOKBACK = 20
MAX_DAY_ONE_RETURN = 0.25
MIN_PRICE = 5.0
RISK_PER_TRADE = 0.015
# Item 2.02 filings this soon after an event supplement it rather than start a new one.
FOLLOW_UP_WINDOW = timedelta(days=7)
SEC_SUBMISSIONS = "https://data.sec.gov/submissions/"
_MARKET_OPEN = time(9, 30)
_MARKET_CLOSE = time(16)
_BAR_SCHEMA = {
    "ticker": pl.String,
    "date": pl.Date,
    **dict.fromkeys(("open", "high", "low", "close", "volume"), pl.Float64),
}


@dataclass(frozen=True)
class DriftRules:
    top_fraction: float
    min_volume_z: float
    hold_sessions: int
    stop_atr: float


@dataclass(frozen=True)
class DriftSecurity:
    ticker: str
    cik: str
    benchmark: str


@dataclass(frozen=True)
class PriceHistory:
    dates: list[date]
    open: Sequence[float]
    high: Sequence[float]
    low: Sequence[float]
    close: Sequence[float]
    volume: Sequence[float]
    # Unadjusted closes, used only for the price floor.
    raw_close: Sequence[float]

    def index(self, day: date) -> int | None:
        position = bisect_left(self.dates, day)
        return position if position < len(self.dates) and self.dates[position] == day else None


@dataclass(frozen=True)
class EarningsRelease:
    ticker: str
    accession: str
    accepted_at: datetime


@dataclass(frozen=True)
class Reaction:
    ticker: str
    accession: str
    day: date
    index: int
    day_one_return: float
    day_one_excess: float
    volume_z: float | None
    price: float
    atr: float
    next_report: date | None
    rank: float | None = None

    @property
    def tradable(self) -> bool:
        return self.price >= MIN_PRICE and self.day_one_return <= MAX_DAY_ONE_RETURN

    def signals(self, rules: DriftRules) -> bool:
        return (
            self.rank is not None
            and self.rank >= 1 - rules.top_fraction
            and self.volume_z is not None
            and self.volume_z >= rules.min_volume_z
        )


@dataclass(frozen=True)
class Trade:
    ticker: str
    accession: str
    rank: float
    entry_date: date
    exit_date: date
    exit_reason: str
    net_return: float
    net_excess: float
    weight: float


def earnings_releases(ticker: str, pages: Iterable[Mapping[str, Any]]) -> list[EarningsRelease]:
    """Primary 8-K Item 2.02 filings from SEC submissions column pages, oldest first."""

    releases: dict[str, EarningsRelease] = {}
    for page in pages:
        rows = zip(
            page["accessionNumber"],
            page["form"],
            page["items"],
            page["acceptanceDateTime"],
            strict=True,
        )
        for accession, form, items, accepted in rows:
            if form != "8-K" or "2.02" not in {item.strip() for item in str(items).split(",")}:
                continue
            # EDGAR's "Z" is true UTC: the stamp equals the filing header's New York clock in
            # UTC. Read as New York time, a filing accepted mid-session reacted a session late.
            accepted_at = datetime.fromisoformat(str(accepted).replace("Z", "+00:00"))
            releases[accession] = EarningsRelease(ticker, accession, accepted_at)
    return sorted(releases.values(), key=lambda release: release.accepted_at)


def reaction_day(accepted_at: datetime) -> date:
    """The session that first trades on the release.

    A filing accepted before the close counts for that session: most such filings follow a
    pre-market wire release. Later filings react the next session.
    """

    local = accepted_at.astimezone(NEW_YORK)
    if is_us_equity_session(local.date()) and local.time() < _MARKET_CLOSE:
        return local.date()
    return nth_us_equity_session_after(local.date(), 1)


def _average_true_range(history: PriceHistory, index: int) -> float:
    return fmean(
        max(
            history.high[day] - history.low[day],
            abs(history.high[day] - history.close[day - 1]),
            abs(history.low[day] - history.close[day - 1]),
        )
        for day in range(index - ATR_LOOKBACK + 1, index + 1)
    )


def _distinct_events(releases: list[EarningsRelease]) -> list[tuple[EarningsRelease, date]]:
    """One event per report; a later Item 2.02 filing in the same week supplements it."""

    events: list[tuple[EarningsRelease, date]] = []
    for release in sorted(releases, key=lambda item: item.accepted_at):
        day = reaction_day(release.accepted_at)
        if not events or day > events[-1][1] + FOLLOW_UP_WINDOW:
            events.append((release, day))
    return events


def build_reactions(
    releases: Iterable[EarningsRelease],
    histories: Mapping[str, PriceHistory],
    benchmark_of: Mapping[str, str],
) -> list[Reaction]:
    """Measure each release's reaction session and rank it against the trailing seasons.

    ``histories`` holds the issuers and their sector benchmarks alike.
    """

    by_ticker: dict[str, list[EarningsRelease]] = defaultdict(list)
    for release in releases:
        by_ticker[release.ticker].append(release)
    reactions: list[Reaction] = []
    for ticker, items in by_ticker.items():
        history = histories.get(ticker)
        benchmark = histories.get(benchmark_of[ticker])
        if history is None or benchmark is None:
            continue
        events = _distinct_events(items)
        for position, (release, day) in enumerate(events):
            index = history.index(day)
            benchmark_index = benchmark.index(day)
            if (
                index is None
                or index < max(VOLUME_LOOKBACK, ATR_LOOKBACK)
                or benchmark_index is None
                or benchmark.dates[benchmark_index - 1] != history.dates[index - 1]
            ):
                continue
            atr = _average_true_range(history, index)
            if atr <= 0:
                continue
            day_one_return = history.close[index] / history.close[index - 1] - 1
            benchmark_return = (
                benchmark.close[benchmark_index] / benchmark.close[benchmark_index - 1] - 1
            )
            volumes = history.volume[index - VOLUME_LOOKBACK : index]
            spread = pstdev(volumes)
            later = events[position + 1][0] if position + 1 < len(events) else None
            reactions.append(
                Reaction(
                    ticker=ticker,
                    accession=release.accession,
                    day=day,
                    index=index,
                    day_one_return=day_one_return,
                    day_one_excess=day_one_return - benchmark_return,
                    volume_z=(history.volume[index] - fmean(volumes)) / spread if spread else None,
                    price=history.raw_close[index],
                    atr=atr,
                    next_report=later.accepted_at.astimezone(NEW_YORK).date() if later else None,
                )
            )
    return _ranked(reactions)


def _ranked(reactions: list[Reaction]) -> list[Reaction]:
    """Percentile of each reaction among those from strictly earlier sessions in the window."""

    pool: list[float] = []
    window: deque[Reaction] = deque()
    ranked: list[Reaction] = []
    ordered = sorted(reactions, key=lambda reaction: (reaction.day, reaction.ticker))
    for day, group in groupby(ordered, key=lambda reaction: reaction.day):
        same_day = list(group)
        while window and window[0].day < day - RANK_WINDOW:
            del pool[bisect_left(pool, window.popleft().day_one_excess)]
        for reaction in same_day:
            rank = (
                bisect_left(pool, reaction.day_one_excess) / len(pool)
                if len(pool) >= MIN_RANK_POOL
                else None
            )
            ranked.append(replace(reaction, rank=rank))
        for reaction in same_day:
            insort(pool, reaction.day_one_excess)
            window.append(reaction)
    return ranked


def first_exit(
    history: PriceHistory, entry: int, stop: float, last: int
) -> tuple[int, float, bool, str] | None:
    """The first exit of a position bought at the ``entry`` open; None while it is still open.

    It sells at the stop, or at the open when that gaps below it, otherwise at the close of
    ``last``. Returns the exit index, price, whether it filled at the open, and the reason.
    """

    for day in range(entry, min(last, len(history.dates) - 1) + 1):
        if history.open[day] <= stop:
            return day, history.open[day], True, "stop"
        if history.low[day] <= stop:
            return day, stop, False, "stop"
        if day == last:
            return day, history.close[day], False, "time"
    return None


def benchmark_return(
    history: PriceHistory, benchmark: PriceHistory, entry: int, exit_index: int, at_open: bool
) -> float | None:
    """The sector's return from the entry open to the exit, read at the open for a gap fill."""

    start = benchmark.index(history.dates[entry])
    end = benchmark.index(history.dates[exit_index])
    if start is None or end is None:
        return None
    return (benchmark.open if at_open else benchmark.close)[end] / benchmark.open[start] - 1


def position_weight(price: float, atr: float, stop_atr: float, max_positions: int) -> float:
    """Share of the path's capital: a stop-out loses about ``RISK_PER_TRADE``, capped at a slot."""

    return min(1 / max_positions, RISK_PER_TRADE * price / (stop_atr * atr))


def summarize(
    trades: Sequence[Trade],
    settings: Settings,
    *,
    path: str,
    held: Iterable[tuple[date, float]] = (),
) -> dict[str, Any]:
    """Score trades with the paper scorecard's gate and kill rule.

    Weights are shares of the path's capital; entries fill at the open and exits at the close.
    ``held`` is the entry day and weight of each position not yet closed: it has no result to
    score, but its capital is invested.
    """

    lots: list[tuple[RealizedLot, Decimal | None]] = []
    exposure: list[tuple[datetime, Decimal]] = []
    for trade in trades:
        invested = Decimal(str(trade.weight))
        entered = datetime.combine(trade.entry_date, _MARKET_OPEN, NEW_YORK)
        exited = datetime.combine(trade.exit_date, _MARKET_CLOSE, NEW_YORK)
        net = invested * Decimal(str(trade.net_return))
        # The scorecard reads only the net result.
        lot = RealizedLot(
            path,
            uuid5(NAMESPACE_URL, trade.ticker),
            entered,
            exited,
            invested,
            gross=net,
            net=net,
            downside_exit=trade.exit_reason == "stop",
        )
        lots.append((lot, Decimal(str(trade.net_return - trade.net_excess))))
        exposure += [(entered, invested), (exited, -invested)]
    exposure += [
        (datetime.combine(day, _MARKET_OPEN, NEW_YORK), Decimal(str(weight)))
        for day, weight in held
    ]
    return path_scorecard(path, lots, exposure, settings) | {
        "exit_reasons": dict(Counter(trade.exit_reason for trade in trades))
    }


def eligible_drift_universe(session: Session, now: datetime) -> list[DriftSecurity]:
    """Today's eligible issuers with their sector benchmark, one share class per CIK."""

    by_cik: dict[str, Security] = {}
    for security in session.scalars(
        select(Security)
        .where(Security.active_to.is_(None), Security.cik.is_not(None))
        .order_by(Security.avg_daily_dollar_volume.desc().nulls_last(), Security.ticker)
    ):
        if security.cik and assess_security_eligibility(security, now=now).eligible:
            by_cik.setdefault(security.cik.zfill(10), security)
    return sorted(
        (
            DriftSecurity(security.ticker, cik, benchmark_ticker(security.sector))
            for cik, security in by_cik.items()
        ),
        key=lambda item: item.ticker,
    )


async def _cached_json(
    path: Path, fetch_json: Callable[[str], Awaitable[dict[str, Any]]], url: str
) -> dict[str, Any]:
    """Older submissions pages never change, so one download serves every rerun."""

    if path.is_file():
        payload: dict[str, Any] = orjson.loads(path.read_bytes())
        return payload
    payload = await fetch_json(url)
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(orjson.dumps(payload))
    temporary.replace(path)
    return payload


async def collect_releases(
    universe: Sequence[DriftSecurity],
    fetch_json: Callable[[str], Awaitable[dict[str, Any]]],
    *,
    start: date,
    cache: Path,
) -> list[EarningsRelease]:
    """Item 2.02 releases since ``start``, reading older submissions pages only when needed.

    The current page changes with every filing, so it is always fetched fresh.
    """

    cache.mkdir(parents=True, exist_ok=True)

    async def issuer(security: DriftSecurity) -> list[EarningsRelease]:
        main = await fetch_json(f"{SEC_SUBMISSIONS}CIK{security.cik}.json")
        pages = [main["filings"]["recent"]]
        for older in main["filings"].get("files", []):
            if date.fromisoformat(older["filingTo"]) >= start:
                pages.append(
                    await _cached_json(
                        cache / older["name"], fetch_json, SEC_SUBMISSIONS + older["name"]
                    )
                )
        return [
            release
            for release in earnings_releases(security.ticker, pages)
            if release.accepted_at.date() >= start
        ]

    releases: list[EarningsRelease] = []
    # The SEC client paces requests; a small batch keeps it busy without piling up retries.
    for offset in range(0, len(universe), 8):
        for batch in await asyncio.gather(*map(issuer, universe[offset : offset + 8])):
            releases.extend(batch)
    return releases


async def collect_bars(
    market: AlpacaMarketDataSource,
    symbols: Sequence[str],
    *,
    start: date,
    end: date,
    adjustment: Literal["raw", "all"],
    cache: Path,
) -> pl.DataFrame:
    """Daily bars for every symbol, cached per request so a rerun skips the download.

    Requests span at most a year, which keeps each symbol batch inside Alpaca's row budget.
    """

    key = sha256(orjson.dumps([sorted(symbols), start, end, adjustment])).hexdigest()[:16]
    path = cache / f"bars-{adjustment}-{key}.parquet"
    if path.is_file():
        return pl.read_parquet(path)
    frames: list[pl.DataFrame] = []
    window_start = start
    while window_start <= end:
        window_end = min(window_start + timedelta(days=365), end + timedelta(days=1))
        async for batch in market.iter_bar_batches(
            list(symbols),
            datetime.combine(window_start, time.min, tzinfo=UTC),
            datetime.combine(window_end, time.min, tzinfo=UTC),
            adjustment=adjustment,
        ):
            # One small frame per batch keeps millions of bars out of Python objects.
            frames.append(
                pl.DataFrame(
                    {
                        "ticker": [bar.ticker for bar in batch],
                        "date": [utc_datetime(bar.timestamp).date() for bar in batch],
                        "open": [float(bar.open) for bar in batch],
                        "high": [float(bar.high) for bar in batch],
                        "low": [float(bar.low) for bar in batch],
                        "close": [float(bar.close) for bar in batch],
                        "volume": [float(bar.volume) for bar in batch],
                    },
                    schema=_BAR_SCHEMA,
                )
            )
        window_start = window_end
    frame = pl.concat(frames) if frames else pl.DataFrame(schema=_BAR_SCHEMA)
    cache.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(path)
    return frame


def price_histories(adjusted: pl.DataFrame, raw: pl.DataFrame) -> dict[str, PriceHistory]:
    """Split- and dividend-adjusted daily bars per ticker, with raw closes for the price floor."""

    joined = adjusted.join(
        raw.select("ticker", "date", pl.col("close").alias("raw_close")),
        on=["ticker", "date"],
        how="left",
    ).with_columns(pl.col("raw_close").fill_null(0.0))
    histories: dict[str, PriceHistory] = {}
    for (ticker,), bars in joined.sort("date").group_by("ticker", maintain_order=True):
        # Packed arrays hold millions of bars in a quarter of the memory of float lists.
        histories[str(ticker)] = PriceHistory(
            bars["date"].to_list(),
            *(
                array("d", bars[column].to_list())
                for column in ("open", "high", "low", "close", "volume", "raw_close")
            ),
        )
    return histories


class DriftInputs:
    """Free history for the drift signal: SEC submissions and Alpaca SIP daily bars."""

    def __init__(self, settings: Settings, cache: Path) -> None:
        keys = settings.market_data_keys
        if not settings.sec_user_agent or keys is None:
            raise ValueError("the drift signal needs SEC_USER_AGENT and Alpaca credentials")
        self.sec = SecCompanyFactsSource(settings.sec_user_agent)
        self.market = AlpacaMarketDataSource(*keys, feed="sip")
        self.cache = cache

    async def _fetch_json(self, url: str) -> dict[str, Any]:
        payload: dict[str, Any] = (await self.sec.client.get(url)).json()
        return payload

    async def releases(
        self, universe: Sequence[DriftSecurity], start: date
    ) -> list[EarningsRelease]:
        return await collect_releases(
            universe, self._fetch_json, start=start, cache=self.cache / "sec"
        )

    async def bars(self, symbols: Iterable[str], start: date, end: date) -> dict[str, PriceHistory]:
        ordered = sorted(set(symbols))
        adjusted, raw = await asyncio.gather(
            *(
                collect_bars(
                    self.market,
                    ordered,
                    start=start,
                    end=end,
                    adjustment=adjustment,
                    cache=self.cache,
                )
                for adjustment in ("all", "raw")
            )
        )
        return price_histories(adjusted, raw)

    async def close(self) -> None:
        await self.sec.client.close()
        await self.market.client.close()
