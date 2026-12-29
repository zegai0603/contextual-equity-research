"""sector_fund_redemption: each month-end hold, equal weight, the three of the nine original
sector funds whose shares outstanding fell most over the last month.

The rule, its eight tuning variants, the choice rule, the tuning gate and the pass mark are fixed
in ``card.md`` (written 2026-12-17 before any run); this script implements that card.

Benchmark: SPY bought and held over the same days, dividends counted, $15,000 in whole shares.
Every account (the rule, SPY, the nine funds, each placebo) goes through ``run``: whole shares at
State Street's NAV as reported, the cost taken at the close it is paid, positions growing by the
daily return series (NAV plus a dividend credit to 2016-01-04, adjusted closes after).

    uv run python -m trials.sector_fund_redemption.run tune
    uv run python -m trials.sector_fund_redemption.run judge

No gated loader exists for this data: ``load`` keeps only rows dated to ``trial.visible_end``
before a value is parsed and asserts it. ``mkts.pkl`` is not opened while the visible end is
before 2018-12-31. judge needs pandas for the pickle; it is not a project dependency, so judge
restarts itself once under ``uv run --offline --with pandas`` before it freezes anything.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common

NAME = "sector-fund-redemption"
OUT = common.OUT / "sector_fund_redemption"
ARTIFACTS = Path("/data/contextual/artifacts")
SSGA = ARTIFACTS / "quant-factory/cycle-3/ssga"
YAHOO = Path("/data/strategy-factory/data/sp500-yahoo-1995-2015/bars.parquet")
PICKLE = ARTIFACTS / "beat-spy-2026-11-08/data/mkts.pkl"

QUESTION = (
    "Does holding, each month, the three of the nine original sector funds (XLB, XLE, XLF, XLI, "
    "XLK, XLP, XLU, XLV, XLY) whose shares outstanding fell most over the last month, equal "
    "weight, beat SPY bought and held over the same days after 10 bps a side?"
)
BENCHMARK = (
    "SPY bought and held over the same days, dividends counted, $15,000 in whole shares; an "
    "equal holding of all nine funds printed beside"
)
PASS_MARK = (
    "2010-2025, 10 bps a side: account excess over SPY > 0 and above >= 90% of 200 placebos "
    "holding the rule's own picks in shuffled months = pass, >= 70% = shadow candidate; needs "
    "picks >= 0.25 pts a month ahead of the funds not picked, ahead of SPY in 3 of 5 blocks, "
    "ahead over 2017-25 alone, ahead over 2016-25 on real adjusted prices. Ceiling: a no-orders "
    "shadow"
)
MAX_VARIANTS = 8

FUNDS = ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY")
SPY = 9  # SPY's column beside the nine funds
# Yearly dividend credit on NAV returns to 2015-12-31: the card's figures, from memory, unchecked.
YIELD = {
    "XLU": 0.037,
    "XLP": 0.026,
    "XLB": 0.022,
    "XLI": 0.020,
    "XLE": 0.018,
    "XLF": 0.018,
    "XLV": 0.017,
    "XLK": 0.014,
    "XLY": 0.013,
}
ACCOUNT = 15_000.0
COST = 0.001  # a side, on the value traded
ABS_MARK = 0.25  # points a month: the picks' mean return less the funds not picked
PLACEBO_SEEDS = range(1000, 1200)
RANDOM_SEEDS = range(2000, 2200)
PAIRED_SEEDS = range(40)
FIRST = "2006-05-31"  # the first session with a share count
LAST_YAHOO = "2015-12-31"  # SPY's adjusted closes come from the Yahoo file to here
SPLICE = "2016-01-04"  # the pickle's first session; returns after it are its adjusted closes
REAL_OPEN = date(2018, 12, 31)  # mkts.pkl is not opened while the visible end is before this
PUBLISHED = "2016-12-30"  # mark c counts from this close: after the paper's sample
XLRE_DAY = "2016-09-19"  # XLF paid out its real estate holdings as XLRE shares
SPLITS = {"2025-12-05": {"XLK", "XLY", "XLE", "XLU", "XLB"}}  # 2-for-1 (State Street)
TUNE_START = "2006-09-29"
HALVES = {
    "2006-10_2008-04": (date(2006, 10, 1), date(2008, 4, 30)),
    "2008-05_2009-12": (date(2008, 5, 1), date(2009, 12, 31)),
}
RERUN = "SECTOR_FUND_REDEMPTION_PANDAS"  # set on judge's restart with pandas
CHECK = True  # the card's counts are asserted on the real files; a synthetic check turns it off
# number: months of change, funds, delay in sessions (5 = the fifth session of the next month)
VARIANTS = {
    number: (span, k, delay)
    for number, (span, k, delay) in enumerate(
        ((span, k, delay) for span in (1, 3) for k in (3, 2) for delay in (0, 5)), start=1
    )
}
assert VARIANTS[1] == (1, 3, 0) and VARIANTS[4] == (1, 2, 5) and VARIANTS[7] == (3, 2, 0)
HEADER = {
    "trial": NAME,
    "benchmark": "SPY bought and held over the same days: $15,000 at the window's first close, "
    "whole shares at that close's NAV, 10 bps on the purchase, never traded again",
    "units": "excess in points a year; gaps in points a month; returns and trade excess are "
    "fractions; turnover is value traded a year (both sides) over the account's value",
    "account": ACCOUNT,
    "returns": "funds: State Street NAV ratios plus a fixed yearly dividend credit / 252 to "
    "2015-12-31 (the card's table, from memory), NAV ratio on 2016-01-04, adjusted closes after; "
    "SPY: Yahoo adjusted closes to 2015-12-31, NAV ratio on 2016-01-04, adjusted closes after",
    "fills": "at the close (the NAV as reported is the share price for sizing), 10 bps a side",
    "skipped": "the layers' kill rule, the cash limit, the pre-report entry block and open fills "
    "0.3-0.7% above the open: they belong to the single-stock layers (card)",
    "cannot_show": "share counts as first published (today's download), next-morning "
    "publication, dividends before 2016 (a fixed table), NAV against the traded close before "
    "2016, real estate after 2016 and the XLC names after 2018, anything after 2025",
}


def variant(number: int) -> dict[str, Any]:
    """Every number of the rule: this dictionary is what tune logs and judge freezes."""
    span, k, delay = VARIANTS[number]
    return {
        "months_of_change": span,
        "funds": k,
        "delay_sessions": delay,
        "reading_session": "second-last of the month",
        "dividend_yield_to_2015": YIELD,
        "cost_side": COST,
        "account": ACCOUNT,
        "absolute_mark_points_a_month": ABS_MARK,
        "placebos": len(PLACEBO_SEEDS),
        "placebo_strata": "the tuning window and each block, by quarter-end reading or not",
        "placebo_seeds": [PLACEBO_SEEDS[0], PLACEBO_SEEDS[-1]],
        "random_fund_seeds": [RANDOM_SEEDS[0], RANDOM_SEEDS[-1]],
        "paired_seeds": [PAIRED_SEEDS[0], PAIRED_SEEDS[-1]],
    }


@dataclass
class Data:
    days: list[str]  # the sessions (SPY's bars) from FIRST, ISO dates, oldest first
    dates: list[date]
    nav: np.ndarray  # (sessions, 10) State Street NAV as reported: the share price for sizing
    shares: np.ndarray  # (sessions, 9) shares outstanding, divided by any split's ratio after it
    ok: np.ndarray  # (sessions, 9) net assets / NAV agrees with the reported shares within 5%
    growth: np.ndarray  # (sessions, 10) growth of $1 from the first session, dividends in
    growth_nav: np.ndarray  # the same from NAVs alone: no dividends on either side
    keys: list[tuple[int, int]]  # (year, month) of each month
    first: np.ndarray  # each month's first session
    last: np.ndarray  # each month's last session
    month_of: np.ndarray  # each session's month
    newest: str  # the newest date read from any file
    notes: dict[str, Any]

    def before(self, day: date) -> int:
        """The last session before ``day``."""
        return bisect_left(self.days, day.isoformat()) - 1

    def on(self, day: date) -> int:
        """The last session on or before ``day``."""
        return bisect_right(self.days, day.isoformat()) - 1


def _ssga(symbol: str, lo: str, hi: str) -> dict[str, tuple[float, ...]]:
    """NAV, shares and net assets by day; a row is kept by its date string before any value is
    parsed, so nothing after ``hi`` is ever a number in memory."""
    out = {}
    for line in (SSGA / f"{symbol}.csv").read_text().splitlines()[1:]:
        day, *cells = line.split(",")
        if lo <= day <= hi:
            out[day] = tuple(np.nan if cell == "-" else float(cell) for cell in cells)
    assert out and max(out) <= hi and max(out) < "2026", f"{symbol}.csv: read {max(out)}"
    return out


def _yahoo(lo: str, hi: str) -> dict[str, float]:
    """SPY's dividend-adjusted closes by day."""
    frame = (
        pl.scan_parquet(YAHOO)
        .filter((pl.col("symbol") == "SPY") & (pl.col("date") >= lo) & (pl.col("date") <= hi))
        .select("date", "close")
        .collect()
    )
    assert frame.height and frame["date"].max() <= hi and frame["date"].n_unique() == frame.height
    return dict(zip(frame["date"], frame["close"], strict=True))


