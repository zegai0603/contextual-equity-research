"""first_13g_infrequent_filer: buy a stock the session after a first Schedule 13G by a filer
who rarely files one, outside the calendar filing waves, and hold 20 sessions.

The rule, its eight tuning variants, the selection rule, the checks, the tuning gate and the
pass mark are fixed in ``card.md`` (written 2026-12-17 before any run); this script implements
that card and nothing else.

Rule (default): a first 13G (``SC 13G`` or ``SCHEDULE 13G``) with two company numbers, exactly
one of them listed by its Form 4 ticker of the time; the filer on at most two other first 13Gs
in 365 days; the pair never on file before; not dated in a filing wave; the stock at $5 or more,
$1 million a day, 61 bars. On the next session a buy limit 1% over the last close for 10% of the
account, ten slots, hold 20 sessions, sell with a limit 2% under the last close. Idle cash sits
in IWM. $15,000, long only, whole shares.

Pass mark: 2020-25 after costs: account excess over IWM > 0 with idle cash in IWM; beats 90% of
200 same-day placebo accounts matched on 60-session return and volatility fifths = pass, 70% =
shadow candidate; needs 300+ filled trades, mean all-signal excess over matched stocks >= 0.5%
an event, all-signal mean above the placebo median with the best 2% of trades removed from both,
and mean all-signal trade excess over IWM > 0.

Tuning gate: the chosen variant on 2016-19 must have excess > 0 and beat 70% of its placebos, or
the trial ends in tuning and 2020-25 is never read.

    uv run python -m trials.first_13g_infrequent_filer.run checks
    uv run python -m trials.first_13g_infrequent_filer.run tune
    uv run python -m trials.first_13g_infrequent_filer.run judge
"""

from __future__ import annotations

import gzip
import json
import random
import re
import sys
import time
import warnings
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from heapq import heappop, heappush
from math import ceil, floor
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from typing import Any, NamedTuple

import numpy as np
import polars as pl

from quant_research.backtesting.limit_fills import COST_PER_SIDE
from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common

# The fill, exit and bars-end rules of this card are those of insider_cluster_thin (limit at a
# multiple of the reference close, open slippage, 0.98 sell limit, five sessions without a bar):
# its one-trade engine is used as it is; only the account differs ($15,000, matched placebo).
from trials.insider_cluster_thin.run import (
    GAP,
    HAIRCUT,
    OPEN_SLIP,
    SELL_LIMIT,
    SLIP_RANGE,
    Trade,
    _window,
    _worst_drop,
    repair_factors,
    sim_trade,
)

NAME = "first-13g-infrequent-filer"
OUT = common.OUT / "first_13g_infrequent_filer"
IDX = Path("/data/contextual/artifacts/alpha-2026-11-10/tender/idx")
QUESTION = (
    "An investor who crosses 5% of a listed company and declares itself passive must file a "
    "Schedule 13G. When the filer is one who rarely files such a form, and the filing falls "
    "outside the calendar filing waves, does buying the stock on the next session with a resting "
    "limit order and holding 20 sessions beat IWM, and beat random stocks of the same recent "
    "return and volatility bought the same day, after costs, on a $15,000 long-only account?"
)
BENCHMARK = "IWM bought on the first session and held over the same days; idle cash parked in IWM"
PASS_MARK = (
    "2020-25 after costs: account excess over IWM > 0 with idle cash in IWM; beats 90% of 200 "
    "same-day placebo accounts matched on 60-session return and volatility fifths = pass, 70% = "
    "shadow candidate; needs 300+ filled trades, mean all-signal excess over matched stocks >= "
    "0.5% an event, all-signal mean above the placebo median with the best 2% of trades removed "
    "from both, and mean all-signal trade excess over IWM > 0"
)
MAX_VARIANTS = 8

ACCOUNT = 15_000.0
SIGNAL_DOLLARS = 1_500.0  # the all-signals table: every signal, slots ignored
PARTICIPATION = 0.05
PAIRED_PARTICIPATION = (0.025, 0.05, 0.10)
MISSED = 0.10
PLACEBO_SEEDS = range(1000, 1200)
PAIRED_SEEDS = range(40)
HAND_SEED = 20261217
GUARD_COST = 0.005
MIN_TUNE_TRADES, MIN_JUDGE_TRADES = 150, 300
MIN_MATCHED = 0.005  # the absolute mark: mean matched excess an event
BEST_SHARE = 0.02  # the best trades removed for the trimmed comparison
MIN_TWO_CIK_SHARE = 0.90  # check 1: first 13Gs with exactly two company numbers

LINE = re.compile(
    r"^(SC 13[DG](?:/A)?|SCHEDULE 13[DG](?:/A)?)\s{2,}(.*?)\s+(\d+)\s+(\d{4}-\d{2}-\d{2})"
    r"\s+edgar/data/\d+/(\S+?)\.txt"
)
FIRST = ("SC 13G", "SCHEDULE 13G")
EVENTS_FROM = "2017-01-01"  # the filer count needs a year of index history
RULE_CHANGE = "2024-10-01"  # filings from this day fall under the SEC's quarterly deadlines
NEW_WAVES = (("04-01", "05-29"), ("07-01", "08-28"), ("10-01", "11-28"))
LOOKBACK = 400  # days a Form 4 ticker stays good
MIN_PRICE, MIN_DV, MIN_VOL = 5.0, 1_000_000.0, 0.003
DV_BARS, RETURN_BARS = 20, 60
BAD_NAME = re.compile(r"ACQUISITION|MERGER|WARRANT| UNIT| RIGHT")
MIN_CELL = 5  # fewer candidates in a cell: the volatility fifth alone
EPOCH = date(1970, 1, 1).toordinal()

DEFAULT: dict[str, Any] = {
    "hold": 20,
    "max_other_firsts": 2,
    "limit_mult": 1.01,
    "entry_sessions": 1,
    "slots": 10,
    "slot_frac": 0.10,
}
VARIANTS: dict[int, dict[str, Any]] = {
    1: {},
    2: {"hold": 40},
    3: {"max_other_firsts": 0},
    4: {"limit_mult": 1.03},
    5: {"hold": 40, "max_other_firsts": 0},
    6: {"hold": 40, "limit_mult": 1.03},
    7: {"max_other_firsts": 0, "limit_mult": 1.03},
    8: {"hold": 40, "max_other_firsts": 0, "limit_mult": 1.03},
}
PARENTS = {5: (2, 3), 6: (2, 4), 7: (3, 4), 8: (2, 3, 4)}  # single-change parents


