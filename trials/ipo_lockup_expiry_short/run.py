"""ipo_lockup_expiry_short: sell a recent IPO short N sessions before the day its holders'
lock-up ends, paired with an equal purchase of SPY, and cover at that day's close.

The rule, its three tuning variants, the choice rule, the checks, the tuning gate and the pass
mark are fixed in ``card.md`` (written 2026-12-18 before any run); this script implements that
card and nothing else. Backtest only: no short order goes to any account.

Rule (default): an IPO is a common stock whose first bar is on or after 2016-02-01 and whose name
matches a 424B4 or 424B1 filed from 4 days before to 7 days after that bar. Its prospectus must
state one fixed holders' lock-up of 90 to 365 days with no shorter tier, early release or
extension (``terms.py``, the card's parser). E is the first session on or after the first bar's
date plus that length. At the close of r = E - N - 1 the stock needs 61 bars, $5 or more, a
median of $10 million a day over 60 bars and no short-sale price test. On n = E - N a sell-short
limit at 0.97 x the close of r for 5% of the account, ten slots, open shorts at most half the
account, each short paired with SPY of equal size; cover at the close of E. 10 bps a side on both
legs, the sale 0.3% to 0.7% under the open and the cover the same distance over the close, a
borrow fee of 1% a year (25% as the attack). $15,000, whole shares, no stop.

The engine (SPY pair, slots, borrow fee, bars-end cover, matched placebo accounts) is that of
``trials/acquirer_s4_registration_short/run.py``, imported, as the card says to reuse it.

    uv run python -m trials.ipo_lockup_expiry_short.run terms         (the lock-up table; no prices)
    uv run python -m trials.ipo_lockup_expiry_short.run read SYMBOL   (a lock-up text to read)
    uv run python -m trials.ipo_lockup_expiry_short.run checks        (counts and fills, no returns)
    uv run python -m trials.ipo_lockup_expiry_short.run tune
    uv run python -m trials.ipo_lockup_expiry_short.run judge-events
    uv run python -m trials.ipo_lockup_expiry_short.run judge
"""

from __future__ import annotations

import calendar
import csv
import json
import random
import re
import sys
import time
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from hashlib import sha256
from math import ceil, floor
from statistics import median
from types import SimpleNamespace
from typing import Any, NamedTuple

import numpy as np
import polars as pl

from quant_research.backtesting.limit_fills import COST_PER_SIDE
from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common
from trials.acquirer_s4_registration_short import run as eng
from trials.first_13g_infrequent_filer.run import _carry, _epoch, _mean, fifth
from trials.insider_cluster_thin.run import _window, _worst_drop, repair_factors
from trials.ipo_lockup_expiry_short import terms as lockup
from trials.ipo_quiet_period_runup.run import (
    BAD_NAME,
    MATCH_DAYS,
    MIN_LISTING,
    Ipo,
    key,
    prospectuses,
)

NAME = "ipo-lockup-expiry-short"
OUT = common.OUT / "ipo_lockup_expiry_short"
QUESTION = (
    "Insiders and early investors in an IPO agree with the underwriters not to sell for a "
    "stated period, usually 180 days; the date is in the prospectus. Does selling a recent IPO "
    "short in the weeks before that date, paired with an equal purchase of SPY, and covering at "
    "the close of the first session the holders may sell, earn more than SPY alone, more than "
    "the same short in seasoned stocks of the same recent return and volatility over the same "
    "days, and more than the same short in the same IPOs at other points of their first year, "
    "after trading costs and a borrow fee, on a $15,000 account? Only IPOs whose prospectus "
    "gives one fixed date are traded. Backtest only; no short order goes to any account."
)
BENCHMARK = (
    "SPY bought at the first session's close in whole shares and held over the same days; the "
    "account holds the same SPY and each short is paired with SPY of equal size"
)
PASS_MARK = (
    "2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over SPY "
    "> 0; beats 90% of 200 placebo accounts of same-day shorts in seasoned stocks matched on "
    "60-session return and volatility fifths = pass, 70% = shadow candidate; needs 100+ trades, "
    "mean all-signal net slot return (SPY less the stock) >= 2% an event, above its matched "
    "placebo shorts and above the same IPOs shorted in two other windows, above the placebo "
    "median with the best 2% of trades removed from both, account excess > 0 at a 25% borrow "
    "fee, and the size and placebo marks holding without events flagged from the prospectus "
    "text before any return was read"
)
MAX_VARIANTS = 3

REFERENCE = {  # the card's parser and table: file in artifacts/quant-factory/cycle-7, SHA-256
    "c7_lockup_excerpts.py": "4b27047d7433d5d09fbb70c272a4ab4af199a7ab8956f395ffc63bb4c22be929",
    "c7_lockup_terms.py": "7fa95f9b5331ec3de851b3d225067852a2c8c5837bb5b5793fd9fe156601133f",
    "lockup_terms.csv": "095dd8440f316c20ddfc6a3292819c04e78da13be03e30a011fd8c3d38e2a26b",
}
TABLE = OUT / "lockup_terms.csv"  # written by the terms stage, read by every later one

FEE, FEE_ATTACK = 0.01, 0.25  # borrow fee a year
FEES = (0.0, 0.01, 0.05, 0.10, 0.25, 0.50)
BUMPS = (0.10, 0.30)  # the bars-end cover at the last close plus this much, as an attack
U_RANGE = (0.003, 0.007)
SEED = 20261218
PAIRED = (
    ("10% of signals missed", range(40), 0.10),
    ("30% of signals missed", range(100, 140), 0.30),
)
MIN_TUNE_TRADES, MIN_JUDGE_TRADES = 35, 100
MIN_NET = 0.02  # the size mark: mean net slot return an event
BIG_FALL = -0.20  # a one-day fall this large in a trade is listed by name (spin-offs)
MIN_PRICE, MIN_DV = 5.0, 10_000_000.0
BARS = 60  # dollar volume, return and volatility are over the last 60 bars
MIN_BARS = BARS + 1  # from the first bar through r
YEAR, YEAR_BARS, EARLY_SHARE = 252, 240, 0.95  # the placebo pool: listed more than a year
MIN_CELL = 5  # fewer candidates in a cell: the volatility fifth alone
AFTER_GAP = 21  # the after window is sold this many sessions after the event day
BEFORE_MIN = 20  # the before window's sale is at least this many sessions after the first bar
ACCESSION = re.compile(r"\d{10}-\d{2}-\d{6}")
READ_PAD = (250, 900)  # the read stage prints this much text before and after a lock-up word