def _pickle(end: date) -> tuple[list[str], np.ndarray]:
    """The adjusted closes of the nine funds and SPY from SPLICE, cut at ``end``."""
    import pandas as pd  # not a project dependency: judge restarts itself with it overlaid

    # one statement: every other frame and fund (XLRE and XLC included) is dropped, then the cut
    close = pd.read_pickle(PICKLE)["close"][[*FUNDS, "SPY"]].sort_index().loc[: end.isoformat()]
    close = close.loc[SPLICE:]
    days = [stamp.date().isoformat() for stamp in close.index]
    assert days == sorted(set(days)) and days[-1] <= end.isoformat() and days[-1] < "2026", days[-1]
    values = close.to_numpy(dtype=float)
    if days[0] != SPLICE or not (np.isfinite(values).all() and (values > 0).all()):
        raise SystemExit(f"mkts.pkl: starts {days[0]} (expected {SPLICE}) or a close is missing")
    return days, values


def load(trial: Trial) -> Data:
    end = trial.visible_end
    assert end <= date(2025, 12, 31), "2026 is never read"
    hi = end.isoformat()
    adjusted = _yahoo(FIRST, min(hi, LAST_YAHOO))
    days, real = sorted(adjusted), None
    yahoo = len(days)
    if end >= REAL_OPEN:
        assert days[-1] == LAST_YAHOO, days[-1]
        real_days, real = _pickle(end)
        days += real_days
    assert days[0] == FIRST and (hi <= LAST_YAHOO or real is not None), (days[0], hi)
    files = {symbol: _ssga(symbol, FIRST, hi) for symbol in (*FUNDS, "SPY")}
    newest = max(days[-1], *(max(rows) for rows in files.values()))
    assert newest <= hi and newest < "2026", f"read {newest}, after {hi}"
    lacking = [(s, day) for s, rows in files.items() for day in days if day not in rows]
    if lacking:
        raise SystemExit(f"State Street has no row on {len(lacking)} sessions: {lacking[:5]}")
    table = np.array([[files[s][day] for s in (*FUNDS, "SPY")] for day in days])
    if not (np.isfinite(table).all() and (table > 0).all()):
        raise SystemExit("a NAV, share count or net assets figure is missing on a session")
    nav, shares, assets = table[..., 0], table[..., 1], table[..., 2]
    ok = np.abs(assets / nav / shares - 1)[:, :9] < 0.05

    # Splits: the file is as reported, so a NAV step beyond 0.6 or 1.67 is a split of ratio r;
    # shares from that session are divided by r (and the NAV-only series multiplied by it).
    step = nav[1:] / nav[:-1]
    factor, found = np.ones_like(nav), {}
    for i, f in zip(*np.nonzero((step < 0.6) | (step > 1.67)), strict=True):
        factor[i + 1 :, f] *= round(1 / step[i, f]) if step[i, f] < 1 else 1 / round(step[i, f])
        found.setdefault(days[i + 1], set()).add((*FUNDS, "SPY")[f])
    expected = {day: funds for day, funds in SPLITS.items() if day <= hi}
    if found != expected:
        raise SystemExit(f"splits found {found}, expected {expected}")
    shares = (shares / factor)[:, :9]

    plain = (nav * factor)[1:] / (nav * factor)[:-1] - 1  # NAV returns, no dividends
    r = plain.copy()
    credit = np.array([day <= LAST_YAHOO for day in days[1:]])[:, None] / 252
    r[:, :9] += credit * np.array([YIELD[s] for s in FUNDS])
    spy = np.array([adjusted[day] for day in days[:yahoo]])
    r[: yahoo - 1, SPY] = spy[1:] / spy[:-1] - 1
    if real is not None:  # r[i] is session i + 1's return: the sessions after SPLICE
        r[yahoo:] = real[1:] / real[:-1] - 1
    notes: dict[str, Any] = {"splits": {day: sorted(funds) for day, funds in found.items()}}
    if XLRE_DAY in days:
        i, f = days.index(XLRE_DAY) - 1, FUNDS.index("XLF")
        notes["xlre"] = {
            "xlf_return": float(r[i, f]),
            "spy_return": float(r[i, SPY]),
            "pickle_adjusted_for_the_distribution": bool(r[i, f] >= r[i, SPY] - 0.10),
        }
        if r[i, f] < r[i, SPY] - 0.10:  # not adjusted: that one session is set to SPY's return
            r[i, f] = r[i, SPY]
        if plain[i, f] < plain[i, SPY] - 0.10:  # the NAV is never adjusted for it
            plain[i, f] = r[i, f]
    for name, series in (("return", r), ("NAV return", plain)):
        if not (np.abs(series[:, :9]) < 0.30).all():
            i, f = np.argwhere(np.abs(series[:, :9]) >= 0.30)[0]
            raise SystemExit(f"{FUNDS[f]} {name} {series[i, f]:+.1%} on {days[i + 1]}")
    dates = [date.fromisoformat(day) for day in days]
    keys = sorted({(day.year, day.month) for day in dates})
    month_of = np.array([keys.index((day.year, day.month)) for day in dates])
    return Data(
        days,
        dates,
        nav,
        shares,
        ok,
        np.vstack([np.ones(10), np.cumprod(1 + r, axis=0)]),
        np.vstack([np.ones(10), np.cumprod(1 + plain, axis=0)]),
        keys,
        np.searchsorted(month_of, range(len(keys))),
        np.searchsorted(month_of, range(len(keys)), side="right") - 1,
        month_of,
        newest,
        notes,
    )