def variant(number: int) -> dict[str, Any]:
    return DEFAULT | VARIANTS[number]


def _epoch(day: str) -> int:
    return date.fromisoformat(day).toordinal() - EPOCH


def in_wave(day: str) -> bool:
    """A filing dated in a calendar filing wave is never an event (card, Filing waves)."""
    month_day = day[5:]
    if month_day < "03-01":
        return True
    return day >= RULE_CHANGE and any(a <= month_day <= b for a, b in NEW_WAVES)


def fifth(sorted_pool: np.ndarray, values: Any) -> Any:
    """1 to 5: where ``values`` fall among the session's pool, cut into fifths."""
    rank = np.searchsorted(sorted_pool, values, "right")
    return np.clip(np.ceil(rank / len(sorted_pool) * 5), 1, 5).astype(int)


class Event(NamedTuple):
    """One first 13G that passed the wave and stock filters, before the filer cuts."""

    r: int
    sym: int
    filed: str
    form: str
    accession: str
    cik: int
    company: str
    filer: str
    prior: int  # other first 13Gs the filer is on in the 365 days to the filing day
    old_pair: bool  # filer and subject share an earlier 13D or 13G filing
    # Other first 13Gs the SUBJECT's number is on in those 365 days. Reported only: a large
    # count marks a listed bank or fund group that is in truth the filer (the other party being
    # an unlisted fund), which the index cannot tell from a subject.
    subject_prior: int


class Signal(NamedTuple):
    r: int  # reference session: the last one on or before the filing day
    sym: int
    day: int  # the filing day (the latest of merged filings), days since 1970
    filed: str
    prior: int  # the fewest other first 13Gs among the merged filings' filers
    dv: float
    q: int  # fifth of the 60-bar return on r
    vq: int  # fifth of the 60-bar volatility on r
    form: str
    accession: str
    cik: int
    company: str
    filer: str
    merged: int
    subject_prior: int  # reported only, see Event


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
    dv: np.ndarray  # median raw close x volume over the symbol's last 20 bars
    p60: np.ndarray
    v60: np.ndarray
    pool: np.ndarray  # passes the stock filter and is some listed company's Form 4 ticker
    iwm: np.ndarray
    events: list[Event]
    funnel: dict[str, int]
    index_structure: dict[str, dict[str, Any]]
    misses: list[tuple[str, str, int, list[str]]]  # first 13Gs with no listed company number
    names: dict[str, list[str]]  # securities(): symbol -> "kind: name"
    newest: str  # the newest date read from any file
    repairs: list[dict[str, Any]]
    factor_steps_left: int
    reach_mismatch: int  # check: pool matrix against the per-company ticker lookup
    _cells: dict[int, tuple[np.ndarray, ...]] = field(default_factory=dict)

    def cells(self, r: int) -> tuple[np.ndarray, ...]:
        """The session's pool with each member's return and volatility fifth."""
        if r not in self._cells:
            members = np.flatnonzero(self.pool[:, r])
            p, v = np.sort(self.p60[members, r]), np.sort(self.v60[members, r])
            q, vq = fifth(p, self.p60[members, r]), fifth(v, self.v60[members, r])
            self._cells[r] = (members, q, vq, p, v)
        return self._cells[r]


def filings(visible_end: date) -> list[tuple[str, str, int, str, str]]:
    """(form, company, company number, day, accession) of every 13D and 13G family row dated
    on or before ``visible_end``. The index has no gated loader: a quarter file that starts
    after that day is never opened and later rows are dropped before anything else."""
    end = visible_end.isoformat()
    rows = []
    for path in sorted(IDX.glob("20??Q?.gz")):
        year, quarter = int(path.name[:4]), int(path.name[5])
        if year > 2025 or date(year, 3 * quarter - 2, 1) > visible_end:
            continue  # 2026 is never opened
        with gzip.open(path, "rt", errors="ignore") as handle:
            for line in handle:
                if line.startswith(("SC 13", "SCHEDULE 13")):
                    found = LINE.match(line)
                    if found:
                        form, company, cik, day, accession = found.groups()
                        rows.append((form, company, int(cik), day, accession))
    rows = [row for row in rows if row[3] <= end]
    assert rows and max(row[3] for row in rows) <= end, "an index row after the visible end"
    return rows