PARAMS: dict[str, Any] = {"slots": eng.SLOTS, "slot_frac": eng.SLOT_FRAC, "limit_mult": 0.97}
VARIANTS = {1: 10, 2: 20, 3: 40}  # N: sessions before the event day; nothing else varies
# status in the lock-up table -> the length used; None: the parsed one. Only the first is traded.
GROUPS: dict[str, tuple[tuple[str, ...], tuple[int, str] | None]] = {
    "eligible": (("eligible",), None),
    "info: early release or shorter tier, flat day 180": (
        ("early release", "shorter tier"),
        (180, "d"),
    ),
    "info: extension wording, parsed length": (("extension",), None),
    "info: no length parsed, flat day 180": (("no length",), (180, "d")),
}


def variant(number: int) -> dict[str, Any]:
    return {"sessions_before": VARIANTS[number]} | PARAMS


class Signal(NamedTuple):
    """One IPO that passed the terms rule and the stock tests at its reference session. The
    first six fields are what the imported engine reads."""

    r: int  # reference session: E - N - 1
    sym: int
    filed: str  # the prospectus filing day
    dv: float
    q: int  # fifth of the 60-bar return on r among the session's placebo pool
    vq: int  # fifth of the 60-bar volatility
    u: float  # the trade's fill distance
    ipo: int  # index in Market.ipos
    e: int  # the event session
    length: str  # the lock-up length used, "180d" or "6m"


class Other(NamedTuple):
    """The other-window placebo: the same stock shorted over the before window (row 0) and the
    after window (row 1), a column per signal, NaN where there is none. Net = a - b x fee."""

    a: np.ndarray
    b: np.ndarray
    dropped: dict[str, int]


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
    nbars: np.ndarray  # bars from the first bar through this session
    first: np.ndarray  # session of each symbol's first bar
    dv: np.ndarray  # median raw close x volume over the symbol's last 60 bars
    p60: np.ndarray
    v60: np.ndarray
    price_test: np.ndarray  # the low 10% or more under the previous bar's close
    pool: np.ndarray  # may be drawn by a placebo on this session
    spy_o: np.ndarray
    spy_c: np.ndarray
    ipos: list[Ipo]
    terms: dict[str, dict[str, str]]  # the lock-up table by prospectus path
    funnel: dict[str, int]
    names: dict[str, list[str]]  # securities(): symbol -> "kind: name"
    newest: str  # the newest date read from any file
    repairs: list[dict[str, Any]]
    factor_steps_left: int
    _cells: dict[int, tuple[np.ndarray, ...]] = field(default_factory=dict)
    _paths: dict[tuple[int, int, int, int], tuple[int | None, float, float, bool]] = field(
        default_factory=dict
    )

    def cells(self, r: int) -> tuple[np.ndarray, ...]:
        """The session's pool with each member's return and volatility fifth."""
        if r not in self._cells:
            members = np.flatnonzero(self.pool[:, r])
            assert len(members), f"no placebo pool on {self.dates[r]}"
            p, v = np.sort(self.p60[members, r]), np.sort(self.v60[members, r])
            q, vq = fifth(p, self.p60[members, r]), fifth(v, self.v60[members, r])
            self._cells[r] = (members, q, vq, p, v)
        return self._cells[r]


def _sha(path: Any) -> str:
    return sha256(path.read_bytes()).hexdigest()


def reference() -> dict[str, dict[str, str]]:
    """The card's table by prospectus path, after checking that it and the two parser files
    are the ones the card pins."""
    for name, want in REFERENCE.items():
        assert _sha(lockup.ROOT / name) == want, f"{name} is not the file the card pins"
    with (lockup.ROOT / "lockup_terms.csv").open(newline="") as handle:
        return {row["path"]: row for row in csv.DictReader(handle)}


def terms_table() -> dict[str, dict[str, str]]:
    """This script's lock-up table (the terms stage's), asserted equal to the card's in status,
    L and unit for every row: the rule may not change once tuning starts."""
    if not TABLE.exists():
        raise SystemExit("run the terms stage first")
    with TABLE.open(newline="") as handle:
        mine = {row["path"]: row for row in csv.DictReader(handle)}
    ref = reference()
    assert mine.keys() == ref.keys() and len(mine) == 1668, "the table's rows differ"
    for path, row in mine.items():
        got, want = (row["status"], row["L"], row["unit"]), ref[path]
        assert got == (want["status"], want["L"], want["unit"]), f"{path}: {got}"
    return mine


def terms_stage() -> None:
    """Parse all 1,668 prospectuses with ``terms.py`` and compare with the card's table. Terms
    only: no price file is opened. The files are read as text and nothing else."""
    lockup.selfcheck()
    ref = reference()
    began = time.time()
    rows = [lockup.build(row) for row in lockup.rows()]
    wrong = [
        row["path"]
        for row in rows
        if (row["status"], str(row["L"]), row["unit"])
        != (ref[row["path"]]["status"], ref[row["path"]]["L"], ref[row["path"]]["unit"])
    ]
    assert len(rows) == len(ref) == 1668 and not wrong, f"{len(wrong)} rows differ: {wrong[:5]}"
    OUT.mkdir(parents=True, exist_ok=True)
    with TABLE.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    same_text = sum(row["sentence"] == ref[row["path"]]["sentence"] for row in rows)
    print(
        f"terms: {len(rows)} prospectuses parsed from the downloaded files in "
        f"{time.time() - began:.0f} s; status, L and unit equal the card's table in all "
        f"{len(rows)}; matched sentence identical in {same_text}; selfcheck passed"
    )
    print("year  IPOs " + " ".join(f"{name[:15]:>15}" for name in lockup.STATUSES))
    for year in sorted({row["listed"][:4] for row in rows}):
        found = Counter(row["status"] for row in rows if row["listed"][:4] == year)
        print(
            f"{year:>4} {sum(found.values()):>5} "
            + " ".join(f"{found[name]:>15}" for name in lockup.STATUSES)
        )
    print(f"wrote {TABLE}")


