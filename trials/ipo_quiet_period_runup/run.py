"""ipo_quiet_period_runup: buy a new US IPO in the week before its underwriters' analysts start
coverage (about 25 calendar days after listing) and sell at the close of that day.

The rule, its twelve tuning variants, the choice rule, the tuning gate and the pass mark are fixed
in ``card.md`` (written 2026-12-17 before any run); this script implements that card.

Rule (default): an IPO is a symbol whose first bar is on or after 2016-02-01 and whose name
matches a 424B4 or 424B1 prospectus filed from 4 days before to 7 days after that bar. E is the
first session on or after listing + 25 calendar days. If at the close of E-6 the stock is at $5 or
more and has traded a median of $1,000,000 a day, rest a buy limit at that close on E-5 for 10% of
the account, the remainder at the close of E-5 on E-4, then cancel; sell at the close of E. Idle
cash sits in IWM. $30,000, long only, whole shares, ten slots.

Pass mark: 2020-25 after costs: account excess over IWM > 0 with idle cash in IWM; beats 90% of
200 same-stock random-timing placebos and 90% of 200 same-day same-bucket placebos = pass, 70% =
shadow candidate; needs 100+ filled trades, mean all-signal trade excess over IWM > 0 at 10 and
at 50 bps a side and with the best 1% of trades removed, and ahead of IWM in 4 of 6 years.

Tuning gate: the chosen variant on 2016-19 must have excess > 0 and beat 70% of each placebo
family, or the trial ends in tuning and 2020-25 is never read.

    uv run python -m trials.ipo_quiet_period_runup.run checks   (counts and fills, no returns)
    uv run python -m trials.ipo_quiet_period_runup.run tune
    uv run python -m trials.ipo_quiet_period_runup.run judge
"""

from __future__ import annotations

import gzip
import json
import random
import re
import sys
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from heapq import heappop, heappush
from math import ceil, floor, inf
from pathlib import Path
from statistics import median
from typing import Any, NamedTuple

import numpy as np
import polars as pl

from quant_research.backtesting.limit_fills import COST_PER_SIDE, buy_limit_fill
from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common
from trials.insider_cluster_thin.run import repair_factors

NAME = "ipo-quiet-period-runup"
OUT = common.OUT / "ipo_quiet_period_runup"
IDX = Path("/data/contextual/artifacts/alpha-2026-11-10/tender/idx")
QUESTION = (
    "Underwriters' analysts start coverage of a US IPO about 25 calendar days after it lists, "
    "nearly always with buy ratings. Does buying a new IPO with a resting limit order in the "
    "week before that day and selling at the close of that day beat IWM, the same stocks bought "
    "at random times in their first three months, and random seasoned stocks bought on the same "
    "days, after costs, on a $30,000 long-only account?"
)
BENCHMARK = "IWM bought on the first session and held over the same days; idle cash parked in IWM"
PASS_MARK = (
    "2020-25 after costs: account excess over IWM > 0 with idle cash in IWM; beats 90% of 200 "
    "same-stock random-timing placebos and 90% of 200 same-day same-bucket placebos = pass, 70% "
    "= shadow candidate; needs 100+ filled trades, mean all-signal trade excess over IWM > 0 at "
    "10 and at 50 bps a side and with the best 1% of trades removed, and ahead of IWM in 4 of 6 "
    "years"
)
MAX_VARIANTS = 12

ACCOUNT = 30_000.0
SLOTS, SLOT_FRAC = 10, 0.10
SIGNAL_DOLLARS = 3_000.0  # the all-signals table: every signal, slots ignored
SLIP = 0.005  # a buy filled at the open pays this over it; a closing sale receives this less
SLIP_RANGE = (0.003, 0.007)
HAIRCUT = 0.30  # bars end while held
GAP = 5  # sessions without a bar before a held name is closed
MIN_LISTING = "2016-02-01"
FIRST_WEEK_END = "2016-01-08"
QUIET_DAYS = 25
MIN_PRICE = 5.0
MATCH_DAYS = (-4, 7)  # prospectus day less the first bar's day
FORMS = ("424B4", "424B1")
KINDS = {"common", "unknown", "depositary"}
BAD_NAME = re.compile(r"ACQUISITION|WARRANT| UNIT| RIGHT|MERGER")
LINE = re.compile(r"^(\S+)\s+(.*?)\s+(\d+)\s+(\d{4}-\d{2}-\d{2})\s+(edgar\S*)")
CUT = re.compile(
    r" COMMON| CLASS | ORDINARY| AMERICAN DEPOSIT| - |/[A-Z]{2}/?$| DEPOSITARY| SHARES"
)
STOP = {
    "INC",
    "CORP",
    "CORPORATION",
    "LTD",
    "LIMITED",
    "CO",
    "COMPANY",
    "PLC",
    "SA",
    "NV",
    "LP",
    "LLC",
    "HOLDINGS",
    "HOLDING",
    "GROUP",
    "THE",
    "AG",
    "SE",
}
PRICE_EDGES = (5.0, 15.0, 40.0)  # buckets: $5 to $15, $15 to $40, $40 and over
DV_EDGES = (1e6, 5e6, 25e6)  # buckets: $1 to $5 million, $5 to $25 million, $25 million and over
SEASONED = 120  # sessions since its first bar before a stock may stand in as a bucket placebo
TIMING_SEEDS = range(1000, 1200)
BUCKET_SEEDS = range(2000, 2200)
PAIRED_SEEDS = range(40)
PARTICIPATION = 0.05
PAIRED_PARTICIPATION = (0.025, 0.05, 0.10)
MISSED = 0.10
MIN_TUNE_TRADES, MIN_JUDGE_TRADES, MIN_YEARS_AHEAD = 80, 100, 4
GUARD_COST = 0.005
HAND_SEED = 20261217

