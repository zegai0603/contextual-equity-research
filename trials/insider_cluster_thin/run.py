"""insider_cluster_thin: buy thin US stocks after a cluster of open-market insider purchases.

The rule, its fifteen tuning variants, the selection rule, the tuning gate and the pass mark are
fixed in ``card.md`` (written 2026-12-17 before any run); this script implements that card.

Rule (default): three or more officers or directors of one issuer buy on the open market within
30 days for $100,000 or more in total; once the filings are public, and the stock trades a median
of $100,000 to $5,000,000 a day at $2 or more, rest a buy limit 2% above the last close for three
sessions on 10% of the account, hold 60 sessions, then sell with a limit 2% under the last close.
Idle cash sits in IWM. $30,000, long only, whole shares.

Pass mark: 2020-25 after costs: account excess over IWM > 0 with idle cash in IWM; beats 90% of
200 same-bucket placebo accounts = pass, 70% = shadow candidate; needs 100+ filled trades, mean
all-signal trade excess over IWM > 0, and excess > 0 at 50 bps a side.

Tuning gate: the chosen variant on 2016-19 must have excess > 0 and beat 70% of its placebos, or
the trial ends in tuning and 2020-25 is never read.

    uv run python -m trials.insider_cluster_thin.run tune
    uv run python -m trials.insider_cluster_thin.run judge
"""

from __future__ import annotations

import json
import sys
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import date
from heapq import heappop, heappush
from math import ceil, floor, inf
from statistics import median
from typing import Any

import numpy as np
import polars as pl

from quant_research.backtesting.limit_fills import COST_PER_SIDE, buy_limit_fill, sell_limit_fill
from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common

NAME = "insider-cluster-thin"
OUT = common.OUT / "insider_cluster_thin"
QUESTION = (
    "When three or more officers and directors of the same thinly traded US company buy its "
    "shares on the open market within a month, does buying the stock after the filings are "
    "public, with resting limit orders, and holding about three months beat IWM and random "
    "similar stocks after costs, on a $30,000 long-only account?"
)
BENCHMARK = "IWM bought on the first session and held over the same days; idle cash parked in IWM"
PASS_MARK = (
    "2020-25 after costs: account excess over IWM > 0 with idle cash in IWM; beats 90% of 200 "
    "same-bucket placebo accounts = pass, 70% = shadow candidate; needs 100+ filled trades, mean "
    "all-signal trade excess over IWM > 0, and excess > 0 at 50 bps a side"
)
MAX_VARIANTS = 20  # the factory's limit; the card lists fifteen

ACCOUNT = 30_000.0
SIGNAL_DOLLARS = 3_000.0  # the all-signals table: every signal, slots ignored
OPEN_SLIP = 0.005  # a fill at the open, middle of the paper account's 0.3% to 0.7%
SLIP_RANGE = (0.003, 0.007)
HAIRCUT = 0.30  # bars end while held
GAP = 5  # sessions without a bar before a held name is closed
SELL_LIMIT = 0.98
QUIET_DAYS = 90  # no second cluster, and no placebo with a recent insider purchase
MIN_BARS, BAR_SESSIONS = 60, 70
EXCLUDED_KINDS = {"etf", "fund", "spac", "preferred", "unit", "right", "depositary"}
TITLE_OK = r"(?i)common|ordinary|class [ab]"
TITLE_BAD = r"(?i)unit|preferred|warrant|note|beneficial interest|depositary"
FOOTNOTE_BAD = (
    r"(?i)10b5-?1|offering|private placement|underwrit|reinvest|purchase plan|401\(k\)"
    r"|subscription|rights"
)
PRICE_EDGES = (5.0, 15.0)  # buckets: $2 to $5, $5 to $15, $15 and over
DV_EDGES = (500_000.0, 2_000_000.0, 5_000_000.0)  # buckets end at each edge, then the ceiling
PLACEBO_SEEDS = range(1000, 1200)
PAIRED_SEEDS = range(40)
PARTICIPATION = 0.05
PAIRED_PARTICIPATION = (0.025, 0.05, 0.10)
MISSED = 0.10
MIN_TUNE_TRADES, MIN_JUDGE_TRADES = 60, 100
GUARD_COST = 0.005
# Data repair (card, Data repair): a bar-to-bar change in raw_close / close above FACTOR_STEP
# is an adjustment factor, and the raw close must show it.
FACTOR_STEP = 0.15
FACTOR_CONFIRM = 0.5  # the raw close moved at least this share of the factor, in logs
FACTOR_SEARCH = 3  # bars either side searched for the raw move of a misdated factor
FACTOR_MATCH = 0.25  # how far, as a share of the factor in logs, that raw move may be off

DEFAULT: dict[str, Any] = {
    "min_insiders": 3,
    "window_days": 30,
    "min_value": 100_000,
    "need_officer": False,
    "dv_floor": 100_000,
    "dv_ceiling": 5_000_000,
    "min_price": 2.0,
    "limit_mult": 1.02,
    "entry_sessions": 3,
    "hold": 60,
    "slots": 10,
    "slot_frac": 0.10,
}
VARIANTS: dict[int, dict[str, Any]] = {
    1: {},
    2: {"min_insiders": 2},
    3: {"min_insiders": 4},
    4: {"window_days": 10},
    5: {"min_value": 250_000},
    6: {"min_value": 25_000},
    7: {"need_officer": True},
    8: {"dv_ceiling": 2_000_000},
    9: {"dv_ceiling": 20_000_000},
    10: {"hold": 20},
    11: {"hold": 120},
    12: {"limit_mult": 1.00, "entry_sessions": 5},
    13: {"min_insiders": 2, "hold": 20},
    14: {"slots": 20, "slot_frac": 0.05},
    15: {"min_insiders": 2, "min_value": 250_000},
}