def reading(d: Data, i: int, span: int, lag: np.ndarray, kind: str) -> np.ndarray | None:
    """Month i's reading for the nine funds: the change from the reading day of ``span`` months
    before to this month's (``lag`` sessions before each month's last; 1 = the second-last, whose
    count was public before the last close). None when the earlier day has no share count."""
    j = i - span
    if j < 0:
        return None
    x, y = d.last[j] - lag[j], d.last[i] - lag[i]
    if x < d.first[j] or (kind == "mean5" and x < 4):
        return None
    if kind == "return":  # description: the funds' own return over the reading's span
        return d.growth[y, :9] / d.growth[x, :9] - 1
    rows = [x, y] if kind == "shares" else [*range(x - 4, x + 1), *range(y - 4, y + 1)]
    if not d.ok[rows].all():
        raise SystemExit(f"net assets / NAV disagrees with shares by 5% or more near {d.days[y]}")
    if kind == "shares":
        return d.shares[y] / d.shares[x] - 1
    return d.shares[y - 4 : y + 1].mean(axis=0) / d.shares[x - 4 : x + 1].mean(axis=0) - 1


@dataclass
class Plan:
    t: np.ndarray  # the session of each trade; t[0] is the window's first close
    month: list[int]  # the month each set's reading belongs to; -1: SPY before a first reading
    signal: list[int]  # the reading session
    values: list[np.ndarray | None]  # the nine readings
    sets: np.ndarray  # (trades, 10) the weights held from each trade


def plan(
    d: Data,
    p: dict[str, Any],
    a: int,
    b: int,
    *,
    kind: str = "shares",
    largest: bool = False,
    lag: np.ndarray | None = None,
    late: np.ndarray | None = None,
) -> Plan:
    """What the account holds from close a to close b: the set its variant would hold at a, then
    each scheduled trade strictly inside. A reading whose trade falls on b or later sets a
    position not held in the visible data and is ignored. ``lag`` and ``late`` are the paired
    histories' draws by month: the reading day, and a trade one session late (never for a trade
    in the last visible month, never for the position held at a)."""
    span, k, delay = p["months_of_change"], p["funds"], p["delay_sessions"]
    months = len(d.keys)
    lag = np.ones(months, dtype=int) if lag is None else lag
    rows: list[tuple[int, int, np.ndarray]] = []
    for i in range(months):
        if delay and i + 1 == months:
            continue
        t = int(d.first[i + 1]) + delay - 1 if delay else int(d.last[i])
        assert t <= d.last[min(i + 1, months - 1)], f"{d.keys[i + 1]} has no session {delay}"
        if t > a and late is not None and late[i] and d.month_of[t] != months - 1:
            t += 1
        values = reading(d, i, span, lag, kind) if t < b else None
        if values is not None:
            rows.append((t, i, values))
    held = [row for row in rows if row[0] <= a][-1:]
    rows = held + [row for row in rows if row[0] > a]
    sets = np.zeros((len(rows) + (not held), 10))
    if not held:  # variants 6 and 8 in tuning: SPY until the first reading is traded
        sets[0, SPY] = 1.0
    for j, (_, _, values) in enumerate(rows, start=len(sets) - len(rows)):
        order = sorted(range(9), key=lambda f: (-values[f] if largest else values[f], f))
        sets[j, order[:k]] = 1 / k
    return Plan(
        np.array([a, *(row[0] for row in rows[len(held) :])]),
        [*([] if held else [-1]), *(row[1] for row in rows)],
        [*([] if held else [-1]), *(int(d.last[row[1]] - lag[row[1]]) for row in rows)],
        [*([] if held else [None]), *(row[2] for row in rows)],
        sets,
    )


