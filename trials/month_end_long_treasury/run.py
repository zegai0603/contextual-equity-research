"""month_end_long_treasury: hold the overlay's bond sixth in a long-Treasury fund for the month's
last K sessions instead of the 7-10 year fund.

The rule, its twelve tuning variants, the choice rule, the tuning gate and the pass mark are fixed
in ``card.md`` (written 2026-12-17 before any run); this script implements that card.

Rule (default): the $2,500 sixth sits in the 10-year Treasury fund. At the close of the month's
session N-3 it moves into the 3x long-Treasury fund, and back at the month's last close; 10 bps a
side on each of the four trades. Benchmark: the sixth in the 10-year fund all the time.

Everything is priced from FRED constant-maturity yields (the 10-year for IEF, the 30-year for TLT,
three times its daily return less financing and a 1% fee for TMF), 1990-2025, because no real fund
price is on disk before 2016. Real funds are a second record from 2016, read only by the judge
stage once the 2016-18 block is open.

Tuning gate: the chosen variant on 1990-2009 must be ahead in both decades, by 3 points a year
pooled, above 70% of its 200 same-month random-day placebos, with a worst drop no more than 18
points deeper than the benchmark's and a neighbour in K also ahead in both decades; or the trial
ends in tuning and no row after 2009 is read.

    uv run python -m trials.month_end_long_treasury.run tune
    uv run python -m trials.month_end_long_treasury.run judge

judge needs pandas to open the fund pickle; it is not a project dependency, so judge restarts
itself once under ``uv run --offline --with pandas`` before it freezes anything.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any

import numpy as np

from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common

NAME = "month-end-long-treasury"
OUT = common.OUT / "month_end_long_treasury"
ARTIFACTS = Path("/data/contextual/artifacts")
DGS10 = ARTIFACTS / "diversifier-2026-11-27/data/DGS10.csv"
DGS30 = ARTIFACTS / "quant-factory/cycle-2/DGS30.csv"
DGS20 = ARTIFACTS / "quant-factory/cycle-2/DGS20.csv"
FRENCH = ARTIFACTS / "beat-spy-2026-11-08/data/french/F-F_Research_Data_Factors_daily.csv"
ETF = ARTIFACTS / "beat-spy-2026-11-08/data/etf.pkl"

QUESTION = (
    "Does holding the overlay's bond sixth in a long-Treasury fund (3x or 1x) for the month's "
    "last K sessions, instead of the 7-10 year fund, beat leaving it in the 7-10 year fund, "
    "after 10 bps a side?"
)
BENCHMARK = (
    "the bond sixth always in the 10-year Treasury stand-in priced from DGS10 (IEF in the "
    "real-fund check from 2016); the stock market (Ken French Mkt-RF + RF, a substitute for SPY) "
    "printed beside"
)
PASS_MARK = (
    "2010-2025, 10 bps a side, bonds priced from FRED yields: account excess over "
    "always-10-year > 0 and above >= 90% of 200 same-month random-day placebos = pass, >= 70% = "
    "shadow candidate; needs excess >= 3 pts/yr, ahead in 3 of 5 blocks, mean trade excess > 0 "
    "in 2019-25, ahead in real funds (IEF, TMF or TLT closes) 2016-25, worst drop <= 18 pts "
    "deeper, >= 60 swaps. Ceiling: a no-orders shadow"
)
MAX_VARIANTS = 12

ACCOUNT = 2_500.0  # nominal: the stand-ins have no share price, so nothing depends on it
FIRST = date(1989, 12, 1)  # the month before the first scored one: its last close is the base
COST = 0.001  # a side, on each of a swap's four trades
BESIDE_COST = 0.0002
FINANCING = 0.005  # a year over the bill rate, on the 3x fund's borrowed two parts
FEE = 0.01  # the 3x fund's yearly fee
PLACEBO_SEEDS = range(1000, 1200)
PAIRED_SEEDS = range(40)
MIN_EXCESS = 3.0  # points a year
DROP_MARK = 18.0  # points deeper than the benchmark's worst drop
MIN_SWAPS, JUDGED_MONTHS = 60, 192
ERAS = {
    "1990_1999": (date(1990, 1, 1), date(1999, 12, 31)),
    "2000_2009": (date(2000, 1, 1), date(2009, 12, 31)),
}
# 2001-10-31: Treasury ended 30-year issuance and the 30-year yield fell 33 bps in the day.
SKIPPED = frozenset({(2001, 10)})
# Treasury published no 30-year yield here; the file's values are proxies with false seams, so
# the long bond is a 20-year bond from DGS20 on these sessions (card, Data).
STRETCH = (date(2002, 2, 19), date(2006, 2, 9))
# The exchange shut without notice; the scheduled calendar still counted these as sessions.
PHANTOM = (date(2012, 10, 29), date(2012, 10, 30))
REAL_OPEN = date(2018, 12, 31)  # etf.pkl is not opened while the visible end is before this
RERUN = "MONTH_END_LONG_TREASURY_PANDAS"  # set on judge's restart with pandas
RAW_2015 = {"IEF": 106.0, "TLT": 121.0}  # unadjusted quotes at the end of 2015 (card, from memory)
VARIANTS = {
    number: (k, fund, when)
    for number, (when, fund, k) in enumerate(
        (
            (when, fund, k)
            for when in ("always", "stocks ahead")
            for fund in ("3x", "1x")
            for k in (3, 2, 5)
        ),
        start=1,
    )
}
assert VARIANTS[1] == (3, "3x", "always") and VARIANTS[11] == (2, "1x", "stocks ahead")
HEADER = {
    "trial": NAME,
    "benchmark": "the sixth always in the 10-year stand-in (DGS10); the stock market (French "
    "Mkt-RF + RF, a substitute for SPY) is printed beside",
    "units": "excess and drops in points a year / points; returns and trade excess are fractions",
    "account": ACCOUNT,
    "pricing": "bonds from FRED constant-maturity yields (yield change plus carry); 3x fund = 3 x "
    "the long bond's daily return - 2 x (bill rate + 0.5%/yr) - 1%/yr; fills at the close less "
    "the cost a side",
    "not_modelled": "whole shares (the stand-ins have no share price), the overlay's kill rule, "
    "the cash limit, the pre-report entry block and open fills: skipped as the card states; the "
    "on-the-run bond changing at auctions, closing-auction fills and real fund tracking before "
    "2016 cannot be shown",
}


def variant(number: int) -> dict[str, Any]:
    """Every number of the rule: this dictionary is what tune logs and judge freezes."""
    k, fund, when = VARIANTS[number]
    return {
        "k": k,
        "fund": fund,
        "when": when,
        "cost_side": COST,
        "financing_spread": FINANCING,
        "fee": FEE,
        "placebos": len(PLACEBO_SEEDS),
        "placebo_seeds": [PLACEBO_SEEDS[0], PLACEBO_SEEDS[-1]],
        "paired_seeds": [PAIRED_SEEDS[0], PAIRED_SEEDS[-1]],
    }


@dataclass
class Data:
    dates: list[date]  # the sessions (French file), oldest first, from FIRST
    ten: np.ndarray  # cumulative log growth of the 10-year stand-in, 0 at the first session
    long: np.ndarray  # the long bond (DGS30; DGS20 as a 20-year bond inside STRETCH)
    x3: np.ndarray  # the 3x fund on the long bond
    long_file: np.ndarray  # description only: DGS30's own values throughout
    x3_file: np.ndarray
    mkt: np.ndarray  # the stock market
    months: dict[tuple[int, int], tuple[int, int]]  # (year, month) -> first and last session
    newest: date  # the newest date read from any file
    no_yield: dict[str, int]  # sessions from 1990 without an observation, by series

    def fund(self, p: dict[str, Any], file: bool = False) -> np.ndarray:
        if p["fund"] == "3x":
            return self.x3_file if file else self.x3
        return self.long_file if file else self.long


def _rows(path: Path, lo: str, hi: str) -> list[list[str]]:
    """The file's rows dated lo to hi; rows are kept by their date string before any value is
    parsed, so nothing after ``hi`` is ever a number in memory."""
    rows = []
    for line in path.read_text().splitlines():
        cells = [cell.strip() for cell in line.split(",")]
        day = cells[0]
        if len(day) == len(lo) and day.replace("-", "").isdigit() and lo <= day <= hi:
            rows.append(cells)
    days = [cells[0] for cells in rows]
    assert days and days == sorted(set(days)), f"{path.name}: dates not unique and ascending"
    assert days[-1] <= hi and days[-1][:4] < "2026", f"{path.name}: read {days[-1]} after {hi}"
    return rows


def _yields(path: Path, end: date, sessions: list[date]) -> tuple[np.ndarray, int, date]:
    """The yield on each session as a decimal; a session without one keeps the previous
    session's, and a yield on a day that is not a session is ignored."""
    rows = _rows(path, FIRST.isoformat(), end.isoformat())
    seen = {date.fromisoformat(day): float(v) / 100 for day, v in rows if v not in ("", ".")}
    bad = {day: y for day, y in seen.items() if not 0 < y <= 0.20}
    assert not bad, f"{path.name}: yields outside 0-20%: {bad}"
    out, missing = np.full(len(sessions), np.nan), 0
    for i, day in enumerate(sessions):
        if day in seen:
            out[i] = seen[day]
        elif i:
            out[i] = out[i - 1]
            missing += day.year >= 1990
    return out, missing, date.fromisoformat(rows[-1][0])