# Keys and values are hashed into the ledger: changing them would use up tuning variants.
DEFAULT: dict[str, Any] = {
    "entry": 5,  # first entry session is E - entry, the second E - entry + 1
    "exit": 0,  # sold at the close of E + exit
    "dv_floor": 1_000_000,
    "first_day_winners": False,
}
VARIANTS: dict[int, dict[str, Any]] = {
    1: {},
    2: {"entry": 7},
    3: {"entry": 3},
    4: {"exit": -1},
    5: {"exit": 1},
    6: {"dv_floor": 5_000_000},
    7: {"first_day_winners": True},
    8: {"entry": 3, "exit": -1},
    9: {"entry": 7, "exit": 1},
    10: {"dv_floor": 5_000_000, "first_day_winners": True},
    11: {"dv_floor": 5_000_000, "entry": 7},
    12: {"dv_floor": 5_000_000, "exit": -1},
}
PARENTS = {8: (3, 4), 9: (2, 5), 10: (6, 7), 11: (6, 2), 12: (6, 4)}


def variant(number: int) -> dict[str, Any]:
    return DEFAULT | VARIANTS[number]


def key(name: str) -> str:
    """The name key of the card (step 4), for the price file's names and EDGAR's alike."""
    name = re.sub(r"[^A-Z0-9 ]", "", CUT.split(name.upper())[0])
    return "".join([word for word in name.split() if word not in STOP][:3])


class Ipo(NamedTuple):
    sym: int
    symbol: str
    first: int  # session of the first bar (the listing day L)
    listed: str
    kind: str
    name: str
    filed: str
    cik: str
    form: str
    company: str  # EDGAR's name
    path: str  # the prospectus on EDGAR


class Signal(NamedTuple):
    r: int  # reference session: the one before the first entry session
    x: int  # exit session
    sym: int
    e: int  # the true event session, also on a timing placebo
    dv: float  # median raw close x volume over the bars after the first, up to the rule's r
    pb: int
    db: int
    ipo: int