def _carry(c: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    has = ~np.isnan(c)
    at = np.arange(c.shape[1])
    last_bar = np.maximum.accumulate(np.where(has, at, -1), axis=1)
    lc = np.where(last_bar >= 0, np.take_along_axis(c, np.maximum(last_bar, 0), axis=1), np.nan)
    return has, lc, at - last_bar


def load(trial: Trial) -> Market:
    end = trial.visible_end.isoformat()
    bench = common.benchmark(trial)
    dates = bench["date"].to_list()
    days = np.array([_epoch(day) for day in dates])
    bars, repairs, factor_steps_left = repair_factors(common.bars(trial))
    if not set(bars["date"].unique()) <= set(dates):
        raise ValueError("a stock bar falls on a day IWM did not trade")
    symbols = sorted(bars["symbol"].unique())
    index = {s: i for i, s in enumerate(symbols)}
    change = pl.col("close") / pl.col("close").shift(1).over("symbol") - 1
    bars = bars.with_columns(  # sorted by symbol and date: bars, not sessions, are counted
        dv=(pl.col("raw_close") * pl.col("volume")).rolling_median(DV_BARS).over("symbol"),
        p60=pl.col("close") / pl.col("close").shift(RETURN_BARS).over("symbol") - 1,
        v60=change.rolling_std(RETURN_BARS).over("symbol"),
    )
    si = bars["symbol"].replace_strict(index, return_dtype=pl.Int64).to_numpy()
    ti = (
        bars["date"]
        .replace_strict({d: i for i, d in enumerate(dates)}, return_dtype=pl.Int64)
        .to_numpy()
    )
    shape = (len(symbols), len(dates))

    def dense(column: str) -> np.ndarray:
        out = np.full(shape, np.nan)
        out[si, ti] = bars[column].to_numpy()
        return out

    c, rc, dv, p60, v60 = (
        dense("close"),
        dense("raw_close"),
        dense("dv"),
        dense("p60"),
        dense("v60"),
    )
    has, lc, run = _carry(c)

    # securities(): only kind and name are read (first, last and bars describe the future)
    listed: set[str] = set()
    bad: set[str] = set()
    names: dict[str, list[str]] = {}
    for symbol, kind, name in common.securities().select("symbol", "kind", "name").iter_rows():
        names.setdefault(symbol, []).append(f"{kind}: {name}")
        if kind == "common":
            listed.add(symbol)
        if BAD_NAME.search((name or "").upper()):
            bad.add(symbol)
    name_ok = np.array([s not in bad for s in symbols])
    seasoned = ~np.isnan(p60) & ~np.isnan(v60) & ~np.isnan(dv)  # 61 bars through the session
    with np.errstate(invalid="ignore"):
        stock_ok = (
            has
            & seasoned
            & (rc >= MIN_PRICE)
            & (dv >= MIN_DV)
            & (v60 >= MIN_VOL)
            & name_ok[:, None]
        )

    # Form 4 ticker of a company number: the symbol on its latest filing before the day
    rows = common.insider(trial).filter(
        pl.col("issuer_symbol").is_not_null(), pl.col("filing_date") <= end
    )
    newest_form4 = rows["filing_date"].max()
    form4 = (
        rows.select(
            cik=pl.col("issuer_cik").cast(pl.Int64),
            day="filing_date",
            sy=pl.col("issuer_symbol").str.strip_chars().str.to_uppercase(),
        )
        .group_by("cik", "day")
        .agg(pl.col("sy").mode().sort().first())  # sorted: a tie is settled the same way each run
        .sort("cik", "day")
        .with_columns(e=pl.col("day").str.to_date().dt.epoch("d"))
        .with_columns(nxt=pl.col("e").shift(-1).over("cik"))
    )
    by_cik: dict[int, tuple[list[str], list[str]]] = {}
    for cik, day, sy in form4.select("cik", "day", "sy").iter_rows():
        entry = by_cik.setdefault(cik, ([], []))
        entry[0].append(day)
        entry[1].append(sy)

    def ticker(cik: int, day: str) -> str | None:
        found = by_cik.get(cik)
        if found is None:
            return None
        i = bisect_left(found[0], day) - 1
        oldest = (date.fromisoformat(day) - timedelta(days=LOOKBACK)).isoformat()
        return found[1][i] if i >= 0 and found[0][i] >= oldest else None

    # the same lookup for every session at once: a filing's ticker holds from the day after it
    # to the company's next filing day, at most 400 days
    filed = form4["e"].to_numpy()
    until = np.minimum(form4["nxt"].fill_null(2**31 - 1).to_numpy(), filed + LOOKBACK)
    row_sym = np.array([index.get(s, -1) if s in listed else -1 for s in form4["sy"]])
    first, stop = np.searchsorted(days, filed, "right"), np.searchsorted(days, until, "right")
    keep = (row_sym >= 0) & (stop > first)
    steps = np.zeros((len(symbols), len(dates) + 1), dtype=np.int32)
    np.add.at(steps, (row_sym[keep], first[keep]), 1)
    np.add.at(steps, (row_sym[keep], stop[keep]), -1)
    reach = np.cumsum(steps, axis=1)[:, :-1] > 0
    probe = random.Random(HAND_SEED)
    reach_mismatch = 0
    for cik in probe.sample(sorted(by_cik), min(300, len(by_cik))):
        t = probe.randrange(len(dates))
        symbol = ticker(cik, dates[t])
        if symbol in listed and symbol in index and not reach[index[symbol], t]:
            reach_mismatch += 1

    # filings
    family = filings(trial.visible_end)
    accessions: dict[str, list[tuple[str, str, int, str]]] = {}
    for form, company, cik, day, accession in family:
        accessions.setdefault(accession, []).append((form, company, cik, day))
    first_days: dict[int, list[str]] = {}
    pair_first: dict[tuple[int, int], str] = {}
    structure: dict[str, dict[str, Any]] = {}
    for rows_ in accessions.values():
        form, _, _, day = rows_[0]
        ciks = sorted({row[2] for row in rows_})
        for x in ciks:
            for y in ciks:
                if x != y and pair_first.get((x, y), "9") > day:
                    pair_first[(x, y)] = day
        if form in FIRST:
            for cik in ciks:
                first_days.setdefault(cik, []).append(day)
            year = structure.setdefault(day[:4], {"first_13g": 0, "two_numbers": 0, "forms": {}})
            year["first_13g"] += 1
            year["two_numbers"] += len(ciks) == 2
            year["forms"][form] = year["forms"].get(form, 0) + 1
    for days_ in first_days.values():
        days_.sort()
    for year, row in structure.items():
        row["share"] = row["two_numbers"] / row["first_13g"]
        if year <= "2019" and row["share"] < MIN_TWO_CIK_SHARE:
            raise SystemExit(f"check 1 fails: {year} has {row['share']:.1%} two-number first 13Gs")

    def prior_firsts(cik: int, day: str) -> int:
        found = first_days[cik]
        oldest = (date.fromisoformat(day) - timedelta(days=365)).isoformat()
        return bisect_right(found, day) - bisect_left(found, oldest) - 1

    funnel: Counter[str] = Counter()
    events: list[Event] = []
    misses = []
    for accession, rows_ in accessions.items():
        form, _, _, day = rows_[0]
        if form not in FIRST or day < EVENTS_FROM:
            continue
        funnel["first 13G from 2017"] += 1
        company = {row[2]: row[1] for row in rows_}
        mapped = [(cik, ticker(cik, day)) for cik in sorted(company)]
        subject = [(cik, symbol) for cik, symbol in mapped if symbol in listed]
        if len(subject) != 1 or len(company) != 2:
            reason = (
                "no listed company number"
                if not subject
                else "both listed"
                if len(subject) > 1
                else "one company number only"
                if len(company) == 1
                else "more than two company numbers"
            )
            funnel[f"- {reason}"] += 1
            if not subject and not in_wave(day):
                misses.append((day, accession, len(company), sorted(company.values())))
            continue
        funnel["one listed company number"] += 1
        (cik, symbol), other = subject[0], next(c for c in company if c != subject[0][0])
        if in_wave(day):
            funnel["- in a filing wave"] += 1
            continue
        r = bisect_right(dates, day) - 1
        s = index.get(symbol, -1)
        if r < 0 or r >= len(dates) - 1:
            reason = "no next session"
        elif s < 0 or not has[s, r]:
            reason = "no bar on r"
        elif not seasoned[s, r]:
            reason = "under 61 bars"
        elif rc[s, r] < MIN_PRICE:
            reason = "under $5"
        elif dv[s, r] < MIN_DV:
            reason = "under $1 million a day"
        elif not name_ok[s]:
            reason = "by name"
        elif v60[s, r] < MIN_VOL:
            reason = "volatility under 0.3%"
        else:
            assert stock_ok[s, r]
            funnel["passes the stock filter"] += 1
            events.append(
                Event(
                    r,
                    s,
                    day,
                    form,
                    accession,
                    cik,
                    company[cik],
                    company[other],
                    prior_firsts(other, day),
                    pair_first.get((other, cik), "9") < day,
                    prior_firsts(cik, day),
                )
            )
            continue
        funnel[f"- {reason}"] += 1
    newest = max(row[3] for row in family)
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
        run=run,
        dv=dv,
        p60=p60,
        v60=v60,
        pool=stock_ok & reach,
        iwm=bench["close"].to_numpy(),
        events=events,
        funnel=dict(funnel),
        index_structure=dict(sorted(structure.items())),
        misses=misses,
        names=names,
        newest=max(newest, newest_form4, bars["date"].max(), dates[-1]),
        repairs=repairs,
        factor_steps_left=factor_steps_left,
        reach_mismatch=reach_mismatch,
    )