def _section(text: str) -> int:
    """Where the section "Shares eligible for future sale" starts: the mention of that title
    outside quotation marks (a heading, not a cross-reference) with the most lock-up words in
    the 8,000 characters after it, the later on a tie (0 when there is none)."""
    title = r"(?i)(?<![“\"'‘]) ?shares\s+eligible\s+for\s+future\s+sales?(?![”\"'’,.]*[”\"])"
    starts = [found.start() for found in re.finditer(title, text)]
    return max(
        starts, key=lambda at: (len(lockup.LOCKWORD.findall(text[at : at + 8000])), at), default=0
    )


def read_stage(symbols: list[str]) -> None:
    """Print, for a hand-check, the lock-up description from the section "Shares eligible for
    future sale" to the end of the prospectus (that section and "Underwriting"): the text
    from 250 characters before each lock-up word to 900 after it, joined where they overlap.
    Text only."""
    for row in lockup.rows():
        if row["symbol"] not in symbols:
            continue
        text = lockup.text_of(lockup.file_of(row))
        start = _section(text)
        # "Legal matters" follows "Underwriting"; the financial statements after it are not read
        legal = re.search(r"(?i)legal\s+matters.{0,400}?passed\s+upon", text[start:])
        stop = start + legal.start() if legal else len(text)
        spans: list[list[int]] = []
        for found in lockup.LOCKWORD.finditer(text, start, stop):
            a, b = max(start, found.start() - READ_PAD[0]), found.end() + READ_PAD[1]
            if spans and a <= spans[-1][1]:
                spans[-1][1] = b
            else:
                spans.append([a, b])
        got = lockup.build(row)
        print(
            f"\n##### {row['symbol']} listed {row['listed']} {row['company']} | "
            f"{lockup.file_of(row).name} | status {got['status']} L {got['L']}{got['unit']} "
            f"lengths {got['lengths']} early [{got['early']}] extension {got['extension']} | "
            f"{len(text):,} characters, read from {start:,} to {stop:,}"
        )
        for a, b in spans:
            print(f"--- {a:,} to {min(b, len(text)):,}\n{text[a:b]}")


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
    first = has.argmax(axis=1)
    nbars = np.cumsum(has, axis=1)
    in_year = nbars.copy()
    in_year[:, YEAR:] -= nbars[:, :-YEAR]
    year = has & (in_year >= YEAR_BARS)  # bars on 240 of the 252 sessions ending here
    # in the file's first 252 sessions: a bar on its first session and on 95% of those since
    early = min(YEAR, len(dates))
    year[:, :early] = (
        has[:, :early] & has[:, :1] & (nbars[:, :early] >= EARLY_SHARE * (np.arange(early) + 1))
    )
    with np.errstate(invalid="ignore"):
        price_test = np.zeros(shape, dtype=bool)
        price_test[:, 1:] = lo[:, 1:] / lc[:, :-1] - 1 <= eng.PRICE_TEST
        liquid = (rc >= MIN_PRICE) & (dv >= MIN_DV)
    history = ~np.isnan(p60) & ~np.isnan(v60)

    # securities(): only kind and name are read (first, last and bars describe the future)
    rows: dict[str, list[tuple[str, str]]] = {}
    for symbol, kind, name in common.securities().select("symbol", "kind", "name").iter_rows():
        rows.setdefault(symbol, []).append((kind, name or ""))
    name_ok = np.array(
        [
            any(kind == "common" for kind, _ in rows.get(s, []))
            and not any(BAD_NAME.search(name.upper()) for _, name in rows.get(s, []))
            for s in symbols
        ]
    )
    pool = year & liquid & history & ~price_test & name_ok[:, None]

    # The IPO list, as trials/ipo_quiet_period_runup/run.py builds it, kind common only. The
    # form index has no gated loader: prospectuses() opens no quarter file that starts after
    # the visible end and drops every later row; asserted below.
    pros = prospectuses(trial.visible_end)
    filed = max((row[0] for found in pros.values() for row in found), default="")
    assert filed <= end, f"an index row dated {filed}, after the visible end {end}"
    funnel: Counter[str] = Counter(symbols=len(symbols))
    ipos: list[Ipo] = []
    for s, symbol in enumerate(symbols):
        f = int(first[s])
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
                for kind, name in rows.get(symbol, [])
                for row in pros.get(key(name), [])
                if MATCH_DAYS[0] <= (date.fromisoformat(row[0]) - day).days <= MATCH_DAYS[1]
            ),
            None,
        )
        if hit is None:
            funnel["no prospectus match"] += 1
        elif hit[0] != "common" or BAD_NAME.search(hit[1].upper()):
            funnel["kind not common or name excluded"] += 1
        else:
            funnel["matched, common"] += 1
            ipos.append(Ipo(s, symbol, f, listed, *hit))
    assert all(i.filed <= end and i.listed <= end for i in ipos), "an IPO after the visible end"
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
        nbars=nbars,
        first=first,
        dv=dv,
        p60=p60,
        v60=v60,
        price_test=price_test,
        pool=pool,
        spy_o=bench["open"].to_numpy(),
        spy_c=bench["close"].to_numpy(),
        ipos=ipos,
        terms=terms_table(),
        funnel=dict(funnel),
        names={s: [f"{kind}: {name}" for kind, name in found] for s, found in rows.items()},
        newest=max(filed, bars["date"].max(), dates[-1]),
        repairs=repairs,
        factor_steps_left=factor_steps_left,
    )


