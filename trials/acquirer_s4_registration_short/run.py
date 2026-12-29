"""acquirer_s4_registration_short: sell short a company the session after it registers merger
shares on Form S-4, paired with an equal purchase of SPY, and cover 20 sessions later.

The rule, its three tuning variants, the selection rule, the checks, the tuning gate and the
pass mark are fixed in ``card.md`` (written 2026-12-17 before any run); this script implements
that card and nothing else. Backtest only: no short order goes to any account.

Rule (default): a Form S-4 with one registrant that has a 425 in the prior 150 days, no
blank-cheque name and no 424B4 or 424B1 in the prior 1,100 days; its Form 4 ticker of the time
a common stock with a year of bars, $5 or more and $10 million a day. On the next session a
sell-short limit at 0.97 x the last close for 5% of the account, ten slots, open shorts at most
half the account, each short paired with SPY of equal size; cover at the close 20 sessions
later. 10 bps a side on both legs, the sale 0.3% to 0.7% under the open and the cover the same
distance over the close, a borrow fee of 1% a year. $15,000, whole shares, no stop.

Pass mark: 2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess
over SPY > 0; beats 90% of 200 placebo accounts of same-day shorts matched on 60-session return
and volatility fifths = pass, 70% = shadow candidate; needs 150+ trades, mean all-signal net
slot return (SPY less the stock) >= 0.5% an event and above its matched placebo shorts, above
the placebo median with the best 2% of trades removed from both, account excess > 0 at a 5%
borrow fee, and both absolute marks holding without events flagged as blank-cheque companies
before any return was read.

Tuning gate: the chosen variant on 2016-19 at a 1% borrow fee must have account excess > 0,
beat 70% of its 200 placebo accounts and have a mean all-signal net slot return > 0, or the
trial ends in tuning and 2020-25 is never read.

    uv run python -m trials.acquirer_s4_registration_short.run checks
    uv run python -m trials.acquirer_s4_registration_short.run tune
    uv run python -m trials.acquirer_s4_registration_short.run judge-events
    uv run python -m trials.acquirer_s4_registration_short.run judge
"""

from __future__ import annotations

import csv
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

from quant_research.backtesting.limit_fills import COST_PER_SIDE, sell_limit_fill
from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common
from trials.first_13g_infrequent_filer.run import (
    _carry,
    _epoch,
    _mean,
    _t_by_month,
    _trimmed,
    fifth,
)
from trials.insider_cluster_thin.run import _window, _worst_drop, repair_factors

NAME = "acquirer-s4-registration-short"
OUT = common.OUT / "acquirer_s4_registration_short"
IDX = Path("/data/contextual/artifacts/alpha-2026-11-10/tender/idx")
QUESTION = (
    "In a merger paid in shares the acquirer registers the new shares on Form S-4, about 40 "
    "days after the deal is announced. Does selling the acquirer short at the next session's "
    "open, paired with an equal purchase of SPY, and covering 20 sessions later, earn more than "
    "SPY alone and more than the same short in random stocks of the same recent return and "
    "volatility over the same days, after trading costs and a borrow fee, on a $15,000 account? "
    "Backtest only; no short order goes to any account."
)
BENCHMARK = (
    "SPY bought at the first session's close in whole shares and held over the same days; the "
    "account holds the same SPY and each short is paired with SPY of equal size"
)
PASS_MARK = (
    "2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over SPY "
    "> 0; beats 90% of 200 placebo accounts of same-day shorts matched on 60-session return and "
    "volatility fifths = pass, 70% = shadow candidate; needs 150+ trades, mean all-signal net "
    "slot return (SPY less the stock) >= 0.5% an event and above its matched placebo shorts, "
    "above the placebo median with the best 2% of trades removed from both, account excess > 0 "
    "at a 5% borrow fee, and both absolute marks holding without events flagged as blank-cheque "
    "companies before any return was read"
)
MAX_VARIANTS = 3

ACCOUNT = 15_000.0
SLOTS, SLOT_FRAC, HALF = 10, 0.05, 0.5
LIMIT_MULT = 0.97
PRICE_TEST = -0.10  # the low of r this far under the previous close: no short sale on n
U_RANGE = (0.003, 0.007)  # the fill distance, one draw a trade
FEE, FEE_ATTACK = 0.01, 0.05  # borrow fee a year
FEES = (0.0, 0.01, 0.05, 0.10)
YEAR_SESSIONS = 252
GAP = 5  # sessions without a bar before a short is covered at its last close
BUMPS = (0.10, 0.30)  # the bars-end cover at the last close plus this much, as an attack
PLACEBO_SEEDS = range(1000, 1200)
PAIRED_SEEDS = range(40)
SEED = 20261217
MISSED = 0.10
MIN_TUNE_TRADES, MIN_JUDGE_TRADES = 75, 150
MIN_NET = 0.005  # the absolute mark: mean net slot return an event
BIG_FALL = -0.20  # a one-day fall this large in a trade is listed by name (spin-offs)

PAT = re.compile(
    r"^(S-4|425|424B4|424B1)\s{2,}(.*?)\s+(\d+)\s+(\d{4}-\d{2}-\d{2})\s+edgar/data/\d+/(\S+?)\.txt"
)
WINDOW_425 = 150  # days before the S-4 in which the registrant must be on a 425
PROSPECTUS_DAYS = 1100  # a 424B4 or 424B1 this recent: a blank-cheque company or a new listing
LOOKBACK = 400  # days a Form 4 ticker stays good
NO_TICKER = ("", "NONE", "NA")  # what a Form 4 says when the issuer has no ticker
INDEX_NAME = re.compile(r"ACQUISITION|MERGER|BLANK CHECK")
BAD_NAME = re.compile(r"ACQUISITION|MERGER|BLANK CHECK|\b(?:UNITS?|WARRANTS?|RIGHTS?)\b")
BANK = re.compile(r"BANC|BANK|FINANCIAL|SAVINGS|TRUST")  # reported split only
ACCESSION = re.compile(r"\d{10}-\d{2}-\d{6}")
MIN_PRICE, MIN_DV = 5.0, 10_000_000.0
BARS = 60  # dollar volume, return and volatility are over the last 60 bars
YEAR_BARS = 240  # of the 252 sessions ending at r
QUIET = 60  # a placebo stock has had no signal of the rule in this many sessions up to n
MIN_CELL = 5  # fewer candidates in a cell: the volatility fifth alone

PARAMS: dict[str, Any] = {"slots": SLOTS, "slot_frac": SLOT_FRAC, "limit_mult": LIMIT_MULT}
VARIANTS = {1: 20, 2: 40, 3: 60}  # the hold in sessions; nothing else varies


def variant(number: int) -> dict[str, Any]:
    return {"hold": VARIANTS[number]} | PARAMS


def _back(day: str, days: int) -> str:
    return (date.fromisoformat(day) - timedelta(days=days)).isoformat()


class Event(NamedTuple):
    """One registration that passed every company and stock test."""

    r: int  # reference session: the last one on or before the filing day
    sym: int
    filed: str
    accession: str
    cik: int
    company: str  # the registrant's name in the index
    lag: int  # days from the first 425 in the window to the S-4


class Signal(NamedTuple):
    r: int
    sym: int
    filed: str
    dv: float
    q: int  # fifth of the 60-bar return on r among the session's placebo pool
    vq: int  # fifth of the 60-bar volatility
    accessions: tuple[str, ...]  # several registrations with one entry session are one signal
    cik: int
    company: str
    lag: int
    u: float  # the trade's fill distance
    bank: bool


class Short(NamedTuple):
    """One filled short. Prices are adjusted; a share is worth ``ratio`` adjusted shares, so
    the count is in the raw shares of session ``r``."""

    i: int  # the signal it trades or shadows
    sym: int
    r: int
    shares: int
    ratio: float
    sale: float  # price received, before the 10 bps
    at_open: bool
    x: int | None  # cover session; None: still short at the window's end
    cover: float  # price paid, before the 10 bps (window's end: the last close plus u)
    lcsum: float  # the closes from n to x added up: the borrow fee is charged on each
    ended: bool  # covered because the bars ended
    u: float

    @property
    def n(self) -> int:
        return self.r + 1

    @property
    def value(self) -> float:  # the entry value: what the SPY pair is sized on
        return self.shares * self.sale * self.ratio

    def fee(self, rate: float) -> float:
        return self.shares * self.ratio * self.lcsum * rate / YEAR_SESSIONS