def signals(m: Market, p: dict[str, Any], start: int, end: int) -> list[Signal]:
    """The variant's events, several filings on one stock and session merged, in trading order:
    fewer other first 13Gs by the filer, then higher dollar volume, then symbol."""
    groups: dict[tuple[int, int], list[Event]] = {}
    for e in m.events:
        # r < end: an order needs a later session to rest on
        if e.prior <= p["max_other_firsts"] and not e.old_pair and start <= e.r < end:
            groups.setdefault((e.r, e.sym), []).append(e)
    out = []
    for (r, s), found in groups.items():
        best = min(found, key=lambda e: (e.prior, e.accession))
        _, _, _, p_sorted, v_sorted = m.cells(r)
        latest = max(e.filed for e in found)
        out.append(
            Signal(
                r,
                s,
                _epoch(latest),
                latest,
                best.prior,
                float(m.dv[s, r]),
                int(fifth(p_sorted, m.p60[s, r])),
                int(fifth(v_sorted, m.v60[s, r])),
                best.form,
                best.accession,
                best.cik,
                best.company,
                best.filer,
                len(found),
                best.subject_prior,
            )
        )
    return sorted(out, key=lambda g: (g.r, g.prior, -g.dv, m.symbols[g.sym]))


def placebo_pools(m: Market, sigs: list[Signal]) -> tuple[list[np.ndarray], int]:
    """For each signal the stocks a placebo may draw: the session's pool in the signal's return
    and volatility fifths, the rule's own signals of that session left out. Returns the pools
    and how many signals fell back to the volatility fifth alone."""
    taken: dict[int, list[int]] = {}
    for g in sigs:
        taken.setdefault(g.r, []).append(g.sym)
    pools, fallback = [], 0
    for g in sigs:
        members, q, vq, _, _ = m.cells(g.r)
        free = ~np.isin(members, taken[g.r])
        cell = members[free & (q == g.q) & (vq == g.vq)]
        if len(cell) < MIN_CELL:
            cell = members[free & (vq == g.vq)]
            fallback += 1
        pools.append(cell)
    return pools, fallback


def _flat() -> float:
    return OPEN_SLIP


def run_account(
    m: Any,
    sigs: list[Signal],
    p: dict[str, Any],
    start: int,
    end: int,
    *,
    cost: float = COST_PER_SIDE,
    part: float = PARTICIPATION,
    slip: Any = _flat,
    haircut: float = HAIRCUT,
    park: bool = True,
    pools: list[np.ndarray] | None = None,
    draws: np.ndarray | None = None,
    missed: np.ndarray | None = None,
    curve: bool = False,
) -> dict[str, Any]:
    """The account from the close of ``start`` to the close of ``end``; with ``pools`` it buys
    a drawn stock in place of each signal's. A trade's fills depend only on its own bars once
    its size is set, so each is simulated when its order is placed and its cash is booked on
    the fill days; sizing and slots read nothing after session ``r``."""
    cash, parked = ACCOUNT, 0
    flows: dict[int, float] = {start: 0.0}
    due = [start]
    steps: list[tuple[int, int, float]] = []
    active: list[Trade] = []
    trades: list[Trade] = []
    skipped: Counter[str] = Counter()

    def settle(upto: int) -> None:
        nonlocal cash, parked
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
            steps.append((t, parked, cash))

    for i, sig in enumerate(sigs):
        if missed is not None and missed[i]:
            continue
        r = sig.r
        settle(r)
        active = [tr for tr in active if tr.free_at > r]
        if len(active) >= p["slots"]:
            skipped["no free slot"] += 1
            continue
        names = {tr.sym for tr in active}
        if pools is None:
            s = sig.sym
        else:  # the same draw as the slot-free set; a name the account holds is left out
            pool = pools[i]
            if names:
                pool = pool[~np.isin(pool, list(names))]
            s = int(pool[int(draws[i] * len(pool))]) if len(pool) else None
        if s is None or s in names:
            skipped["held or resting" if s is not None else "empty pool"] += 1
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
            skipped["zero shares"] += 1
            continue
        tr = sim_trade(m, s, r, shares, p, end, cost=cost, part=part, slip=slip, haircut=haircut)
        tr.signal = sig
        assert not tr.buys or m.days[tr.first] > sig.day, "a fill on or before its filing day"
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
        "skipped": dict(skipped),
        "net_return": final / ACCOUNT - 1,
        "net_return_per_year": annual,
        "iwm_return": m.iwm[end] / m.iwm[start] - 1,
        "iwm_return_per_year": iwm_annual,
        "excess": 100 * (annual - iwm_annual),  # points a year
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


def _draws(seed: int, n: int) -> np.ndarray:
    return np.random.default_rng(seed).random(n)


def placebo_accounts(
    m: Market,
    sigs: list[Signal],
    p: dict[str, Any],
    start: int,
    end: int,
    pools: list[np.ndarray],
    **how: Any,
) -> list[float]:
    """The excess over IWM of each of the 200 placebo accounts."""
    return [
        run_account(m, sigs, p, start, end, pools=pools, draws=_draws(seed, len(sigs)), **how)[
            "excess"
        ]
        for seed in PLACEBO_SEEDS
    ]