def release(listed: str, n: int, unit: str) -> date:
    """The first bar's date plus the lock-up: n days, or n calendar months (the same day of the
    month, cut to the month's end)."""
    day = date.fromisoformat(listed)
    if unit == "d":
        return day + timedelta(days=n)
    month = day.month - 1 + n
    year, month = day.year + month // 12, month % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def signals(
    m: Market, back: int, start: int, end: int, group: str = "eligible"
) -> tuple[list[Signal], dict[str, int]]:
    """The window's signals of one group, one an IPO, in trading order: reference session, then
    higher dollar volume, then symbol. The fill distance of each is drawn here, in the order of
    entry session and symbol. Nothing after session ``r`` is read but the calendar (E). Returns
    the signals and why the group's other IPOs gave none."""
    statuses, flat = GROUPS[group]
    left: Counter[str] = Counter()
    found = []
    for i, ipo in enumerate(m.ipos):
        row = m.terms.get(ipo.path)
        if row is None:
            left["no row in the lock-up table"] += 1
            continue
        if row["status"] not in statuses:
            continue
        n, unit = flat or (int(row["L"]), row["unit"])
        e = bisect_left(m.dates, release(ipo.listed, n, unit).isoformat())
        r, s = e - back - 1, ipo.sym
        if e > end:
            reason = "event day after the data"
        elif r < start:
            reason = "reference session before the window"
        elif not m.has[s, r] or m.nbars[s, r] < MIN_BARS:
            reason = "no bar on r or under 61 bars"
        elif m.rc[s, r] < MIN_PRICE:
            reason = "under $5"
        elif not m.dv[s, r] >= MIN_DV:
            reason = "under $10 million a day"
        elif m.price_test[s, r]:
            reason = "price test in force"
        else:
            assert ipo.filed <= m.dates[r] and ipo.first < r, "a signal before its prospectus"
            found.append((r, s, i, e, f"{n}{unit}"))
            continue
        left[reason] += 1
    rng = random.Random(SEED)
    out = []
    for r, s, i, e, length in sorted(found, key=lambda k: (k[0], m.symbols[k[1]])):
        _, _, _, p_sorted, v_sorted = m.cells(r)
        out.append(
            Signal(
                r,
                s,
                m.ipos[i].filed,
                float(m.dv[s, r]),
                int(fifth(p_sorted, m.p60[s, r])),
                int(fifth(v_sorted, m.v60[s, r])),
                rng.uniform(*U_RANGE),
                i,
                e,
                length,
            )
        )
    return sorted(out, key=lambda g: (g.r, -g.dv, m.symbols[g.sym])), dict(left)


def placebo_pools(m: Market, sigs: list[Signal]) -> tuple[list[np.ndarray], int]:
    """For each signal the seasoned stocks a placebo may draw: the session's pool in the IPO's
    return and volatility fifths (an IPO is under a year old, so never in the pool). Returns
    the pools and how many fell back to the volatility fifth alone."""
    pools, fallback = [], 0
    for g in sigs:
        members, q, vq, _, _ = m.cells(g.r)
        cell = members[(q == g.q) & (vq == g.vq)]
        if len(cell) < MIN_CELL:
            cell = members[vq == g.vq]
            fallback += 1
        pools.append(cell)
    return pools, fallback


def other_windows(m: Any, sigs: list[Signal], back: int, end: int, filled: np.ndarray) -> Other:
    """For each filled signal, slots ignored, the same stock sold at the open of n - N - 1 and
    covered at the close of n - 1 (before), and sold at the open of E + 21 and covered at the
    close of E + 21 + N (after): the open less the trade's u, the close plus u, the same costs,
    borrow fee and bars-end rule; no limit and no liquidity test of its own."""
    a = np.full((2, len(sigs)), np.nan)
    b = np.full((2, len(sigs)), np.nan)
    dropped: Counter[str] = Counter()
    for i, g in enumerate(sigs):
        if not filled[i]:
            continue
        for k, at in enumerate((g.r - back, g.e + AFTER_GAP)):
            if k == 0 and at < m.first[g.sym] + BEFORE_MIN:
                dropped["before: under 20 sessions after the first bar"] += 1
            elif k == 1 and at + back > end:
                dropped["after: past the last visible session"] += 1
            elif not m.has[g.sym, at]:
                dropped[f"{('before', 'after')[k]}: no bar at its entry"] += 1
            else:
                x, last, lcsum, ended = eng.path(m, g.sym, at, back, end)
                if x is None:
                    dropped[f"{('before', 'after')[k]}: no cover in the data"] += 1
                    continue
                sale = float(m.o[g.sym, at]) * (1 - g.u)
                sh = eng.Short(
                    i, g.sym, at - 1, 1, 1.0, sale, True, x, last * (1 + g.u), lcsum, ended, g.u
                )
                a[k, i], b[k, i], _ = eng.slot_return(m, sh)
    return Other(a, b, dict(dropped))


def _without_best(values: np.ndarray, share: float) -> float:
    """The mean with the best ``share`` of trades (rounded up) removed."""
    cut = ceil(share * len(values))
    return float(np.sort(values)[: len(values) - cut].mean()) if len(values) > cut else 0.0


def summary(table: Any, other: Other, keep: Any = None, fee: float = FEE) -> dict[str, Any]:
    """The card's net slot return table for the filled signals, or those ``keep`` selects."""
    out = eng.summary(table, keep, fee)
    if not out["n"]:
        return out
    net = table.net(fee)
    keep = ~np.isnan(net) & (True if keep is None else np.asarray(keep, dtype=bool))
    windows = other.a[:, keep] - other.b[:, keep] * fee
    pooled = _mean(windows)
    return out | {
        "mean_without_best_10pct": _without_best(net[keep], 0.10),
        "mean_without_best_25pct": _without_best(net[keep], 0.25),
        "other_windows": {
            "before": {"n": int((~np.isnan(windows[0])).sum()), "mean": _mean(windows[0])},
            "after": {"n": int((~np.isnan(windows[1])).sum()), "mean": _mean(windows[1])},
            "pooled_n": int((~np.isnan(windows)).sum()),
            "pooled_mean": pooled,
        },
        "mean_less_other_windows": out["mean"] - pooled,
    }


def group_row(m: Market, back: int, start: int, end: int, group: str) -> dict[str, Any]:
    """An information group that enters no mark: its signals as their own shorts, slots
    ignored, with their matched placebo draws and other windows."""
    sigs, left = signals(m, back, start, end, group)
    if not sigs:
        return {"signals": 0, "left_out": left}
    pools, fallback = placebo_pools(m, sigs)
    table = eng.signal_table(m, sigs, back, end, pools)
    other = other_windows(m, sigs, back, end, ~np.isnan(table.a))
    return {
        "signals": len(sigs),
        "signals_by_entry_year": eng._by_year(m.dates[g.r + 1][:4] for g in sigs),
        "symbols": [m.symbols[g.sym] for g in sigs],
        "left_out": left,
        "placebo_fallback_signals": fallback,
        **summary(table, other),
        "at_25pct_fee": summary(table, other, fee=FEE_ATTACK),
    }