def variant(number: int) -> dict[str, Any]:
    return DEFAULT | VARIANTS[number]


def _days(column: str) -> pl.Expr:
    return pl.col(column).str.to_date(strict=False).dt.epoch("d")


@dataclass
class Market:
    """Everything on one grid: a row per symbol, a column per session (the IWM dates)."""

    dates: list[str]
    days: np.ndarray  # days since 1970 of each session
    symbols: list[str]
    o: np.ndarray
    h: np.ndarray
    lo: np.ndarray
    c: np.ndarray
    rc: np.ndarray
    v: np.ndarray
    has: np.ndarray
    lc: np.ndarray  # last close, carried over sessions without a bar
    run: np.ndarray  # sessions in a row without a bar, ending here
    dv: np.ndarray  # median raw close x volume over the symbol's last 60 bars
    base_ok: np.ndarray  # the universe filter except the dollar-volume ceiling
    price_bucket: np.ndarray
    dv_bucket: np.ndarray
    recent: np.ndarray  # a qualifying insider purchase became public in the last 90 days
    iwm: np.ndarray
    purchases: pl.DataFrame
    newest: str  # the newest date read from any file
    repairs: list[dict[str, Any]]  # adjustment factors moved or removed, any symbol
    factor_steps_left: int  # factor steps the raw close still does not show (expected 0)
    pools: dict[tuple[int, int, int, float], np.ndarray] = field(default_factory=dict)

    def pool(self, r: int, price_bucket: int, dv_bucket: int, ceiling: float) -> np.ndarray:
        key = (r, price_bucket, dv_bucket, ceiling)
        if key not in self.pools:
            self.pools[key] = np.flatnonzero(
                self.base_ok[:, r]
                & (self.dv[:, r] <= ceiling)
                & (self.price_bucket[:, r] == price_bucket)
                & (self.dv_bucket[:, r] == dv_bucket)
                & ~self.recent[:, r]
            )
        return self.pools[key]


def _purchases(trial: Trial, bars: pl.DataFrame) -> tuple[pl.DataFrame, str]:
    """Qualifying purchase rows (card, steps 1 to 7), oldest public day first."""
    rows = common.insider(trial)
    accepted = (
        pl.col("accepted_at").dt.convert_time_zone("America/New_York").dt.date().cast(pl.String)
    )
    newest = max(rows["filing_date"].max(), rows.select(accepted.max()).item() or "")
    officer_or_director = (pl.col("officer") | pl.col("director")) & ~(
        pl.col("ten_percent_owner") & ~pl.col("officer")
    )
    kept = (
        rows.filter(
            pl.col("form") == "4",
            pl.col("trans_code") == "P",
            pl.col("acquired_disposed") == "A",
            pl.col("price") > 0,
            pl.col("shares") > 0,
            officer_or_director,
            pl.col("security_title").str.contains(TITLE_OK),
            ~pl.col("security_title").str.contains(TITLE_BAD),
            ~pl.col("rule_10b5_1").fill_null(False),
            ~pl.col("footnotes").fill_null("").str.contains(FOOTNOTE_BAD),
        )
        .with_columns(
            symbol=pl.col("issuer_symbol").str.strip_chars().str.to_uppercase(),
            # accepted_at only ever makes a filing later: most early rows have none
            public=pl.when(accepted > pl.col("filing_date"))
            .then(accepted)
            .otherwise(pl.col("filing_date")),
        )
        .join(
            bars.select("symbol", trans_date="date", trade_close="raw_close"),
            on=["symbol", "trans_date"],
        )
        .filter((pl.col("price") / pl.col("trade_close") - 1).abs() <= 0.20)
        .sort("public", "accession", "line_sk")
        .unique(["issuer_cik", "trans_date", "shares", "price"], keep="first", maintain_order=True)
        .select(
            "issuer_cik",
            "symbol",
            "reporter_cik",
            "officer",
            public=_days("public"),
            traded=_days("trans_date"),
            value=pl.col("shares") * pl.col("price"),
        )
    )
    return kept, newest


def _unconfirmed(lj: np.ndarray, lr: np.ndarray) -> np.ndarray:
    """Factor steps over the tolerance that the raw close of the same bar does not show."""
    with np.errstate(invalid="ignore", divide="ignore"):
        return (np.abs(lj) > np.log1p(FACTOR_STEP)) & ~(lr / lj >= FACTOR_CONFIRM)