@dataclass
class Market:
    """Everything on one grid: a row per symbol, a column per session (the SPY dates)."""

    dates: list[str]
    days: np.ndarray  # days since 1970 of each session
    symbols: list[str]
    o: np.ndarray
    h: np.ndarray
    c: np.ndarray
    rc: np.ndarray
    v: np.ndarray
    has: np.ndarray
    lc: np.ndarray  # last close, carried over sessions without a bar
    run: np.ndarray  # sessions in a row without a bar, ending here
    dv: np.ndarray  # median raw close x volume over the symbol's last 60 bars
    p60: np.ndarray
    v60: np.ndarray
    price_test: np.ndarray  # the low 10% or more under the previous bar's close
    pool: np.ndarray  # may be drawn by a placebo on this session
    bank: np.ndarray  # per symbol: a securities() name reads like a bank
    spy_o: np.ndarray
    spy_c: np.ndarray
    events: list[Event]
    funnel: dict[str, int]
    notes: dict[str, Any]  # counts and lists for the checks; no returns
    structure: dict[str, dict[str, Any]]
    names: dict[str, list[str]]  # securities(): symbol -> "kind: name"
    newest: str  # the newest date read from any file
    repairs: list[dict[str, Any]]
    factor_steps_left: int
    reach_mismatch: int  # check: pool matrix against the per-company ticker lookup
    _cells: dict[int, tuple[np.ndarray, ...]] = field(default_factory=dict)
    _paths: dict[tuple[int, int, int, int], tuple[int | None, float, float, bool]] = field(
        default_factory=dict
    )

    def cells(self, r: int) -> tuple[np.ndarray, ...]:
        """The session's pool with each member's return and volatility fifth."""
        if r not in self._cells:
            members = np.flatnonzero(self.pool[:, r])
            p, v = np.sort(self.p60[members, r]), np.sort(self.v60[members, r])
            q, vq = fifth(p, self.p60[members, r]), fifth(v, self.v60[members, r])
            self._cells[r] = (members, q, vq, p, v)
        return self._cells[r]


def filings(visible_end: date) -> list[tuple[str, str, int, str, str]]:
    """(form, company, company number, day, accession) of every S-4, 425, 424B4 and 424B1 row
    dated on or before ``visible_end``. The index has no gated loader: a quarter file that
    starts after that day is never opened and later rows are dropped before anything else."""
    end = visible_end.isoformat()
    rows = []
    for path in sorted(IDX.glob("20??Q?.gz")):
        year, quarter = int(path.name[:4]), int(path.name[5])
        if year > 2025 or date(year, 3 * quarter - 2, 1) > visible_end:
            continue  # 2026 is never opened
        with gzip.open(path, "rt", errors="ignore") as handle:
            for line in handle:
                if line.startswith(("S-4 ", "425 ", "424B4 ", "424B1 ")):
                    found = PAT.match(line)
                    if found:
                        form, company, cik, day, accession = found.groups()
                        rows.append((form, company.strip(), int(cik), day, accession))
    rows = [row for row in rows if row[3] <= end]
    assert rows and max(row[3] for row in rows) <= end, "an index row after the visible end"
    return rows


def _within(days_sorted: list[str], day: str, back: int) -> bool:
    """A date in the list from ``day - back`` days to ``day``, both included."""
    return bisect_right(days_sorted, day) - bisect_left(days_sorted, _back(day, back)) > 0