def signal_sets(
    m: Market,
    sigs: list[Signal],
    p: dict[str, Any],
    end: int,
    pools: list[np.ndarray],
    cost: float = COST_PER_SIDE,
) -> tuple[list[Trade | None], np.ndarray]:
    """Every signal as its own $1,500 order through the same fill and exit rules, slots ignored
    (None when nothing filled), and the net return of the stock each of the 200 placebo sets
    drew for it (NaN when that order did not fill)."""
    done: dict[tuple[int, int], Trade | None] = {}

    def trade(s: int, r: int) -> Trade | None:
        if (s, r) not in done:
            shares = floor(SIGNAL_DOLLARS / m.rc[s, r])
            tr = None
            if shares:
                tr = sim_trade(
                    m,
                    s,
                    r,
                    shares,
                    p,
                    end,
                    cost=cost,
                    part=PARTICIPATION,
                    slip=_flat,
                    haircut=HAIRCUT,
                )
            done[s, r] = tr if tr is not None and tr.buys else None
        return done[s, r]

    own = [trade(g.sym, g.r) for g in sigs]
    drawn = np.full((len(PLACEBO_SEEDS), len(sigs)), np.nan)
    for k, seed in enumerate(PLACEBO_SEEDS):
        draws = _draws(seed, len(sigs))
        for i, g in enumerate(sigs):
            pool = pools[i]
            if len(pool):
                tr = trade(int(pool[int(draws[i] * len(pool))]), g.r)
                if tr is not None:
                    drawn[k, i] = tr.net
    return own, drawn


def _at_open(m: Market, tr: Trade) -> bool:
    return bool(m.o[tr.sym, tr.buys[0][0]] <= tr.limit)


def _trimmed(values: np.ndarray) -> float:
    """The mean with the best 2% of trades (rounded up) removed."""
    cut = ceil(BEST_SHARE * len(values))
    return float(np.sort(values)[: len(values) - cut].mean()) if len(values) > cut else 0.0


def _t_by_month(months: list[str], values: np.ndarray) -> float:
    """Monthly means are the observations: trades entered in one month share their market."""
    groups: dict[str, list[float]] = {}
    for month, value in zip(months, values, strict=True):
        groups.setdefault(month, []).append(float(value))
    monthly = np.array([np.mean(found) for found in groups.values()])
    spread = monthly.std(ddof=1) if len(monthly) > 1 else 0.0
    return float(monthly.mean() / (spread / len(monthly) ** 0.5)) if spread else 0.0


def _mean(values: Any) -> float:
    values = np.asarray(values, dtype=float)
    values = values[~np.isnan(values)]
    return float(values.mean()) if len(values) else 0.0


class Table(NamedTuple):
    """The filled signals of the slot-free set, one entry each."""

    at: np.ndarray  # index into the signal list
    net: np.ndarray
    excess: np.ndarray  # net less IWM's close-to-close return from r to the last exit session
    matched: np.ndarray  # net less the mean net of the stocks the 200 placebo sets drew (NaN: none)
    month: list[str]  # of the fill session


def signal_table(
    m: Market, sigs: list[Signal], own: list[Trade | None], drawn: np.ndarray
) -> Table:
    at = np.array([i for i, tr in enumerate(own) if tr is not None], dtype=int)
    trades = [own[i] for i in at]
    net = np.array([tr.net for tr in trades])
    index = np.array([m.iwm[tr.last] / m.iwm[tr.r] - 1 for tr in trades])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # a signal none of whose draws filled
        placebo = np.nanmean(drawn[:, at], axis=0) if len(at) else np.array([])
    return Table(at, net, net - index, net - placebo, [m.dates[tr.first][:7] for tr in trades])


def summary(table: Table, keep: Any = None) -> dict[str, Any]:
    """Count and means of the table's rows, or of the rows ``keep`` selects."""
    keep = np.ones(len(table.at), dtype=bool) if keep is None else np.asarray(keep, dtype=bool)
    excess = table.excess[keep]
    if not len(excess):
        return {"n": 0}
    return {
        "n": len(excess),
        "mean_net_return": float(table.net[keep].mean()),
        "mean": float(excess.mean()),  # trade excess over IWM
        "median": float(np.median(excess)),
        "share_above_zero": float((excess > 0).mean()),
        "mean_without_best_2pct": _trimmed(excess),
        "mean_matched_excess": _mean(table.matched[keep]),
    }


def trimmed_comparison(table: Table, drawn: np.ndarray) -> dict[str, Any]:
    """The rule's mean net return against each placebo set's, the best 2% removed from each."""
    sets = [row[~np.isnan(row)] for row in drawn]
    means = [_trimmed(row) for row in sets if len(row)]
    rule = _trimmed(table.net) if len(table.net) else 0.0
    middle = float(np.median(means)) if means else 0.0
    return {
        "rule_mean_net_without_best_2pct": rule,
        "placebo_sets_median_of_means_without_best_2pct": middle,
        "placebo_sets_median_of_means": float(np.median([row.mean() for row in sets if len(row)]))
        if means
        else 0.0,
        "share_of_placebo_sets_below": float(np.mean(np.array(means) < rule)) if means else 0.0,
        "ok": bool(means and rule > middle),
    }


def _numbers(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if k not in ("filled", "curve")}


def _by_year(years: Any) -> dict[str, int]:
    return dict(sorted(Counter(years).items()))


def _annual_excess(m: Market, curve: np.ndarray, start: int, a: int, b: int) -> float:
    """Points a year of the account over IWM between the closes of sessions ``a`` and ``b``."""
    years = (m.days[b] - m.days[a]) / 365.25
    account = (curve[b - start] / curve[a - start]) ** (1 / years) - 1
    return float(100 * (account - ((m.iwm[b] / m.iwm[a]) ** (1 / years) - 1)))


def evaluate(m: Market, p: dict[str, Any], start: int, end: int) -> dict[str, Any]:
    """The base account, its 200 placebo accounts and the all-signals table for one variant."""
    sigs = signals(m, p, start, end)
    pools, fallback = placebo_pools(m, sigs)
    base = run_account(m, sigs, p, start, end, curve=True)
    placebo = placebo_accounts(m, sigs, p, start, end, pools)
    own, drawn = signal_sets(m, sigs, p, end, pools)
    table = signal_table(m, sigs, own, drawn)
    account_excess = np.array(
        [tr.net - (m.iwm[tr.last] / m.iwm[tr.r] - 1) for tr in base["filled"]]
    )
    at_open = sum(_at_open(m, tr) for tr in own if tr is not None)
    first_event_year = bisect_left(m.dates, EVENTS_FROM) - 1  # the last session before 2017
    everything = summary(table)
    return {
        "params": p,
        "first_close": m.dates[start],
        "last_close": m.dates[end],
        "signals": len(sigs),
        "signals_by_year": _by_year(g.filed[:4] for g in sigs),
        "signals_merged_from_filings": sum(g.merged for g in sigs),
        **_numbers(base),
        "excess_from_2017": _annual_excess(m, base["curve"], start, first_event_year, end)
        if start < first_event_year < end
        else None,
        "placebo_share": float(np.mean(np.array(placebo) < base["excess"])),
        "placebo_excess_median": float(np.median(placebo)),
        "placebo_fallback_signals": fallback,
        "placebo_pool_sizes": {
            "smallest": int(min(map(len, pools), default=0)),
            "median": float(np.median([len(pool) for pool in pools])) if pools else 0.0,
        },
        "account_trade_excess": {
            "n": len(account_excess),
            "mean": _mean(account_excess),
            "median": float(np.median(account_excess)) if len(account_excess) else 0.0,
            "share_above_zero": _mean(account_excess > 0),
        },
        "all_signals": {
            **everything,
            "filled_at_the_open": at_open,
            "unfilled_or_too_dear": len(sigs) - len(table.at),
            "t_by_month": _t_by_month(table.month, table.excess),
            "t_by_month_matched": _t_by_month(table.month, np.nan_to_num(table.matched)),
            "by_year": {
                year: summary(table, [month[:4] == year for month in table.month])
                for year in sorted({month[:4] for month in table.month})
            },
        },
        "without_best_trades": trimmed_comparison(table, drawn),
        "placebo_excess": placebo,
    }