@dataclass
class Run:
    equity: np.ndarray  # (accounts, sessions) after each close's trade; ACCOUNT at the start close
    paid: np.ndarray  # (accounts, trades) the cost as a fraction of the account's value
    held: np.ndarray  # (accounts, trades, 10) dollars in each fund after the trade
    moved: np.ndarray  # (accounts, trades, 10) dollars bought (+) or sold (-)


def _size(value: np.ndarray, weights: np.ndarray, nav: np.ndarray | None) -> np.ndarray:
    """Dollars in each fund: its weight of ``value``, rounded down to whole shares at ``nav``."""
    budget = value[:, None] * weights
    return budget if nav is None else np.floor(budget / nav) * nav


def run(
    d: Data,
    sets: np.ndarray,
    t: np.ndarray,
    cost: np.ndarray,
    b: int,
    *,
    frac: np.ndarray | None = None,
    whole: bool = True,
    growth: np.ndarray | None = None,
) -> Run:
    """The engine every account goes through. ``sets`` (accounts, trades, 10) are the weights
    set at the closes ``t``; each fund gets its weight of the account's value after the cost,
    rounded down to whole shares at that close's NAV, the rest is cash at no interest. The cost
    is ``cost`` a side on the value traded, or ``frac`` of the account's value when given (the
    matched placebo pays what the rule paid). Positions are marked at close b, no sale charged."""
    g = d.growth if growth is None else growth
    accounts, n = sets.shape[:2]
    equity = np.full((accounts, len(d.days)), np.nan)
    hold, cash = np.zeros((accounts, 10)), np.full(accounts, ACCOUNT)
    paid, held, moved = np.zeros((accounts, n)), np.zeros(sets.shape), np.zeros(sets.shape)
    for j in range(n):
        s, end = int(t[j]), int(t[j + 1]) if j + 1 < n else b
        nav = d.nav[s] if whole else None
        value = hold.sum(axis=1) + cash
        if frac is None:  # two passes: the cost depends on the sizes and the sizes on the cost
            fee = cost[j] * np.abs(_size(value, sets[:, j], nav) - hold).sum(axis=1)
            target = _size(value - fee, sets[:, j], nav)
            fee = cost[j] * np.abs(target - hold).sum(axis=1)
        else:
            fee = frac[j] * value
            target = _size(value - fee, sets[:, j], nav)
        cash = value - fee - target.sum(axis=1)
        # the second pass can leave the cost a hair above the first: never more than that
        assert (cash > -1e-4 * value).all(), f"cash {cash.min():.2f} on {d.days[s]}"
        paid[:, j], held[:, j], moved[:, j] = fee / value, target, target - hold
        path = g[s : end + 1] / g[s]
        equity[:, s : end + 1] = target @ path.T + cash[:, None]
        hold = target * path[-1]
    equity[:, t[0]] = ACCOUNT  # the first purchase's cost falls in the first session's return
    return Run(equity, paid, held, moved)


def yearly(d: Data, equity: np.ndarray, x: int, y: int) -> Any:
    """Yearly compound return from close x to close y."""
    years = (d.dates[y] - d.dates[x]).days / 365.25
    return (equity[..., y] / equity[..., x]) ** (1 / years) - 1


def excess(d: Data, equity: np.ndarray, spy: np.ndarray, x: int, y: int) -> Any:
    """Account excess over SPY from close x to close y, points a year."""
    return 100 * (yearly(d, equity, x, y) - yearly(d, spy[0], x, y))


def share_below(placebos: np.ndarray, rule: float) -> float:
    """The share of placebo accounts below the rule, a tie counting half."""
    return float(((placebos < rule) + 0.5 * (placebos == rule)).mean())


def stats(values: Any) -> dict[str, Any]:
    v = np.asarray(values, dtype=float)
    if not len(v):
        return {"n": 0}
    return {
        "n": len(v),
        "mean": float(v.mean()),
        "median": float(np.median(v)),
        "share_above_zero": float((v > 0).mean()),
        "worst": float(v.min()),
    }


def holding_month(d: Data, pl_: Plan, j: int) -> tuple[int, int]:
    """The month set j is held in (the month after its reading), not before the window's first."""
    return max(d.keys[pl_.month[j] + 1], d.keys[d.month_of[pl_.t[0] + 1]])


def strata(d: Data, pl_: Plan, ends: list[date]) -> list[tuple[int, int] | None]:
    """Each set's stratum: its period (the tuning window is 0, then the blocks) and whether its
    reading was a quarter-end's. None for SPY held before a first reading: it is not shuffled."""
    out: list[tuple[int, int] | None] = []
    for j, i in enumerate(pl_.month):
        if i < 0:
            out.append(None)
            continue
        hold = holding_month(d, pl_, j)
        out.append((sum(hold > (e.year, e.month) for e in ends), int(d.keys[i][1] % 3 == 0)))
    return out


def shuffled(labels: list[tuple[int, int] | None], seed: int) -> np.ndarray:
    """One permutation of the sets within each stratum; it depends only on the seed and the
    stratum, so opening a block never changes an earlier block's draw."""
    index = np.arange(len(labels))
    for label in sorted({x for x in labels if x is not None}):
        members = np.array([j for j, x in enumerate(labels) if x == label])
        index[members] = members[np.random.default_rng([seed, *label]).permutation(len(members))]
    return index


def random_sets(d: Data, pl_: Plan, k: int) -> np.ndarray:
    """Description: k funds drawn at random for each holding month, by seed and reading month."""
    out = np.repeat(pl_.sets[None], len(RANDOM_SEEDS), axis=0)
    for x, seed in enumerate(RANDOM_SEEDS):
        for j, i in enumerate(pl_.month):
            if i >= 0:
                key = d.keys[i][0] * 100 + d.keys[i][1]
                out[x, j] = 0.0
                out[x, j, np.random.default_rng([seed, key]).choice(9, k, replace=False)] = 1 / k
    return out