def load(trial: Trial) -> Market:
    end = trial.visible_end.isoformat()
    bench = common.benchmark(trial)
    dates = bench["date"].to_list()
    days = np.array([_epoch(day) for day in dates])
    bars, repairs, factor_steps_left = repair_factors(common.bars(trial))
    if not set(bars["date"].unique()) <= set(dates):
        raise ValueError("a stock bar falls on a day SPY did not trade")
    symbols = sorted(bars["symbol"].unique())
    index = {s: i for i, s in enumerate(symbols)}
    change = pl.col("close") / pl.col("close").shift(1).over("symbol") - 1
    bars = bars.with_columns(  # sorted by symbol and date: bars, not sessions, are counted
        dv=(pl.col("raw_close") * pl.col("volume")).rolling_median(BARS).over("symbol"),
        p60=pl.col("close") / pl.col("close").shift(BARS).over("symbol") - 1,
        v60=change.rolling_std(BARS).over("symbol"),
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

    c, rc, lo = dense("close"), dense("raw_close"), dense("low")
    dv, p60, v60 = dense("dv"), dense("p60"), dense("v60")
    has, lc, run = _carry(c)
    seen = np.cumsum(has, axis=1)
    seen[:, YEAR_SESSIONS:] -= seen[:, :-YEAR_SESSIONS].copy()
    year = has & (seen >= YEAR_BARS)  # bars on 240 of the 252 sessions ending here
    with np.errstate(invalid="ignore"):
        price_test = np.zeros(shape, dtype=bool)
        price_test[:, 1:] = lo[:, 1:] / lc[:, :-1] - 1 <= PRICE_TEST
        liquid = (rc >= MIN_PRICE) & (dv >= MIN_DV)
    history = ~np.isnan(p60) & ~np.isnan(v60)

    # securities(): only kind and name are read (first, last and bars describe the future)
    listed: set[str] = set()
    bad: set[str] = set()
    bankish: set[str] = set()
    names: dict[str, list[str]] = {}
    for symbol, kind, name in common.securities().select("symbol", "kind", "name").iter_rows():
        names.setdefault(symbol, []).append(f"{kind}: {name}")
        upper = (name or "").upper()
        if kind == "common":
            listed.add(symbol)
        if BAD_NAME.search(upper):
            bad.add(symbol)
        if BANK.search(upper):
            bankish.add(symbol)
    name_ok = np.array([s in listed and s not in bad for s in symbols])

    # Form 4 ticker of a company number: the symbol on its latest filing before the day
    rows = common.insider(trial).filter(
        pl.col("issuer_symbol").is_not_null(), pl.col("filing_date") <= end
    )
    newest_form4 = rows["filing_date"].max()
    said = rows.select(
        cik=pl.col("issuer_cik").cast(pl.Int64),
        day="filing_date",
        sy=pl.col("issuer_symbol").str.strip_chars().str.to_uppercase(),
    )

    def by_day(frame: pl.DataFrame) -> pl.DataFrame:
        return (
            frame.group_by("cik", "day")
            .agg(pl.col("sy").mode().sort().first())  # sorted: a tie is settled the same each run
            .sort("cik", "day")
        )

    def lookup(frame: pl.DataFrame) -> dict[int, tuple[list[str], list[str]]]:
        out: dict[int, tuple[list[str], list[str]]] = {}
        for cik, day, sy in frame.select("cik", "day", "sy").iter_rows():
            entry = out.setdefault(cik, ([], []))
            entry[0].append(day)
            entry[1].append(sy)
        return out

    # A Form 4 that says "NONE" or "NA" names no ticker and is passed over, as the card's event
    # counts did; ``plain`` keeps such rows, to count what that changes (checks).
    form4 = by_day(said.filter(~pl.col("sy").is_in(NO_TICKER))).with_columns(
        e=pl.col("day").str.to_date().dt.epoch("d")
    )
    form4 = form4.with_columns(nxt=pl.col("e").shift(-1).over("cik"))
    by_cik, plain = lookup(form4), lookup(by_day(said))

    def ticker(cik: int, day: str, table: Any = by_cik) -> str | None:
        found = table.get(cik)
        if found is None:
            return None
        i = bisect_left(found[0], day) - 1
        return found[1][i] if i >= 0 and found[0][i] >= _back(day, LOOKBACK) else None

    # filings
    family = filings(trial.visible_end)
    s4: dict[str, list[tuple[str, int, str]]] = {}
    on_425: dict[int, list[str]] = {}
    prospectus: dict[int, list[str]] = {}
    for form, company, cik, day, accession in family:
        if form == "S-4":
            s4.setdefault(accession, []).append((company, cik, day))
        else:
            (on_425 if form == "425" else prospectus).setdefault(cik, []).append(day)
    for found in (*on_425.values(), *prospectus.values()):
        found.sort()

    # The ticker lookup for every session at once: a filing's ticker holds from the day after
    # it to the company's next filing day, at most 400 days; a company with a 424B4 or 424B1
    # in the prior 1,100 days gives its ticker no place in the placebo pool.
    filed = form4["e"].to_numpy()
    until = np.minimum(form4["nxt"].fill_null(2**31 - 1).to_numpy(), filed + LOOKBACK)
    row_sym = np.array([index.get(s, -1) for s in form4["sy"]])
    row_cik = form4["cik"].to_numpy()
    first, stop = np.searchsorted(days, filed, "right"), np.searchsorted(days, until, "right")
    keep = (row_sym >= 0) & (stop > first)
    fresh = np.isin(row_cik, list(prospectus))
    steps = np.zeros((len(symbols), len(dates) + 1), dtype=np.int32)
    np.add.at(steps, (row_sym[keep & ~fresh], first[keep & ~fresh]), 1)
    np.add.at(steps, (row_sym[keep & ~fresh], stop[keep & ~fresh]), -1)
    reach = np.cumsum(steps, axis=1)[:, :-1] > 0
    blocked: dict[int, np.ndarray] = {}
    for k in np.flatnonzero(keep & fresh).tolist():
        cik = int(row_cik[k])
        if cik not in blocked:
            blocked[cik] = np.zeros(len(dates), dtype=bool)
            for day in prospectus[cik]:
                a = np.searchsorted(days, _epoch(day), "left")
                b = np.searchsorted(days, _epoch(day) + PROSPECTUS_DAYS, "right")
                blocked[cik][a:b] = True
        reach[row_sym[k], first[k] : stop[k]] |= ~blocked[cik][first[k] : stop[k]]
    probe = random.Random(SEED)
    reach_mismatch = 0
    for cik in probe.sample(sorted(by_cik), min(300, len(by_cik))):
        t = probe.randrange(len(dates))
        symbol = ticker(cik, dates[t])
        clean = not _within(prospectus.get(cik, []), dates[t], PROSPECTUS_DAYS)
        if symbol in index and clean and not reach[index[symbol], t]:
            reach_mismatch += 1
    pool = has & year & liquid & history & ~price_test & name_ok[:, None] & reach

    structure: dict[str, dict[str, Any]] = {}
    funnel: Counter[str] = Counter()
    notes: dict[str, Any] = {"removed by the price-file name test": [], "plain ticker differs": []}
    events: list[Event] = []
    for accession, found in sorted(s4.items(), key=lambda kv: (kv[1][0][2], kv[0])):
        company, cik, day = found[0]
        lone = len(found) == 1
        since = _back(day, WINDOW_425)
        on = on_425.get(cik, [])
        has_425 = lone and _within(on, day, WINDOW_425)
        row = structure.setdefault(
            day[:4], {"s4": 0, "registrants": Counter(), "one_registrant": 0, "with_425": 0}
        )
        row["s4"] += 1
        row["registrants"][min(len(found), 4)] += 1
        row["one_registrant"] += lone
        row["with_425"] += has_425
        funnel["S-4 accessions"] += 1
        symbol = ticker(cik, day) if has_425 else None
        if has_425 and ticker(cik, day, plain) != symbol:
            notes["plain ticker differs"].append(
                f"{day} {company}: {symbol} | {ticker(cik, day, plain)}"
            )
        r = bisect_right(dates, day) - 1
        s = index.get(symbol, -1) if symbol else -1
        if not lone:
            reason = "several registrants"
        elif not has_425:
            reason = "no 425 in the prior 150 days"
        elif symbol is None:
            reason = "no Form 4 ticker"
        elif symbol not in listed:
            reason = "ticker not a common stock in the price file"
        elif r < 0 or r >= len(dates) - 1:
            reason = "no next session"
        elif s < 0 or not has[s, r]:
            reason = "no bar on r"
        elif INDEX_NAME.search(company.upper()) or symbol in bad:
            reason = "blank-cheque name"
            if not INDEX_NAME.search(company.upper()):
                notes["removed by the price-file name test"].append(
                    f"{day} {symbol} {company} | {' / '.join(names[symbol])}"
                )
        elif _within(prospectus.get(cik, []), day, PROSPECTUS_DAYS):
            reason = "424B4 or 424B1 in the prior 1,100 days"
        elif not year[s, r]:
            reason = "under a year of bars"
        elif rc[s, r] < MIN_PRICE:
            reason = "under $5"
        elif not dv[s, r] >= MIN_DV:
            reason = "under $10 million a day"
        elif not history[s, r]:
            reason = "no 60-bar history"
        else:
            funnel["pass company and stock tests"] += 1
            lag = (date.fromisoformat(day) - date.fromisoformat(on[bisect_left(on, since)])).days
            events.append(Event(r, s, day, accession, cik, company, lag))
            continue
        funnel[f"- {reason}"] += 1
    for row in structure.values():
        row["registrants"] = dict(sorted(row["registrants"].items()))
        row["share_with_425"] = row["with_425"] / max(row["one_registrant"], 1)
    return Market(
        dates=dates,
        days=days,
        symbols=symbols,
        o=dense("open"),
        h=dense("high"),
        c=c,
        rc=rc,
        v=dense("volume"),
        has=has,
        lc=lc,
        run=run,
        dv=dv,
        p60=p60,
        v60=v60,
        price_test=price_test,
        pool=pool,
        bank=np.array([s in bankish for s in symbols]),
        spy_o=bench["open"].to_numpy(),
        spy_c=bench["close"].to_numpy(),
        events=events,
        funnel=dict(funnel),
        notes=notes,
        structure=dict(sorted(structure.items())),
        names=names,
        newest=max(max(row[3] for row in family), newest_form4, bars["date"].max(), dates[-1]),
        repairs=repairs,
        factor_steps_left=factor_steps_left,
        reach_mismatch=reach_mismatch,
    )


def signals(m: Any, start: int, end: int) -> tuple[list[Signal], dict[str, int]]:
    """The window's events, one signal a stock and entry session, in trading order: session,
    then higher dollar volume, then symbol. The fill distance of each is drawn here, in the
    order of entry session and symbol. Returns the signals and what was merged or left out."""
    groups: dict[tuple[int, int], list[Event]] = {}
    for e in m.events:
        if start <= e.r < end:  # r < end: an order needs a later session
            groups.setdefault((e.r, e.sym), []).append(e)
    left: Counter[str] = Counter()
    rng = random.Random(SEED)
    out = []
    for r, s in sorted(groups, key=lambda k: (k[0], m.symbols[k[1]])):
        found = sorted(groups[r, s], key=lambda e: e.accession)
        left["same stock, same entry session"] += len(found) - 1
        if m.price_test[s, r]:  # the SEC's short-sale price test is in force on n: no order
            left["price test in force"] += 1
            continue
        _, _, _, p_sorted, v_sorted = m.cells(r)
        e = found[0]
        out.append(
            Signal(
                r,
                s,
                e.filed,
                float(m.dv[s, r]),
                int(fifth(p_sorted, m.p60[s, r])),
                int(fifth(v_sorted, m.v60[s, r])),
                tuple(x.accession for x in found),
                e.cik,
                e.company,
                e.lag,
                rng.uniform(*U_RANGE),
                bool(BANK.search(e.company.upper())),
            )
        )
    return sorted(out, key=lambda g: (g.r, -g.dv, m.symbols[g.sym])), dict(left)


def placebo_pools(m: Market, sigs: list[Signal]) -> tuple[list[np.ndarray], int]:
    """For each signal the stocks a placebo may draw: the session's pool in the signal's return
    and volatility fifths, less every stock with a registration of its own entering in the 60
    sessions up to n. Returns the pools and how many fell back to the volatility fifth alone."""
    entered: dict[int, list[int]] = {}
    for e in m.events:
        entered.setdefault(e.sym, []).append(e.r + 1)
    pools, fallback = [], 0
    for g in sigs:
        n = g.r + 1
        recent = [s for s, at in entered.items() if any(n - QUIET <= t <= n for t in at)]
        members, q, vq, _, _ = m.cells(g.r)
        free = ~np.isin(members, recent)
        cell = members[free & (q == g.q) & (vq == g.vq)]
        if len(cell) < MIN_CELL:
            cell = members[free & (vq == g.vq)]
            fallback += 1
        pools.append(cell)
    return pools, fallback


def sell(m: Any, s: int, r: int, shares: int, u: float) -> tuple[int, float, bool]:
    """(shares sold, price received, filled at the open) for the sell-short limit resting on
    session r + 1 at 0.97 x the close of r; (0, 0.0, False) when nothing fills."""
    n = r + 1
    if not m.has[s, n]:
        return 0, 0.0, False
    limit = LIMIT_MULT * m.c[s, r]
    opened = float(m.o[s, n])
    filled, price = sell_limit_fill(
        limit, open=opened, high=float(m.h[s, n]), volume=float(m.v[s, n]), shares=shares
    )
    if not filled:
        return 0, 0.0, False
    if opened >= limit:  # at the open less the fill distance, never less than the limit
        return filled, max(opened * (1 - u), limit), True
    return filled, price, False


def path(m: Any, s: int, n: int, hold: int, end: int) -> tuple[int | None, float, float, bool]:
    """(cover session, the close it covers at, the closes from n to there added up, bars ended)
    for a short sold on n: the first bar on or after the hold's last session, or the fifth
    session in a row without a bar; None when neither comes by the window's end."""
    key = (s, n, hold, end)
    if key not in m._paths:
        ts = np.arange(n + 1, end + 1)
        gone = m.run[s, ts] >= GAP
        hit = np.flatnonzero(gone | ((ts >= n + hold) & m.has[s, ts]))
        x = int(ts[hit[0]]) if len(hit) else None
        last = end if x is None else x
        m._paths[key] = (
            x,
            float(m.lc[s, last]),
            float(m.lc[s, n : last + 1].sum()),
            bool(len(hit) and gone[hit[0]]),
        )
    return m._paths[key]


def short(
    m: Any, i: int, s: int, r: int, shares: int, u: float, hold: int, end: int, bump: float
) -> Short | None:
    filled, sale, at_open = sell(m, s, r, shares, u)
    if not filled:
        return None
    x, last, lcsum, ended = path(m, s, r + 1, hold, end)
    cover = last * (1 + bump if ended else 1.0) * (1 + u)
    return Short(i, s, r, filled, m.rc[s, r] / m.c[s, r], sale, at_open, x, cover, lcsum, ended, u)


def slot_return(m: Any, sh: Short) -> tuple[float, float, float]:
    """The net slot return of a covered short as (a, b, before costs): net at a borrow fee f a
    year is a - b x f. SPY from its open on n to its close on x, less the stock from its sale
    price to its cover price, less 10 bps on each of four sides."""
    spy = m.spy_c[sh.x] / m.spy_o[sh.n] - 1
    opened = m.o[sh.sym, sh.n] if sh.at_open else sh.sale
    plain = sh.cover / (1 + sh.u) / opened - 1
    return (
        float(spy - (sh.cover / sh.sale - 1) - 4 * COST_PER_SIDE),
        float(sh.lcsum / sh.sale / YEAR_SESSIONS),
        float(spy - plain),
    )


def run_account(
    m: Any,
    sigs: list[Signal],
    hold: int,
    start: int,
    end: int,
    *,
    fee: float = FEE,
    bump: float = 0.0,
    pools: list[np.ndarray] | None = None,
    draws: np.ndarray | None = None,
    missed: np.ndarray | None = None,
    curve: bool = False,
) -> dict[str, Any]:
    """The account from the close of ``start`` to the close of ``end``; with ``pools`` it shorts
    a drawn stock in place of each signal's. A short's fill and cover depend only on its own
    bars once its size is set, so each is simulated when its order is placed and its cash is
    booked on the sale and cover sessions; sizing and slots read nothing after session ``r``.
    The SPY leg is in the adjusted price's shares (dividends reinvested)."""
    cost = COST_PER_SIDE
    base = floor(ACCOUNT / m.spy_c[start])  # as the benchmark: no cost on the first purchase
    idle = cash = ACCOUNT - base * m.spy_c[start]
    bench_shares = base
    pair, paired_value = 0, 0.0
    due: list[tuple[int, int, int, Short]] = []  # (session, 0 sale at the open / 1 cover, ...)
    steps = [(start, cash, base)]
    active: list[Short] = []
    shorts: list[Short] = []
    skipped: Counter[str] = Counter()

    def settle(upto: int) -> None:
        """Book every sale and cover through the close of session ``upto``."""
        nonlocal cash, base, pair, paired_value
        while due and due[0][0] <= upto:
            t, covering, _, sh = heappop(due)
            price = m.spy_c[t] if covering else m.spy_o[t]
            if covering:
                cash -= sh.shares * sh.cover * sh.ratio * (1 + cost) + sh.fee(fee)
                paired_value -= sh.value
            else:
                cash += sh.value * (1 - cost)
                paired_value += sh.value
            want = floor(max(paired_value, 0.0) / price + 0.5)  # the pair, pooled for the book
            cash -= (want - pair) * price + abs(want - pair) * price * cost
            pair = want
            if covering and cash < 0:  # sell base shares to bring the cash to zero or above
                k = min(base, ceil(-cash / (price * (1 - cost))))
                base, cash = base - k, cash + k * price * (1 - cost)
            elif covering and cash >= price * (1 + cost):
                k = floor(cash / (price * (1 + cost)))
                base, cash = base + k, cash - k * price * (1 + cost)
            steps.append((t, cash, base + pair))

    at_r, unfilled, unfilled_value = -1, 0, 0.0  # this session's orders that did not fill
    for i, sig in enumerate(sigs):
        if missed is not None and missed[i]:
            continue
        r = sig.r
        settle(r)
        if r != at_r:
            at_r, unfilled, unfilled_value = r, 0, 0.0
        active = [sh for sh in active if sh.x is None or sh.x > r]
        if len(active) + unfilled >= SLOTS:  # a slot is taken when the order is placed
            skipped["no free slot"] += 1
            continue
        held = {sh.sym for sh in active}
        if pools is None:
            s = sig.sym
        else:  # the same draw as the slot-free set; a name the account is short is left out
            pool = pools[i]
            if held:
                pool = pool[~np.isin(pool, list(held))]
            s = int(pool[int(draws[i] * len(pool))]) if len(pool) else None
        if s is None or s in held:
            skipped["already short" if s is not None else "empty pool"] += 1
            continue
        # at the close of r a short ordered this session is worth its order, an open one its close
        values = [sh.shares * sh.ratio * m.lc[sh.sym, r] for sh in active]
        owed = sum(v for v, sh in zip(values, active, strict=True) if sh.n <= r)
        equity = cash + (base + pair) * m.spy_c[r] - owed
        shares = floor(SLOT_FRAC * equity / m.rc[s, r])
        if shares <= 0:
            skipped["zero shares"] += 1
            continue
        if sum(values) + unfilled_value + shares * m.rc[s, r] > HALF * equity:
            skipped["half-account limit"] += 1
            continue
        sh = short(m, i, s, r, shares, sig.u, hold, end, bump)
        if sh is None:
            skipped["unfilled limit"] += 1
            unfilled, unfilled_value = unfilled + 1, unfilled_value + shares * m.rc[s, r]
            continue
        assert m.days[sh.n] > _epoch(sig.filed), "a sale on or before its filing day"
        heappush(due, (sh.n, 0, len(shorts), sh))
        if sh.x is not None:
            heappush(due, (sh.x, 1, len(shorts), sh))
        active.append(sh)
        shorts.append(sh)
    settle(end)
    still = [sh for sh in shorts if sh.x is None]
    # shorts open on the last day are charged their cover: the close plus u, 10 bps, the fee
    # to that day and the pair's sale
    closing = sum(
        sh.shares * sh.ratio * m.lc[sh.sym, end] * ((1 + sh.u) * (1 + cost) - 1) + sh.fee(fee)
        for sh in still
    ) + (pair * m.spy_c[end] * cost if still else 0.0)
    final = (
        cash
        + (base + pair) * m.spy_c[end]
        - sum(sh.shares * sh.ratio * m.lc[sh.sym, end] for sh in still)
        - closing
    )
    years = (m.days[end] - m.days[start]) / 365.25
    annual = (final / ACCOUNT) ** (1 / years) - 1
    bench = (bench_shares * m.spy_c[end] + idle) / ACCOUNT
    out = {
        "orders": len(shorts) + skipped["unfilled limit"],
        "trades": len(shorts),
        "open_at_end": len(still),
        "bars_ended": sum(sh.ended for sh in shorts),
        "skipped": dict(skipped),
        "net_return": final / ACCOUNT - 1,
        "net_return_per_year": annual,
        "spy_return": bench - 1,  # the benchmark: whole shares bought at the first close
        "spy_return_per_year": bench ** (1 / years) - 1,
        "spy_price_return": m.spy_c[end] / m.spy_c[start] - 1,  # with no cash left over
        "excess": 100 * (annual - (bench ** (1 / years) - 1)),  # points a year
        # The benchmark's few idle dollars (under one SPY share) stay idle; the account's are
        # invested once its gains lift its cash over a share. Against SPY's price alone the
        # account carries that idle cash instead: the stricter reading, reported beside.
        "excess_over_spy_price": 100
        * (annual - ((m.spy_c[end] / m.spy_c[start]) ** (1 / years) - 1)),
        "shorts": shorts,
    }
    if curve:
        equity, money = np.zeros(end - start + 1), np.zeros(end - start + 1)
        for at, cash_then, spy_shares in steps:  # in session order; later ones overwrite
            equity[at - start :] = cash_then + spy_shares * m.spy_c[at : end + 1]
            money[at - start :] = cash_then
        for sh in shorts:
            last = end + 1 if sh.x is None else sh.x
            equity[sh.n - start : last - start] -= sh.shares * sh.ratio * m.lc[sh.sym, sh.n : last]
        equity[-1] = final
        out["curve"] = equity
        out["benchmark_curve"] = bench_shares * m.spy_c[start : end + 1] + idle
        out["cash_share_of_equity"] = {
            "lowest": float((money / equity).min()),
            "highest": float((money / equity).max()),
        }
    return out


def _draws(seed: int, n: int) -> np.ndarray:
    return np.random.default_rng(seed).random(n)


def placebo_accounts(
    m: Market,
    sigs: list[Signal],
    hold: int,
    start: int,
    end: int,
    pools: list[np.ndarray],
    **how: Any,
) -> np.ndarray:
    """The excess over SPY of each of the 200 placebo accounts."""
    return np.array(
        [
            run_account(
                m, sigs, hold, start, end, pools=pools, draws=_draws(seed, len(sigs)), **how
            )["excess"]
            for seed in PLACEBO_SEEDS
        ]
    )


class Table(NamedTuple):
    """Every signal as its own short, slots ignored, no share rounding; NaN where the order did
    not fill or the cover falls after the window. ``a - b x fee`` is the net slot return."""

    a: np.ndarray
    b: np.ndarray
    plain: np.ndarray  # before costs
    month: list[str]  # of the entry session
    drawn_a: np.ndarray  # the same for the stock each of the 200 placebo sets drew: sets x signals
    drawn_b: np.ndarray
    drawn_sym: np.ndarray

    def net(self, fee: float = FEE) -> np.ndarray:
        return self.a - self.b * fee

    def drawn(self, fee: float = FEE) -> np.ndarray:
        return self.drawn_a - self.drawn_b * fee


def signal_table(
    m: Market, sigs: list[Signal], hold: int, end: int, pools: list[np.ndarray], bump: float = 0.0
) -> Table:
    done: dict[tuple[int, int], tuple[float, float, float]] = {}
    nothing = (np.nan, np.nan, np.nan)

    def one(i: int, s: int) -> tuple[float, float, float]:
        if (i, s) not in done:
            sh = short(m, i, s, sigs[i].r, 1, sigs[i].u, hold, end, bump)
            done[i, s] = nothing if sh is None or sh.x is None else slot_return(m, sh)
        return done[i, s]

    own = np.array([one(i, g.sym) for i, g in enumerate(sigs)]).reshape(len(sigs), 3)
    shape = (len(PLACEBO_SEEDS), len(sigs))
    drawn_a, drawn_b = np.full(shape, np.nan), np.full(shape, np.nan)
    drawn_sym = np.full(shape, -1)
    for k, seed in enumerate(PLACEBO_SEEDS):
        draws = _draws(seed, len(sigs))
        for i, pool in enumerate(pools):
            if len(pool):
                s = int(pool[int(draws[i] * len(pool))])
                drawn_a[k, i], drawn_b[k, i], _ = one(i, s)
                drawn_sym[k, i] = s
    month = [m.dates[g.r + 1][:7] for g in sigs]
    return Table(own[:, 0], own[:, 1], own[:, 2], month, drawn_a, drawn_b, drawn_sym)


def summary(table: Table, keep: Any = None, fee: float = FEE) -> dict[str, Any]:
    """Count and means of the filled signals' net slot returns, or of those ``keep`` selects."""
    net = table.net(fee)
    keep = ~np.isnan(net) & (True if keep is None else np.asarray(keep, dtype=bool))
    if not keep.any():
        return {"n": 0}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # a signal none of whose draws filled
        matched = net[keep] - np.nanmean(table.drawn(fee)[:, keep], axis=0)
    months = [month for month, kept in zip(table.month, keep, strict=True) if kept]
    return {
        "n": int(keep.sum()),
        "mean": float(net[keep].mean()),
        "median": float(np.median(net[keep])),
        "share_above_zero": float((net[keep] > 0).mean()),
        "mean_without_best_2pct": _trimmed(net[keep]),
        "t_by_month": _t_by_month(months, net[keep]),
        "mean_before_costs": float(table.plain[keep].mean()),
        "mean_matched_excess": _mean(matched),
        "t_by_month_matched": _t_by_month(months, np.nan_to_num(matched)),
    }


def trimmed_comparison(table: Table, fee: float = FEE) -> dict[str, Any]:
    """The rule's mean net slot return against each placebo set's, the best 2% removed from each."""
    net = table.net(fee)
    sets = [row[~np.isnan(row)] for row in table.drawn(fee)]
    means = [_trimmed(row) for row in sets if len(row)]
    rule = _trimmed(net[~np.isnan(net)]) if (~np.isnan(net)).any() else 0.0
    middle = float(np.median(means)) if means else 0.0
    return {
        "rule_mean_without_best_2pct": rule,
        "placebo_sets_median_of_means_without_best_2pct": middle,
        "placebo_sets_median_of_means": float(np.median([row.mean() for row in sets if len(row)]))
        if means
        else 0.0,
        "share_of_placebo_sets_below": float(np.mean(np.array(means) < rule)) if means else 0.0,
        "ok": bool(means and rule > middle),
    }


def _zero_fee(points: dict[float, float]) -> dict[str, Any]:
    """The borrow fee at which a figure measured at several fees reaches zero, on a straight
    line between the two fees either side (beyond the last fee: the last two, carried on)."""
    fees = sorted(points)
    pairs = list(zip(fees, fees[1:], strict=False))
    inside = [(lo, hi) for lo, hi in pairs if points[lo] > 0 >= points[hi]]
    lo, hi = inside[0] if inside else pairs[0 if points[fees[0]] <= 0 else -1]
    slope = (points[hi] - points[lo]) / (hi - lo)
    return {
        "fee": lo - points[lo] / slope if slope else None,
        "beyond_the_fees_tried": not inside,
    }


def _numbers(result: dict[str, Any]) -> dict[str, Any]:
    drop = ("shorts", "curve", "benchmark_curve")
    return {k: v for k, v in result.items() if k not in drop}


def _by_year(years: Any) -> dict[str, int]:
    return dict(sorted(Counter(years).items()))


def _annual_excess(m: Market, base: dict[str, Any], start: int, a: int, b: int) -> float:
    """Points a year of the account over the benchmark between the closes of ``a`` and ``b``."""
    years = (m.days[b] - m.days[a]) / 365.25
    curve, bench = base["curve"], base["benchmark_curve"]
    account = (curve[b - start] / curve[a - start]) ** (1 / years) - 1
    return float(100 * (account - ((bench[b - start] / bench[a - start]) ** (1 / years) - 1)))


def evaluate(
    m: Market, hold: int, start: int, end: int, flagged: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """One hold: the base account, its 200 placebo accounts, the all-signals table and
    everything the card reports beside them. ``flagged``: accessions of events judged to be
    blank-cheque companies before any return was read; they stay in the account."""
    sigs, left = signals(m, start, end)
    pools, fallback = placebo_pools(m, sigs)
    base = run_account(m, sigs, hold, start, end, curve=True)
    placebo = placebo_accounts(m, sigs, hold, start, end, pools)
    table = signal_table(m, sigs, hold, end, pools)
    net = table.net()
    filled = ~np.isnan(net)
    everything = summary(table)

    years = sorted({month[:4] for month in table.month})

    def by_year(keep: Any = True) -> dict[str, Any]:
        in_year = {y: np.array([month[:4] == y for month in table.month]) for y in years}
        return {y: summary(table, in_year[y] & keep) for y in years}

    taken = np.zeros(len(sigs), dtype=bool)  # the signals the account shorted and covered
    taken[[sh.i for sh in base["shorts"] if sh.x is not None]] = True
    slot = np.sort(net[taken])
    worst = slot[: max(ceil(0.02 * len(slot)), 1)] if len(slot) else np.array([0.0])
    dollars = [  # the stock leg alone, in dollars
        sh.value * (1 - COST_PER_SIDE) - sh.shares * sh.cover * sh.ratio * (1 + COST_PER_SIDE)
        for sh in base["shorts"]
        if sh.x is not None
    ]

    by_fee = {f: run_account(m, sigs, hold, start, end, fee=f)["excess"] for f in FEES}
    mean_a, mean_b = float(table.a[filled].mean()), float(table.b[filled].mean())
    attacks = {}
    for bump in BUMPS:
        own = run_account(m, sigs, hold, start, end, bump=bump)
        others = placebo_accounts(m, sigs, hold, start, end, pools, bump=bump)
        attacks[f"+{bump:.0%}"] = {
            "excess": own["excess"],
            "placebo_share": float(np.mean(others < own["excess"])),
            "placebo_excess_median": float(np.median(others)),
            "all_signals_mean": summary(signal_table(m, sigs, hold, end, pools, bump)).get("mean"),
        }

    bank = np.array([g.bank for g in sigs], dtype=bool)
    drawn = table.drawn()
    drawn_bank = m.bank[np.maximum(table.drawn_sym, 0)] & (table.drawn_sym >= 0)
    clean = np.array([not flagged.intersection(g.accessions) for g in sigs], dtype=bool)
    unflagged = summary(table, clean)
    dividend = bisect_left(m.dates, "2018-06-15")  # the SPY file lacks this dividend
    first_2017 = bisect_left(m.dates, "2017-01-01") - 1  # the last session before 2017
    return {
        "hold": hold,
        "params": {"hold": hold} | PARAMS,
        "first_close": m.dates[start],
        "last_close": m.dates[end],
        "signals": len(sigs),
        "signals_by_year": _by_year(g.filed[:4] for g in sigs),
        "merged_or_left_out": left,
        **_numbers(base),
        "excess_from_2017": _annual_excess(m, base, start, first_2017, end)
        if start < first_2017 < end
        else None,
        "placebo_share": float(np.mean(placebo < base["excess"])),
        "placebo_excess_median": float(np.median(placebo)),
        "placebo_fallback_signals": fallback,
        "placebo_pool_sizes": {
            "smallest": int(min(map(len, pools), default=0)),
            "median": float(np.median([len(pool) for pool in pools])) if pools else 0.0,
        },
        "account_trades": {
            **summary(table, taken),
            "by_year": by_year(taken),
            "worst_slot": float(worst[0]),
            "largest_stock_leg_loss_dollars": float(min(dollars, default=0.0)),
            "mean_of_worst_2pct": float(worst.mean()),
            "open_across_2018-06-15": sum(
                sh.n < dividend <= (end if sh.x is None else sh.x) for sh in base["shorts"]
            ),
        },
        "all_signals": {
            **everything,
            "unfilled": int(sum(sell(m, g.sym, g.r, 1, g.u)[0] == 0 for g in sigs)),
            "cover_after_the_window": int(
                sum(sell(m, g.sym, g.r, 1, g.u)[0] > 0 for g in sigs) - filled.sum()
            ),
            "by_year": by_year(),
            "bank_like": summary(table, bank),
            "other": summary(table, ~bank),
            "placebo_draws_bank_like_mean": _mean(drawn[drawn_bank]),
            "placebo_draws_other_mean": _mean(drawn[~drawn_bank]),
            "placebo_draws_bank_like_share": float(
                (drawn_bank & ~np.isnan(drawn)).sum() / max((~np.isnan(drawn)).sum(), 1)
            ),
        },
        "without_best_trades": trimmed_comparison(table),
        "without_flagged_blank_cheque": {"flagged_signals": int((~clean).sum()), **unflagged},
        "borrow_fee": {
            "account_excess_by_fee": {f"{f:.0%}": by_fee[f] for f in FEES},
            "all_signals_mean_by_fee": {f"{f:.0%}": mean_a - mean_b * f for f in FEES},
            "break_even_all_signals": mean_a / mean_b if mean_b else None,
            "break_even_account": _zero_fee(by_fee),
        },
        "bars_end_cover": attacks,
        "worst_drop": _worst_drop(base["curve"]),
        "spy_worst_drop": _worst_drop(base["benchmark_curve"]),
        "placebo_excess": placebo.tolist(),
    }


def marks(row: dict[str, Any]) -> dict[str, bool]:
    """The card's ``extra_ok`` conditions (the judged window's; in tuning they are reported)."""
    everything, clean = row["all_signals"], row["without_flagged_blank_cheque"]
    return {
        "150+ trades": row["trades"] >= MIN_JUDGE_TRADES,
        "mean all-signal net slot return >= 0.5%": everything.get("mean", 0.0) >= MIN_NET,
        "mean matched excess > 0": everything.get("mean_matched_excess", 0.0) > 0,
        "above the placebo median without the best 2%": row["without_best_trades"]["ok"],
        "account excess > 0 at a 5% borrow fee": row["borrow_fee"]["account_excess_by_fee"]["5%"]
        > 0,
        "both absolute marks without flagged blank-cheque events": clean.get("mean", 0.0) >= MIN_NET
        and clean.get("mean_matched_excess", 0.0) > 0,
    }


def _moves(m: Market, sh: Short, end: int) -> np.ndarray:
    """The stock's one-day moves from the close of r to its cover (or the window's end)."""
    return (
        np.diff(m.lc[sh.sym, sh.r : (end if sh.x is None else sh.x) + 1])
        / m.lc[sh.sym, sh.r : (end if sh.x is None else sh.x)]
    )


def _trade_row(m: Market, sigs: list[Signal], sh: Short, end: int) -> dict[str, Any]:
    g = sigs[sh.i]
    moves = _moves(m, sh, end)
    big = int(np.abs(moves).argmax())
    covered = sh.x is not None
    net, per_fee, _ = slot_return(m, sh) if covered else (None, None, None)
    return {
        "symbol": m.symbols[sh.sym],
        "company": g.company,
        "company_number": g.cik,
        "accessions": list(g.accessions),
        "signal_day": g.filed,
        "signal_time": "filed on signal_day, no time of day: tradable from the next session",
        "days_since_first_425": g.lag,
        "reference_session": m.dates[sh.r],
        "order_day": m.dates[sh.n],  # a sell-short limit good for this session only
        "limit": float(LIMIT_MULT * m.c[sh.sym, sh.r]),
        "fill_distance": sh.u,
        "shares": sh.shares,
        "raw_per_adjusted": float(sh.ratio),  # dollars = shares x price x this
        "fill_day": m.dates[sh.n],
        "fill_price": float(sh.sale),
        "filled_at_the_open": sh.at_open,
        "cover_day": m.dates[sh.x] if covered else None,
        "cover_price": float(sh.cover) if covered else None,
        "bars_ended": sh.ended,
        "open_at_end": not covered,
        "net_slot_return": net - per_fee * FEE if covered else None,
        "spy_return": float(m.spy_c[sh.x] / m.spy_o[sh.n] - 1) if covered else None,
        "largest_day_move": [m.dates[sh.r + 1 + big], float(moves[big])],
        "largest_day_fall": float(moves.min()),
    }


def details(m: Market, hold: int, start: int, end: int) -> dict[str, Any]:
    """The by-year table, the paired histories and the trade list of the chosen variant."""
    sigs, _ = signals(m, start, end)
    pools, _ = placebo_pools(m, sigs)
    base = run_account(m, sigs, hold, start, end, curve=True)
    curve, bench = base["curve"], base["benchmark_curve"]
    by_year = []
    for year in sorted({day[:4] for day in m.dates[start : end + 1]}):
        last = max(t for t in range(start, end + 1) if m.dates[t][:4] == year) - start
        first = max(min(t for t in range(start, end + 1) if m.dates[t][:4] == year) - start - 1, 0)
        account, index = curve[last] / curve[first] - 1, bench[last] / bench[first] - 1
        by_year.append(
            {
                "year": year,
                "account": float(account),
                "spy": float(index),
                "excess": float(account - index),
                "trades_entered": sum(m.dates[sh.n][:4] == year for sh in base["shorts"]),
            }
        )

    paired = []
    for seed in PAIRED_SEEDS:
        rng = np.random.default_rng(seed)
        us = rng.uniform(*U_RANGE, len(sigs))
        drawn = [g._replace(u=float(u)) for g, u in zip(sigs, us, strict=True)]
        missed = rng.random(len(sigs)) < MISSED
        how = {"missed": missed}
        rule = run_account(m, drawn, hold, start, end, **how)["excess"]
        other = run_account(
            m, drawn, hold, start, end, pools=pools, draws=rng.random(len(sigs)), **how
        )["excess"]
        paired.append({"seed": seed, "excess": rule, "placebo_excess": other})
    excess = [row["excess"] for row in paired]
    trades = [_trade_row(m, sigs, sh, end) for sh in base["shorts"]]
    # Reported only (audit notes 1 and 2): every filled signal as its own short, slots ignored,
    # as the absolute marks count them. A spin-off reads as a fall, a false gain for a short.
    alone = [short(m, i, g.sym, g.r, 1, g.u, hold, end, 0.0) for i, g in enumerate(sigs)]
    alone = [sh for sh in alone if sh is not None and sh.x is not None]
    falls = [(sh, _moves(m, sh, end)) for sh in alone]
    return {
        "all_signals_one_day_falls_of_20pct_or_more": [
            f"{m.symbols[sh.sym]} {sigs[sh.i].company} {m.dates[sh.r + 1 + int(moves.argmin())]} "
            f"{moves.min():+.1%}"
            for sh, moves in falls
            if moves.min() <= BIG_FALL
        ],
        # counted in the all-signals table though the account skips them as already short
        "all_signals_entered_while_the_same_stock_is_short": [
            f"{m.symbols[sh.sym]} {sigs[sh.i].filed}"
            for sh in alone
            if any(o.sym == sh.sym and o.n < sh.n <= o.x for o in alone)
        ],
        "by_year": by_year,
        "paired_histories": {
            "draw": "u uniform on 0.3% to 0.7% a trade and a random 10% of signals missed, "
            "numpy default_rng(seed), seeds 0 to 39; the placebo history shares both",
            "median_excess": median(excess),
            "worst_excess": min(excess),
            "share_ahead_of_spy": sum(x > 0 for x in excess) / len(excess),
            "share_ahead_of_paired_placebo": sum(
                row["excess"] > row["placebo_excess"] for row in paired
            )
            / len(paired),
            "histories": paired,
        },
        "one_day_falls_of_20pct_or_more": [
            f"{row['symbol']} {row['company']} {row['largest_day_move'][0]} "
            f"{row['largest_day_fall']:+.1%}"
            for row in trades
            if row["largest_day_fall"] <= BIG_FALL
        ],
        "trade_list": trades,
    }


def choose(rows: dict[int, dict[str, Any]]) -> int:
    """The card's selection rule: the default unless a challenger with 75 or more trades beats
    it on placebo share by 10 points, on account excess and on mean matched excess; among
    those the highest placebo share, then the lowest number."""
    default = rows[1]

    def matched(row: dict[str, Any]) -> float:
        return row["all_signals"].get("mean_matched_excess", 0.0)

    better = [
        number
        for number, row in rows.items()
        if number != 1
        and row["trades"] >= MIN_TUNE_TRADES
        and row["placebo_share"] - default["placebo_share"] >= 0.10 - 1e-9
        and row["excess"] > default["excess"]
        and matched(row) > matched(default)
    ]
    return min(better, key=lambda n: (-rows[n]["placebo_share"], n), default=1)


def gate(row: dict[str, Any]) -> dict[str, bool]:
    """The tuning gate, on the chosen variant at a 1% borrow fee."""
    return {
        "account excess over SPY > 0": bool(row["excess"] > 0),
        "beats 70% of its 200 placebo accounts": bool(row["placebo_share"] >= SHADOW),
        "mean all-signal net slot return > 0": bool(row["all_signals"].get("mean", 0.0) > 0),
    }


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def _tier(share: float) -> int:
    return (share >= SHADOW) + (share >= PASS)


def selfcheck() -> None:
    """The card's engine checks on a hand-made stock with SPY flat at $1 (so the pair rounds to
    a dollar): a flat slot loses exactly its costs, a stock up 10% loses 10% more; the three
    fills; the bars-end cover."""
    pool = np.arange(1.0, 11.0)
    assert fifth(pool, pool).tolist() == [1, 1, 2, 2, 3, 3, 4, 4, 5, 5]
    assert BAD_NAME.search("ACME UNITS") and not BAD_NAME.search("PEOPLE'S UNITED FINANCIAL")
    cost, u, hold, t_end = COST_PER_SIDE, 0.005, 20, 29

    def market(c: np.ndarray, o: np.ndarray | None = None, h: np.ndarray | None = None) -> Any:
        o = c.copy() if o is None else o
        has, lc, run = _carry(c)
        m = SimpleNamespace(o=o, h=o.copy() if h is None else h, c=c, rc=c * 2, lc=lc, _paths={})
        m.has, m.run, m.v = has, run, np.full(c.shape, 1e6)
        m.spy_o = m.spy_c = np.ones(c.shape[1])
        m.days, m.symbols = np.arange(c.shape[1]) + _epoch("2017-01-02"), ["X"]
        return m

    sig = Signal(1, 0, "2017-01-01", 0.0, 1, 1, ("a",), 0, "X", 0, u, False)
    losses = []
    for last in (10.0, 11.0):
        c = np.full((1, t_end + 1), 10.0)
        c[0, 2 + hold] = last  # sold on session 2, covered at the close of session 22
        m = market(c)
        out = run_account(m, [sig], hold, 0, t_end)
        (sh,) = out["shorts"]
        assert sh.shares == floor(SLOT_FRAC * ACCOUNT / 20) == 37 and sh.x == 2 + hold
        stock = 740 * ((last / 10) * (1 + u) * (1 + cost) - (1 - u) * (1 - cost))
        fee = 74 * (10 * hold + last) * FEE / YEAR_SESSIONS
        pair = floor(740 * (1 - u) + 0.5) * 2 * cost
        loss = -out["net_return"] * ACCOUNT
        # two cents: the 10 bps on the few base shares sold to bring the cash back to zero
        assert 0 <= loss - (stock + fee + pair) < 0.02 + (last - 10) * 0.1, loss
        net, per_fee, plain = slot_return(m, sh)
        assert abs(net - (-(last / 10 * (1 + u) / (1 - u) - 1) - 4 * cost)) < 1e-12
        assert abs(per_fee - (10 * hold + last) / (10 * (1 - u)) / YEAR_SESSIONS) < 1e-12
        assert abs(plain + (last / 10 - 1)) < 1e-12
        losses.append(loss)
    assert abs(losses[1] - losses[0] - 74 * (1 + u) * (1 + cost)) < 0.15  # 10% of the $740 slot

    # the three fills: at the open less u, at the limit, nothing
    for opened, high, want in (
        (10.0, 10.0, (5, 10 * (1 - u), True)),
        (9.72, 9.8, (5, 9.7, True)),  # the open less u is under the limit: the limit
        (9.5, 9.8, (5, 9.7, False)),  # opens under the limit, trades up through it
        (9.5, 9.7, (0, 0.0, False)),  # a touch fills nothing
    ):
        c = np.full((1, 4), 10.0)
        o, h = c.copy(), c.copy()
        o[0, 2], h[0, 2] = opened, high
        got = sell(market(c, o, h), 0, 1, 5, u)
        assert got[0] == want[0] and abs(got[1] - want[1]) < 1e-12 and got[2] == want[2], got

    # bars end on session 5: covered on the fifth session without a bar at the last close
    c = np.full((1, 15), 10.0)
    c[0, 5:] = np.nan
    assert path(market(c), 0, 2, hold, 14) == (9, 10.0, 80.0, True)
    assert path(market(np.full((1, 15), 10.0)), 0, 2, hold, 14) == (None, 10.0, 130.0, False)


def checks(trial: Trial) -> None:
    """The card's checks before tuning: counts, names and fills only; no return is printed."""
    m = load(trial)
    start, end = _window(m, date(2016, 1, 1), trial.visible_end)
    print(f"newest date read {m.newest}; sessions {m.dates[start]} to {m.dates[end]}")
    print(f"factor repairs {len(m.repairs)}, unconfirmed steps left {m.factor_steps_left}")
    print(f"pool matrix against the ticker lookup, 300 probes: {m.reach_mismatch} mismatches")
    print("\ncheck 1, S-4 accessions by year: registrants (4 = four or more), 425 share")
    for year, row in m.structure.items():
        print(
            f"  {year}: {row['s4']} S-4s, by registrants {row['registrants']}; one registrant "
            f"{row['one_registrant']}, of which a 425 in the prior 150 days {row['with_425']} "
            f"= {row['share_with_425']:.1%}"
        )
    print("\ncheck 2, counts:")
    for name, count in m.funnel.items():
        print(f"  {name}: {count}")
    print("  passes by year:", _by_year(e.filed[:4] for e in m.events))
    for label, found in m.notes.items():
        print(f"  {label}: {len(found)}")
        for line in found:
            print(f"    {line}")
    sigs, left = signals(m, start, end)
    print(
        f"  signals {len(sigs)} {_by_year(g.filed[:4] for g in sigs)} on "
        f"{len({g.sym for g in sigs})} stocks; merged or left out {left}"
    )
    print(
        "  by quarter:",
        _by_year(f"{g.filed[:4]}Q{(int(g.filed[5:7]) + 2) // 3}" for g in sigs),
    )
    lags = [g.lag for g in sigs]
    print(
        f"  days from the first 425 to the S-4: median {np.median(lags):.0f}, quartiles "
        f"{np.percentile(lags, [25, 75]).tolist()}"
    )
    pools, fallback = placebo_pools(m, sigs)
    sizes = [len(pool) for pool in pools]
    whole = [len(m.cells(g.r)[0]) for g in sigs]
    print(
        f"  placebo pool on signal days: median {int(np.median(whole))}"
        f", smallest {min(whole)}; candidates in the signal's cell: "
        f"median {int(np.median(sizes))}, 5th pct {int(np.percentile(sizes, 5))}, smallest "
        f"{min(sizes)}; fallbacks {fallback}"
    )
    print(
        "  by return fifth",
        _by_year(g.q for g in sigs),
        "by volatility fifth",
        _by_year(g.vq for g in sigs),
        f"; bank-like {sum(g.bank for g in sigs)}; median dollar volume "
        f"${np.median([g.dv for g in sigs]) / 1e6:.0f}m",
    )
    for hold in VARIANTS.values():
        account = run_account(m, sigs, hold, start, end)
        ended = sum(path(m, g.sym, g.r + 1, hold, end)[3] for g in sigs)
        print(
            f"  hold {hold}: orders {account['orders']}, filled {account['trades']}, skipped "
            f"{account['skipped']}, open at the end {account['open_at_end']}; signals whose "
            f"bars end before the cover {ended}"
        )

    ordered = sorted(sigs, key=lambda g: (g.filed, m.symbols[g.sym]))
    print("\ncheck 3, twenty default signals (seed 20261217): index name | securities() names")
    for g in random.Random(SEED).sample(ordered, 20):
        symbol = m.symbols[g.sym]
        print(f"  {g.filed} {symbol:<6} {g.company} | {' / '.join(m.names.get(symbol, []))}")
    print("\ncheck 4, every tuning signal: filed, ticker, index name | price-file name, $m a day")
    for g in ordered:
        symbol = m.symbols[g.sym]
        print(
            f"  {g.filed} {symbol:<6} {g.company[:40]:<40} | "
            f"{' / '.join(m.names.get(symbol, []))[:60]:<60} {g.dv / 1e6:7.0f} lag {g.lag}"
        )
    print("\ncheck 5, engine self-checks: passed (asserts in selfcheck, run before every stage)")
    print("\ncheck 6, ten fills (seed 20261217): close of r, limit, u | bar on n | fill")
    for g in random.Random(SEED).sample(ordered, 10):
        s, n = g.sym, g.r + 1
        filled, price, at_open = sell(m, s, g.r, floor(750 / m.rc[s, g.r]), g.u)
        print(
            f"  {m.symbols[s]:<6} r {m.dates[g.r]} close {m.c[s, g.r]:.4f} limit "
            f"{LIMIT_MULT * m.c[s, g.r]:.4f} u {g.u:.5f} | {m.dates[n]} open {m.o[s, n]:.4f} "
            f"high {m.h[s, n]:.4f} volume {m.v[s, n]:,.0f} | {filled} shares at {price:.4f} "
            f"({'open less u' if at_open else 'limit'}; "
            f"open x (1 - u) = {m.o[s, n] * (1 - g.u):.4f})"
        )


def _line(number: int, row: dict[str, Any]) -> str:
    everything = row["all_signals"]
    return (
        f"{number} hold {row['hold']:>2} signals {row['signals']:>4} trades {row['trades']:>4} "
        f"net {row['net_return']:+7.1%} spy {row['spy_return']:+7.1%} "
        f"excess {row['excess']:+6.2f} placebos {row['placebo_share']:4.0%} | all signals "
        f"n {everything['n']} net slot {everything['mean']:+.2%} median "
        f"{everything['median']:+.2%} matched {everything['mean_matched_excess']:+.2%} "
        f"t {everything['t_by_month']:+.1f} | excess from 2017 {row['excess_from_2017']:+.2f}, "
        f"over SPY's price alone {row['excess_over_spy_price']:+.2f}, at a 5% fee "
        f"{row['borrow_fee']['account_excess_by_fee']['5%']:+.2f}; break-even fee "
        f"{row['borrow_fee']['break_even_all_signals']:.1%} a signal; slots open across "
        f"2018-06-15 {row['account_trades']['open_across_2018-06-15']}"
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
    for number, hold in VARIANTS.items():
        rows[number] = row = {"variant": number, **evaluate(m, hold, start, end)}
        row["eligible"] = row["trades"] >= MIN_TUNE_TRADES
        trial.tune(
            variant(number),
            note=f"variant {number}: {row['trades']} trades, excess {row['excess']:+.2f} pts/yr, "
            f"ahead of {row['placebo_share']:.0%} of placebos, mean all-signal net slot return "
            f"{row['all_signals']['mean']:+.2%}, matched excess "
            f"{row['all_signals']['mean_matched_excess']:+.2%}",
        )
        print(_line(number, row), flush=True)
    chosen = choose(rows)
    gated = gate(rows[chosen])
    out = {
        "trial": NAME,
        "newest_date_read": m.newest,
        "funnel": m.funnel,
        "index_structure": m.structure,
        "factor_repairs": len(m.repairs),
        "fill_distance": "one u a signal, uniform on 0.3% to 0.7%, random.Random(20261217), "
        "drawn in the order of entry session and symbol",
        "chosen_variant": chosen,
        "chosen_params": variant(chosen),
        "gate": gated,
        "gate_met": all(gated.values()),
        # the judged window's conditions on the tuning years: reported, not part of the gate
        "pass_mark_conditions_on_tuning_years": marks(rows[chosen]),
        "variants": list(rows.values()),
        "chosen_details": details(m, VARIANTS[chosen], start, end),
        "seconds": round(time.time() - began),
    }
    _write("tune.json", out)
    print(
        f"chosen variant {chosen}; tuning gate {gated}: "
        f"{'met' if out['gate_met'] else 'NOT met: ended in tuning'}"
    )
    return out


def _tuned() -> tuple[int, int]:
    tuned = json.loads((OUT / "tune.json").read_text())
    if not tuned["gate_met"]:
        raise SystemExit("the tuning gate is not met: the trial ended in tuning, nothing is frozen")
    return tuned["chosen_variant"], VARIANTS[tuned["chosen_variant"]]


def judge_events(trial: Trial) -> None:
    """Freeze the chosen variant and list the 2020-25 signals by name. No return is computed
    and no price after a signal's reference session is used."""
    number, _ = _tuned()
    if trial.state == "open":  # a run that died after its freeze: the same block
        first, last = trial.open_window
    else:
        first, last = trial.freeze(variant(number))
    m = load(trial)
    assert m.newest <= last.isoformat(), f"judging read {m.newest}, after {last}"
    sigs, left = signals(m, *_window(m, first, last))
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "events_2020_25.csv").open("w", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(
            [
                "filing_date",
                "ticker",
                "index_name",
                "price_file_name",
                "dollar_volume_60_bars",
                "days_since_first_425",
                "accessions",
            ]
        )
        for g in sorted(sigs, key=lambda g: (g.filed, m.symbols[g.sym])):
            symbol = m.symbols[g.sym]
            row = [g.filed, symbol, g.company, " / ".join(m.names.get(symbol, []))]
            row += [round(g.dv), g.lag, " ".join(g.accessions)]
            out.writerow(row)
            print(*row, sep=" | ")
    print(f"{len(sigs)} signals {_by_year(g.filed[:4] for g in sigs)}; merged or left out {left}")
    print(f"funnel {m.funnel}")
    print(f"write {OUT / 'spac_flags.csv'} (accession, reason; may be empty), then run judge")


def judge(trial: Trial) -> None:
    number, hold = _tuned()
    flags = OUT / "spac_flags.csv"
    if trial.state != "open" or not flags.exists():
        raise SystemExit("run judge-events, then write spac_flags.csv (it may be empty)")
    flagged = frozenset(ACCESSION.findall(flags.read_text()))
    first, last = trial.open_window
    m = load(trial)
    assert m.newest <= last.isoformat(), f"judging read {m.newest}, after {last}"
    start, end = _window(m, first, last)
    row = evaluate(m, hold, start, end, flagged)
    more = details(m, hold, start, end)
    extra = marks(row)
    extra_ok = all(extra.values())
    payload = {
        "trial": NAME,
        "variant": number,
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
        "flagged_accessions": sorted(flagged),
        # the verdict must say so when the two readings of the benchmark differ in sign
        "benchmark_readings_disagree": (row["excess"] > 0) != (row["excess_over_spy_price"] > 0),
        # the verdict must say so when a dearer bars-end cover puts the share across a mark
        "bars_end_cover_crosses_a_mark": any(
            _tier(attack["placebo_share"]) != _tier(row["placebo_share"])
            for attack in row["bars_end_cover"].values()
        ),
        "factor_steps_left": m.factor_steps_left,
        "factor_repairs": len(m.repairs),
        "funnel": m.funnel,
        "index_structure": m.structure,
        **row,
        **more,
    }
    _write("judge.json", payload)  # before the record, so a failed write leaves the block open
    payload["result"] = result = trial.record(
        params=variant(number),
        excess=row["excess"],
        placebo_share=row["placebo_share"],
        extra_ok=extra_ok,
        note=f"variant {number}: {row['trades']} trades, mean all-signal net slot return "
        f"{row['all_signals'].get('mean', 0.0):+.2%}, extra {extra}",
    )
    _write("judge.json", payload)
    print(
        f"{result}: excess {row['excess']:+.2f} pts/yr, ahead of {row['placebo_share']:.0%} of "
        f"placebos, {row['trades']} trades, extra_ok {extra_ok} {extra}"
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
            protocol="recent",
            max_variants=MAX_VARIANTS,
        )


if __name__ == "__main__":
    stages = {"checks": checks, "tune": tune, "judge-events": judge_events, "judge": judge}
    stage = stages.get(sys.argv[1] if len(sys.argv) == 2 else "")
    if stage is None:
        raise SystemExit(
            "usage: python -m trials.acquirer_s4_registration_short.run "
            "checks|tune|judge-events|judge"
        )
    selfcheck()
    stage(open_trial())