def evaluate(
    m: Market, back: int, start: int, end: int, flagged: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """One N: the base account, its 200 placebo accounts, the all-signals table and everything
    the card reports beside them. ``flagged``: accessions of prospectuses the audit flagged
    before any return was read; their events stay in the account."""
    sigs, left = signals(m, back, start, end)
    pools, fallback = placebo_pools(m, sigs)

    def account(**how: Any) -> dict[str, Any]:
        return eng.run_account(m, sigs, back, start, end, **how)

    def placebos(**how: Any) -> np.ndarray:
        return eng.placebo_accounts(m, sigs, back, start, end, pools, **how)

    base = account(curve=True)
    placebo = placebos()
    table = eng.signal_table(m, sigs, back, end, pools)
    net = table.net()
    filled = ~np.isnan(net)
    other = other_windows(m, sigs, back, end, filled)
    everything = summary(table, other)
    years = sorted({month[:4] for month in table.month})
    year_of = np.array([month[:4] for month in table.month])

    def by_year(keep: Any = True) -> dict[str, Any]:
        return {y: summary(table, other, (year_of == y) & keep) for y in years}

    periods = {  # reported apart in the judged window; neither is a mark
        label: summary(table, other, (year_of >= a) & (year_of <= b))
        for label, a, b in (("2020-21", "2020", "2021"), ("2022-25", "2022", "2025"))
        if years and years[-1] >= "2020"
    }
    taken = np.zeros(len(sigs), dtype=bool)  # the signals the account shorted and covered
    taken[[sh.i for sh in base["shorts"] if sh.x is not None]] = True
    slot = np.sort(net[taken])
    worst = slot[: max(ceil(0.02 * len(slot)), 1)] if len(slot) else np.array([0.0])
    dollars = [  # the stock leg alone, in dollars
        sh.value * (1 - COST_PER_SIDE) - sh.shares * sh.cover * sh.ratio * (1 + COST_PER_SIDE)
        for sh in base["shorts"]
        if sh.x is not None
    ]

    by_fee = {f: account(fee=f)["excess"] for f in FEES}
    mean_a, mean_b = _mean(table.a[filled]), _mean(table.b[filled])
    attacked = summary(table, other, fee=FEE_ATTACK)
    placebo_attacked = placebos(fee=FEE_ATTACK)
    attacks = {}
    for bump in BUMPS:
        own = account(bump=bump)
        others = placebos(bump=bump)
        bumped = eng.signal_table(m, sigs, back, end, pools, bump)
        attacks[f"+{bump:.0%}"] = {
            "excess": own["excess"],
            "placebo_share": float(np.mean(others < own["excess"])),
            "placebo_excess_median": float(np.median(others)),
            "all_signals_mean": eng.summary(bumped).get("mean"),
        }

    clean = np.array(
        [not flagged.intersection(ACCESSION.findall(m.ipos[g.ipo].path)) for g in sigs], dtype=bool
    )
    dividend = bisect_left(m.dates, "2018-06-15")  # the SPY file lacks this dividend
    first_2017 = bisect_left(m.dates, "2017-01-01") - 1  # the last session before 2017
    return {
        "sessions_before": back,
        "params": {"sessions_before": back} | PARAMS,
        "first_close": m.dates[start],
        "last_close": m.dates[end],
        "signals": len(sigs),
        "signals_by_entry_year": eng._by_year(m.dates[g.r + 1][:4] for g in sigs),
        "signal_lengths": dict(Counter(g.length for g in sigs)),
        "eligible_ipos_without_a_signal": left,
        **eng._numbers(base),
        "excess_from_2017": eng._annual_excess(m, base, start, first_2017, end)
        if start < first_2017 < end
        else None,
        "placebo_share": float(np.mean(placebo < base["excess"])),
        "placebo_excess_median": float(np.median(placebo)),
        "placebo_fallback_signals": fallback,
        "placebo_pool_sizes": {
            "smallest": int(min(map(len, pools), default=0)),
            "median": float(np.median([len(pool) for pool in pools])) if pools else 0.0,
        },
        "at_25pct_fee": {  # what the choice rule compares
            "excess": by_fee[FEE_ATTACK],
            "placebo_share": float(np.mean(placebo_attacked < by_fee[FEE_ATTACK])),
            "all_signals_mean": attacked.get("mean", 0.0),
            "mean_matched_excess": attacked.get("mean_matched_excess", 0.0),
        },
        "account_trades": {
            **summary(table, other, taken),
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
            "unfilled": int(sum(eng.sell(m, g.sym, g.r, 1, g.u)[0] == 0 for g in sigs)),
            "by_year": by_year(),
            "periods": periods,
            "other_windows_dropped": other.dropped,
        },
        "without_best_trades": eng.trimmed_comparison(table),
        "without_flagged_events": {
            "flagged_signals": int((~clean).sum()),
            **summary(table, other, clean),
        },
        "borrow_fee": {
            "account_excess_by_fee": {f"{f:.0%}": by_fee[f] for f in FEES},
            "all_signals_mean_by_fee": {f"{f:.0%}": mean_a - mean_b * f for f in FEES},
            "break_even_all_signals": mean_a / mean_b if mean_b else None,
            "break_even_account": eng._zero_fee(by_fee),
        },
        "bars_end_cover": attacks,
        "information_groups": {
            group: group_row(m, back, start, end, group) for group in list(GROUPS)[1:]
        },
        "worst_drop": _worst_drop(base["curve"]),
        "spy_worst_drop": _worst_drop(base["benchmark_curve"]),
        "placebo_excess": placebo.tolist(),
    }


def _size_and_placebo_marks(found: dict[str, Any]) -> dict[str, bool]:
    return {
        "mean all-signal net slot return >= 2%": found.get("mean", 0.0) >= MIN_NET,
        "mean matched excess > 0": found.get("mean_matched_excess", 0.0) > 0,
        "above the other-window placebo": found.get("mean_less_other_windows", 0.0) > 0,
    }


def marks(row: dict[str, Any]) -> dict[str, bool]:
    """The card's ``extra_ok`` conditions (the judged window's; in tuning they are reported)."""
    return {
        "100+ trades": row["trades"] >= MIN_JUDGE_TRADES,
        **_size_and_placebo_marks(row["all_signals"]),
        "above the placebo median without the best 2%": row["without_best_trades"]["ok"],
        "account excess > 0 at a 25% borrow fee": bool(row["at_25pct_fee"]["excess"] > 0),
        "size and placebo marks without flagged events": all(
            _size_and_placebo_marks(row["without_flagged_events"]).values()
        ),
    }


def choose(rows: dict[int, dict[str, Any]]) -> int:
    """The card's choice rule: the default unless a challenger with 35 or more trades beats it
    at the 25% borrow fee on account excess and on mean matched excess with a placebo share at
    least as high; among those the highest account excess at that fee, then the smaller N."""
    default = rows[1]["at_25pct_fee"]
    better = [
        number
        for number, row in rows.items()
        if number != 1
        and row["trades"] >= MIN_TUNE_TRADES
        and row["at_25pct_fee"]["excess"] > default["excess"]
        and row["at_25pct_fee"]["mean_matched_excess"] > default["mean_matched_excess"]
        and row["at_25pct_fee"]["placebo_share"] >= default["placebo_share"]
    ]
    return min(better, key=lambda n: (-rows[n]["at_25pct_fee"]["excess"], n), default=1)


def gate(row: dict[str, Any]) -> dict[str, bool]:
    """The tuning gate, on the chosen variant at a 1% borrow fee."""
    return {
        "account excess over SPY > 0": bool(row["excess"] > 0),
        "ahead of 70% of its 200 placebo accounts": bool(row["placebo_share"] >= SHADOW),
        **_size_and_placebo_marks(row["all_signals"]),
    }


def _moves(m: Market, sh: Any, end: int) -> np.ndarray:
    """The stock's one-day moves from the close of r to its cover (or the window's end)."""
    last = end if sh.x is None else sh.x
    return np.diff(m.lc[sh.sym, sh.r : last + 1]) / m.lc[sh.sym, sh.r : last]


def _trade_row(m: Market, sigs: list[Signal], sh: Any, end: int) -> dict[str, Any]:
    g = sigs[sh.i]
    ipo = m.ipos[g.ipo]
    moves = _moves(m, sh, end)
    big = int(np.abs(moves).argmax())
    covered = sh.x is not None
    net, per_fee, _ = eng.slot_return(m, sh) if covered else (None, None, None)
    return {
        "symbol": m.symbols[sh.sym],
        "company": ipo.company,
        "prospectus": ipo.path,
        "prospectus_filed": ipo.filed,
        "first_bar": ipo.listed,
        "lockup": g.length,
        "event_day": m.dates[g.e],
        "signal_time": "the close of reference_session; the order rests on the next session",
        "reference_session": m.dates[sh.r],
        "order_day": m.dates[sh.n],  # a sell-short limit good for this session only
        "limit": float(eng.LIMIT_MULT * m.c[sh.sym, sh.r]),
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


def details(m: Market, back: int, start: int, end: int) -> dict[str, Any]:
    """The by-year table, the paired histories and the trade list of the chosen variant."""
    sigs, _ = signals(m, back, start, end)
    pools, _ = placebo_pools(m, sigs)
    base = eng.run_account(m, sigs, back, start, end, curve=True)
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

    paired = {}
    for label, seeds, share in PAIRED:
        rows = []
        for seed in seeds:
            rng = np.random.default_rng(seed)
            us = rng.uniform(*U_RANGE, len(sigs))
            drawn = [g._replace(u=float(u)) for g, u in zip(sigs, us, strict=True)]
            missed = rng.random(len(sigs)) < share
            rule = eng.run_account(m, drawn, back, start, end, missed=missed)["excess"]
            other = eng.run_account(
                m, drawn, back, start, end, pools=pools, draws=rng.random(len(sigs)), missed=missed
            )["excess"]
            rows.append({"seed": seed, "excess": rule, "placebo_excess": other})
        excess = [row["excess"] for row in rows]
        paired[label] = {
            "draw": "u uniform on 0.3% to 0.7% a trade and a random share of signals missed, "
            "numpy default_rng(seed); the placebo history shares both",
            "median_excess": median(excess) if excess else None,
            "worst_excess": min(excess, default=None),
            "share_ahead_of_spy": sum(x > 0 for x in excess) / len(excess),
            "share_ahead_of_paired_placebo": sum(
                row["excess"] > row["placebo_excess"] for row in rows
            )
            / len(rows),
            "histories": rows,
        }
    trades = [_trade_row(m, sigs, sh, end) for sh in base["shorts"]]
    return {
        "by_year": by_year,
        "paired_histories": paired,
        "one_day_falls_of_20pct_or_more": [
            f"{row['symbol']} {row['company']} {row['largest_day_move'][0]} "
            f"{row['largest_day_fall']:+.1%}"
            for row in trades
            if row["largest_day_fall"] <= BIG_FALL
        ],
        "trade_list": trades,
    }


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def selfcheck() -> None:
    """The engine's own checks (a flat slot loses exactly its costs: four sides of 10 bps, two
    fill distances and the borrow fee; a stock up 10% loses 10% more; the three fills; the
    bars-end cover), that the engine's constants are the card's, the parser's self-check, the
    event day, the cover on E and an other-window slot."""
    eng.selfcheck()
    lockup.selfcheck()
    card = (15_000.0, 10, 0.05, 0.5, 0.97, -0.10, (0.003, 0.007), 0.01, 252, 5)
    assert card == (
        eng.ACCOUNT,
        eng.SLOTS,
        eng.SLOT_FRAC,
        eng.HALF,
        eng.LIMIT_MULT,
        eng.PRICE_TEST,
        eng.U_RANGE,
        eng.FEE,
        eng.YEAR_SESSIONS,
        eng.GAP,
    ), "the imported engine's constants are not the card's"
    assert list(eng.PLACEBO_SEEDS) == list(range(1000, 1200)) and COST_PER_SIDE == 0.001
    assert release("2019-01-15", 180, "d") == date(2019, 7, 14)
    assert release("2019-08-31", 6, "m") == date(2020, 2, 29)
    assert release("2019-07-10", 12, "m") == date(2020, 7, 10)

    c = np.full((1, 100), 10.0)
    has, lc, run = _carry(c)
    m = SimpleNamespace(o=c, h=c, c=c, rc=c, lc=lc, has=has, run=run, _paths={})
    m.spy_o = m.spy_c = np.ones(100)
    m.first = np.array([0])
    # N = 10, E = 50: sold on n = 40, covered at the close of E, eleven closes of borrow fee
    assert eng.path(m, 0, 40, 10, 99) == (50, 10.0, 110.0, False)
    u = 0.005
    g = Signal(39, 0, "2017-01-01", 0.0, 1, 1, u, 0, 50, "180d")
    other = other_windows(m, [g], 10, 99, np.array([True]))
    flat = -((1 + u) / (1 - u) - 1) - 4 * COST_PER_SIDE  # two fill distances and four sides
    assert np.allclose(other.a, flat) and np.allclose(other.b, 110 / (10 * (1 - u)) / 252)
    late = other_windows(m, [g._replace(r=59, e=70)], 10, 99, np.array([True]))
    assert np.isnan(late.a[1, 0]) and late.dropped == {"after: past the last visible session": 1}

    def row(trades: int, excess: float, matched: float, share: float) -> dict[str, Any]:
        return {
            "trades": trades,
            "at_25pct_fee": {
                "excess": excess,
                "mean_matched_excess": matched,
                "placebo_share": share,
            },
        }

    default = row(48, 1.0, 0.01, 0.8)
    assert choose({1: default, 2: row(46, 2.0, 0.02, 0.8), 3: row(51, 3.0, 0.02, 0.9)}) == 3
    assert choose({1: default, 2: row(46, 2.0, 0.02, 0.8), 3: row(34, 3.0, 0.02, 0.9)}) == 2
    assert choose({1: default, 2: row(46, 2.0, 0.02, 0.7), 3: row(51, 3.0, 0.00, 0.9)}) == 1


def checks(trial: Trial) -> None:
    """The card's checks before tuning: counts, names and fills only; no return is printed."""
    m = load(trial)
    start, end = _window(m, date(2016, 1, 1), trial.visible_end)
    print(f"newest date read {m.newest}; sessions {m.dates[start]} to {m.dates[end]}")
    print(f"factor repairs {len(m.repairs)}, unconfirmed steps left {m.factor_steps_left}")
    print("\ncheck 1, terms: the terms stage's table equals the card's (asserted in load)")
    print("\ncheck 2, counts:")
    print("  funnel", m.funnel)
    print("  common IPOs by year of first bar", eng._by_year(i.listed[:4] for i in m.ipos))
    status = Counter(m.terms[i.path]["status"] if i.path in m.terms else "no row" for i in m.ipos)
    print("  by status", dict(status))
    ordered: list[Signal] = []
    for back in VARIANTS.values():
        sigs, left = signals(m, back, start, end)
        ordered = sorted(sigs, key=lambda g: (g.r, m.symbols[g.sym]))
        pools, fallback = placebo_pools(m, sigs)
        sizes = [len(pool) for pool in pools]
        whole = [len(m.cells(g.r)[0]) for g in sigs]
        account = eng.run_account(m, sigs, back, start, end)
        slots = np.zeros(len(m.dates))
        for sh in account["shorts"]:
            slots[sh.n : sh.x + 1] += 1
        other = other_windows(m, sigs, back, end, np.ones(len(sigs), dtype=bool))
        gaps = sum(not m.has[g.sym, g.r + 1 : g.e + 1].all() for g in sigs)
        spans = [g.e - m.ipos[g.ipo].first for g in sigs]
        print(
            f"  N {back}: signals {len(sigs)} {eng._by_year(m.dates[g.r + 1][:4] for g in sigs)}"
            f"; no signal {left}; lengths {dict(Counter(g.length for g in sigs))}\n"
            f"    account: orders {account['orders']}, filled {account['trades']}, skipped "
            f"{account['skipped']}, open at the end {account['open_at_end']}, bars ended "
            f"{account['bars_ended']}; slots in use: peak {int(slots.max())}, mean "
            f"{slots.mean():.1f}; a session without a bar between entry and event day: {gaps}\n"
            f"    other windows: before {int((~np.isnan(other.a[0])).sum())}, after "
            f"{int((~np.isnan(other.a[1])).sum())}, dropped {other.dropped}\n"
            f"    placebo pool on r: median {int(np.median(whole))}, smallest {min(whole)}; the "
            f"signal's cell: median {int(np.median(sizes))}, 5th percentile "
            f"{int(np.percentile(sizes, 5))}, smallest {min(sizes)}; fallbacks {fallback}\n"
            f"    by return fifth {eng._by_year(g.q for g in sigs)} by volatility fifth "
            f"{eng._by_year(g.vq for g in sigs)}; median dollar volume "
            f"${np.median([g.dv for g in sigs]) / 1e6:.0f}m, under $20m "
            f"{sum(g.dv < 2e7 for g in sigs)}, $100m or more {sum(g.dv >= 1e8 for g in sigs)}; "
            f"sessions from the first bar to the event day {min(spans)} to {max(spans)}"
        )
        for group in list(GROUPS)[1:]:
            found, why = signals(m, back, start, end, group)
            print(f"    {group}: {len(found)} signals {[m.symbols[g.sym] for g in found]} {why}")
    print("  the 40-session signals:", " ".join(m.symbols[g.sym] for g in ordered))

    print("\ncheck 3, twenty 40-session tuning signals to read in full (seed 20261218):")
    for g in random.Random(SEED).sample(ordered, 20):
        ipo, row = m.ipos[g.ipo], m.terms[m.ipos[g.ipo].path]
        print(
            f"  {ipo.symbol:<6} first bar {ipo.listed} filed {ipo.filed} {ipo.company[:40]:<40} "
            f"L {g.length} event {m.dates[g.e]} entry {m.dates[g.r + 1]} | {ipo.path} | "
            f"lengths {row['lengths']} | {' / '.join(m.names.get(ipo.symbol, []))[:70]}"
        )
    print("\ncheck 5, engine self-checks: passed (asserts in selfcheck, run before every stage)")
    print("\ncheck 6, ten 40-session fills (seed 20261218): close of r, limit, u | bar on n | fill")
    for g in random.Random(SEED).sample(ordered, 10):
        s, n = g.sym, g.r + 1
        filled, price, at_open = eng.sell(m, s, g.r, floor(750 / m.rc[s, g.r]), g.u)
        print(
            f"  {m.symbols[s]:<6} r {m.dates[g.r]} close {m.c[s, g.r]:.4f} limit "
            f"{eng.LIMIT_MULT * m.c[s, g.r]:.4f} u {g.u:.5f} | {m.dates[n]} open {m.o[s, n]:.4f} "
            f"high {m.h[s, n]:.4f} volume {m.v[s, n]:,.0f} | {filled} shares at {price:.4f} "
            f"({'open less u' if at_open else 'limit'}; "
            f"open x (1 - u) = {m.o[s, n] * (1 - g.u):.4f})"
        )


def _line(number: int, row: dict[str, Any]) -> str:
    everything, attacked = row["all_signals"], row["at_25pct_fee"]
    return (
        f"{number} N {row['sessions_before']:>2} signals {row['signals']:>4} trades "
        f"{row['trades']:>4} net {row['net_return']:+7.1%} spy {row['spy_return']:+7.1%} "
        f"excess {row['excess']:+6.2f} placebos {row['placebo_share']:4.0%} | all signals "
        f"n {everything['n']} net slot {everything['mean']:+.2%} median "
        f"{everything['median']:+.2%} matched {everything['mean_matched_excess']:+.2%} "
        f"other windows {everything['other_windows']['pooled_mean']:+.2%} "
        f"t {everything['t_by_month']:+.1f} | at a 25% fee: excess {attacked['excess']:+.2f}, "
        f"placebos {attacked['placebo_share']:.0%}, matched "
        f"{attacked['mean_matched_excess']:+.2%} | excess from 2017 "
        f"{row['excess_from_2017']:+.2f}, over SPY's price alone "
        f"{row['excess_over_spy_price']:+.2f}; break-even fee "
        f"{row['borrow_fee']['break_even_all_signals']:.0%} a signal; slots open across "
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
    start, end = _window(m, date(2016, 1, 1), dev_end)
    rows = {}
    for number, back in VARIANTS.items():
        rows[number] = row = {"variant": number, **evaluate(m, back, start, end)}
        row["eligible"] = row["trades"] >= MIN_TUNE_TRADES
        trial.tune(
            variant(number),
            note=f"variant {number}: {row['trades']} trades, excess {row['excess']:+.2f} pts/yr, "
            f"ahead of {row['placebo_share']:.0%} of placebos, mean all-signal net slot return "
            f"{row['all_signals']['mean']:+.2%}, matched excess "
            f"{row['all_signals']['mean_matched_excess']:+.2%}; at a 25% fee excess "
            f"{row['at_25pct_fee']['excess']:+.2f}",
        )
        print(_line(number, row), flush=True)
    chosen = choose(rows)
    gated = gate(rows[chosen])
    out = {
        "trial": NAME,
        "newest_date_read": m.newest,
        "funnel": m.funnel,
        "common_ipos": len(m.ipos),
        "factor_repairs": len(m.repairs),
        "fill_distance": "one u a signal, uniform on 0.3% to 0.7%, random.Random(20261218), "
        "drawn in the order of entry session and symbol",
        "spy_file_note": "the SPY file lacks the dividends of 2016-03-18 and 2018-06-15; only "
        "the pair shares open across 2018-06-15 are touched, against the rule",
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
    number, back = _tuned()
    if trial.state == "open":  # a run that died after its freeze: the same block
        first, last = trial.open_window
    else:
        first, last = trial.freeze(variant(number))
    m = load(trial)
    assert m.newest <= last.isoformat(), f"judging read {m.newest}, after {last}"
    sigs, left = signals(m, back, *_window(m, first, last))
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "events_2020_25.csv").open("w", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(
            [
                "symbol",
                "first_bar",
                "prospectus_file",
                "lockup",
                "event_day",
                "entry_session",
                "dollar_volume_60_bars",
                "matched_sentence",
            ]
        )
        for g in sorted(sigs, key=lambda g: (g.r, m.symbols[g.sym])):
            ipo = m.ipos[g.ipo]
            row = [ipo.symbol, ipo.listed, ipo.path, g.length, m.dates[g.e], m.dates[g.r + 1]]
            row += [round(g.dv), m.terms[ipo.path]["sentence"]]
            out.writerow(row)
            print(*row, sep=" | ")
    print(
        f"{len(sigs)} signals {eng._by_year(m.dates[g.r + 1][:4] for g in sigs)}; "
        f"eligible IPOs without a signal {left}"
    )
    print(f"write {OUT / 'term_flags.csv'} (prospectus file, reason; may be empty), then run judge")


def judge(trial: Trial) -> None:
    number, back = _tuned()
    flags = OUT / "term_flags.csv"
    if trial.state != "open" or not flags.exists():
        raise SystemExit("run judge-events, then write term_flags.csv (it may be empty)")
    flagged = frozenset(ACCESSION.findall(flags.read_text()))
    first, last = trial.open_window
    m = load(trial)
    assert m.newest <= last.isoformat(), f"judging read {m.newest}, after {last}"
    assert not m.factor_steps_left, f"{m.factor_steps_left} factor steps left unconfirmed"
    start, end = _window(m, first, last)
    row = evaluate(m, back, start, end, flagged)
    more = details(m, back, start, end)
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
            eng._tier(attack["placebo_share"]) != eng._tier(row["placebo_share"])
            for attack in row["bars_end_cover"].values()
        ),
        "factor_repairs": len(m.repairs),
        "funnel": m.funnel,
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
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    if name == "terms" and len(sys.argv) == 2:  # text only: no trial, no price file
        terms_stage()
    elif name == "read" and len(sys.argv) > 2:
        read_stage(sys.argv[2:])
    elif name in stages and len(sys.argv) == 2:
        selfcheck()
        stages[name](open_trial())
    else:
        raise SystemExit(
            "usage: python -m trials.ipo_lockup_expiry_short.run "
            "terms|read SYMBOL...|checks|tune|judge-events|judge"
        )