def gaps(d: Data, pl_: Plan, b: int, delay: int) -> np.ndarray:
    """Per whole holding period: the picks' mean return less the mean of the funds not picked,
    dividends in, before costs. A delay variant's first and last periods are partial: left out."""
    ends, out = [*pl_.t[1:], b], []
    for j, (s, e) in enumerate(zip(pl_.t, ends, strict=True)):
        if pl_.month[j] < 0 or (delay and not 0 < j < len(pl_.t) - 1):
            continue
        r, picked = d.growth[e, :9] / d.growth[s, :9] - 1, pl_.sets[j, :9] > 0
        out.append(r[picked].mean() - r[~picked].mean())
    return np.array(out)


def trade_rows(d: Data, pl_: Plan, paid: np.ndarray, b: int, ends: list[date]) -> dict[str, Any]:
    """Trade excess: for every pick and holding period, the fund's return less SPY's over the
    same sessions, before costs and with the period's cost shared among the picks."""
    labels, closes = strata(d, pl_, ends), [*pl_.t[1:], b]
    cols: dict[str, list[Any]] = {name: [] for name in ("gross", "net", "fund", "year", "period")}
    cols["quarter"] = []
    for j, (s, e) in enumerate(zip(pl_.t, closes, strict=True)):
        label = labels[j]
        if label is None:
            continue
        for f in np.flatnonzero(pl_.sets[j, :9]):
            gross = d.growth[e, f] / d.growth[s, f] - d.growth[e, SPY] / d.growth[s, SPY]
            # the cost is a fraction of the account and each pick is 1/k of it: the same fraction
            for name, value in zip(
                cols,
                (gross, gross - paid[j], FUNDS[f], holding_month(d, pl_, j)[0], *label),
                strict=True,
            ):
                cols[name].append(value)
    arrays = {name: np.array(values) for name, values in cols.items()}

    def by(name: str) -> dict[str, Any]:
        return {
            str(key): {
                "before_costs": stats(arrays["gross"][arrays[name] == key]),
                "after_costs": stats(arrays["net"][arrays[name] == key]),
            }
            for key in sorted(set(cols[name]))
        }

    return {
        "before_costs": stats(arrays["gross"]),
        "after_costs": stats(arrays["net"]),
        "by_period": by("period"),  # 0 is the tuning window, 1 to 5 the blocks
        "by_year": by("year"),
        "by_fund": by("fund"),
        "by_quarter_end_reading": by("quarter"),  # 1: the reading was a quarter-end's
    }


def _returns(d: Data, equity: np.ndarray, x: int, y: int) -> dict[str, float]:
    return {
        "total": float(equity[0, y] / equity[0, x] - 1),
        "yearly": float(yearly(d, equity[0], x, y)),
    }


def evaluate(
    d: Data, p: dict[str, Any], a: int, b: int, parts: dict[str, tuple[int, int]], ends: list[date]
) -> dict[str, Any]:
    """The rule, SPY, the 200 matched placebo accounts and everything the card prints beside,
    from close a to close b and over each part (read off the same accounts)."""
    assert b == d.last[d.month_of[b]], "the window ends on a month's last session"
    k, delay = p["funds"], p["delay_sessions"]
    pl_ = plan(d, p, a, b)
    n = len(pl_.t)
    cost = np.full(n, p["cost_side"])
    one = pl_.sets[None]
    rule = run(d, one, pl_.t, cost, b)
    spy_set = np.zeros((1, 1, 10))
    spy_set[0, 0, SPY] = 1.0
    spy = run(d, spy_set, pl_.t[:1], cost[:1], b).equity
    own = float(excess(d, rule.equity[0], spy, a, b))

    order = np.array([shuffled(strata(d, pl_, ends), seed) for seed in PLACEBO_SEEDS])
    matched = excess(
        d, run(d, pl_.sets[order], pl_.t, cost, b, frac=rule.paid[0]).equity, spy, a, b
    )
    matched_own = excess(d, run(d, pl_.sets[order], pl_.t, cost, b).equity, spy, a, b)
    random = excess(d, run(d, random_sets(d, pl_, k), pl_.t, cost, b).equity, spy, a, b)

    nine_set = np.zeros_like(one)
    nine_set[..., :9] = 1 / 9
    nine_set[one[..., SPY] > 0] = one[one[..., SPY] > 0]  # SPY before a first reading stays SPY
    nine = run(d, nine_set, pl_.t, cost, b).equity

    def alone(**changes: Any) -> float:
        """The rule's account excess with one thing changed, against SPY changed the same way."""
        c = np.full(n, changes.pop("cost", p["cost_side"]))
        other = run(d, one, pl_.t, c, b, **changes).equity
        bench = run(d, spy_set, pl_.t[:1], c[:1], b, **changes).equity
        return float(excess(d, other[0], bench, a, b))

    def described(**how: Any) -> dict[str, Any]:
        """Another way to pick, through the same engine: its account excess and its gap."""
        other = plan(d, p, a, b, **how)
        equity = run(d, other.sets[None], other.t, np.full(len(other.t), p["cost_side"]), b).equity
        return {
            "excess": float(excess(d, equity[0], spy, a, b)),
            "gap_points_a_month": float(100 * gaps(d, other, b, delay).mean()),
            "picks_shared_with_the_rule": float(
                np.minimum(other.sets, pl_.sets)[:, :9].sum() / pl_.sets[:, :9].sum()
            ),
        }

    gap = gaps(d, pl_, b, delay)
    traded = np.abs(rule.moved[0]).sum(axis=1) / rule.equity[0, pl_.t]
    years = (d.dates[b] - d.dates[a]).days / 365.25
    picked = np.array(pl_.month) >= 0
    return {
        "window": [d.days[a], d.days[b]],
        "pick_sets": int(picked.sum()),
        "trades": int((np.abs(rule.moved[0]) > 0.005).sum()),  # fund orders, trims included
        "net_return": _returns(d, rule.equity, a, b),
        "spy_return": _returns(d, spy, a, b),
        "nine_funds_return": _returns(d, nine, a, b),
        "excess": own,
        "placebo_share": share_below(matched, own),
        "placebo_median_excess": float(np.median(matched)),
        "placebo_share_own_costs": share_below(matched_own, own),
        "random_funds_share": share_below(random, own),
        "random_funds_median_excess": float(np.median(random)),
        "parts": {
            name: {
                "excess": float(excess(d, rule.equity[0], spy, x, y)),
                "nine_funds_excess": float(excess(d, nine[0], spy, x, y)),
            }
            for name, (x, y) in parts.items()
        },
        "nine_funds_excess": float(excess(d, nine[0], spy, a, b)),
        "rule_less_nine_funds": own - float(excess(d, nine[0], spy, a, b)),
        "gap_points_a_month": float(100 * gap.mean()) if len(gap) else None,
        "gap": stats(100 * gap),
        "excess_no_cost": alone(cost=0.0),
        "excess_20bps": alone(cost=0.002),
        "excess_fractional_shares": alone(whole=False),
        "excess_no_dividends": alone(growth=d.growth_nav),
        "turnover_a_year": float(traded[1:].sum() / years),
        "cost_a_year_points": float(100 * rule.paid[0].sum() / years),
        "picks_kept_next_month": float(
            np.minimum(pl_.sets[1:], pl_.sets[:-1])[picked[1:] & picked[:-1], :9].sum(axis=1).mean()
        ),
        "share_of_holding_months_by_fund": {
            s: float(pl_.sets[picked, f].mean()) for f, s in enumerate(FUNDS)
        },
        "mirror_largest_rises": described(largest=True),
        "last_month_return_in_place_of_shares": described(kind="return"),
        "steadier_five_session_reading": described(kind="mean5"),
        "trade_excess": trade_rows(d, pl_, rule.paid[0], b, ends),
    }