def repair_factors(bars: pl.DataFrame) -> tuple[pl.DataFrame, list[dict[str, Any]], int]:
    """The price file's wrong adjustment factors taken out of the adjusted prices, for every
    symbol alike (card, Data repair). A factor is raw_close / close. Where it steps by more than
    15% between two bars of a symbol, a real split moves the raw close by about as much on that
    bar. When the raw close does not, the matching raw move is looked for within three bars
    either side and the factor is moved to that bar (a misdated split); with no such move the
    factor is removed by rescaling every earlier adjusted price (a spin-off booked as a split, a
    factor applied twice). Raw closes and volumes are never changed. Returns the frame, the
    repaired symbol-days and the number of unconfirmed steps left (expected 0).
    Not repaired, because the file cannot show it: a real split with no factor at all, and the
    value a holder received in a spin-off."""
    bars = bars.sort("symbol", "date")
    rc, c = bars["raw_close"].to_numpy(), bars["close"].to_numpy()
    symbol, day = bars["symbol"].to_numpy(), bars["date"].to_numpy()
    at = np.arange(len(rc))
    begins = np.ones(len(rc), dtype=bool)
    begins[1:] = symbol[1:] != symbol[:-1]
    first = np.maximum.accumulate(np.where(begins, at, 0))  # the first row of each row's symbol

    def steps(close: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        lj, lr = np.zeros(len(rc)), np.zeros(len(rc))
        with np.errstate(invalid="ignore", divide="ignore"):
            lj[1:] = np.diff(np.log(rc / close))
            lr[1:] = np.diff(np.log(rc))
        lj[begins] = lr[begins] = 0.0
        return lj, lr

    lj, lr = steps(c)
    scale = np.ones(len(rc))
    taken: set[int] = set()
    repairs = []
    for k in np.flatnonzero(_unconfirmed(lj, lr)).tolist():
        near = [
            u
            for u in range(max(first[k] + 1, k - FACTOR_SEARCH), k + FACTOR_SEARCH + 1)
            if u != k
            and u < len(rc)
            and first[u] == first[k]
            and u not in taken
            and abs(lj[u]) <= np.log1p(FACTOR_STEP)
            and abs(lr[u] - lj[k]) <= FACTOR_MATCH * abs(lj[k])
        ]
        if near:  # misdated: the bars between the factor and the raw move carry the wrong factor
            u = min(near, key=lambda u: (abs(u - k), abs(lr[u] - lj[k])))
            taken.add(u)
            scale[min(k, u) : max(k, u)] *= np.exp(lj[k] if u > k else -lj[k])
        else:
            scale[first[k] : k] *= np.exp(-lj[k])
        repairs.append(
            {
                "symbol": str(symbol[k]),
                "date": str(day[k]),
                "factor_step": float(np.exp(lj[k])),
                "raw_move": float(np.exp(lr[k]) - 1),
                "action": f"moved to {day[u]}" if near else "removed",
            }
        )
    left = int(_unconfirmed(*steps(c * scale)).sum())
    fixed = bars.with_columns(
        [pl.col(name) * pl.Series(scale) for name in ("open", "high", "low", "close")]
    )
    return fixed, repairs, left


def load(trial: Trial) -> Market:
    bench = common.benchmark(trial)
    dates = bench["date"].to_list()
    days = (
        np.array([date.fromisoformat(day).toordinal() for day in dates])
        - date(1970, 1, 1).toordinal()
    )
    bars, repairs, factor_steps_left = repair_factors(common.bars(trial))
    if not set(bars["date"].unique()) <= set(dates):
        raise ValueError("a stock bar falls on a day IWM did not trade")
    symbols = sorted(bars["symbol"].unique())
    bars = bars.with_columns(  # sorted by symbol and date: each symbol's rows oldest first
        dv=(pl.col("raw_close") * pl.col("volume")).rolling_median(MIN_BARS).over("symbol")
    )
    si = bars["symbol"].replace_strict({s: i for i, s in enumerate(symbols)}, return_dtype=pl.Int64)
    ti = bars["date"].replace_strict({d: i for i, d in enumerate(dates)}, return_dtype=pl.Int64)
    si, ti = si.to_numpy(), ti.to_numpy()
    shape = (len(symbols), len(dates))

    def dense(column: str) -> np.ndarray:
        out = np.full(shape, np.nan)
        out[si, ti] = bars[column].to_numpy()
        return out

    c, rc, dv = dense("close"), dense("raw_close"), dense("dv")
    has = ~np.isnan(c)
    at = np.arange(shape[1])
    last_bar = np.maximum.accumulate(np.where(has, at, -1), axis=1)
    lc = np.where(last_bar >= 0, np.take_along_axis(c, np.maximum(last_bar, 0), axis=1), np.nan)
    count = np.cumsum(has, axis=1)
    count[:, BAR_SESSIONS:] -= count[:, :-BAR_SESSIONS].copy()
    excluded = np.zeros(shape, dtype=bool)
    index = {s: i for i, s in enumerate(symbols)}
    # kind of a reused symbol: the row with the latest `first` on or before the session
    for row in common.securities().sort("first").iter_rows(named=True):
        if row["symbol"] in index:
            start = bisect_left(dates, row["first"])
            excluded[index[row["symbol"]], start:] = row["kind"] in EXCLUDED_KINDS
    with np.errstate(invalid="ignore"):
        base_ok = (
            has
            & (count >= MIN_BARS)
            & (dv >= DEFAULT["dv_floor"])
            & (rc >= DEFAULT["min_price"])
            & ~excluded
        )
    purchases, newest = _purchases(trial, bars)
    recent = np.zeros(shape, dtype=bool)
    for s, public in zip(purchases["symbol"], purchases["public"], strict=True):
        # known from the session before the first one after the public day, for 90 days
        first = max(int(np.searchsorted(days, public, "right")) - 1, 0)
        recent[index[s], first : int(np.searchsorted(days, public + QUIET_DAYS, "right"))] = True
    return Market(
        dates=dates,
        days=days,
        symbols=symbols,
        o=dense("open"),
        h=dense("high"),
        lo=dense("low"),
        c=c,
        rc=rc,
        v=dense("volume"),
        has=has,
        lc=lc,
        run=at - last_bar,
        dv=dv,
        base_ok=base_ok,
        price_bucket=np.searchsorted(PRICE_EDGES, rc, "right"),
        dv_bucket=np.searchsorted(DV_EDGES, dv, "left"),
        recent=recent,
        iwm=bench["close"].to_numpy(),
        purchases=purchases,
        newest=max(newest, bars["date"].max(), dates[-1]),
        repairs=repairs,
        factor_steps_left=factor_steps_left,
    )


@dataclass(frozen=True)
class Signal:
    r: int  # reference session: the last one on or before the cluster day
    sym: int
    day: int  # the cluster day (public after its close), days since 1970
    insiders: int
    value: float
    price_bucket: int
    dv_bucket: int


def clusters(purchases: pl.DataFrame, p: dict[str, Any]) -> list[tuple[int, str, int, float]]:
    """(cluster day, symbol, insiders, value) for every issuer, before the universe filter."""
    out = []
    for group in purchases.partition_by("issuer_cik", maintain_order=True):
        public, traded = group["public"].to_numpy(), group["traded"].to_numpy()
        reporter, value = group["reporter_cik"].to_numpy(), group["value"].to_numpy()
        officer, symbol = group["officer"].to_numpy(), group["symbol"].to_list()
        last = None
        for day in np.unique(public):
            if last is not None and day - last <= QUIET_DAYS:
                continue
            window = (public <= day) & (traded >= day - p["window_days"]) & (traded <= day)
            insiders = len(set(reporter[window].tolist()))
            total = float(value[window].sum())
            if insiders < p["min_insiders"] or total < p["min_value"]:
                continue
            if p["need_officer"] and not officer[window].any():
                continue
            # the symbol typed on the window's newest filing
            out.append((int(day), symbol[int(np.flatnonzero(window)[-1])], insiders, total))
            last = day
    return out


def signals(m: Market, p: dict[str, Any], start: int, end: int) -> list[Signal]:
    """Clusters that pass the universe filter at their reference session, in trading order."""
    index = {s: i for i, s in enumerate(m.symbols)}
    out = []
    for day, symbol, insiders, value in clusters(m.purchases, p):
        r = int(np.searchsorted(m.days, day, "right")) - 1
        s = index[symbol]
        # r < end: an order needs a later session to rest on
        if start <= r < end and m.base_ok[s, r] and m.dv[s, r] <= p["dv_ceiling"]:
            bucket = int(m.price_bucket[s, r]), int(m.dv_bucket[s, r])
            out.append(Signal(r, s, day, insiders, value, *bucket))
    return sorted(out, key=lambda g: (g.r, -g.insiders, -g.value, m.symbols[g.sym]))


class Trade:
    __slots__ = (
        "buys",
        "closed",
        "cost",
        "first",
        "free_at",
        "last",
        "limit",
        "mark",
        "ordered",
        "proceeds",
        "r",
        "ratio",
        "rests_to",
        "sells",
        "signal",
        "sym",
    )

    def held(self, t: int) -> int:
        if self.closed is not None and self.closed[0] <= t:
            return 0
        return sum(n for at, n, _ in self.buys if at <= t) - sum(
            n for at, n, _ in self.sells if at <= t
        )

    @property
    def net(self) -> float:
        return (self.proceeds + self.mark) / self.cost - 1


def sim_trade(
    m: Market,
    s: int,
    r: int,
    shares: int,
    p: dict[str, Any],
    end: int,
    *,
    cost: float,
    part: float,
    slip: Any,
    haircut: float,
) -> Trade:
    """One order through its life. Prices are adjusted; a share is worth ``ratio`` adjusted
    shares, so the count is in the raw shares of session ``r``.
    shortcut: a split while held leaves the volume cap on the old share count, upgrade if a
    larger account makes the cap bind."""
    tr = Trade()
    tr.sym, tr.r, tr.ordered, tr.signal = s, r, shares, None
    tr.ratio = ratio = m.rc[s, r] / m.c[s, r]
    tr.limit = limit = p["limit_mult"] * m.c[s, r]
    tr.buys, tr.sells, tr.closed = [], [], None
    tr.cost = tr.proceeds = tr.mark = 0.0
    tr.rests_to = r + p["entry_sessions"]
    left = shares
    for t in range(r + 1, min(tr.rests_to, end) + 1):
        if not m.has[s, t]:
            continue
        opened = m.o[s, t]
        n, price = buy_limit_fill(
            limit, open=opened, low=m.lo[s, t], volume=m.v[s, t], shares=left, participation=part
        )
        if n:
            if opened <= limit:
                price = min(opened * (1 + slip()), limit)
            tr.buys.append((t, n, float(price)))
            tr.cost += n * price * ratio * (1 + cost)
            left -= n
            if not left:
                break
    if not tr.buys:
        tr.first = tr.last = None
        tr.free_at = tr.rests_to
        return tr
    tr.first = first = tr.buys[0][0]
    held = shares - left
    gaps = np.flatnonzero(m.run[s, first + 1 : end + 1] == GAP)
    gone = first + 1 + int(gaps[0]) if gaps.size else None
    t = first + p["hold"]
    while held and t <= end and (gone is None or t < gone):
        if m.has[s, t]:
            floor_price = SELL_LIMIT * m.lc[s, t - 1]
            opened = m.o[s, t]
            n, price = sell_limit_fill(
                floor_price,
                open=opened,
                high=m.h[s, t],
                volume=m.v[s, t],
                shares=held,
                participation=part,
            )
            if n:
                if opened >= floor_price:
                    price = opened * (1 - slip())
                tr.sells.append((t, n, float(price)))
                tr.proceeds += n * price * ratio * (1 - cost)
                held -= n
        t += 1
    if not held:
        tr.last = tr.free_at = tr.sells[-1][0]
    elif gone is not None:  # bars ended: last close less the haircut, cash on the fifth session
        tr.closed = (gone, held * ratio * m.lc[s, gone] * (1 - haircut))
        tr.proceeds += tr.closed[1]
        tr.last = tr.free_at = gone
    else:  # still held on the last day: marked at the last close
        tr.mark = held * ratio * m.lc[s, end]
        tr.last, tr.free_at = end, inf
    return tr


def run_account(
    m: Market,
    sigs: list[Signal],
    p: dict[str, Any],
    start: int,
    end: int,
    *,
    cost: float = COST_PER_SIDE,
    part: float = PARTICIPATION,
    slip: Any = lambda: OPEN_SLIP,
    haircut: float = HAIRCUT,
    park: bool = True,
    pick: Any = None,
    missed: np.ndarray | None = None,
    curve: bool = False,
) -> dict[str, Any]:
    """The account from the close of ``start`` to the close of ``end``. A trade's fills depend
    only on its own bars once its size is set, so each is simulated when its order is placed and
    its cash is booked on the fill days; sizing and slots read nothing after session ``r``."""
    cash, parked = ACCOUNT, 0
    flows: dict[int, float] = {start: 0.0}
    due = [start]
    steps: list[tuple[int, int, float]] = []
    active: list[Trade] = []
    trades: list[Trade] = []
    worst_cash = 0.0

    def settle(upto: int) -> None:
        nonlocal cash, parked, worst_cash
        while due and due[0] <= upto:
            t = heappop(due)
            cash += flows.pop(t)
            price = m.iwm[t]
            if park and cash < 0:  # IWM always trades at 10 bps a side, whatever the stock cost
                n = min(parked, ceil(-cash / (price * (1 - COST_PER_SIDE))))
                parked, cash = parked - n, cash + n * price * (1 - COST_PER_SIDE)
            elif park:
                n = floor(cash / (price * (1 + COST_PER_SIDE)))
                parked, cash = parked + n, cash - n * price * (1 + COST_PER_SIDE)
            worst_cash = min(worst_cash, cash)
            steps.append((t, parked, cash))

    for i, sig in enumerate(sigs):
        if missed is not None and missed[i]:
            continue
        r = sig.r
        settle(r)
        active = [tr for tr in active if tr.free_at > r]
        if len(active) >= p["slots"]:
            continue
        names = {tr.sym for tr in active}
        s = sig.sym if pick is None else pick(i, sig, names)
        if s is None or s in names:
            continue
        equity = cash + parked * m.iwm[r]
        resting = 0.0
        for tr in active:
            held = tr.held(r)
            equity += held * tr.ratio * m.lc[tr.sym, r]
            if r < tr.rests_to:
                resting += (tr.ordered - held) * tr.limit * tr.ratio * (1 + cost)
        shares = floor(p["slot_frac"] * equity / m.rc[s, r])
        # long only: an order never exceeds what the account could pay at its limit
        funds = cash + (parked * m.iwm[r] * (1 - COST_PER_SIDE) if park else 0.0) - resting
        shares = min(shares, floor(funds / (p["limit_mult"] * m.rc[s, r] * (1 + cost))))
        if shares <= 0:
            continue
        tr = sim_trade(m, s, r, shares, p, end, cost=cost, part=part, slip=slip, haircut=haircut)
        tr.signal = sig
        assert not tr.buys or m.days[tr.first] > sig.day, "a fill on or before its signal day"
        booked = [(t, -n * price * tr.ratio * (1 + cost)) for t, n, price in tr.buys]
        booked += [(t, n * price * tr.ratio * (1 - cost)) for t, n, price in tr.sells]
        if tr.closed is not None:
            booked.append(tr.closed)
        for t, amount in booked:
            if t not in flows:
                flows[t] = 0.0
                heappush(due, t)
            flows[t] += amount
        active.append(tr)
        trades.append(tr)
    settle(end)
    filled = [tr for tr in trades if tr.buys]
    final = cash + parked * m.iwm[end] + sum(tr.mark for tr in filled)
    years = (m.days[end] - m.days[start]) / 365.25
    annual = (final / ACCOUNT) ** (1 / years) - 1
    iwm_annual = (m.iwm[end] / m.iwm[start]) ** (1 / years) - 1
    out = {
        "orders": len(trades),
        "trades": len(filled),
        "net_return": final / ACCOUNT - 1,
        "net_return_per_year": annual,
        "iwm_return": m.iwm[end] / m.iwm[start] - 1,
        "iwm_return_per_year": iwm_annual,
        "excess": 100 * (annual - iwm_annual),  # points a year
        "worst_cash": worst_cash,
        "filled": filled,
    }
    if curve:
        equity = np.zeros(end - start + 1)
        for at, shares_parked, money in steps:  # steps are in session order; later ones overwrite
            equity[at - start :] = money + shares_parked * m.iwm[at : end + 1]
        for tr in filled:
            held = np.zeros(end - tr.first + 1)
            for t, n, _ in tr.buys:
                held[t - tr.first :] += n
            for t, n, _ in tr.sells:
                held[t - tr.first :] -= n
            if tr.closed is not None:
                held[tr.closed[0] - tr.first :] = 0
            equity[tr.first - start :] += held * tr.ratio * m.lc[tr.sym, tr.first : end + 1]
        out["curve"] = equity
    return out


def placebo_pick(m: Market, p: dict[str, Any], draws: np.ndarray) -> Any:
    """A random stock from the signal's own bucket on its reference session (card, Placebo)."""

    def pick(i: int, sig: Signal, names: set[int]) -> int | None:
        pool = m.pool(sig.r, sig.price_bucket, sig.dv_bucket, p["dv_ceiling"])
        pool = pool[pool != sig.sym]
        if names:
            pool = pool[~np.isin(pool, list(names))]
        return int(pool[int(draws[i] * len(pool))]) if len(pool) else None

    return pick


def trade_stats(m: Market, trades: list[Trade]) -> dict[str, Any]:
    """Each trade's net return less IWM's from its first fill day to its last exit day."""
    if not trades:
        return {"n": 0, "mean": 0.0, "median": 0.0, "share_above_zero": 0.0, "t_by_month": 0.0}
    excess = np.array([tr.net - (m.iwm[tr.last] / m.iwm[tr.first] - 1) for tr in trades])
    months: dict[str, list[float]] = {}
    for tr, value in zip(trades, excess, strict=True):
        months.setdefault(m.dates[tr.first][:7], []).append(float(value))
    monthly = np.array([np.mean(values) for values in months.values()])
    spread = monthly.std(ddof=1) if len(monthly) > 1 else 0.0
    return {
        "n": len(trades),
        "mean": float(excess.mean()),
        "median": float(np.median(excess)),
        "share_above_zero": float((excess > 0).mean()),
        # the monthly means are the observations: trades entered in one month share their market
        "t_by_month": float(monthly.mean() / (spread / len(monthly) ** 0.5)) if spread else 0.0,
    }


def all_signals(
    m: Market, sigs: list[Signal], p: dict[str, Any], end: int, cost: float
) -> list[Trade]:
    """Every signal as its own $3,000 trade through the same fill rules, slots ignored."""
    out = []
    for sig in sigs:
        tr = sim_trade(
            m,
            sig.sym,
            sig.r,
            floor(SIGNAL_DOLLARS / m.rc[sig.sym, sig.r]),
            p,
            end,
            cost=cost,
            part=PARTICIPATION,
            slip=lambda: OPEN_SLIP,
            haircut=HAIRCUT,
        )
        if tr.buys:
            out.append(tr)
    return out


def _numbers(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if k not in ("filled", "curve")}


def placebo_excess(
    m: Market, sigs: list[Signal], p: dict[str, Any], start: int, end: int, **how: Any
) -> list[float]:
    """The excess over IWM of each of the 200 placebo accounts."""
    out = []
    for seed in PLACEBO_SEEDS:
        draws = np.random.default_rng(seed).random(len(sigs))
        pick = placebo_pick(m, p, draws)
        out.append(run_account(m, sigs, p, start, end, pick=pick, **how)["excess"])
    return out


def evaluate(m: Market, p: dict[str, Any], start: int, end: int) -> dict[str, Any]:
    """The base account, its 200 placebo accounts and the all-signals table for one variant."""
    sigs = signals(m, p, start, end)
    base = run_account(m, sigs, p, start, end)
    placebo = placebo_excess(m, sigs, p, start, end)
    everything = all_signals(m, sigs, p, end, COST_PER_SIDE)
    return {
        "params": p,
        "first_close": m.dates[start],
        "last_close": m.dates[end],
        "signals": len(sigs),
        "signals_by_year": _by_year(m.dates[g.r][:4] for g in sigs),
        **_numbers(base),
        "placebo_share": float(np.mean(np.array(placebo) < base["excess"])),
        "placebo_excess_median": float(np.median(placebo)),
        "account_trade_excess": trade_stats(m, base["filled"]),
        "all_signal_trade_excess": trade_stats(m, everything),
        "placebo_excess": placebo,
    }


def _by_year(years: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for year in years:
        out[year] = out.get(year, 0) + 1
    return dict(sorted(out.items()))


def _worst_drop(curve: np.ndarray) -> float:
    return float((curve / np.maximum.accumulate(curve) - 1).min())


def details(m: Market, p: dict[str, Any], start: int, end: int) -> dict[str, Any]:
    """What the card reports beside the base result of the chosen or frozen variant."""
    sigs = signals(m, p, start, end)
    base = run_account(m, sigs, p, start, end, curve=True)
    curve, iwm = base["curve"], m.iwm[start : end + 1]
    by_year = []
    for year in sorted({day[:4] for day in m.dates[start : end + 1]}):
        last = max(t for t in range(start, end + 1) if m.dates[t][:4] == year) - start
        first = max(min(t for t in range(start, end + 1) if m.dates[t][:4] == year) - start - 1, 0)
        account = curve[last] / (curve[first] if first else ACCOUNT) - 1
        index = iwm[last] / iwm[first] - 1
        by_year.append(
            {
                "year": year,
                "account": float(account),
                "iwm": float(index),
                "excess": float(account - index),
                "trades_entered": sum(m.dates[tr.first][:4] == year for tr in base["filled"]),
            }
        )
    paired = []
    for seed in PAIRED_SEEDS:
        rng = np.random.default_rng(seed)
        part = PAIRED_PARTICIPATION[int(rng.integers(len(PAIRED_PARTICIPATION)))]
        missed = rng.random(len(sigs)) < MISSED
        draws = rng.random(len(sigs))
        runs = []
        for stream, pick in ((1, None), (2, placebo_pick(m, p, draws))):
            slips = np.random.default_rng([seed, stream])
            runs.append(
                run_account(
                    m,
                    sigs,
                    p,
                    start,
                    end,
                    part=part,
                    slip=lambda slips=slips: slips.uniform(*SLIP_RANGE),
                    missed=missed,
                    pick=pick,
                )["excess"]
            )
        paired.append(
            {"seed": seed, "participation": part, "excess": runs[0], "placebo_excess": runs[1]}
        )
    excess = [row["excess"] for row in paired]
    # The 30% bars-end haircut falls almost only on placebos (insiders cannot buy into a pending
    # deal), so the placebo share is also reported with base and placebos both at 0% and 100%.
    haircuts = {}
    for label, haircut in (("0%", 0.0), ("100%", 1.0)):
        own = run_account(m, sigs, p, start, end, haircut=haircut)["excess"]
        others = np.array(placebo_excess(m, sigs, p, start, end, haircut=haircut))
        haircuts[label] = {
            "excess": own,
            "placebo_share": float(np.mean(others < own)),
            "placebo_excess_median": float(np.median(others)),
        }
    trades = []
    for tr in base["filled"]:
        index = m.iwm[tr.last] / m.iwm[tr.first] - 1
        # the day to look at first when checking a trade for a price-file fault
        moves = np.diff(np.log(m.lc[tr.sym, tr.first : tr.last + 1]))
        big = int(np.abs(moves).argmax()) if moves.size else None
        trades.append(
            {
                "symbol": m.symbols[tr.sym],
                "signal_day": date.fromordinal(
                    tr.signal.day + date(1970, 1, 1).toordinal()
                ).isoformat(),
                "signal_time": "after the close of signal_day",
                "reference_session": m.dates[tr.r],
                "order_day": m.dates[tr.r + 1],
                "insiders": tr.signal.insiders,
                "cluster_value": tr.signal.value,
                "shares_ordered": tr.ordered,
                "limit": float(tr.limit),
                "raw_per_adjusted": float(tr.ratio),  # dollars paid = shares x price x this
                "fills": [[m.dates[t], n, price] for t, n, price in tr.buys],
                "fill_day": m.dates[tr.first],
                "fill_price": tr.buys[0][2],
                "exits": [[m.dates[t], n, price] for t, n, price in tr.sells],
                "bars_ended": None if tr.closed is None else m.dates[tr.closed[0]],
                "open_at_end": tr.mark > 0,
                "last_day": m.dates[tr.last],
                "net_return": float(tr.net),
                "iwm_return": float(index),
                "excess": float(tr.net - index),
                "largest_day_move": None
                if big is None
                else [m.dates[tr.first + 1 + big], float(np.expm1(moves[big]))],
            }
        )
    return {
        "excess_at_50_bps": run_account(m, sigs, p, start, end, cost=GUARD_COST)["excess"],
        "bars_end_haircut": haircuts,
        "idle_cash_as_cash": _numbers(run_account(m, sigs, p, start, end, park=False)),
        "all_signal_trade_excess_at_50_bps": trade_stats(
            m, all_signals(m, sigs, p, end, GUARD_COST)
        ),
        "bars_ended_trades": sum(tr.closed is not None for tr in base["filled"]),
        "worst_drop": _worst_drop(curve),
        "iwm_worst_drop": _worst_drop(iwm),
        "by_year": by_year,
        "paired_histories": {
            "median_excess": median(excess),
            "worst_excess": min(excess),
            "share_ahead_of_iwm": sum(x > 0 for x in excess) / len(excess),
            "share_ahead_of_paired_placebo": sum(
                row["excess"] > row["placebo_excess"] for row in paired
            )
            / len(paired),
            "histories": paired,
        },
        "trade_list": trades,
    }


def choose(rows: dict[int, dict[str, Any]]) -> int:
    """The card's selection rule: the default unless an eligible challenger beats it on placebo
    share by 10 points, on account excess and on mean all-signal trade excess."""
    default = rows[1]
    better = [
        number
        for number, row in rows.items()
        if number != 1
        and row["trades"] >= MIN_TUNE_TRADES
        and row["placebo_share"] - default["placebo_share"] >= 0.10 - 1e-9
        and row["excess"] > default["excess"]
        and row["all_signal_trade_excess"]["mean"] > default["all_signal_trade_excess"]["mean"]
    ]
    return min(
        better,
        key=lambda n: (
            -rows[n]["placebo_share"],
            -rows[n]["all_signal_trade_excess"]["mean"],
            n,
        ),
        default=1,
    )


def _window(m: Market, first: date, last: date) -> tuple[int, int]:
    return bisect_left(m.dates, first.isoformat()), bisect_left(m.dates, last.isoformat() + "~") - 1


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def _tier(share: float) -> int:
    return (share >= SHADOW) + (share >= PASS)


def tune(trial: Trial) -> dict[str, Any]:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(f"{trial.name} is past tuning (state {trial.state})")
    m = load(trial)
    assert m.newest <= dev_end.isoformat(), f"tuning read {m.newest}, after {dev_end}"
    assert not m.factor_steps_left, f"{m.factor_steps_left} factor steps left unconfirmed"
    start, end = _window(m, date(2016, 1, 1), dev_end)
    rows = {}
    for number in VARIANTS:
        p = variant(number)
        rows[number] = row = {"variant": number, **evaluate(m, p, start, end)}
        mean = row["all_signal_trade_excess"]["mean"]
        trial.tune(
            p,
            note=f"variant {number}: {row['trades']} trades, excess {row['excess']:+.2f} pts/yr, "
            f"ahead of {row['placebo_share']:.0%} of placebos, all-signal mean {mean:+.2%}",
        )
        print(
            f"{number:>2} signals {row['signals']:>4} trades {row['trades']:>4} "
            f"net {row['net_return']:+7.1%} iwm {row['iwm_return']:+7.1%} "
            f"excess {row['excess']:+6.2f} placebos {row['placebo_share']:4.0%} "
            f"all-signal {mean:+.2%} (n {row['all_signal_trade_excess']['n']})",
            flush=True,
        )
    chosen = choose(rows)
    gate = rows[chosen]["excess"] > 0 and rows[chosen]["placebo_share"] >= SHADOW
    out = {
        "trial": NAME,
        "newest_date_read": m.newest,
        "qualifying_purchases": m.purchases.height,
        "factor_repairs": m.repairs,
        "chosen_variant": chosen,
        "chosen_params": variant(chosen),
        "gate": "chosen variant: excess over IWM > 0 and ahead of 70% of its 200 placebos",
        "gate_met": bool(gate),
        "variants": list(rows.values()),
        "chosen_details": details(m, variant(chosen), start, end),
    }
    _write("tune.json", out)
    print(f"chosen variant {chosen}; tuning gate {'met' if gate else 'NOT met: ended in tuning'}")
    return out


def judge(trial: Trial) -> None:
    tuned = json.loads((OUT / "tune.json").read_text())
    if not tuned["gate_met"]:
        raise SystemExit("the tuning gate is not met: the trial ended in tuning, nothing is frozen")
    p = variant(tuned["chosen_variant"])
    if trial.state == "open":  # a judge run that died after its freeze: finish that block
        first, last = trial.open_window
    else:
        first, last = trial.freeze(p)
    m = load(trial)
    start, end = _window(m, first, last)
    row = evaluate(m, p, start, end)
    more = details(m, p, start, end)
    extra_ok = bool(
        row["trades"] >= MIN_JUDGE_TRADES
        and row["all_signal_trade_excess"]["mean"] > 0
        and more["excess_at_50_bps"] > 0
    )
    share_0 = more["bars_end_haircut"]["0%"]["placebo_share"]
    payload = {
        "trial": NAME,
        "variant": tuned["chosen_variant"],
        "window": [first.isoformat(), last.isoformat()],
        "newest_date_read": m.newest,
        "result": None,
        "extra_ok": extra_ok,
        # the verdict must say so when the 0% haircut puts the share across the 70% or 90% mark
        "haircut_0_crosses_a_mark": _tier(share_0) != _tier(row["placebo_share"]),
        "factor_steps_left": m.factor_steps_left,
        "factor_repairs": m.repairs,
        **row,
        **more,
    }
    _write("judge.json", payload)  # before the record, so a failed write leaves the block open
    payload["result"] = result = trial.record(
        params=p,
        excess=row["excess"],
        placebo_share=row["placebo_share"],
        extra_ok=extra_ok,
        note=f"variant {tuned['chosen_variant']}: {row['trades']} trades, "
        f"excess at 50 bps {more['excess_at_50_bps']:+.2f}",
    )
    _write("judge.json", payload)
    print(
        f"{result}: excess {row['excess']:+.2f} pts/yr, ahead of {row['placebo_share']:.0%} of "
        f"placebos ({share_0:.0%} with the bars-end haircut at 0%), {row['trades']} trades, "
        f"extra_ok {extra_ok}"
    )


def open_trial() -> Trial:
    try:
        return Trial(NAME, common.LEDGER)
    except ValueError:
        return Trial.register(
            NAME,
            common.LEDGER,
            question=QUESTION,
            benchmark=BENCHMARK,
            pass_mark=PASS_MARK,
            protocol="small-cap",
            max_variants=MAX_VARIANTS,
        )


if __name__ == "__main__":
    stage = {"tune": tune, "judge": judge}.get(sys.argv[1] if len(sys.argv) == 2 else "")
    if stage is None:
        raise SystemExit("usage: python -m trials.insider_cluster_thin.run tune|judge")
    stage(open_trial())