@dataclass
class Market:
    """Everything on one grid: a row per symbol, a column per session (the IWM dates)."""

    dates: list[str]
    symbols: list[str]
    o: np.ndarray
    h: np.ndarray
    lo: np.ndarray
    c: np.ndarray
    rc: np.ndarray
    v: np.ndarray
    iwm: np.ndarray
    pb: np.ndarray  # price bucket of the raw close, -1 under $5
    db: np.ndarray  # bucket of the median raw close x volume of the last 20 bars, -1 if none
    kind_ok: np.ndarray  # per symbol: every securities() row has a kind the rule accepts
    has: np.ndarray = field(init=False)
    lc: np.ndarray = field(init=False)  # last close, carried over sessions without a bar
    lrc: np.ndarray = field(init=False)  # last raw close, carried the same way
    run: np.ndarray = field(init=False)  # sessions in a row without a bar, ending here
    first: np.ndarray = field(init=False)  # session of each symbol's first bar
    old: np.ndarray = field(init=False)  # first bar in the file's first week
    ipos: list[Ipo] = field(default_factory=list)
    funnel: dict[str, int] = field(default_factory=dict)
    misses: list[tuple[int, str]] = field(default_factory=list)  # new symbols with no match
    newest: str = ""  # the newest date read from any file
    repairs: list[dict[str, Any]] = field(default_factory=list)
    factor_steps_left: int = 0
    pools: dict[tuple[int, int, int], np.ndarray] = field(default_factory=dict)
    spans: dict[int, tuple[int, int] | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.has = ~np.isnan(self.c)
        at = np.arange(self.c.shape[1])
        last = np.maximum.accumulate(np.where(self.has, at, -1), axis=1)
        seen, last0 = last >= 0, np.maximum(last, 0)
        self.lc = np.where(seen, np.take_along_axis(self.c, last0, axis=1), np.nan)
        self.lrc = np.where(seen, np.take_along_axis(self.rc, last0, axis=1), np.nan)
        self.run = (at - last).astype(np.int32)
        self.first = self.has.argmax(axis=1)
        self.old = np.array([self.dates[f] <= FIRST_WEEK_END for f in self.first])

    def pool(self, r: int, pb: int, db: int) -> np.ndarray:
        """Seasoned stocks of one bucket with a bar on session ``r`` (card, bucket placebo)."""
        if (r, pb, db) not in self.pools:
            self.pools[r, pb, db] = np.flatnonzero(
                self.has[:, r]
                & self.kind_ok
                & (self.old | (r - self.first >= SEASONED))
                & (self.pb[:, r] == pb)
                & (self.db[:, r] == db)
            )
        return self.pools[r, pb, db]

    def span(self, s: int, end: int) -> tuple[int, int] | None:
        """Sessions of the stock's 4th bar and of its 61st (card, timing placebo). With fewer
        than 61 bars in view the upper end is 60 sessions after the first bar, not the last bar,
        so the draw does not know when the bars stop."""
        if s not in self.spans:
            bars = np.flatnonzero(self.has[s, : end + 1])
            upper = int(bars[60]) if len(bars) > 60 else min(int(bars[0]) + 60, end)
            self.spans[s] = (int(bars[3]), upper) if len(bars) > 3 else None
        return self.spans[s]


def _bucket(edges: tuple[float, ...], values: np.ndarray) -> np.ndarray:
    # NaN sorts last, so it must be sent to -1 by hand
    return np.where(np.isnan(values), -1, np.searchsorted(edges, values, "right") - 1).astype(
        np.int8
    )


def prospectuses(visible_end: date) -> dict[str, list[tuple[str, str, str, str, str]]]:
    """name key -> (filed, cik, form, company, path) of every 424B4 and 424B1 filed by
    ``visible_end``. Quarter files that start after it are never opened, nor is any of 2026."""
    out: dict[str, list[tuple[str, str, str, str, str]]] = {}
    for path in sorted(IDX.glob("*.gz")):
        year, quarter = int(path.name[:4]), int(path.name[5])
        if year >= 2026 or date(year, 3 * quarter - 2, 1) > visible_end:
            continue
        with gzip.open(path, "rt", errors="ignore") as handle:
            for line in handle:
                found = LINE.match(line) if line.startswith("424B") else None
                if not found or found.group(1) not in FORMS:
                    continue
                form, company, cik, filed, where = found.groups()
                if filed <= visible_end.isoformat() and key(company):
                    out.setdefault(key(company), []).append((filed, cik, form, company, where))
    return out


def load(trial: Trial) -> Market:
    bench = common.benchmark(trial)
    dates = bench["date"].to_list()
    bars, repairs, factor_steps_left = repair_factors(common.bars(trial))
    if not set(bars["date"].unique()) <= set(dates):
        raise ValueError("a stock bar falls on a day IWM did not trade")
    symbols = sorted(bars["symbol"].unique())
    bars = bars.with_columns(  # sorted by symbol and date: each symbol's rows oldest first
        dv=(pl.col("raw_close") * pl.col("volume")).rolling_median(20).over("symbol")
    )
    index = {s: i for i, s in enumerate(symbols)}
    si = bars["symbol"].replace_strict(index, return_dtype=pl.Int64).to_numpy()
    ti = (
        bars["date"]
        .replace_strict({d: i for i, d in enumerate(dates)}, return_dtype=pl.Int64)
        .to_numpy()
    )

    def dense(column: str) -> np.ndarray:
        out = np.full((len(symbols), len(dates)), np.nan)
        out[si, ti] = bars[column].to_numpy()
        return out

    # securities(): only symbol, kind and name; first, last and bars describe the file to 2025
    names: dict[str, list[tuple[str, str]]] = {}
    for symbol, kind, name in common.securities().select("symbol", "kind", "name").iter_rows():
        names.setdefault(symbol, []).append((kind, name or ""))
    rc = dense("raw_close")
    m = Market(
        dates=dates,
        symbols=symbols,
        o=dense("open"),
        h=dense("high"),
        lo=dense("low"),
        c=dense("close"),
        rc=rc,
        v=dense("volume"),
        iwm=bench["close"].to_numpy(),
        pb=_bucket(PRICE_EDGES, rc),
        db=_bucket(DV_EDGES, dense("dv")),
        kind_ok=np.array(
            [s in names and all(kind in KINDS for kind, _ in names[s]) for s in symbols]
        ),
        repairs=repairs,
        factor_steps_left=factor_steps_left,
    )
    pros = prospectuses(trial.visible_end)
    funnel: Counter[str] = Counter(symbols=len(symbols))
    for s, symbol in enumerate(symbols):
        f = int(m.first[s])
        listed = dates[f]
        if f == 0:
            continue
        funnel["first bar after the file's first session"] += 1
        if listed < MIN_LISTING:
            funnel["first bar before 2016-02-01"] += 1
            continue
        day = date.fromisoformat(listed)
        hit = next(
            (
                (kind, name, *row)
                for kind, name in names.get(symbol, [])
                for row in pros.get(key(name), [])
                if MATCH_DAYS[0] <= (date.fromisoformat(row[0]) - day).days <= MATCH_DAYS[1]
            ),
            None,
        )
        if hit is None:
            funnel["no prospectus match"] += 1
            m.misses.append((s, listed))
        elif hit[0] not in KINDS or BAD_NAME.search(hit[1].upper()):
            funnel["kind or name excluded"] += 1
        else:
            funnel["matched"] += 1
            m.ipos.append(Ipo(s, symbol, f, listed, *hit))
    m.funnel = dict(funnel)
    filed = max((row[0] for rows in pros.values() for row in rows), default="")
    m.newest = max(bars["date"].max(), dates[-1], filed)
    return m


def signals(
    m: Market, p: dict[str, Any], start: int, end: int
) -> tuple[list[Signal], dict[str, int]]:
    """IPOs that pass the universe filter at their reference session, in trading order. Nothing
    after session ``r`` is read except the calendar (E, and that E + 1 is in view)."""
    out, dropped = [], Counter()
    for i, ipo in enumerate(m.ipos):
        after = date.fromisoformat(ipo.listed) + timedelta(days=QUIET_DAYS)
        e = bisect_left(m.dates, after.isoformat())
        r = e - p["entry"] - 1
        if e + 1 > end or r < start:
            continue
        s = ipo.sym
        if r <= ipo.first or not m.has[s, r]:
            dropped["no bar at r"] += 1
            continue
        if m.rc[s, r] < MIN_PRICE:
            dropped["under $5"] += 1
            continue
        bars = ipo.first + 1 + np.flatnonzero(m.has[s, ipo.first + 1 : r + 1])
        dv = float(np.median(m.rc[s, bars] * m.v[s, bars]))
        if dv < p["dv_floor"]:
            dropped["thin"] += 1
            continue
        if ipo.filed > m.dates[r]:
            dropped["prospectus after r"] += 1
            continue
        if p["first_day_winners"] and not m.c[s, ipo.first] > m.o[s, ipo.first]:
            dropped["first day down"] += 1
            continue
        db = int(np.searchsorted(DV_EDGES, dv, "right")) - 1
        out.append(Signal(r, e + p["exit"], s, e, dv, int(m.pb[s, r]), db, i))
    out.sort(key=lambda g: (g.r, -g.dv, m.symbols[g.sym]))
    return out, dict(dropped)


def timing_orders(
    m: Market, sigs: list[Signal], p: dict[str, Any], draws: np.ndarray, start: int, end: int
) -> list[Signal]:
    """The same stocks with the event day drawn from their first three months (card, timing
    placebo): the first entry session is the 4th bar or later, the exit the 61st or earlier."""
    out = []
    for g, u in zip(sigs, draws, strict=True):
        span = m.span(g.sym, end)
        if span is None:
            continue
        low = max(span[0] + p["entry"], start + p["entry"] + 1)
        high = span[1] - p["exit"]
        if high < low:
            continue
        e = low + int(u * (high - low + 1))
        out.append(g._replace(r=e - p["entry"] - 1, x=e + p["exit"]))
    out.sort(key=lambda g: (g.r, -g.dv, m.symbols[g.sym]))
    return out


def bucket_pick(m: Market, draws: np.ndarray) -> Any:
    """A random seasoned stock from the signal's bucket on its reference session. The stand-in's
    dollar volume is the median of its last 20 bars; the IPO has fewer, so its own bucket comes
    from the median the universe filter used (its bars after the first, up to ``r``)."""

    def pick(i: int, g: Signal, names: set[int]) -> int | None:
        pool = m.pool(g.r, g.pb, g.db)
        if names:
            pool = pool[~np.isin(pool, list(names))]
        return int(pool[int(draws[i] * len(pool))]) if len(pool) else None

    return pick


def _flat() -> float:
    return SLIP


def _random_slip(rng: np.random.Generator) -> Any:
    return lambda: rng.uniform(*SLIP_RANGE)


class Trade:
    __slots__ = (
        "buys",
        "closed",
        "cost",
        "first",
        "free_at",
        "last",
        "mark",
        "ordered",
        "proceeds",
        "ratio",
        "sells",
        "sig",
        "sym",
    )

    def held(self, t: int) -> int:
        if self.closed is not None and self.closed[0] <= t:
            return 0
        bought = sum(b[1] for b in self.buys if b[0] <= t)
        return bought - sum(b[1] for b in self.sells if b[0] <= t)

    @property
    def net(self) -> float:
        return (self.proceeds + self.mark) / self.cost - 1


def sim_trade(
    m: Market,
    s: int,
    sig: Signal,
    shares: int,
    end: int,
    *,
    cost: float = COST_PER_SIDE,
    part: float = PARTICIPATION,
    slip: Any = _flat,
    sell_slip: Any = None,
    haircut: float = HAIRCUT,
) -> Trade:
    """One order through its life. Prices are adjusted; a share is worth ``ratio`` adjusted
    shares, so the count is in the raw shares of session ``r``.
    shortcut: a split while held leaves the volume cap on the old share count, upgrade if a
    larger account makes the cap bind."""
    r = sig.r
    tr = Trade()
    tr.sym, tr.sig, tr.ordered = s, sig, shares
    tr.ratio = ratio = m.lrc[s, r] / m.lc[s, r]
    tr.buys, tr.sells, tr.closed = [], [], None
    tr.cost = tr.proceeds = tr.mark = 0.0
    tr.first = tr.last = None
    tr.free_at = r + 2  # nothing filled after the second entry session: the slot is free
    left = shares
    for t in (r + 1, r + 2):
        if t > end:
            break
        limit = m.lc[s, t - 1]  # the close of r, then the close of the first entry session
        if not m.has[s, t]:
            continue
        opened = m.o[s, t]
        n, price = buy_limit_fill(
            limit, open=opened, low=m.lo[s, t], volume=m.v[s, t], shares=left, participation=part
        )
        if n:
            at_open = bool(opened <= limit)
            if at_open:
                price = min(opened * (1 + slip()), limit)
            tr.buys.append((t, n, float(price), "open" if at_open else "limit", float(limit)))
            tr.cost += n * price * ratio * (1 + cost)
            left -= n
            if not left:
                break
    if not tr.buys:
        return tr
    tr.first = t = tr.buys[0][0]
    held = shares - left
    sell_slip = sell_slip or slip
    while held and t < end:
        t += 1
        if m.run[s, t] == GAP:  # bars ended: last close less the haircut, cash on this session
            tr.closed = (t, held * ratio * m.lc[s, t] * (1 - haircut))
            tr.proceeds += tr.closed[1]
            held = 0
        elif t >= sig.x and m.has[s, t]:  # x is after both entry sessions
            # a closing order: the close less slippage, for at most the cap of the day's volume
            n = min(held, floor(part * m.v[s, t]))
            if n:
                price = m.c[s, t] * (1 - sell_slip())
                tr.sells.append((t, n, float(price)))
                tr.proceeds += n * price * ratio * (1 - cost)
                held -= n
    if held:  # still held on the last day: marked at the last close
        tr.mark = held * ratio * m.lc[s, end]
        tr.last, tr.free_at = end, inf
    else:
        tr.last = tr.free_at = t
    return tr


def run_account(
    m: Market,
    sigs: list[Signal],
    start: int,
    end: int,
    *,
    park: bool = True,
    pick: Any = None,
    curve: bool = False,
    **how: Any,
) -> dict[str, Any]:
    """The account from the close of ``start`` to the close of ``end``. A trade's fills depend
    only on its own bars once its size is set, so each is simulated when its order is placed and
    its cash is booked on the fill days; sizing and slots read nothing after session ``r``."""
    cost = how.get("cost", COST_PER_SIDE)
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
        r = sig.r
        settle(r)
        active = [tr for tr in active if tr.free_at > r]
        if len(active) >= SLOTS:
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
            if r < tr.sig.r + 2:  # its order still rests on the next session
                resting += (tr.ordered - held) * m.lc[tr.sym, r] * tr.ratio * (1 + cost)
        price = m.lrc[s, r]
        # long only: an order never exceeds what the account could pay at its limit
        funds = cash + (parked * m.iwm[r] * (1 - COST_PER_SIDE) if park else 0.0) - resting
        shares = min(floor(SLOT_FRAC * equity / price), floor(funds / (price * (1 + cost))))
        if shares <= 0:
            continue
        tr = sim_trade(m, s, sig, shares, end, **how)
        assert not tr.buys or tr.first > r, "a fill on or before its reference session"
        booked = [(b[0], -b[1] * b[2] * tr.ratio * (1 + cost)) for b in tr.buys]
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
    years = (date.fromisoformat(m.dates[end]) - date.fromisoformat(m.dates[start])).days / 365.25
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
            for b in tr.buys:
                held[b[0] - tr.first :] += b[1]
            for t, n, _ in tr.sells:
                held[t - tr.first :] -= n
            if tr.closed is not None:
                held[tr.closed[0] - tr.first :] = 0
            equity[tr.first - start :] += held * tr.ratio * m.lc[tr.sym, tr.first : end + 1]
        out["curve"] = equity
    return out


def all_signals(m: Market, sigs: list[Signal], end: int, **how: Any) -> list[Trade]:
    """Every signal as its own $3,000 order through the same fill and exit rules, slots
    ignored; unfilled ones are kept (``buys`` empty)."""
    return [
        sim_trade(m, g.sym, g, floor(SIGNAL_DOLLARS / m.lrc[g.sym, g.r]), end, **how) for g in sigs
    ]


def trade_excess(m: Market, trades: list[Trade]) -> np.ndarray:
    """Each trade's net return less IWM's from the close before its first fill to its exit."""
    return np.array([tr.net - (m.iwm[tr.last] / m.iwm[tr.first - 1] - 1) for tr in trades])


def trade_stats(m: Market, trades: list[Trade]) -> dict[str, Any]:
    trades = [tr for tr in trades if tr.buys]
    if not trades:
        return {"n": 0, "mean": 0.0}
    excess = trade_excess(m, trades)
    months: dict[str, list[float]] = {}
    for tr, value in zip(trades, excess, strict=True):
        months.setdefault(m.dates[tr.first][:7], []).append(float(value))
    monthly = np.array([np.mean(values) for values in months.values()])
    spread = monthly.std(ddof=1) if len(monthly) > 1 else 0.0
    best = max(3, ceil(0.01 * len(excess)))  # the best 1% of trades, at least 3
    years = sorted({month[:4] for month in months})
    return {
        "n": len(trades),
        "mean": float(excess.mean()),
        "median": float(np.median(excess)),
        "share_above_zero": float((excess > 0).mean()),
        "mean_without_best_1pct": float(np.sort(excess)[:-best].mean())
        if len(excess) > best
        else 0.0,
        # the monthly means are the observations: trades entered in one month share their market
        "t_by_month": float(monthly.mean() / (spread / len(monthly) ** 0.5)) if spread else 0.0,
        "mean_by_year": {
            year: float(np.mean([x for mo, xs in months.items() if mo[:4] == year for x in xs]))
            for year in years
        },
    }


def _numbers(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if k not in ("filled", "curve")}


def placebos(
    m: Market, sigs: list[Signal], p: dict[str, Any], start: int, end: int, **how: Any
) -> dict[str, Any]:
    """The excess over IWM of the 200 timing and the 200 bucket placebo accounts, and the timing
    placebo's trades split by where their window lies against the true one."""
    timing, bucket = [], []
    where: dict[str, list[float]] = {"ends before E-7": [], "starts after E+1": [], "overlaps": []}
    for seed in TIMING_SEEDS:
        orders = timing_orders(
            m, sigs, p, np.random.default_rng(seed).random(len(sigs)), start, end
        )
        result = run_account(m, orders, start, end, **how)
        timing.append(result["excess"])
        for tr, value in zip(result["filled"], trade_excess(m, result["filled"]), strict=True):
            g = tr.sig  # r + 1 is the first entry session
            late = "starts after E+1" if g.r > g.e else "overlaps"
            where["ends before E-7" if g.x < g.e - 7 else late].append(float(value))
    for seed in BUCKET_SEEDS:
        pick = bucket_pick(m, np.random.default_rng(seed).random(len(sigs)))
        bucket.append(run_account(m, sigs, start, end, pick=pick, **how)["excess"])
    return {
        "timing": timing,
        "bucket": bucket,
        "timing_trades": {
            side: {"n": len(values), "mean": float(np.mean(values)) if values else 0.0}
            for side, values in where.items()
        },
    }


def _shares(own: float, others: dict[str, Any]) -> dict[str, float]:
    timing = float(np.mean(np.array(others["timing"]) < own))
    bucket = float(np.mean(np.array(others["bucket"]) < own))
    return {
        "timing_placebo_share": timing,
        "bucket_placebo_share": bucket,
        "placebo_share": min(timing, bucket),  # the card's share: the lower of the two
        "timing_placebo_excess_median": float(np.median(others["timing"])),
        "bucket_placebo_excess_median": float(np.median(others["bucket"])),
    }


def _by_year(years: Any) -> dict[str, int]:
    return dict(sorted(Counter(years).items()))


def evaluate(m: Market, p: dict[str, Any], start: int, end: int) -> dict[str, Any]:
    """The base account, its 400 placebo accounts and the all-signals table for one variant."""
    sigs, dropped = signals(m, p, start, end)
    base = run_account(m, sigs, start, end)
    others = placebos(m, sigs, p, start, end)
    return {
        "params": p,
        "first_close": m.dates[start],
        "last_close": m.dates[end],
        "signals": len(sigs),
        "signals_by_year": _by_year(m.dates[g.e][:4] for g in sigs),
        "dropped": dropped,
        **_numbers(base),
        **_shares(base["excess"], others),
        "account_trade_excess": trade_stats(m, base["filled"]),
        "all_signal_trade_excess": trade_stats(m, all_signals(m, sigs, end)),
        "timing_placebo_trades": others["timing_trades"],
        "timing_placebo_excess": others["timing"],
        "bucket_placebo_excess": others["bucket"],
    }


def _worst_drop(curve: np.ndarray) -> float:
    return float((curve / np.maximum.accumulate(curve) - 1).min())


def _trade_row(m: Market, tr: Trade) -> dict[str, Any]:
    g, ipo = tr.sig, m.ipos[tr.sig.ipo]
    index = m.iwm[tr.last] / m.iwm[tr.first - 1] - 1
    bars = g.r + np.flatnonzero(m.has[tr.sym, g.r : tr.last + 1])
    factor = m.rc[tr.sym, bars] / m.c[tr.sym, bars]
    return {
        "symbol": m.symbols[tr.sym],
        "name": ipo.name,
        "listed": ipo.listed,
        "prospectus": [ipo.form, ipo.filed, ipo.path],
        "event_session": m.dates[g.e],
        "signal_time": f"close of {m.dates[g.r]}",
        "order_day": m.dates[g.r + 1],
        "shares_ordered": tr.ordered,
        "raw_per_adjusted": float(tr.ratio),  # dollars paid = shares x price x this
        "fills": [[m.dates[t], n, price, how, limit] for t, n, price, how, limit in tr.buys],
        "fill_day": m.dates[tr.first],
        "fill_price": tr.buys[0][2],
        "exit_session": m.dates[g.x],
        "exits": [[m.dates[t], n, price] for t, n, price in tr.sells],
        "bars_ended": None if tr.closed is None else m.dates[tr.closed[0]],
        "open_at_end": tr.mark > 0,
        "last_day": m.dates[tr.last],
        "net_return": float(tr.net),
        "iwm_return": float(index),
        "excess": float(tr.net - index),
        "factor_step": float(factor.max() / factor.min() - 1),  # raw_close / close, r to exit
    }


def details(m: Market, p: dict[str, Any], start: int, end: int) -> dict[str, Any]:
    """What the card reports beside the base result of the chosen or frozen variant."""
    sigs, _ = signals(m, p, start, end)
    base = run_account(m, sigs, start, end, curve=True)
    curve, iwm = base["curve"], m.iwm[start : end + 1]
    by_year = []
    for year in sorted({day[:4] for day in m.dates[start : end + 1]}):
        inside = [t - start for t in range(start, end + 1) if m.dates[t][:4] == year]
        first, last = max(inside[0] - 1, 0), inside[-1]
        account = curve[last] / (curve[first] if inside[0] else ACCOUNT) - 1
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
        kept = [g for g, miss in zip(sigs, rng.random(len(sigs)) < MISSED, strict=True) if not miss]
        orders = timing_orders(m, kept, p, rng.random(len(kept)), start, end)
        runs = []
        for stream, book in ((1, kept), (2, orders)):
            slip = _random_slip(np.random.default_rng([seed, stream]))
            runs.append(run_account(m, book, start, end, part=part, slip=slip)["excess"])
        paired.append(
            {"seed": seed, "participation": part, "excess": runs[0], "placebo_excess": runs[1]}
        )
    excess = [row["excess"] for row in paired]
    haircuts = {}
    for label, haircut in (("0%", 0.0), ("100%", 1.0)):
        own = run_account(m, sigs, start, end, haircut=haircut)["excess"]
        others = placebos(m, sigs, p, start, end, haircut=haircut)
        haircuts[label] = {"excess": own, **_shares(own, others)}
    # Filled against all signals: the paper return from the close of r to the exit close less
    # IWM, no costs, by what the resting bid did. A bid at the last close fills more readily in
    # the names that then fall.
    paper: dict[str, list[float]] = {"filled first session": [], "filled second": [], "never": []}
    everything = all_signals(m, sigs, end)
    for g, tr in zip(sigs, everything, strict=True):
        ret = m.lc[g.sym, g.x] / m.c[g.sym, g.r] - m.iwm[g.x] / m.iwm[g.r]
        got = "filled second" if tr.buys and tr.first > g.r + 1 else "filled first session"
        paper[got if tr.buys else "never"].append(float(ret))
    account_rows = [_trade_row(m, tr) for tr in base["filled"]]
    return {
        "by_year": by_year,
        "years_ahead_of_iwm": sum(row["excess"] > 0 for row in by_year),
        "worst_drop": _worst_drop(curve),
        "iwm_worst_drop": _worst_drop(iwm),
        "idle_cash_as_cash": _numbers(run_account(m, sigs, start, end, park=False)),
        "bars_end_haircut": haircuts,
        "bars_ended_trades": sum(tr.closed is not None for tr in base["filled"]),
        "all_signal_trade_excess_at_50_bps": trade_stats(
            m, all_signals(m, sigs, end, cost=GUARD_COST)
        ),
        "all_signal_trade_excess_exit_slippage_zero": trade_stats(
            m, all_signals(m, sigs, end, sell_slip=lambda: 0.0)
        ),
        "filled_against_all_signals": {
            how: {"n": len(values), "mean": float(np.mean(values)) if values else 0.0}
            for how, values in paper.items()
        },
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
        "factor_step_trades": [row for row in account_rows if row["factor_step"] > 0.01],
        "trade_list": account_rows,
    }


def choose(rows: dict[int, dict[str, Any]]) -> int:
    """The card's choice: the default unless an eligible challenger beats it on placebo share by
    10 points, on account excess and on mean all-signal trade excess; a combined variant also
    needs both its single-change parents ahead of the default on that mean."""

    def mean(number: int) -> float:
        return rows[number]["all_signal_trade_excess"]["mean"]

    better = [
        number
        for number, row in rows.items()
        if number != 1
        and row["trades"] >= MIN_TUNE_TRADES
        and row["placebo_share"] - rows[1]["placebo_share"] >= 0.10 - 1e-9
        and row["excess"] > rows[1]["excess"]
        and mean(number) > mean(1)
        and all(mean(parent) > mean(1) for parent in PARENTS.get(number, ()))
    ]
    return min(better, key=lambda n: (-rows[n]["placebo_share"], -mean(n), n), default=1)


def _window(m: Market, first: date, last: date) -> tuple[int, int]:
    return bisect_left(m.dates, first.isoformat()), bisect_left(m.dates, last.isoformat() + "~") - 1


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def _hand_sample(m: Market, sigs: list[Signal]) -> list[dict[str, str]]:
    """Twenty signals for the by-hand check that the list is underwritten IPOs (card, Checks)."""
    rows = sorted({m.ipos[g.ipo] for g in sigs}, key=lambda ipo: (ipo.listed, ipo.symbol))
    return [
        {k: str(v) for k, v in ipo._asdict().items() if k not in ("sym", "first")}
        for ipo in random.Random(HAND_SEED).sample(rows, min(20, len(rows)))
    ]


def selfcheck() -> None:
    """The fill, exit and bars-end rules on a hand-made stock of ten sessions."""
    nan = np.nan

    def row(values: list[float]) -> np.ndarray:
        return np.array([values], dtype=float)

    def market(o: list[float], lo: list[float], c: list[float], v: list[float]) -> Market:
        days = [f"2016-01-{d:02d}" for d in range(4, 4 + len(c))]
        none = np.zeros((1, len(c)), dtype=np.int8)
        return Market(
            dates=days,
            symbols=["X"],
            o=row(o),
            h=row(o),
            lo=row(lo),
            c=row(c),
            rc=row(c) * 2,  # two adjusted shares per raw share
            v=row(v),
            iwm=np.ones(len(c)),
            pb=none,
            db=none,
            kind_ok=np.array([True]),
        )

    sig = Signal(1, 5, 0, 5, 0.0, 0, 0, 0)
    big = [1e6] * 10
    closes = [10.0, 10, 10.1, 10.2, 10.3, 11, 11, 11, 11, 11]
    # trades through the limit of 10: filled at 10; sold at the close of session 5 less 0.5%
    m = market([10.0, 10, 10.2, 10.2, 10.3, 11, 11, 11, 11, 11], [9.9] * 10, closes, big)
    tr = sim_trade(m, 0, sig, 100, 9)
    assert tr.buys == [(2, 100, 10.0, "limit", 10.0)] and tr.sells == [(5, 100, 11 * (1 - SLIP))]
    assert abs(tr.net - (11 * 0.995 * 0.999 / (10 * 1.001) - 1)) < 1e-12 and tr.ratio == 2
    # a touch of the limit fills nothing on either day: the slot is free after session 3
    m = market([10.2] * 10, [10.0, 10, 10, 10.1, 10.3, 11, 11, 11, 11, 11], closes, big)
    tr = sim_trade(m, 0, sig, 100, 9)
    assert not tr.buys and tr.free_at == 3
    # open under the limit: the open plus 0.5%; the 5% cap splits the buy over both sessions
    # (the second rests at the first session's close) and the sale over sessions 5 and 6
    m = market([10.0, 10, 9.8, 10.0, 10.3, 11, 11, 11, 11, 11], [9.7] * 10, closes, [1200.0] * 10)
    tr = sim_trade(m, 0, sig, 100, 9)
    assert [b[:4] for b in tr.buys] == [(2, 60, 9.8 * 1.005, "open"), (3, 40, 10 * 1.005, "open")]
    assert [(t, n) for t, n, _ in tr.sells] == [(5, 60), (6, 40)] and tr.last == 6
    # bars end after the fill: closed on the fifth session without a bar at the last close -30%
    gone = [10.0, 10, 10.1, nan, nan, nan, nan, nan, nan, nan]
    m = market([10.0, 10, 10.2, *[nan] * 7], [9.9, 9.9, 9.9, *[nan] * 7], gone, big)
    tr = sim_trade(m, 0, sig, 100, 9)
    assert tr.closed[0] == 7 and abs(tr.closed[1] - 100 * 2 * 10.1 * 0.7) < 1e-9
    assert not tr.sells and tr.last == 7 and abs(tr.net - (0.7 * 10.1 / 10.01 - 1)) < 1e-12
    # the account: all in IWM, one trade, back in IWM; flat IWM leaves only the trade's result
    m = market([10.0, 10, 10.2, 10.2, 10.3, 11, 11, 11, 11, 11], [9.9] * 10, closes, big)
    m.ipos = [Ipo(0, "X", 0, "2016-01-04", "common", "X", "", "", "", "", "")]
    out = run_account(m, [sig], 0, 9)
    assert out["trades"] == 1 and out["filled"][0].ordered == floor(0.1 * 29970 / 20)


def checks(trial: Trial) -> None:
    """The card's checks before tuning: counts and fills only, no return is printed."""
    m = load(trial)
    start, end = _window(m, date(2016, 1, 1), trial.visible_end)
    print(f"newest date read {m.newest}; sessions {m.dates[start]} to {m.dates[end]}")
    print(f"factor repairs {len(m.repairs)}, unconfirmed steps left {m.factor_steps_left}")
    print("funnel:", m.funnel)
    ipos = m.ipos
    print("matched by year:", _by_year(ipo.listed[:4] for ipo in ipos))
    print("forms:", dict(Counter(ipo.form for ipo in ipos)))
    print("kinds:", dict(Counter(ipo.kind for ipo in ipos)))
    gap = Counter(
        (date.fromisoformat(ipo.filed) - date.fromisoformat(ipo.listed)).days for ipo in ipos
    )
    print("prospectus day less first bar, days:", dict(sorted(gap.items())))
    for number in VARIANTS:
        p = variant(number)
        sigs, dropped = signals(m, p, start, end)
        got = Counter(
            "never" if not tr.buys else "first" if tr.first == tr.sig.r + 1 else "second"
            for tr in all_signals(m, sigs, end)
        )
        account = run_account(m, sigs, start, end)
        print(
            f"variant {number:>2} {VARIANTS[number]}: signals {len(sigs)} "
            f"{_by_year(m.dates[g.e][:4] for g in sigs)} dropped {dropped} | $3,000 orders "
            f"filled {dict(got)} | account orders {account['orders']}, filled "
            f"{account['trades']}, skipped for no slot {len(sigs) - account['orders']}"
        )
    sigs, _ = signals(m, variant(1), start, end)
    print("sessions from first bar to E:", _by_year(g.e - ipos[g.ipo].first for g in sigs))
    everything = all_signals(m, sigs, end)
    fills = [(tr, b) for tr in everything for b in tr.buys]
    part = [tr for tr in everything if tr.buys and sum(b[1] for b in tr.buys) < tr.ordered]
    capped = sum(b[1] == floor(PARTICIPATION * m.v[tr.sym, b[0]]) for tr, b in fills)
    print(
        f"default fills: {dict(Counter(b[3] for _, b in fills))}; orders filled in part "
        f"{len(part)}; fills equal to the 5% cap {capped}"
    )
    odd: Counter[str] = Counter()
    for g in sigs:
        s, span = g.sym, slice(ipos[g.ipo].first, g.e + 2)
        has = m.has[s, span]
        o, h, lo, c, v = (a[s, span][has] for a in (m.o, m.h, m.lo, m.c, m.v))
        odd["bars"] += int(has.sum())
        odd["sessions without a bar"] += int((~has).sum())
        odd["zero volume"] += int((v == 0).sum())
        odd["low above open or close"] += int((lo > np.minimum(o, c) * (1 + 1e-9)).sum())
        odd["high below open or close"] += int((h < np.maximum(o, c) * (1 - 1e-9)).sum())
    print("bars from L to E+1 of the default's signals:", dict(odd))
    print("\nten fills (seed 20261217): symbol day | limit | open low volume | shares price how")
    for tr, (t, n, price, how, limit) in random.Random(HAND_SEED).sample(fills, 10):
        s = tr.sym
        print(
            f"  {m.symbols[s]:<6} {m.dates[t]} | limit {limit:.4f} | open {m.o[s, t]:.4f} low "
            f"{m.lo[s, t]:.4f} volume {m.v[s, t]:,.0f} | {n} of {tr.ordered} at {price:.4f} {how}"
        )
    print("\ncheck 1, twenty signals of the default (seed 20261217):")
    for row in _hand_sample(m, sigs):
        print(
            f"  {row['symbol']:<6} {row['listed']} {row['form']} {row['filed']} "
            f"{row['name'][:40]:<40} | {row['company']} | {row['path']}"
        )
    names: dict[str, list[str]] = {}
    for symbol, kind, name in common.securities().select("symbol", "kind", "name").iter_rows():
        names.setdefault(symbol, []).append(f"{kind}: {name}")
    misses = []
    for s, listed in m.misses:
        bars = np.flatnonzero(m.has[s])
        if len(bars) > 10 and m.rc[s, bars[10]] >= MIN_PRICE:
            dv = np.median(m.rc[s, bars[1:11]] * m.v[s, bars[1:11]])
            if dv >= DEFAULT["dv_floor"]:
                misses.append((listed, m.symbols[s]))
    kinds = Counter(names.get(symbol, ["none"])[0].split(":")[0] for _, symbol in misses)
    print(f"\ncheck 2, twenty of {len(misses)} unmatched new symbols over the floors:")
    print("  kinds of all of them:", dict(kinds))
    for listed, symbol in random.Random(HAND_SEED).sample(sorted(misses), 20):
        print(f"  {symbol:<6} {listed} {' / '.join(names.get(symbol, []))}")


def tune(trial: Trial) -> dict[str, Any]:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(f"{trial.name} is past tuning (state {trial.state})")
    if not (OUT / "checks.md").exists():
        raise SystemExit("write checks.md first (card, Checks before tuning)")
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
            f"ahead of {row['timing_placebo_share']:.0%} of timing and "
            f"{row['bucket_placebo_share']:.0%} of bucket placebos, all-signal mean {mean:+.2%}",
        )
        print(
            f"{number:>2} signals {row['signals']:>4} trades {row['trades']:>4} "
            f"net {row['net_return']:+7.1%} iwm {row['iwm_return']:+7.1%} "
            f"excess {row['excess']:+6.2f} timing {row['timing_placebo_share']:4.0%} "
            f"bucket {row['bucket_placebo_share']:4.0%} all-signal {mean:+.2%} "
            f"(n {row['all_signal_trade_excess']['n']})",
            flush=True,
        )
    chosen = choose(rows)
    gate = rows[chosen]["excess"] > 0 and rows[chosen]["placebo_share"] >= SHADOW
    out = {
        "trial": NAME,
        "newest_date_read": m.newest,
        "ipo_list": m.funnel,
        "factor_repairs": len(m.repairs),
        "chosen_variant": chosen,
        "chosen_params": variant(chosen),
        "gate": "chosen variant: excess over IWM > 0 and ahead of 70% of each placebo family",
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
    assert m.newest <= last.isoformat(), f"judging read {m.newest}, after {last}"
    start, end = _window(m, first, last)
    row = evaluate(m, p, start, end)
    more = details(m, p, start, end)
    everything = row["all_signal_trade_excess"]
    extra = {
        "100+ filled trades": row["trades"] >= MIN_JUDGE_TRADES,
        "all-signal mean > 0": everything["mean"] > 0,
        "all-signal mean > 0 at 50 bps": more["all_signal_trade_excess_at_50_bps"]["mean"] > 0,
        "all-signal mean > 0 without the best 1%": everything.get("mean_without_best_1pct", 0) > 0,
        "ahead of IWM in 4 of 6 years": more["years_ahead_of_iwm"] >= MIN_YEARS_AHEAD,
    }
    extra_ok = all(extra.values())
    payload = {
        "trial": NAME,
        "variant": tuned["chosen_variant"],
        "window": [first.isoformat(), last.isoformat()],
        "newest_date_read": m.newest,
        "result": None,
        "gate": {
            "excess > 0": row["excess"] > 0,
            "placebo_share": row["placebo_share"],
            "pass_at": PASS,
            "shadow_at": SHADOW,
            "extra": extra,
            "extra_ok": extra_ok,
        },
        "factor_steps_left": m.factor_steps_left,
        "factor_repairs": len(m.repairs),
        "ipo_list": m.funnel,
        # the card's second by-hand sample, to be checked and reported with the verdict
        "hand_check_sample": _hand_sample(m, signals(m, p, start, end)[0]),
        **row,
        **more,
    }
    _write("judge.json", payload)  # before the record, so a failed write leaves the block open
    payload["result"] = result = trial.record(
        params=p,
        excess=row["excess"],
        placebo_share=row["placebo_share"],
        extra_ok=extra_ok,
        note=f"variant {tuned['chosen_variant']}: {row['trades']} trades, timing share "
        f"{row['timing_placebo_share']:.0%}, bucket share {row['bucket_placebo_share']:.0%}",
    )
    _write("judge.json", payload)
    print(
        f"{result}: excess {row['excess']:+.2f} pts/yr, ahead of {row['placebo_share']:.0%} of "
        f"placebos (the lower family), {row['trades']} trades, extra_ok {extra_ok}"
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
    stage = {"checks": checks, "tune": tune, "judge": judge}.get(
        sys.argv[1] if len(sys.argv) == 2 else ""
    )
    if stage is None:
        raise SystemExit("usage: python -m trials.ipo_quiet_period_runup.run checks|tune|judge")
    selfcheck()
    stage(open_trial())