def _draw(seed: int, key: int) -> list[float]:
    """Two uniforms that depend only on the seed and the key: a month's (yyyymm) reading day and
    late trade, or a trading day's (yyyymmdd) cost in the first."""
    return np.random.default_rng([seed, key]).random(2).tolist()


def paired(d: Data, p: dict[str, Any], a: int, b: int, ends: list[date]) -> dict[str, Any]:
    """40 histories: each trading day draws its cost (2 to 18 bps a side), each month its reading
    day (the third-last session 1 time in 5) and a trade one session late (1 in 5). Each is
    paired with SPY and one matched placebo (seed 1000 + the history's) on the same draws."""
    rule, placebo = [], []
    spy_set = np.zeros((1, 1, 10))
    spy_set[0, 0, SPY] = 1.0
    for seed in PAIRED_SEEDS:
        u = np.array([_draw(seed, year * 100 + month) for year, month in d.keys])
        pl_ = plan(d, p, a, b, lag=1 + (u[:, 0] < 0.2), late=u[:, 1] < 0.2)
        days = [int(d.days[t].replace("-", "")) for t in pl_.t]
        cost = 0.0002 + 0.0016 * np.array([_draw(seed, day)[0] for day in days])
        own = run(d, pl_.sets[None], pl_.t, cost, b)
        spy = run(d, spy_set, pl_.t[:1], cost[:1], b).equity
        order = shuffled(strata(d, pl_, ends), PLACEBO_SEEDS[0] + seed)
        other = run(d, pl_.sets[order][None], pl_.t, cost, b, frac=own.paid[0])
        rule.append(float(excess(d, own.equity[0], spy, a, b)))
        placebo.append(float(excess(d, other.equity[0], spy, a, b)))
    return {
        "histories": len(rule),
        "median_excess": float(np.median(rule)),
        "worst_excess": float(min(rule)),
        "best_excess": float(max(rule)),
        "share_ahead_of_spy": float(np.mean(np.array(rule) > 0)),
        "share_ahead_of_paired_placebo": float(np.mean(np.array(rule) > np.array(placebo))),
        "median_placebo_excess": float(np.median(placebo)),
    }


def drop(equity: np.ndarray, x: int, y: int) -> float:
    """Worst fall from a high on the daily closes x to y, in points."""
    part = equity[x : y + 1]
    return float(100 * (1 - (part / np.maximum.accumulate(part)).min()))