def _bond(y: np.ndarray, days: np.ndarray, n: int) -> np.ndarray:
    """Daily return of a par bond of n half-years from the yield change plus carry (the formula
    of artifacts/month-end-flows-2026-12-14/flows.py); 0 on the first session."""
    out = np.zeros(len(y))
    s, t = y[:-1], y[1:]
    disc = (1 + t / 2) ** -n
    out[1:] = s / t * (1 - disc) + disc - 1 + s * days / 365.25
    return out


assert abs(_bond(np.array([0.05, 0.05]), np.array([1]), 60)[1] - 0.05 / 365.25) < 1e-15


def load(trial: Trial) -> Data:
    end = trial.visible_end
    assert end <= date(2025, 12, 31), "2026 is never read"
    assert any(
        line.replace(" ", "") == ",Mkt-RF,SMB,HML,RF" for line in FRENCH.read_text().splitlines()
    )
    french = _rows(FRENCH, FIRST.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
    dates = [date(int(r[0][:4]), int(r[0][4:6]), int(r[0][6:])) for r in french]
    mkt_rf, rf = (np.array([float(r[j]) for r in french]) / 100 for j in (1, 4))
    assert (dates[0], dates[-1].year, dates[-1].month) == (FIRST, end.year, end.month)
    days = np.diff([day.toordinal() for day in dates])

    y10, no10, new10 = _yields(DGS10, end, dates)
    y30, no30, new30 = _yields(DGS30, end, dates)
    y20, _, new20 = _yields(DGS20, end, dates)
    stretch = np.array([STRETCH[0] <= day <= STRETCH[1] for day in dates])
    with np.errstate(invalid="ignore"):
        r20 = _bond(y20, days, 40)  # DGS20 has no values before 1993-10: unused there
    ten, long_file = _bond(y10, days, 20), _bond(y30, days, 60)
    long = np.where(stretch, r20, long_file)

    def x3(r: np.ndarray) -> np.ndarray:
        out = 3 * r - 2 * (rf + FINANCING / 252) - FEE / 252
        out[0] = 0.0
        return out

    stocks = mkt_rf + rf
    stocks[0] = 0.0
    series = [ten, long, x3(long), long_file, x3(long_file), stocks]
    assert all(np.isfinite(r).all() and (r > -1).all() for r in series)
    months: dict[tuple[int, int], tuple[int, int]] = {}
    for i, day in enumerate(dates):
        key = (day.year, day.month)
        months[key] = (months.get(key, (i, i))[0], i)
    newest = max(dates[-1], new10, new30, new20)
    assert newest <= end and newest.year < 2026, f"read {newest}, after {end}"
    return Data(
        dates,
        *(np.cumsum(np.log1p(r)) for r in series),
        months,
        newest,
        {"DGS10": no10, "DGS30": no30},
    )


@dataclass
class Swaps:
    months: list[tuple[int, int]]
    e: np.ndarray  # session of the entry close
    x: np.ndarray  # session of the exit close (the month's last)
    lo: np.ndarray  # placebo: the earliest entry close (the previous month's last close)
    size: np.ndarray  # placebo: how many entry closes keep K sessions clear of the last five


def entry(d: Data, key: tuple[int, int], k: int) -> int | None:
    """Session of the close before the month's last K sessions, counted on the calendar as
    scheduled; None when that close never traded (October 2012, K = 2)."""
    first, last = d.months[key]
    held = d.dates[first : last + 1]
    days = sorted([*held, *(day for day in PHANTOM if (day.year, day.month) == key)])
    day = days[-(k + 1)]
    return None if day in PHANTOM else first + bisect_left(held, day)


def stocks_ahead(d: Data, key: tuple[int, int], e: int) -> bool:
    """At close e, stocks since the previous month's last close are ahead of the 10-year."""
    base = d.months[key][0] - 1
    return bool(d.mkt[e] - d.mkt[base] > d.ten[e] - d.ten[base])


def swaps(
    d: Data,
    p: dict[str, Any],
    first: date,
    last: date,
    skipped: frozenset[tuple[int, int]] = SKIPPED,
) -> Swaps:
    rows = []
    for key, (lo, hi) in d.months.items():
        if not (first.year, first.month) <= key <= (last.year, last.month) or key in skipped:
            continue
        e = entry(d, key, p["k"])
        if e is None or (p["when"] == "stocks ahead" and not stocks_ahead(d, key, e)):
            continue
        rows.append((key, e, hi, lo - 1, hi - lo - p["k"] - 3))
    columns = list(zip(*rows, strict=True)) or [[], [], [], [], []]
    return Swaps(list(columns[0]), *(np.array(column, dtype=int) for column in columns[1:]))


@cache
def _draw(seed: int, key: tuple[int, int]) -> tuple[float, ...]:
    """Four uniforms that depend only on the seed and the month, so opening a block never
    changes an earlier month's draw: placebo start day, cost, late entry, late exit."""
    return tuple(np.random.default_rng([seed, key[0] * 100 + key[1]]).random(4).tolist())


def draws(seeds: range, months: list[tuple[int, int]]) -> np.ndarray:
    out = np.array([[_draw(seed, key) for key in months] for seed in seeds])
    return out.reshape(len(seeds), len(months), 4)


def span(d: Data, first: date, last: date) -> tuple[int, int]:
    """The close before ``first``'s month and the last close of ``last``'s month."""
    return d.months[(first.year, first.month)][0] - 1, d.months[(last.year, last.month)][1]


def gain(d: Data, lf: np.ndarray, e: Any, x: Any, cost: Any) -> Any:
    """Log growth a swap adds over staying in the 10-year fund from close e to close x: the
    fund less the 10-year, less the four trades."""
    return lf[x] - lf[e] - (d.ten[x] - d.ten[e]) + 4 * np.log1p(-cost)


def excess(d: Data, a: int, b: int, gains: Any) -> Any:
    """Account excess over closes a to b, points a year: the yearly compound return of the
    10-year fund plus the summed gains of the swaps inside, less the 10-year fund's own."""
    years = (d.dates[b] - d.dates[a]).days / 365.25
    base = d.ten[b] - d.ten[a]
    return 100 * (np.exp((base + gains) / years) - np.exp(base / years))


def trade_excess(d: Data, lf: np.ndarray, e: Any, x: Any, cost: float) -> Any:
    return np.exp(lf[x] - lf[e]) * (1 - cost) ** 4 - np.exp(d.ten[x] - d.ten[e])


def path(d: Data, lf: np.ndarray, sw: Swaps, cost: float) -> np.ndarray:
    """Daily log equity of the rule's account: the fund on window sessions, the 10-year fund on
    the others, two trades at the entry close and two at the exit close."""
    step, fund = np.diff(d.ten, prepend=0.0), np.diff(lf, prepend=0.0)
    for e, x in zip(sw.e, sw.x, strict=True):
        step[e + 1 : x + 1] = fund[e + 1 : x + 1]
        step[e] += 2 * np.log1p(-cost)
        step[x] += 2 * np.log1p(-cost)
    return np.cumsum(step)


def drop(log_equity: np.ndarray, a: int, b: int) -> float:
    """Worst fall from a high on the daily closes a to b, in points."""
    part = log_equity[a : b + 1]
    return float(100 * (1 - np.exp(part - np.maximum.accumulate(part)).min()))


def stats(values: Any) -> dict[str, Any]:
    v = np.asarray(values, dtype=float)
    if not len(v):
        return {"n": 0}
    return {
        "n": len(v),
        "mean": float(v.mean()),
        "median": float(np.median(v)),
        "sd": float(v.std(ddof=1)) if len(v) > 1 else 0.0,
        "share_above_zero": float((v > 0).mean()),
        "worst": float(v.min()),
    }


def _yearly(log: np.ndarray, d: Data, a: int, b: int) -> dict[str, float]:
    years = (d.dates[b] - d.dates[a]).days / 365.25
    return {
        "total": float(np.exp(log[b] - log[a]) - 1),
        "yearly": float(np.exp((log[b] - log[a]) / years) - 1),
    }


def evaluate(
    d: Data, p: dict[str, Any], first: date, last: date, parts: dict[str, tuple[date, date]]
) -> dict[str, Any]:
    """The rule and its 200 placebo accounts over ``first`` to ``last`` and over each part."""
    lf, cost, k = d.fund(p), p["cost_side"], p["k"]
    sw = swaps(d, p, first, last)
    a, b = span(d, first, last)
    n = len(sw.e)
    free = gain(d, lf, sw.e, sw.x, 0.0)  # before costs
    g = free + 4 * np.log1p(-cost)
    start = sw.lo + (draws(PLACEBO_SEEDS, sw.months)[:, :, 0] * sw.size).astype(int)
    assert n == 0 or ((start + k <= sw.x - 5) & (start >= sw.lo)).all()
    placebo = gain(d, lf, start, start + k, cost)  # (accounts, swaps)
    equity = path(d, lf, sw, cost)
    # the engine two ways: the daily path and the summed gains must agree
    assert abs(equity[b] - equity[a] - (d.ten[b] - d.ten[a]) - g.sum()) < 1e-9
    rule = float(excess(d, a, b, g.sum()))
    placebos = excess(d, a, b, placebo.sum(axis=1))
    trades = trade_excess(d, lf, sw.e, sw.x, cost)
    part_rows = {}
    for name, (lo, hi) in parts.items():
        pa, pb = span(d, lo, hi)
        inside = (sw.x > pa) & (sw.x <= pb)
        own = float(excess(d, pa, pb, g[inside].sum()))
        others = excess(d, pa, pb, placebo[:, inside].sum(axis=1))
        part_rows[name] = {
            "trades": int(inside.sum()),
            "excess": own,
            "placebo_share": float((others < own).mean()),
            "mean_trade_excess": float(trades[inside].mean()) if inside.any() else None,
            "drop": drop(equity, pa, pb),
            "benchmark_drop": drop(d.ten, pa, pb),
            "drop_deeper": drop(equity, pa, pb) - drop(d.ten, pa, pb),
        }
    net = _yearly(equity, d, a, b)
    return {
        "trades": n,
        "window": [d.dates[a].isoformat(), d.dates[b].isoformat()],
        "net_return": net,
        "benchmark_return": _yearly(d.ten, d, a, b),
        "stock_market_return": _yearly(d.mkt, d, a, b),
        "excess": rule,
        "placebo_share": float((placebos < rule).mean()),
        "placebo_median_excess": float(np.median(placebos)),
        "excess_no_costs": float(excess(d, a, b, free.sum())),
        "excess_2bps": float(excess(d, a, b, free.sum() + 4 * n * np.log1p(-BESIDE_COST))),
        # the cost a side at which the summed gains, so the account excess, reach zero
        "breakeven_cost_side_bps": float(1e4 * (1 - np.exp(-free.sum() / (4 * n)))) if n else None,
        "drop": drop(equity, a, b),
        "benchmark_drop": drop(d.ten, a, b),
        "drop_deeper": drop(equity, a, b) - drop(d.ten, a, b),
        "trade_excess": stats(trades),
        "trade_excess_no_costs": stats(trade_excess(d, lf, sw.e, sw.x, 0.0)),
        "trade_excess_2bps": stats(trade_excess(d, lf, sw.e, sw.x, BESIDE_COST)),
        "parts": part_rows,
    }


def paired(d: Data, p: dict[str, Any], sw: Swaps, a: int, b: int) -> dict[str, Any]:
    """40 histories: each month-end draws its cost (2 to 18 bps a side), a late entry (1 in 5)
    and a late exit (1 in 5, never past the last visible close); each is paired with a placebo
    history on the same seed, costs and delays."""
    lf, u = d.fund(p), draws(PAIRED_SEEDS, sw.months)
    cost = 0.0002 + 0.0016 * u[:, :, 1]
    late_in = (u[:, :, 2] < 0.2).astype(int)
    late_out = ((u[:, :, 3] < 0.2) & (sw.x < len(d.dates) - 1)).astype(int)
    rule = excess(d, a, b, gain(d, lf, sw.e + late_in, sw.x + late_out, cost).sum(axis=1))
    start = sw.lo + (u[:, :, 0] * sw.size).astype(int)
    held = gain(d, lf, start + late_in, start + p["k"] + late_out, cost)
    placebo = excess(d, a, b, held.sum(axis=1))
    return {
        "histories": len(PAIRED_SEEDS),
        "median_excess": float(np.median(rule)),
        "worst_excess": float(rule.min()),
        "best_excess": float(rule.max()),
        "share_ahead_of_benchmark": float((rule > 0).mean()),
        "share_ahead_of_paired_placebo": float((rule > placebo).mean()),
        "median_placebo_excess": float(np.median(placebo)),
    }


def details(d: Data, p: dict[str, Any], first: date, last: date) -> dict[str, Any]:
    """The by-year table, the paired histories, the card's descriptions and the trade list."""
    lf, cost = d.fund(p), p["cost_side"]
    sw = swaps(d, p, first, last)
    a, b = span(d, first, last)
    equity = path(d, lf, sw, cost)
    trades = trade_excess(d, lf, sw.e, sw.x, cost)
    years = np.array([key[0] for key in sw.months])
    by_year = {}
    for year in range(first.year, last.year + 1):
        ya, yb = span(d, date(year, 1, 1), date(year, 12, 31))
        rule, bench = (float(np.exp(log[yb] - log[ya]) - 1) for log in (equity, d.ten))
        by_year[year] = {
            "swaps": int((years == year).sum()),
            "return": rule,
            "benchmark_return": bench,
            "stock_market_return": float(np.exp(d.mkt[yb] - d.mkt[ya]) - 1),
            "excess_points": 100 * (rule - bench),
            "mean_trade_excess": float(trades[years == year].mean())
            if (years == year).any()
            else None,
            "worst_drop": drop(equity, ya, yb),
        }
    quarter = np.array([key[1] % 3 == 0 for key in sw.months], dtype=bool)
    ahead = np.array([stocks_ahead(d, key, e) for key, e in zip(sw.months, sw.e, strict=True)])
    after = sw.x + 3 <= len(d.dates) - 1  # the next month's first three sessions are visible
    trade_list = []
    for i, (key, e, x) in enumerate(zip(sw.months, sw.e, sw.x, strict=True)):
        day_in, day_out = d.dates[e].isoformat(), d.dates[x].isoformat()
        trade_list.append(
            {
                "month": f"{key[0]}-{key[1]:02d}",
                # the calendar is known in advance; the "stocks ahead" reading is taken at the
                # entry close and traded at that close, as the card fixes
                "signal_time": f"{day_in} close",
                "entry": {
                    "order_day": day_in,
                    "fill_day": day_in,
                    # stand-in index levels, 100 at the 1989-12-01 close: no share price exists
                    "sell_10y_at": float(100 * np.exp(d.ten[e])),
                    "buy_fund_at": float(100 * np.exp(lf[e])),
                },
                "exit": {
                    "order_day": day_out,
                    "fill_day": day_out,
                    "sell_fund_at": float(100 * np.exp(lf[x])),
                    "buy_10y_at": float(100 * np.exp(d.ten[x])),
                },
                "sessions_held": int(x - e),
                "stocks_ahead_at_entry": bool(ahead[i]),
                "fund_return": float(np.exp(lf[x] - lf[e]) - 1),
                "ten_year_return": float(np.exp(d.ten[x] - d.ten[e]) - 1),
                "trade_excess_after_costs": float(trades[i]),
            }
        )
    return {
        "by_year": by_year,
        "worst_drop": drop(equity, a, b),
        "benchmark_worst_drop": drop(d.ten, a, b),
        "paired_histories": paired(d, p, sw, a, b),
        "descriptions": {
            "quarter_ends": stats(trades[quarter]),
            "other_month_ends": stats(trades[~quarter]),
            "stocks_ahead_months": stats(trades[ahead]),
            "stocks_behind_months": stats(trades[~ahead]),
            # fund less 10-year over the three sessions after the exit, no costs: a reversal
            # would show here
            "next_three_sessions": stats(
                trade_excess(d, lf, sw.x[after], sw.x[after] + 3, 0.0) if after.any() else []
            ),
        },
        "trade_list": trade_list,
    }


def eligibility(rows: dict[int, dict[str, Any]], number: int) -> dict[str, bool]:
    k, fund, when = VARIANTS[number]
    near = [
        other
        for other, (k2, fund2, when2) in VARIANTS.items()
        if (fund2, when2) == (fund, when) and {k, k2} in ({2, 3}, {3, 5})
    ]

    def ahead(n: int) -> bool:
        return all(part["excess"] > 0 for part in rows[n]["parts"].values())

    row = rows[number]
    return {
        "ahead_in_each_period": ahead(number),
        "pooled_excess_3_points": row["excess"] >= MIN_EXCESS,
        "pooled_placebo_share_70": row["placebo_share"] >= SHADOW,
        "drop_within_18_points_each_period": all(
            part["drop_deeper"] <= DROP_MARK for part in row["parts"].values()
        ),
        "neighbour_ahead_in_each_period": any(ahead(n) for n in near),
    }


def choose(rows: dict[int, dict[str, Any]]) -> int | None:
    """The card's choice: variant 1 if eligible, unless an eligible challenger is ahead of it in
    both periods and in the pooled placebo share; without variant 1, the eligible variant with
    the highest score; none when nothing is eligible."""

    def rank(n: int) -> tuple[float, int]:
        return (-rows[n]["score"], n)

    ok = [n for n in rows if rows[n]["eligible"]]
    if 1 not in ok:
        return min(ok, key=rank, default=None)
    better = [
        n
        for n in ok
        if all(rows[n]["parts"][era]["excess"] > rows[1]["parts"][era]["excess"] for era in ERAS)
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


def tune(trial: Trial) -> dict[str, Any]:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(f"{trial.name} is past tuning (state {trial.state})")
    d = load(trial)
    assert d.newest <= dev_end, f"tuning read {d.newest}, after {dev_end}"
    first, last = ERAS["1990_1999"][0], ERAS["2000_2009"][1]
    a, b = span(d, first, last)
    # self-checks against the card's counts on data to 2009
    scored = [key for key in d.months if key >= (1990, 1)]
    assert (b - a, len(scored)) == (5043, 240), (b - a, len(scored))
    assert d.no_yield == {"DGS10": 45, "DGS30": 45}, d.no_yield
    conditioned = {
        k: len(swaps(d, {"k": k, "when": "stocks ahead"}, first, last, frozenset()).e)
        for k in (2, 3, 5)
    }
    pools = {
        k: swaps(d, {"k": k, "when": "always"}, first, last, frozenset()).size for k in (2, 3, 5)
    }
    assert conditioned == {2: 135, 3: 133, 5: 139}, conditioned
    assert [(int(v.min()), int(v.max())) for v in pools.values()] == [(9, 17), (8, 16), (6, 14)]
    counts = {
        "sessions_1990_2009": b - a,
        "months": len(scored),
        "sessions_without_a_yield": d.no_yield,
        "stocks_ahead_months_by_k": conditioned,
        "placebo_start_days_by_k": {
            k: [int(v.min()), float(np.median(v)), int(v.max())] for k, v in pools.items()
        },
    }

    rows: dict[int, dict[str, Any]] = {}
    for number in VARIANTS:
        p = variant(number)
        row = {"variant": number, "params": p, **evaluate(d, p, first, last, ERAS)}
        row["score"] = min(part["excess"] for part in row["parts"].values())
        # beside, entering nothing: October 2001 swapped as well; DGS30's own 2002-06 values
        with_october = swaps(d, p, first, last, frozenset())
        row["excess_with_october_2001"] = float(
            excess(d, a, b, gain(d, d.fund(p), with_october.e, with_october.x, COST).sum())
        )
        era = swaps(d, p, *ERAS["2000_2009"])
        row["excess_2000_2009_file_30y_values"] = float(
            excess(
                d,
                *span(d, *ERAS["2000_2009"]),
                gain(d, d.fund(p, file=True), era.e, era.x, COST).sum(),
            )
        )
        rows[number] = row
    for number, row in rows.items():
        row["eligibility"] = eligibility(rows, number)
        row["eligible"] = all(row["eligibility"].values())
        p, parts = row["params"], row["parts"]
        text = (
            f"K{p['k']} {p['fund']} {p['when']}: {row['trades']} swaps, account excess "
            f"{row['excess']:+.2f} pts/yr (90-99 {parts['1990_1999']['excess']:+.2f}, 00-09 "
            f"{parts['2000_2009']['excess']:+.2f}; no costs {row['excess_no_costs']:+.2f}, 2 bps "
            f"{row['excess_2bps']:+.2f}), placebos beaten {row['placebo_share']:.0%}, drop "
            f"{row['drop_deeper']:+.1f} pts deeper, mean trade excess "
            f"{row['trade_excess']['mean']:+.2%}, eligible {row['eligible']}"
        )
        trial.tune(p, note=f"variant {number}: {text}")
        print(f"{number:>2} {text}", flush=True)
    chosen = choose(rows)
    gate = chosen is not None and rows[chosen]["eligible"]
    shown = chosen or 1  # with nothing eligible the default's details are printed, as a description
    ten3 = swaps(d, {"k": 3, "when": "always"}, first, last, frozenset())
    ten3_year = np.array([key[0] for key in ten3.months])
    last3 = 1e4 * (np.exp(d.ten[ten3.x] - d.ten[ten3.e]) - 1)
    out = {
        **HEADER,
        "newest_date_read": d.newest.isoformat(),
        "counts": counts,
        "october_2001": "left out of every score (no swap that month); each variant's pooled "
        "excess with it swapped is printed beside",
        "long_bond_2002_2006": "priced from DGS20 as a 20-year bond on 2002-02-19 to 2006-02-09; "
        "the 2000-09 excess on the file's own 30-year values is printed beside",
        # the research agent's check: +21.0 and +24.8 bps
        "ten_year_last_3_sessions_bps": {
            "1990_1999": float(last3[ten3_year < 2000].mean()),
            "2000_2009": float(last3[ten3_year >= 2000].mean()),
        },
        "chosen_variant": chosen,
        "chosen_params": variant(chosen) if chosen else None,
        "gate": "the chosen variant is eligible: account excess > 0 in 1990-99 and in 2000-09, "
        "pooled excess >= 3 pts/yr and above >= 70% of 200 placebos, worst drop <= 18 pts deeper "
        "than the benchmark's in each period, a neighbour in K ahead in both periods",
        "gate_met": bool(gate),
        "variants": list(rows.values()),
        "details_variant": shown,
        "details": details(d, variant(shown), first, last),
    }
    _write("tune.json", out)
    print(
        f"10-year, last 3 sessions: {out['ten_year_last_3_sessions_bps']}; counts {counts}\n"
        f"paired histories (variant {shown}): {out['details']['paired_histories']}\n"
        + (
            f"chosen variant {chosen}; tuning gate met"
            if gate
            else "no variant is eligible: tuning gate NOT met, ended in tuning"
        )
    )
    return out


def real_funds(d: Data, p: dict[str, Any], sw: Swaps, end: date) -> dict[str, Any]:
    """Condition d and the stand-in check: the same swaps on the adjusted closes of IEF and TMF
    (TLT for a 1x variant), from the pickle's first session to ``end``."""
    import pandas as pd  # not a project dependency: judge restarts itself with it overlaid

    close = (
        pd.read_pickle(ETF)["close"][["IEF", "TLT", "TMF", "SPY"]]
        .sort_index()
        .loc[: end.isoformat()]
    )
    days = [stamp.date() for stamp in close.index]
    assert days == sorted(set(days)) and days[-1] <= end and days[-1].year < 2026, days[-1]
    unadjusted = {s: float(close[s].iloc[0]) for s, raw in RAW_2015.items()}
    if any(abs(unadjusted[s] / raw - 1) < 0.02 for s, raw in RAW_2015.items()):
        raise SystemExit(
            f"etf.pkl looks unadjusted (first closes {unadjusted} against raw quotes {RAW_2015}): "
            "condition d cannot be computed from it; the open block is left unrecorded"
        )
    a, b = d.dates.index(days[0]), len(d.dates) - 1
    assert d.dates[a:] == days, "the pickle's sessions are not the French file's"
    logs = {s: np.full(len(d.dates), np.nan) for s in close.columns}
    for s in close.columns:
        logs[s][a:] = np.log(close[s].to_numpy(dtype=float))
    fund = "TMF" if p["fund"] == "3x" else "TLT"
    inside = sw.e >= a
    e, x = sw.e[inside], sw.x[inside]
    traded = np.concatenate([logs[s][i] for s in ("IEF", fund) for i in (e, x, [a, b])])
    if not np.isfinite(traded).all():
        raise SystemExit(f"a close of IEF or {fund} is missing on a session the check trades")
    g = logs[fund][x] - logs[fund][e] - (logs["IEF"][x] - logs["IEF"][e])
    years = (d.dates[b] - d.dates[a]).days / 365.25
    base = logs["IEF"][b] - logs["IEF"][a]

    def account(cost: float) -> float:
        total = g.sum() + 4 * len(g) * np.log1p(-cost)
        return float(100 * (np.exp((base + total) / years) - np.exp(base / years)))

    pairs = {}
    for name, stand_in, s in (
        ("10-year", d.ten, "IEF"),
        ("long bond", d.long, "TLT"),
        ("3x", d.x3, "TMF"),
    ):
        ok = np.isfinite(logs[s][a + 1 :]) & np.isfinite(logs[s][a:-1])
        daily = np.diff(stand_in[a:])[ok], np.diff(logs[s][a:])[ok]
        windows = np.exp(stand_in[x] - stand_in[e]) - 1, np.exp(logs[s][x] - logs[s][e]) - 1
        by_year = {}
        for year in range(d.dates[a].year, end.year + 1):
            ya, yb = span(d, date(year, 1, 1), date(year, 12, 31))
            ya = max(ya, a)  # the pickle starts on the year's first session, not the close before
            by_year[year] = [
                float(np.exp(stand_in[yb] - stand_in[ya]) - 1),
                float(np.exp(logs[s][yb] - logs[s][ya]) - 1),
            ]
        pairs[name] = {
            "fund": s,
            "yearly_return_stand_in_and_fund": by_year,
            "daily_correlation": float(np.corrcoef(*daily)[0, 1]),
            "window_correlation": float(np.corrcoef(*windows)[0, 1]) if len(e) > 2 else None,
            "mean_window_difference": float((windows[0] - windows[1]).mean()) if len(e) else None,
        }
    return {
        "window": [d.dates[a].isoformat(), d.dates[b].isoformat()],
        "first_closes": {s: float(close[s].iloc[0]) for s in close.columns},
        "fund": fund,
        "swaps": len(g),
        "excess": account(p["cost_side"]),
        "excess_no_costs": account(0.0),
        "excess_2bps": account(BESIDE_COST),
        "ahead": bool(g.sum() + 4 * len(g) * np.log1p(-p["cost_side"]) > 0),
        "mean_trade_excess": float(
            (
                np.exp(logs[fund][x] - logs[fund][e]) * (1 - p["cost_side"]) ** 4
                - np.exp(logs["IEF"][x] - logs["IEF"][e])
            ).mean()
        )
        if len(g)
        else None,
        "ief_return": float(np.exp(base) - 1),
        "spy_return": float(np.exp(logs["SPY"][b] - logs["SPY"][a]) - 1),
        "stand_ins_against_funds": pairs,
    }


def judge(trial: Trial) -> None:
    tuned = json.loads((OUT / "tune.json").read_text())
    if not tuned["gate_met"]:
        raise SystemExit("the tuning gate is not met: the trial ended in tuning, nothing is frozen")
    if importlib.util.find_spec("pandas") is None:
        # etf.pkl (read from the 2016-18 block) is a pandas pickle and pandas is not a project
        # dependency: before anything is frozen, start again with it overlaid from uv's cache
        # (--offline: nothing is downloaded).
        if os.environ.get(RERUN):
            raise SystemExit("pandas cannot be imported even under `uv run --with pandas`")
        command = ["uv", "run", "--offline", "--with", "pandas", "python", "-m", __spec__.name]
        os.execvpe("uv", [*command, "judge"], {**os.environ, RERUN: "1"})
    p = variant(tuned["chosen_variant"])
    assert p == tuned["chosen_params"]
    all_blocks = trial.protocol.blocks
    saved = OUT / "judge.json"
    blocks: list[dict[str, Any]] = json.loads(saved.read_text())["blocks"] if saved.exists() else []
    while trial.state in ("developing", "open"):
        if trial.state == "open":  # a judge run that died after its freeze: finish that block
            first, last = trial.open_window
            blocks = [block for block in blocks if block["window"][1] != last.isoformat()]
        else:
            first, last = trial.freeze(p)
        d = load(trial)
        assert d.newest <= last and trial.visible_end == last
        parts = {f"{lo.year}-{hi.year}": (lo, hi) for lo, hi in all_blocks if hi <= last}
        row = evaluate(d, p, first, last, parts)
        sw = swaps(d, p, first, last)
        real = real_funds(d, p, sw, last) if last >= REAL_OPEN else None
        late = np.array([key[0] >= 2019 for key in sw.months], dtype=bool)
        late_mean = (
            float(trade_excess(d, d.fund(p), sw.e[late], sw.x[late], p["cost_side"]).mean())
            if late.any()
            else None
        )
        ahead = sum(part["excess"] > 0 for part in row["parts"].values())
        months = sum(first <= date(*key, 1) <= last for key in d.months)
        # each mark on what is visible; they decide only at the last block
        marks = {
            "a_excess_3_points": row["excess"] >= MIN_EXCESS,
            # still reachable while blocks are unopened; 3 of 5 at the last block
            "b_ahead_in_3_of_5_blocks": ahead + len(all_blocks) - len(parts) >= 3,
            "c_mean_trade_excess_2019_2025": late_mean is None or late_mean > 0,
            "d_real_funds_ahead": real is None or real["ahead"],
            "e_drop_within_18_points": row["drop_deeper"] <= DROP_MARK,
            # pro rata before the last block: 60 swaps in 192 months
            "f_60_swaps": row["trades"] * JUDGED_MONTHS >= MIN_SWAPS * months,
        }
        block = {
            "variant": tuned["chosen_variant"],
            "params": p,
            "window": [first.isoformat(), last.isoformat()],
            "newest_date_read": d.newest.isoformat(),
            "result": None,
            "extra_ok": all(marks.values()),
            "extra_marks": marks,
            "blocks_ahead": [ahead, len(parts)],
            "mean_trade_excess_2019_2025": late_mean,
            "drop_within_5_points_beside": row["drop_deeper"] <= 5.0,
            "real_funds": real,
            **row,
            **details(d, p, first, last),
        }
        blocks.append(block)
        payload = {**HEADER, **block, "blocks": blocks}
        _write("judge.json", payload)  # before the record, so a failed write leaves the block open
        block["result"] = payload["result"] = result = trial.record(
            params=p,
            excess=row["excess"],
            placebo_share=row["placebo_share"],
            extra_ok=block["extra_ok"],
            note=f"variant {tuned['chosen_variant']}: {row['trades']} swaps, ahead in {ahead} of "
            f"{len(parts)} blocks, mean trade excess {row['trade_excess']['mean']:+.2%}, drop "
            f"{row['drop_deeper']:+.1f} pts deeper; marks {marks}; priced from FRED yields; kill "
            "rule, cash limit, pre-report block, open fills and whole shares skipped (card)",
        )
        _write("judge.json", payload)
        print(
            f"{first} to {last}: {result}: excess {row['excess']:+.2f} pts/yr, placebos beaten "
            f"{row['placebo_share']:.0%} (pass {PASS:.0%}, shadow {SHADOW:.0%}), {row['trades']} "
            f"swaps, extra_ok {block['extra_ok']} {marks}",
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
        raise SystemExit("usage: python -m trials.month_end_long_treasury.run tune|judge")
    stage(open_trial())