def marks(row: dict[str, Any]) -> dict[str, bool]:
    """The card's ``extra_ok`` conditions (the judged window's; in tuning they are reported)."""
    return {
        "300+ filled trades": row["trades"] >= MIN_JUDGE_TRADES,
        "mean matched excess >= 0.5% an event": row["all_signals"].get("mean_matched_excess", 0.0)
        >= MIN_MATCHED,
        "all-signal mean above the placebo median without the best 2%": row["without_best_trades"][
            "ok"
        ],
        "mean all-signal trade excess over IWM > 0": row["all_signals"].get("mean", 0.0) > 0,
    }


def _trade_row(m: Market, tr: Trade) -> dict[str, Any]:
    g = tr.signal
    index = m.iwm[tr.last] / m.iwm[tr.r] - 1
    # the day to look at first when checking a trade for a price-file fault
    moves = np.diff(np.log(m.lc[tr.sym, tr.first : tr.last + 1]))
    big = int(np.abs(moves).argmax()) if moves.size else None
    return {
        "symbol": m.symbols[tr.sym],
        "company": g.company,
        "company_number": g.cik,
        "filer": g.filer,
        "filer_other_first_13gs": g.prior,
        "subject_other_first_13gs": g.subject_prior,  # large: the listed party is the filer
        "form": g.form,
        "accession": g.accession,
        "filings_merged": g.merged,
        "signal_day": g.filed,
        "signal_time": "filed on signal_day, no time of day: tradable from the next session",
        "reference_session": m.dates[tr.r],
        "order_day": m.dates[tr.r + 1],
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


def details(m: Market, p: dict[str, Any], start: int, end: int) -> dict[str, Any]:
    """What the card reports beside the base result of the chosen or frozen variant."""
    sigs = signals(m, p, start, end)
    pools, _ = placebo_pools(m, sigs)
    base = run_account(m, sigs, p, start, end, curve=True)
    curve, iwm = base["curve"], m.iwm[start : end + 1]
    own, drawn = signal_sets(m, sigs, p, end, pools)
    table = signal_table(m, sigs, own, drawn)
    picked = [sigs[i] for i in table.at]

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
        for stream, chosen_pools in ((1, None), (2, pools)):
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
                    pools=chosen_pools,
                    draws=draws,
                )["excess"]
            )
        paired.append(
            {"seed": seed, "participation": part, "excess": runs[0], "placebo_excess": runs[1]}
        )
    excess = [row["excess"] for row in paired]

    haircuts = {}
    for label, haircut in (("0%", 0.0), ("100%", 1.0)):
        own_excess = run_account(m, sigs, p, start, end, haircut=haircut)["excess"]
        others = np.array(placebo_accounts(m, sigs, p, start, end, pools, haircut=haircut))
        haircuts[label] = {
            "excess": own_excess,
            "placebo_share": float(np.mean(others < own_excess)),
            "placebo_excess_median": float(np.median(others)),
        }

    # before and after the rule change: reported, not part of the mark
    change = bisect_left(m.dates, RULE_CHANGE) - 1  # the last session before 2024-10-01
    before = np.array([g.filed < RULE_CHANGE for g in picked], dtype=bool)
    split = {
        "filings_before_2024-10-01": summary(table, before),
        "filings_from_2024-10-01": summary(table, ~before),
        "from_2024-10-01_by_form": {
            form: summary(table, ~before & np.array([g.form == form for g in picked], dtype=bool))
            for form in FIRST
        },
        "account_excess_before": _annual_excess(m, curve, start, start, min(change, end))
        if change > start
        else None,
        "account_excess_from": _annual_excess(m, curve, start, change, end)
        if start <= change < end
        else None,
    }

    # filled against all signals: the paper return from the close of r over the hold less IWM
    paper: dict[str, list[float]] = {"filled": [], "unfilled": []}
    for g, tr in zip(sigs, own, strict=True):
        stop = min(g.r + 1 + p["hold"], end)
        gain = m.lc[g.sym, stop] / m.c[g.sym, g.r] - m.iwm[stop] / m.iwm[g.r]
        paper["filled" if tr is not None else "unfilled"].append(float(gain))

    costly_own, costly_drawn = signal_sets(m, sigs, p, end, pools, cost=GUARD_COST)
    return {
        "excess_at_50_bps": run_account(m, sigs, p, start, end, cost=GUARD_COST)["excess"],
        "all_signals_at_50_bps": summary(signal_table(m, sigs, costly_own, costly_drawn)),
        "bars_end_haircut": haircuts,
        "idle_cash_as_cash": _numbers(run_account(m, sigs, p, start, end, park=False)),
        "bars_ended_trades": sum(tr.closed is not None for tr in base["filled"]),
        "worst_drop": _worst_drop(curve),
        "iwm_worst_drop": _worst_drop(iwm),
        "by_year": by_year,
        "rule_change_split": split,
        "paper_return_less_iwm_no_costs": {
            name: {"n": len(found), "mean": _mean(found)} for name, found in paper.items()
        },
        "all_signals_by_filer_count": {
            str(count): summary(table, [g.prior == count for g in picked]) for count in (0, 1, 2)
        },
        "all_signals_by_volatility_fifth": {
            str(vq): summary(table, [g.vq == vq for g in picked]) for vq in range(1, 6)
        },
        "all_signals_by_return_fifth": {
            str(q): summary(table, [g.q == q for g in picked]) for q in range(1, 6)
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
        "trade_list": [_trade_row(m, tr) for tr in base["filled"]],
    }


def _matched(row: dict[str, Any]) -> float:
    return row["all_signals"].get("mean_matched_excess", 0.0)


def choose(rows: dict[int, dict[str, Any]]) -> int:
    """The card's selection rule: the default unless an eligible challenger beats it on placebo
    share by 10 points, on account excess and on mean matched excess; a variant with two or
    three changes also needs each single-change parent ahead of the default on the last."""
    default = rows[1]
    better = [
        number
        for number, row in rows.items()
        if number != 1
        and row["trades"] >= MIN_TUNE_TRADES
        and row["placebo_share"] - default["placebo_share"] >= 0.10 - 1e-9
        and row["excess"] > default["excess"]
        and _matched(row) > _matched(default)
        and all(_matched(rows[parent]) > _matched(default) for parent in PARENTS.get(number, ()))
    ]
    return min(better, key=lambda n: (-rows[n]["placebo_share"], -_matched(rows[n]), n), default=1)


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def _tier(share: float) -> int:
    return (share >= SHADOW) + (share >= PASS)


def selfcheck() -> None:
    """The wave calendar, the fifths and one account trade on a hand-made stock."""
    waves = {
        "2019-02-28": True,
        "2019-03-01": False,
        "2019-04-15": False,
        "2024-09-30": False,
        "2024-10-01": True,
        "2024-11-28": True,
        "2024-11-29": False,
        "2025-03-10": False,
        "2025-04-01": True,
        "2025-05-29": True,
        "2025-05-30": False,
        "2025-08-28": True,
        "2025-08-29": False,
        "2025-12-31": False,
    }
    assert all(in_wave(day) == expected for day, expected in waves.items())
    pool = np.arange(1.0, 11.0)
    assert fifth(pool, pool).tolist() == [1, 1, 2, 2, 3, 3, 4, 4, 5, 5]
    assert int(fifth(pool, -3.0)) == 1 and int(fifth(pool, 99.0)) == 5
    # flat IWM at $1; the stock opens under the limit, is bought at the open plus 0.5%, and is
    # sold at the open of the hold's last session less 0.5%
    c = np.array([[10.0, 10.0, 10.1, 10.2, 11.0, 11.0]])
    o = np.array([[10.0, 10.0, 10.0, 10.2, 11.0, 11.0]])
    has, lc, run = _carry(c)
    volume = np.full(c.shape, 1e6)
    m = SimpleNamespace(o=o, h=c * 1.01, lo=o * 0.99, c=c, rc=c * 2, v=volume, has=has, lc=lc)
    m.run, m.iwm, m.days = run, np.ones(6), np.arange(6)
    sig = Signal(1, 0, 1, "", 0, 0.0, 1, 1, "", "", 0, "", "", 1, 0)
    p = DEFAULT | {"hold": 2}
    out = run_account(m, [sig], p, 0, 5)
    (tr,) = out["filled"]
    assert tr.ordered == floor(0.10 * (ACCOUNT - 14985 * COST_PER_SIDE) / 20) == 74
    assert tr.buys == [(2, 74, 10.0 * (1 + OPEN_SLIP))]
    assert tr.sells == [(4, 74, 11.0 * (1 - OPEN_SLIP))]
    assert abs(tr.net - (11 * 0.995 * 0.999 / (10 * 1.005 * 1.001) - 1)) < 1e-12
    assert SELL_LIMIT == 0.98 and GAP == 5 and HAIRCUT == 0.30  # the card's exit rules


def _name_key(name: str) -> str:
    """The first two words of a company name, for the by-eye check of unmapped filings."""
    return " ".join(re.sub(r"[^A-Z0-9 ]", "", name.upper()).split()[:2])


def checks(trial: Trial) -> None:
    """The card's checks before tuning: counts, names and fills only; no return is printed."""
    m = load(trial)
    start, end = _window(m, date(2016, 1, 1), trial.visible_end)
    print(f"newest date read {m.newest}; sessions {m.dates[start]} to {m.dates[end]}")
    print(f"factor repairs {len(m.repairs)}, unconfirmed steps left {m.factor_steps_left}")
    print(f"pool matrix against the ticker lookup, 300 probes: {m.reach_mismatch} mismatches")
    print("\ncheck 1, first 13Gs with exactly two company numbers, by year:")
    for year, row in m.index_structure.items():
        print(f"  {year}: {row['two_numbers']} of {row['first_13g']} = {row['share']:.1%}")
    print("\ncheck 2, counts:")
    for name, count in m.funnel.items():
        print(f"  {name}: {count}")
    passed = m.events
    print("  passes by year:", _by_year(e.filed[:4] for e in passed))
    for label, most in (("at most two other first 13Gs", 2), ("none", 0)):
        few = [e for e in passed if e.prior <= most]
        new = [e for e in few if not e.old_pair]
        print(
            f"  filer with {label}: {len(few)}; pair not on file before: {len(new)} "
            f"{_by_year(e.filed[:4] for e in new)}"
        )
    for number in VARIANTS:
        p = variant(number)
        sigs = signals(m, p, start, end)
        pools, fallback = placebo_pools(m, sigs)
        own, _ = signal_sets(m, sigs, p, end, [np.array([], dtype=int)] * len(sigs))
        filled = [tr for tr in own if tr is not None]
        account = run_account(m, sigs, p, start, end)
        sizes = [len(pool) for pool in pools]
        print(
            f"  variant {number} {VARIANTS[number]}: signals {len(sigs)} "
            f"{_by_year(g.filed[:4] for g in sigs)} from {sum(g.merged for g in sigs)} filings on "
            f"{len({g.sym for g in sigs})} stocks | $1,500 orders filled {len(filled)}, "
            f"{sum(_at_open(m, tr) for tr in filled)} at the open | account orders "
            f"{account['orders']}, filled {account['trades']}, skipped {account['skipped']} | "
            f"placebo pool smallest {min(sizes)}, 5th pct {int(np.percentile(sizes, 5))}, median "
            f"{int(np.median(sizes))}, fallbacks {fallback}"
        )
    sigs = signals(m, variant(1), start, end)
    print("  default signals by month:", _by_year(g.filed[5:7] for g in sigs))
    print(
        "  default signals in the top volatility fifth "
        f"{np.mean([g.vq == 5 for g in sigs]):.0%}, top return fifth "
        f"{np.mean([g.q == 5 for g in sigs]):.0%}"
    )

    busy = Counter(
        "0 to 5" if g.subject_prior <= 5 else "6 to 20" if g.subject_prior <= 20 else "over 20"
        for g in sigs
    )
    print(
        "  default signals by the other first 13Gs the SUBJECT's number is on in 365 days "
        f"(over 20: a listed bank or fund group that is really the filer): {dict(busy)}"
    )

    print("\ncheck 3, twenty default signals (seed 20261217): index name | securities() names")
    ordered = sorted(sigs, key=lambda g: (g.filed, m.symbols[g.sym]))
    for g in random.Random(HAND_SEED).sample(ordered, 20):
        symbol = m.symbols[g.sym]
        print(f"  {g.filed} {symbol:<6} {g.company} | {' / '.join(m.names.get(symbol, []))}")

    print("\ncheck 4, twenty first 13Gs outside the waves with no listed company number:")
    bar_names: dict[str, list[str]] = {}
    index = {s: i for i, s in enumerate(m.symbols)}
    for symbol, found in m.names.items():
        if symbol in index and any(name.startswith("common:") for name in found):
            for name in found:
                bar_names.setdefault(_name_key(name.split(": ", 1)[1]), []).append(symbol)
    print(f"  {len(m.misses)} such filings")
    for day, accession, numbers, companies in random.Random(HAND_SEED).sample(sorted(m.misses), 20):
        r = bisect_right(m.dates, day) - 1
        hits = []
        for company in companies:
            hits += dict.fromkeys(
                f"{symbol} ({'bar' if m.has[index[symbol], r] else 'no bar'} on r; "
                f"{m.names[symbol][0]})"
                for symbol in bar_names.get(_name_key(company), [])
            )
        print(f"  {day} {accession} {numbers} numbers: {' | '.join(companies)} -> {hits or 'none'}")

    print("\ncheck 5, ten fills (seed 20261217): limit | open low volume | shares price")
    own, _ = signal_sets(m, sigs, variant(1), end, [np.array([], dtype=int)] * len(sigs))
    for tr in random.Random(HAND_SEED).sample([tr for tr in own if tr is not None], 10):
        s, (t, n, price) = tr.sym, tr.buys[0]
        print(
            f"  {m.symbols[s]:<6} r {m.dates[tr.r]} close {m.c[s, tr.r]:.4f} | limit "
            f"{tr.limit:.4f} | {m.dates[t]} open {m.o[s, t]:.4f} low {m.lo[s, t]:.4f} volume "
            f"{m.v[s, t]:,.0f} | {n} of {tr.ordered} at {price:.4f}"
        )


def _line(number: int, row: dict[str, Any]) -> str:
    everything = row["all_signals"]
    return (
        f"{number:>2} signals {row['signals']:>4} trades {row['trades']:>4} "
        f"net {row['net_return']:+7.1%} iwm {row['iwm_return']:+7.1%} "
        f"excess {row['excess']:+6.2f} placebos {row['placebo_share']:4.0%} | all signals "
        f"n {everything['n']} excess {everything['mean']:+.2%} median {everything['median']:+.2%} "
        f"matched {everything['mean_matched_excess']:+.2%} t {everything['t_by_month']:+.1f}"
    )


def tune(trial: Trial) -> dict[str, Any]:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(f"{trial.name} is past tuning (state {trial.state})")
    if not (OUT / "checks.md").exists():
        raise SystemExit("write checks.md first (card, Checks before tuning)")
    began = time.time()
    m = load(trial)
    assert m.newest <= dev_end.isoformat(), f"tuning read {m.newest}, after {dev_end}"
    assert not m.factor_steps_left, f"{m.factor_steps_left} factor steps left unconfirmed"
    assert not m.reach_mismatch, "the pool matrix disagrees with the ticker lookup"
    start, end = _window(m, date(2016, 1, 1), dev_end)
    rows = {}
    for number in VARIANTS:
        p = variant(number)
        rows[number] = row = {"variant": number, **evaluate(m, p, start, end)}
        row["eligible"] = row["trades"] >= MIN_TUNE_TRADES
        trial.tune(
            p,
            note=f"variant {number}: {row['trades']} trades, excess {row['excess']:+.2f} pts/yr, "
            f"ahead of {row['placebo_share']:.0%} of placebos, mean matched excess "
            f"{_matched(row):+.2%}",
        )
        print(_line(number, row), flush=True)
    chosen = choose(rows)
    gate = rows[chosen]["excess"] > 0 and rows[chosen]["placebo_share"] >= SHADOW
    out = {
        "trial": NAME,
        "newest_date_read": m.newest,
        "funnel": m.funnel,
        "index_structure": m.index_structure,
        "factor_repairs": len(m.repairs),
        "chosen_variant": chosen,
        "chosen_params": variant(chosen),
        "gate": "chosen variant: excess over IWM > 0 and ahead of 70% of its 200 placebos",
        "gate_met": bool(gate),
        # the judged window's conditions on the tuning years: reported, not part of the gate
        "pass_mark_conditions_on_tuning_years": marks(rows[chosen]),
        "variants": list(rows.values()),
        "chosen_details": details(m, variant(chosen), start, end),
        "seconds": round(time.time() - began),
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
    extra = marks(row)
    extra_ok = all(extra.values())
    share_0 = more["bars_end_haircut"]["0%"]["placebo_share"]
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
        # the verdict must say so when the 0% haircut puts the share across the 70% or 90% mark
        "haircut_0_crosses_a_mark": _tier(share_0) != _tier(row["placebo_share"]),
        "factor_steps_left": m.factor_steps_left,
        "factor_repairs": len(m.repairs),
        "funnel": m.funnel,
        "index_structure": m.index_structure,  # check 1 again, by year and form name
        **row,
        **more,
    }
    _write("judge.json", payload)  # before the record, so a failed write leaves the block open
    payload["result"] = result = trial.record(
        params=p,
        excess=row["excess"],
        placebo_share=row["placebo_share"],
        extra_ok=extra_ok,
        note=f"variant {tuned['chosen_variant']}: {row['trades']} trades, mean matched excess "
        f"{_matched(row):+.2%}, extra {extra}",
    )
    _write("judge.json", payload)
    print(
        f"{result}: excess {row['excess']:+.2f} pts/yr, ahead of {row['placebo_share']:.0%} of "
        f"placebos ({share_0:.0%} with the bars-end haircut at 0%), {row['trades']} trades, "
        f"extra_ok {extra_ok} {extra}"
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
        raise SystemExit("usage: python -m trials.first_13g_infrequent_filer.run checks|tune|judge")
    selfcheck()
    stage(open_trial())