def details(d: Data, p: dict[str, Any], a: int, b: int, ends: list[date]) -> dict[str, Any]:
    """The by-year table, the worst drops, the paired histories, the checks on the dividend
    method and the full trade list."""
    pl_ = plan(d, p, a, b)
    n = len(pl_.t)
    cost = np.full(n, p["cost_side"])
    rule = run(d, pl_.sets[None], pl_.t, cost, b)
    spy_set = np.zeros((1, 1, 10))
    spy_set[0, 0, SPY] = 1.0
    spy = run(d, spy_set, pl_.t[:1], cost[:1], b).equity
    by_year, spy_yield, fund_yield = {}, {}, {}
    for year in range(d.dates[a + 1].year, d.dates[b].year + 1):
        x, y = max(d.before(date(year, 1, 1)), a), d.on(date(year, 12, 31))
        own, bench = (float(e[0, y] / e[0, x] - 1) for e in (rule.equity, spy))
        by_year[year] = {
            "pick_sets": sum(
                pl_.month[j] >= 0 and d.dates[t].year == year for j, t in enumerate(pl_.t)
            ),
            "return": own,
            "spy_return": bench,
            "excess_points": 100 * (own - bench),
            "worst_drop": drop(rule.equity[0], x, y),
        }
        # the method's check: adjusted growth over NAV growth, less one, is the measured yield
        spy_yield[year] = float(
            d.growth[y, SPY] / d.growth[x, SPY] / (d.growth_nav[y, SPY] / d.growth_nav[x, SPY]) - 1
        )
        if d.days[y] > SPLICE:  # real adjusted closes from SPLICE: each fund's measured yield
            x = max(x, d.days.index(SPLICE))
            measured = d.growth[y] / d.growth[x] / (d.growth_nav[y] / d.growth_nav[x]) - 1
            fund_yield[year] = {s: float(measured[f]) for f, s in enumerate(FUNDS)}
    table = np.array([YIELD[s] for s in FUNDS])
    early = [year for year in fund_yield if year <= 2018]
    mean = (
        np.mean([[fund_yield[year][s] for s in FUNDS] for year in early], axis=0) if early else []
    )
    closes, trades = [*pl_.t[1:], b], []
    for j, (s, e) in enumerate(zip(pl_.t, closes, strict=True)):
        funds = np.flatnonzero(pl_.sets[j])
        names = [(*FUNDS, "SPY")[f] for f in funds]
        signal = pl_.signal[j]
        trades.append(
            {
                "reading_month": "-" if signal < 0 else d.days[signal][:7],
                # the count of the reading session is published the next morning
                "signal_time": "-"
                if signal < 0
                else f"{d.days[signal]} close, public next morning",
                "order_day": d.days[s],
                "fill_day": d.days[s],
                "held_to": d.days[e],
                "picks": names,
                "readings": None
                if signal < 0
                else dict(zip(FUNDS, map(float, pl_.values[j]), strict=True)),
                "fill_price": [float(d.nav[s, f]) for f in funds],  # the NAV as reported
                "shares": [round(float(rule.held[0, j, f] / d.nav[s, f])) for f in funds],
                "dollars_moved": float(np.abs(rule.moved[0, j]).sum()),
                "cost_paid": float(cost[j] * np.abs(rule.moved[0, j]).sum()),
                "return": [float(d.growth[e, f] / d.growth[s, f] - 1) for f in funds],
                "spy_return": float(d.growth[e, SPY] / d.growth[s, SPY] - 1),
                "account_after": float(rule.equity[0, e]),
            }
        )
    return {
        "by_year": by_year,
        "worst_drop": drop(rule.equity[0], a, b),
        "spy_worst_drop": drop(spy[0], a, b),
        "paired_histories": paired(d, p, a, b, ends),
        "spy_measured_yield_by_year": spy_yield,
        "fund_measured_yield_by_year": fund_yield,
        "funds_more_than_a_point_from_the_dividend_table": [
            s for s, m, t in zip(FUNDS, mean, table, strict=False) if abs(m - t) > 0.01
        ],
        "september_2016_and_2018": [  # the XLRE and XLC months, shown apart
            trade for trade in trades if trade["reading_month"] in ("2016-09", "2018-09")
        ],
        "trade_list": trades,
        "notes": d.notes,
    }


def choose(rows: dict[int, dict[str, Any]]) -> int | None:
    """The card's choice: variant 1 if eligible, unless an eligible challenger is strictly ahead
    of it in each half's account excess and in the placebo share (the highest score among such,
    then the lowest number); without variant 1, the eligible variant with the highest score."""

    def rank(n: int) -> tuple[float, int]:
        return (-rows[n]["excess"], n)

    ok = [n for n in rows if rows[n]["eligible"]]
    if 1 not in ok:
        return min(ok, key=rank, default=None)
    better = [
        n
        for n in ok
        if all(rows[n]["parts"][h]["excess"] > rows[1]["parts"][h]["excess"] for h in HALVES)
        and rows[n]["placebo_share"] > rows[1]["placebo_share"]
    ]
    return min(better, key=rank, default=1)


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(
            payload, indent=1, default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o)
        )
    )


def _ends(trial: Trial) -> list[date]:
    return [trial.protocol.dev_end, *(hi for _, hi in trial.protocol.blocks)]


def tune(trial: Trial) -> dict[str, Any]:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(f"{trial.name} is past tuning (state {trial.state})")
    d = load(trial)
    assert d.newest <= dev_end.isoformat(), f"tuning read {d.newest}, after {dev_end}"
    a, b = d.days.index(TUNE_START), len(d.days) - 1
    ends = _ends(trial)
    parts = {name: (d.before(lo), d.on(hi)) for name, (lo, hi) in HALVES.items()}
    if CHECK:  # the card's counts on data to 2009: sessions, readings, picks by fund
        one = plan(d, variant(1), d.on(date(2006, 7, 31)), b + 1)
        three = plan(d, variant(5), d.on(date(2006, 9, 29)), b + 1)
        by_fund = dict(zip(FUNDS, (one.sets[:, :9] > 0).sum(axis=0).tolist(), strict=True))
        assert (len(d.days), len(one.t), len(three.t)) == (905, 42, 40), (len(d.days), len(one.t))
        assert by_fund == dict(
            XLB=16, XLE=17, XLF=18, XLI=13, XLK=11, XLP=8, XLU=14, XLV=11, XLY=18
        )
        assert (d.days[b], d.keys[d.month_of[a + 1]]) == ("2009-12-31", (2006, 10))

    rows: dict[int, dict[str, Any]] = {}
    for number in VARIANTS:
        p = variant(number)
        row = {"variant": number, "params": p, **evaluate(d, p, a, b, parts, ends)}
        row["eligibility"] = {
            "excess_above_zero": row["excess"] > 0,
            "above_70_of_placebos": row["placebo_share"] >= SHADOW,
        }
        row["eligible"] = all(row["eligibility"].values())
        halves = ", ".join(f"{part['excess']:+.2f}" for part in row["parts"].values())
        text = (
            f"{p['months_of_change']} month, {p['funds']} funds, delay {p['delay_sessions']}: "
            f"{row['pick_sets']} pick sets, {row['trades']} orders, net "
            f"{row['net_return']['total']:+.1%}, SPY {row['spy_return']['total']:+.1%}, account "
            f"excess {row['excess']:+.2f} pts/yr (halves {halves}; nine funds "
            f"{row['nine_funds_excess']:+.2f}), placebos beaten {row['placebo_share']:.0%} (own "
            f"costs {row['placebo_share_own_costs']:.0%}, random funds "
            f"{row['random_funds_share']:.0%}), gap {row['gap_points_a_month']:+.2f} pts/month, "
            f"eligible {row['eligible']}"
        )
        trial.tune(p, note=f"variant {number}: {text}")
        print(f"{number} {text}", flush=True)
        rows[number] = row
    chosen = choose(rows)
    gate = chosen is not None and rows[chosen]["eligible"]
    shown = chosen or 1  # with nothing eligible the default's details are printed, as a description
    out = {
        **HEADER,
        "newest_date_read": d.newest,
        "window": [d.days[a], d.days[b]],
        "sessions_from_first_share_count": len(d.days),
        "chosen_variant": chosen,
        "chosen_params": variant(chosen) if chosen else None,
        "gate": "the chosen variant is eligible: on the data to 2009, after costs, account excess "
        "over SPY above zero and above at least 70% of its 200 matched placebos",
        "gate_met": bool(gate),
        "variants": list(rows.values()),
        "details_variant": shown,
        "details": details(d, variant(shown), a, b, ends),
    }
    _write("tune.json", out)
    print(
        f"paired histories (variant {shown}): {out['details']['paired_histories']}\n"
        f"SPY's measured yield by year: {out['details']['spy_measured_yield_by_year']}\n"
        + (
            f"chosen variant {chosen}; tuning gate met"
            if gate
            else "no variant is eligible: tuning gate NOT met, ended in tuning"
        )
    )
    return out


def judge(trial: Trial) -> None:
    tuned = json.loads((OUT / "tune.json").read_text())
    if not tuned["gate_met"]:
        raise SystemExit("the tuning gate is not met: the trial ended in tuning, nothing is frozen")
    if importlib.util.find_spec("pandas") is None:
        # mkts.pkl (read from the 2016-18 block) is a pandas pickle and pandas is not a project
        # dependency: before anything is frozen, start again with it overlaid from uv's cache
        # (--offline: nothing is downloaded).
        if os.environ.get(RERUN):
            raise SystemExit("pandas cannot be imported even under `uv run --with pandas`")
        command = ["uv", "run", "--offline", "--with", "pandas", "python", "-m", __spec__.name]
        os.execvpe("uv", [*command, "judge"], {**os.environ, RERUN: "1"})
    p = variant(tuned["chosen_variant"])
    assert p == tuned["chosen_params"]
    all_blocks, ends = trial.protocol.blocks, _ends(trial)
    saved = OUT / "judge.json"
    blocks: list[dict[str, Any]] = json.loads(saved.read_text())["blocks"] if saved.exists() else []
    while trial.state in ("developing", "open"):
        if trial.state == "open":  # a judge run that died after its freeze: finish that block
            first, last = trial.open_window
            blocks = [block for block in blocks if block["window"][1] != last.isoformat()]
        else:
            first, last = trial.freeze(p)
        d = load(trial)
        assert d.newest <= last.isoformat() and trial.visible_end == last
        a, b = d.before(first), len(d.days) - 1
        assert d.days[a] == "2009-12-31" and d.dates[b].year == last.year, (d.days[a], d.days[b])
        parts = {
            f"{lo.year}-{hi.year}": (d.before(lo), d.on(hi)) for lo, hi in all_blocks if hi <= last
        }
        # marks c and d, each once its start is visible: read off the same two accounts
        for name, day in (
            ("after_publication_2017_on", PUBLISHED),
            ("real_prices_2016_on", SPLICE),
        ):
            if day < d.days[b]:
                parts[name] = (d.days.index(day), b)
        row = evaluate(d, p, a, b, parts, ends)
        block_rows = [row["parts"][f"{lo.year}-{hi.year}"] for lo, hi in all_blocks if hi <= last]
        ahead = sum(part["excess"] > 0 for part in block_rows)
        gap = row["gap_points_a_month"]
        # each mark on what is visible; they decide only at the last block
        marks = {
            "a_picks_025_points_a_month_ahead": gap is not None and gap >= ABS_MARK,
            # still reachable while blocks are unopened; 3 of 5 at the last block
            "b_ahead_in_3_of_5_blocks": ahead + len(all_blocks) - len(block_rows) >= 3,
            "c_ahead_after_publication": row["parts"]
            .get("after_publication_2017_on", {})
            .get("excess", 1.0)
            > 0,
            "d_ahead_on_real_adjusted_prices": row["parts"]
            .get("real_prices_2016_on", {})
            .get("excess", 1.0)
            > 0,
        }
        block = {
            "variant": tuned["chosen_variant"],
            "params": p,
            "newest_date_read": d.newest,
            "result": None,
            "gate": f"pass: excess > 0, placebo share >= {PASS:.0%}, extra_ok; shadow candidate: "
            f"the same with >= {SHADOW:.0%}; a block before the last only advances or dies",
            "extra_ok": all(marks.values()),
            "extra_marks": marks,
            "blocks_ahead": [ahead, len(block_rows)],
            **row,
            **details(d, p, a, b, ends),
        }
        block["window"] = [first.isoformat(), last.isoformat()]  # as freeze returned it
        blocks.append(block)
        payload = {**HEADER, **block, "blocks": blocks}
        _write("judge.json", payload)  # before the record, so a failed write leaves the block open
        block["result"] = payload["result"] = result = trial.record(
            params=p,
            excess=row["excess"],
            placebo_share=row["placebo_share"],
            extra_ok=block["extra_ok"],
            note=f"variant {tuned['chosen_variant']}: {row['pick_sets']} pick sets, ahead in "
            f"{ahead} of {len(block_rows)} blocks, gap {gap:+.2f} pts/month, nine funds "
            f"{row['nine_funds_excess']:+.2f} pts/yr against SPY; marks {marks}; NAV plus a fixed "
            "dividend credit before 2016; kill rule, cash limit, pre-report block and open fills "
            "skipped (card); one of the family (leveraged-fund-creation) is already dead",
        )
        _write("judge.json", payload)
        print(
            f"{first} to {last}: {result}: excess {row['excess']:+.2f} pts/yr, placebos beaten "
            f"{row['placebo_share']:.0%} (pass {PASS:.0%}, shadow {SHADOW:.0%}), "
            f"{row['pick_sets']} pick sets, extra_ok {block['extra_ok']} {marks}",
            flush=True,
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
            protocol="standard",
            max_variants=MAX_VARIANTS,
        )


if __name__ == "__main__":
    stage = {"tune": tune, "judge": judge}.get(sys.argv[1] if len(sys.argv) == 2 else "")
    if stage is None:
        raise SystemExit("usage: python -m trials.sector_fund_redemption.run tune|judge")
    stage(open_trial())
