"""leveraged_fund_creation: hold the overlay to 1x for the month after net share creation in the
2x long funds (SSO, QLD, DDM) less the 2x inverse funds (SDS, QID, DXD) was in the top quarter of
its own history.

The rule, its eight tuning variants, the choice rule, the tuning gate and the pass mark are fixed
in ``card.md`` (written 2026-12-17 before any run); this script implements that card.

Benchmark: the overlay left alone. The reading after each close comes from the live rule itself
(``overlay_reading`` in ``quant_research.services.overlay_layer``) on SPY's total-return level;
the holding is the real-fund replay of ``real()`` in
``artifacts/month-end-flows-2026-12-14/flows.py`` (SPY at 1x, SSO at 2x, closes), with a switch
costing 10 bps on each of its two sides. SPY bought and held is printed beside.

Costs sit at the close they are paid: the equity at a close is after that close's switch. A
switch at the window's last close is therefore charged though it earns nothing visible, and one
at the close before the window is not.

    uv run python -m trials.leveraged_fund_creation.run tune
    uv run python -m trials.leveraged_fund_creation.run judge

No gated loader exists for this data: ``load`` cuts every file at ``trial.visible_end`` before a
value is parsed and asserts it. ``etf.pkl`` and State Street's file are not opened while the
visible end is before 2018-12-31. judge needs pandas for the pickle; it is not a project
dependency, so judge restarts itself once under ``uv run --offline --with pandas`` before it
freezes anything.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from quant_research.backtesting.staged import PASS, SHADOW, Trial
from quant_research.services.overlay_layer import CALM_UPTREND_TARGETS, overlay_reading
from trials import common

NAME = "leveraged-fund-creation"
OUT = common.OUT / "leveraged_fund_creation"
ARTIFACTS = Path("/data/contextual/artifacts")
C3 = ARTIFACTS / "quant-factory/cycle-3"
NAV = C3 / "proshares/historical_nav.csv"
SPLITS = C3 / "proshares/etf_splits.csv"
SSGA = C3 / "ssga/SPY.csv"
YAHOO = Path("/data/strategy-factory/data/sp500-yahoo-1995-2015/bars.parquet")
ETF = ARTIFACTS / "beat-spy-2026-11-08/data/etf.pkl"

QUESTION = (
    "Does holding the overlay to 1x for the month after net share creation in the 2x long funds "
    "(SSO, QLD, DDM) less the 2x inverse funds (SDS, QID, DXD) was in the top quarter of its own "
    "history beat the overlay left alone, on real fund prices after 10 bps a side?"
)
BENCHMARK = (
    "the overlay left alone: the live trend rule (2x while SPY is above its 200-session average "
    "with 20-session volatility under 25%, else 1x) replayed on SPY and SSO without this signal, "
    "10 bps a side; SPY bought and held printed beside"
)
PASS_MARK = (
    "2010-2025, real SPY and SSO prices, 10 bps a side: account excess over the overlay left "
    "alone > 0 and above >= 90% of 200 random-month placebos = pass, >= 70% = shadow candidate; "
    "needs excess >= 0.5 pts/yr, SPY's mean return in capped months >= 0.5 pts below other "
    "months, worst drop no deeper, ahead over 2020-25 alone, ahead in 3 of 5 blocks, >= 16 "
    "binding months. Ceiling: a no-orders shadow"
)
MAX_VARIANTS = 8

LONG, SHORT = ("SSO", "QLD", "DDM"), ("SDS", "QID", "DXD")
LONG3, SHORT3 = ("UPRO", "TQQQ", "UDOW"), ("SPXU", "SQQQ", "SDOW")  # a description only
FIRST_READING = (2006, 10)  # the paper's first month
MIN_HISTORY = 12  # readings before a month can be high or low
COST = 0.001  # a side; a switch between SPY and SSO is two sides
SSO_CREDIT = 0.010  # a year, SSO's missing distributions before 2016 (card, Prices)
PLACEBO_SEEDS = range(1000, 1200)
PAIRED_SEEDS = range(40)
SSO_FIRST = date(2006, 6, 19)
SIX_FIRST = date(2006, 7, 11)  # all six signal funds have shares from here
LAST_YAHOO = date(2015, 12, 31)
SPLICE = date(2016, 1, 4)  # the pickle's first session; its returns start the session after
REAL_OPEN = date(2018, 12, 31)  # etf.pkl and SPY.csv are not opened before this is visible
RERUN = "LEVERAGED_FUND_CREATION_PANDAS"  # set on judge's restart with pandas
# An unadjusted split would show as a day 50% or more away from twice SPY; to 2009 the widest
# gap between SSO's NAV return and twice SPY's is printed in tune.json.
SSO_GAP = 0.15
TUNE_WINDOW = ((2007, 10), (2009, 12))
HALVES = {"2007-10_2008-10": ((2007, 10), (2008, 10)), "2008-11_2009-12": ((2008, 11), (2009, 12))}
MIN_EXCESS = 0.5  # points a year
ABSOLUTE_MARK = 0.005  # SPY's mean monthly return, capped months against the others
MIN_BINDING, JUDGED_MONTHS = 16, 192
# number: months of change, top share, lift as well as cap
VARIANTS = {
    1: (1, 0.25, False),
    2: (1, 0.20, False),
    3: (1, 0.25, True),
    4: (1, 0.20, True),
    5: (3, 0.25, False),
    6: (3, 0.20, False),
    7: (3, 0.25, True),
    8: (3, 0.20, True),
}
# the card's counts on data to 2009: capped months of 27, binding months, binding sessions,
# lifted months, binding months, binding sessions
CARD_COUNTS = {
    1: (10, 2, 16, 0, 0, 0),
    2: (7, 2, 16, 0, 0, 0),
    3: (10, 2, 16, 7, 6, 109),
    4: (7, 2, 16, 4, 4, 67),
    5: (9, 1, 8, 0, 0, 0),
    6: (9, 1, 8, 0, 0, 0),
    7: (9, 1, 8, 5, 2, 26),
    8: (9, 1, 8, 4, 2, 26),
}
HEADER = {
    "trial": NAME,
    "benchmark": "the overlay left alone: the live trend overlay rule (overlay_reading) replayed "
    "without this signal on SPY (1x) and SSO (2x) closes, 10 bps a side, as real() in "
    "artifacts/month-end-flows-2026-12-14/flows.py; SPY bought and held is printed beside. Each "
    "account is compared with the overlay holding SSO with the 1.0% a year credit on the "
    "sessions before 2016-01-05 on which that account holds SPY instead",
    "units": "excess and drops in points a year / points; returns and trade excess are fractions",
    "prices": "SPY: Yahoo dividend-adjusted closes to 2015, State Street NAVs across 2016-01-04, "
    "etf.pkl closes after; SSO: ProShares NAVs to 2016-01-04, etf.pkl closes after. Levels in "
    "the trade list are these chained series (SSO's NAV is restated for later splits), not what "
    "a share cost on the day",
    "placebo": "matched on the overlay's reading at the entry close (card, Placebo, amended "
    "2026-12-17 before any block was opened): per stratum, as many binding months entered at 1x "
    "and as many entered at 2x as the rule had, drawn from the can-bind months entered alike",
    "costs": "at the close they are paid: a switch at the window's last close is charged, one "
    "at the close before the window is not",
    "not_modelled": "whole shares (bounded on the card), the overlay's kill rule, the cash limit, "
    "the pre-report entry block and open fills: skipped as the card states; the 3x fund, the "
    "gold and bond sleeve and the month-end tilt of the live overlay are not in this engine",
}


def variant(number: int) -> dict[str, Any]:
    """Every number of the rule: this dictionary is what tune logs and judge freezes."""
    months, q, lift = VARIANTS[number]
    return {
        "change_months": months,
        "q": q,
        "lift": lift,
        "min_history": MIN_HISTORY,
        "first_reading": list(FIRST_READING),
        "cost_side": COST,
        "sso_credit": SSO_CREDIT,
        "placebos": len(PLACEBO_SEEDS),
        "placebo_seeds": [PLACEBO_SEEDS[0], PLACEBO_SEEDS[-1]],
        "paired_seeds": [PAIRED_SEEDS[0], PAIRED_SEEDS[-1]],
    }


@dataclass
class Data:
    days: list[date]  # the sessions (SPY's bars), oldest first, from 1995-01-03
    rs: np.ndarray  # SPY's log return on each session, dividends in; 0 on the first
    rl: np.ndarray  # SSO's; nan before its second NAV
    rl_credit: np.ndarray  # SSO's with the credit on sessions before 2016-01-05
    spy: np.ndarray  # SPY's total-return level, the reading's price series
    sso: np.ndarray  # SSO's level: its NAV, chained from 2016-01-05
    sso_nav: np.ndarray  # ProShares' NAV on every session (nan where the file has none)
    base: np.ndarray  # the reading after each close: 1 or 2
    months: list[tuple[int, int]]
    first: np.ndarray  # each month's first session
    last: np.ndarray  # and last
    applied: np.ndarray  # per close: the month whose state governs it (the next session's month)
    held2: np.ndarray  # per month: the closes governing it after which the reading is 2x
    sessions: np.ndarray  # per month: the closes governing it
    shares: dict[str, np.ndarray]  # assets / NAV on each session; only ratios are used
    newest: date  # the newest date read from any file
    checks: dict[str, Any]

    def month(self, key: tuple[int, int]) -> int:
        return self.months.index(key)

    def span(self, first: tuple[int, int], last: tuple[int, int]) -> tuple[int, int]:
        """The close before ``first``'s month and the last close of ``last``'s month."""
        return int(self.last[self.month(first) - 1]), int(self.last[self.month(last)])


def _num(column: str) -> pl.Expr:
    return pl.col(column).str.replace_all(",", "").cast(pl.Float64, strict=False)


def _proshares(end: date) -> tuple[dict[str, dict[date, tuple[Any, Any]]], date]:
    """NAV and assets by fund and day; rows are kept by date while every cell is still text."""
    raw = (
        pl.scan_csv(NAV, infer_schema_length=0)
        .with_columns(pl.col("Date").str.to_date("%m/%d/%Y").alias("day"))
        .filter(pl.col("day") <= end)
        .collect()
    )
    newest = raw["day"].max()
    assert raw.height and newest <= end and newest.year < 2026, f"ProShares: read {newest}"
    kept = raw.filter(pl.col("Ticker").is_in([*LONG, *SHORT, *LONG3, *SHORT3])).select(
        "day", "Ticker", _num("NAV"), _num("Assets Under Management")
    )
    assert not kept.select("day", "Ticker").is_duplicated().any(), "ProShares: a day twice"
    out: dict[str, dict[date, tuple[Any, Any]]] = {}
    for day, ticker, nav, assets in kept.iter_rows():
        out.setdefault(ticker, {})[day] = (nav, assets)
    return out, newest


def _ratio(text: str) -> float:
    """The size of a split from "4", "1:4", "2 for 1" or "0.25"; only |ln| of it is used."""
    found = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", text)]
    return max(found) / min(found) if len(found) > 1 else found[0]


def _splits(end: date, days: list[date], shares: dict[str, np.ndarray]) -> int:
    """The card's one use of the split file: the shares of the six funds do not jump around a
    split dated to the visible end, so the file's counts are split-adjusted there."""
    rows = (
        pl.scan_csv(SPLITS, infer_schema_length=0)
        .with_columns(pl.col("Date of Split").str.to_date("%m/%d/%Y").alias("day"))
        .filter(pl.col("day") <= end)
        .collect()
    )
    assert rows.height == 0 or rows["day"].max() <= end
    checked = 0
    for symbol, ratio, day in rows.select("Symbol", "Ratio", "day").iter_rows():
        if symbol not in (*LONG, *SHORT):
            continue
        if day not in days:
            raise SystemExit(f"split of {symbol} on {day} is not a session")
        i = days.index(day)
        for j in (i - 1, i, i + 1):
            if not 1 <= j < len(days):
                continue
            change = shares[symbol][j] / shares[symbol][j - 1]
            if not (np.isfinite(change) and abs(np.log(change)) < 0.5 * abs(np.log(_ratio(ratio)))):
                raise SystemExit(
                    f"{symbol} shares change {change:.3f} on {days[j]} around its {ratio}-for-1 "
                    f"split of {day}: the file is not split-adjusted there"
                )
        checked += 1
    return checked


def _real(end: date) -> tuple[list[date], np.ndarray, np.ndarray]:
    """SPY's and SSO's dividend-adjusted closes from the pickle, cut at ``end``."""
    import pandas as pd  # not a project dependency: judge restarts itself with it overlaid

    close = pd.read_pickle(ETF)["close"][["SPY", "SSO"]]  # every other frame and fund is dropped
    index = pd.DatetimeIndex(close.index)
    if index.tz is not None:  # as funds() in artifacts/month-end-flows-2026-12-14/flows.py
        index = index.tz_convert("America/New_York").tz_localize(None)
    close.index = index.normalize()
    close = close.sort_index().loc[: end.isoformat()]
    days = [stamp.date() for stamp in close.index]
    assert days == sorted(set(days)) and days[-1] <= end and days[-1].year < 2026, days[-1]
    if days[0] != SPLICE or any(day.weekday() > 4 for day in days):
        raise SystemExit(f"etf.pkl: sessions start {days[0]}, expected {SPLICE} and no weekend")
    spy, sso = (close[s].to_numpy(dtype=float) for s in ("SPY", "SSO"))
    if not (np.isfinite(spy).all() and np.isfinite(sso).all() and (spy > 0).all()):
        raise SystemExit("etf.pkl: a close of SPY or SSO is missing")
    return days, spy, sso


def _ssga(end: date) -> dict[date, float]:
    """State Street's NAV on the two sessions of the splice; no other row is parsed."""
    wanted = {LAST_YAHOO.isoformat(), SPLICE.isoformat()}
    out = {}
    for line in SSGA.read_text().splitlines():
        cells = line.split(",")
        if cells[0] in wanted and cells[0] <= end.isoformat():
            out[date.fromisoformat(cells[0])] = float(cells[1])
    if len(out) != 2:
        raise SystemExit(f"SPY.csv: no NAV on {sorted(wanted - {str(k) for k in out})}")
    return out


def load(trial: Trial) -> Data:
    end = trial.visible_end
    assert end <= date(2025, 12, 31) and (end.month, end.day) == (12, 31), "2026 is never read"
    bars = (
        pl.scan_parquet(YAHOO)
        .filter((pl.col("symbol") == "SPY") & (pl.col("date") <= end.isoformat()))
        .sort("date")
        .select("date", "close")
        .collect()
    )
    days = [date.fromisoformat(day) for day in bars["date"]]
    close = bars["close"].to_numpy()
    assert days[0] == date(1995, 1, 3) and days == sorted(set(days)) and days[-1] <= end
    assert np.isfinite(close).all() and (close > 0).all()
    if days[-1] != min(end, LAST_YAHOO):
        raise SystemExit(f"the Yahoo file's last SPY bar is {days[-1]}, not {min(end, LAST_YAHOO)}")
    rs = np.diff(np.log(close), prepend=np.log(close[0]))
    funds, newest = _proshares(end)

    real = None
    if end >= REAL_OPEN:
        navs = _ssga(end)
        real = _real(end)
        days = days + real[0]
        seam = np.log(navs[SPLICE] / navs[LAST_YAHOO])  # no SPY dividend falls on 2016-01-04
        rs = np.concatenate([rs, [seam], np.diff(np.log(real[1]))])
    splice = days.index(SPLICE) if real else len(days) - 1  # the last session priced from NAVs
    assert days[-1].year == end.year and days[-1].month == 12, days[-1]

    nav, shares = {}, {}
    for ticker, rows in funds.items():
        cells = [rows.get(day, (None, None)) for day in days]
        nav[ticker] = np.array([c[0] or np.nan for c in cells], dtype=float)
        assets = np.array([c[1] or np.nan for c in cells], dtype=float)
        shares[ticker] = assets / nav[ticker]
    six_from = days.index(SIX_FIRST)
    for ticker in (*LONG, *SHORT):
        if not np.isfinite(shares[ticker][six_from:]).all():
            gap = days[six_from + int(np.flatnonzero(~np.isfinite(shares[ticker][six_from:]))[0])]
            raise SystemExit(f"{ticker} has no NAV or assets on {gap}")
    sso_from = days.index(SSO_FIRST)
    if not np.isfinite(nav["SSO"][sso_from : splice + 1]).all():
        raise SystemExit("SSO has no NAV on a session before the pickle takes over")
    rl = np.full(len(days), np.nan)
    with np.errstate(invalid="ignore"):
        rl[1 : splice + 1] = np.diff(np.log(nav["SSO"][: splice + 1]))
    if real:
        rl[splice + 1 :] = np.diff(np.log(real[2]))
    gap = np.abs(
        np.expm1(rl[sso_from + 1 : splice + 1]) - 2 * np.expm1(rs[sso_from + 1 : splice + 1])
    )
    if gap.max() >= SSO_GAP:
        raise SystemExit(
            f"SSO's NAV return is {gap.max():.1%} from twice SPY's on "
            f"{days[sso_from + 1 + int(gap.argmax())]}: an unadjusted split or a bad row"
        )
    before = np.array([day <= SPLICE for day in days])
    rl_credit = np.where(before, np.log(np.exp(rl) + SSO_CREDIT / 252), rl)
    spy = close[0] * np.exp(np.cumsum(rs))
    sso = nav["SSO"].copy()
    sso[splice + 1 :] = sso[splice] * np.exp(np.cumsum(rl[splice + 1 :]))

    levels = spy.tolist()
    base = np.ones(len(days), dtype=np.int8)
    for t in range(len(days)):
        seen = overlay_reading(levels[max(0, t - 399) : t + 1])  # the live rule, 200 closes deep
        if seen is not None and seen["targets"] is CALM_UPTREND_TARGETS:
            base[t] = 2

    months = sorted({(day.year, day.month) for day in days})
    number = {key: i for i, key in enumerate(months)}
    of = np.array([number[(day.year, day.month)] for day in days])
    first = np.searchsorted(of, np.arange(len(months)))
    last = np.searchsorted(of, np.arange(len(months)), side="right") - 1
    assert (last > first).all(), "a month with fewer than two sessions"
    # the visible end is a month's end, so the last visible session is its month's last
    applied = np.append(of[1:], of[-1] + 1)
    newest = max(newest, days[-1])
    assert newest <= end and newest.year < 2026, f"read {newest}, after {end}"
    return Data(
        days,
        rs,
        rl,
        rl_credit,
        spy,
        sso,
        nav["SSO"],
        base,
        months,
        first,
        last,
        applied,
        np.bincount(applied, weights=(base == 2).astype(float), minlength=len(months) + 1).astype(
            int
        ),
        np.bincount(applied, minlength=len(months) + 1),
        shares,
        newest,
        {
            "splits_checked": _splits(end, days, shares),
            "sso_nav_widest_gap_from_twice_spy": float(gap.max()),
            "pickle_open": real is not None,
        },
    )


def reading(d: Data, extra: bool = False) -> np.ndarray:
    """Davies' index per month: the sum over the long funds of the month's change in shares
    (second-last session to second-last session) less the sum over the inverse funds; nan before
    October 2006. ``extra`` adds the 3x funds, each from its fourth monthly change."""
    read, start = d.last - 1, d.month(FIRST_READING)
    out = np.full(len(d.months), np.nan)
    out[start:] = 0.0
    for sign, names, more in ((1, LONG, LONG3), (-1, SHORT, SHORT3)):
        for ticker in (*names, *(more if extra else ())):
            if ticker not in d.shares:
                continue
            held = d.shares[ticker][read]
            change = np.full(len(d.months), np.nan)
            change[1:] = held[1:] / held[:-1] - 1
            if ticker in names:
                assert np.isfinite(change[start:]).all(), ticker
                usable = np.arange(start, len(d.months))
            else:  # launch creations left out
                usable = np.flatnonzero(np.isfinite(change))[3:]
                usable = usable[usable >= start]
            out[usable] += sign * change[usable]
    return out


def ranked(series: np.ndarray, q: float, lift: bool, min_history: int) -> np.ndarray:
    """Per applied month (the month after the signal's): -1 capped, +1 lifted, 0 left alone.
    A month is high when fewer than q n of the n values to date, its own included, are strictly
    above it; low likewise below."""
    out = np.zeros(len(series) + 1, dtype=np.int8)
    seen: list[float] = []
    for month, value in enumerate(series):
        if np.isnan(value):
            assert not seen, "a gap in the signal"
            continue
        seen.append(float(value))
        if len(seen) < min_history:
            continue
        history = np.array(seen)
        high = (history > value).sum() < q * len(seen)
        low = lift and (history < value).sum() < q * len(seen)
        assert not (high and low)
        out[month + 1] = -1 if high else int(low)
    return out


def signal(d: Data, p: dict[str, Any], extra: bool = False) -> tuple[np.ndarray, np.ndarray]:
    """The applied-month states of a variant and the series they were ranked in."""
    r = reading(d, extra)
    series = sum(
        np.concatenate([np.full(i, np.nan), r[: len(r) - i]]) for i in range(p["change_months"])
    )
    return ranked(series, p["q"], p["lift"], p["min_history"]), series


def exposure(d: Data, ap: np.ndarray, late: np.ndarray | None = None) -> np.ndarray:
    """1 or 2 after each close: the state of the month the close governs, else the reading.
    ``late`` (one account only) marks the month-ends at which a start or an end of a cap or a
    lift acts one session later; the last visible close is never late."""
    forced = ap[..., d.applied]
    if late is not None:
        month = np.flatnonzero((ap[1:-1] != ap[:-2]) & late[1:-1]) + 1
        forced = forced.copy()
        forced[d.last[month - 1]] = ap[month - 1]
    return np.where(forced < 0, 1, np.where(forced > 0, 2, d.base))


def binding(d: Data, ap: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per visible month: the cap binds, the lift binds, and on how many sessions."""
    n = len(d.months)
    at2, at1 = d.held2[:n], d.sessions[:n] - d.held2[:n]
    cap, lift = (ap[:n] < 0) & (at2 > 0), (ap[:n] > 0) & (at1 > 0)
    return cap, lift, np.where(cap, at2, 0) + np.where(lift, at1, 0)


def placebo(d: Data, ap: np.ndarray, strata: list[tuple[int, int, int]]) -> np.ndarray:
    """200 accounts' applied-month states. In each stratum (id, first month, last month) and for
    each reading of the overlay at the month's entry close (1x, 2x: known then without any fund
    data), an account caps as many months as the rule had binding capped months entered at that
    reading, drawn from the months entered at it in which a cap would bind; then likewise lifts,
    drawn from the months in which a lift would bind and that it did not cap. Unmatched, a rule
    that only caps months entered at 1x beat 99% of placebos on 1996-2006 with no fund data
    (verify/null_placebo.py). A stratum's draw depends only on the seed and the stratum."""
    cap, lift, _ = binding(d, ap)
    out = np.zeros((len(PLACEBO_SEEDS), len(d.months) + 1), dtype=np.int8)
    for stratum, lo, hi in strata:
        months = np.arange(lo, hi + 1)
        entry = d.base[d.last[months - 1]]
        can_cap = d.held2[months] > 0
        can_lift = d.sessions[months] > d.held2[months]
        for row, seed in enumerate(PLACEBO_SEEDS):
            rng = np.random.default_rng([seed, stratum])
            for state, own, can in ((-1, cap, can_cap), (1, lift, can_lift)):
                for at in (1, 2):
                    n = int((own[months] & (entry == at)).sum())
                    pool = months[can & (entry == at) & (out[row, months] == 0)]
                    assert len(pool) >= n, "a placebo pool is too small"
                    out[row, rng.permutation(pool)[:n]] = state
    return out


def run(
    d: Data, e: np.ndarray, a: int, b: int, cost: np.ndarray, credit: bool = True
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Log steps over sessions a+1..b of the accounts ``e`` (accounts x sessions) and of the
    overlay left alone beside each: return and switch cost, each (accounts, b - a). Exposure set
    at a close earns the next session; a switch costs two sides at its close. The benchmark's
    SSO gets the credit on the sessions before 2016-01-05 on which the account holds SPY."""
    s = slice(a + 1, b + 1)
    prev, sides = e[:, a:b], 2 * np.log1p(-cost[s])
    ret = np.where(prev == 2, d.rl[s], d.rs[s])
    fee = (e[:, s] != prev) * sides
    sso = np.where(prev == 1, d.rl_credit[s], d.rl[s]) if credit else d.rl[s]
    bret = np.broadcast_to(np.where(d.base[a:b] == 2, sso, d.rs[s]), ret.shape)
    bfee = np.broadcast_to((d.base[s] != d.base[a:b]) * sides, ret.shape)
    assert np.isfinite(ret).all() and np.isfinite(bret).all(), "a fund return is missing"
    return ret, fee, bret, bfee


def paths(steps: np.ndarray) -> np.ndarray:
    return np.concatenate([np.zeros((len(steps), 1)), np.cumsum(steps, axis=1)], axis=1)


def points(d: Data, x: int, y: int, rule: Any, bench: Any) -> Any:
    """Account excess over closes x to y, points a year, from the two log growths."""
    years = (d.days[y] - d.days[x]).days / 365.25
    return 100 * (np.exp(rule / years) - np.exp(bench / years))


def drop(log_equity: np.ndarray) -> float:
    """Worst fall from a high on the daily closes, in points; the first close is the base."""
    return float(100 * (1 - np.exp(log_equity - np.maximum.accumulate(log_equity)).min()))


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


def _yearly(d: Data, log: float, x: int, y: int) -> dict[str, float]:
    years = (d.days[y] - d.days[x]).days / 365.25
    return {"total": float(np.expm1(log)), "yearly": float(np.expm1(log / years))}


def _label(key: tuple[int, int]) -> str:
    return f"{key[0]}-{key[1]:02d}"


def _share(excess: np.ndarray) -> tuple[float, float]:
    """The share of the placebo accounts (rows 1 on) below the rule (row 0): a tie as half, and
    strictly below."""
    tie = np.abs(excess[1:] - excess[0]) <= 1e-9
    below = (excess[1:] < excess[0]) & ~tie
    return float(below.mean() + tie.mean() / 2), float(below.mean())


@dataclass
class Work:
    """One evaluated window: closes a..b, months lo..hi, the rule's account beside its
    benchmark, and the binding months."""

    a: int
    b: int
    lo: int
    hi: int
    ap: np.ndarray
    pap: np.ndarray  # the placebo accounts' states
    acc: np.ndarray  # the rule's log equity on closes a..b, after costs
    ben: np.ndarray  # the overlay's left alone
    cap: np.ndarray
    lift: np.ndarray
    sess: np.ndarray
    trades: list[dict[str, Any]]


def month_trades(d: Data, p: dict[str, Any], ap: np.ndarray, w_lo: int, w_hi: int) -> list[dict]:
    """Each binding month of lo..hi: the rule's return over the month less the overlay's left
    alone, both from the entry close (its switch included) to the month's last close (its switch
    included), after and before costs. A switch at a close two binding months share is in both."""
    cap, lift, sess = binding(d, ap)
    e = exposure(d, ap)[None]
    a, b = int(d.last[w_lo - 1]), int(d.last[w_hi])
    ret, fee, bret, bfee = run(d, e, a - 1, b, np.full(len(d.days), p["cost_side"]))
    spy_month = np.expm1(np.add.reduceat(d.rs, d.first))
    out = []
    for m in range(w_lo, w_hi + 1):
        if not (cap[m] or lift[m]):
            continue
        en, ex = int(d.last[m - 1]), int(d.last[m])
        held, paid = slice(en + 1 - a, ex + 1 - a), slice(en - a, ex + 1 - a)
        rule, bench = ret[0, held].sum(), bret[0, held].sum()
        switches = {
            who: [
                [d.days[t].isoformat(), int(x[t - 1]), int(x[t])]
                for t in range(en, ex + 1)
                if x[t] != x[t - 1]
            ]
            for who, x in (("rule", e[0]), ("overlay_left_alone", d.base))
        }
        out.append(
            {
                "month": _label(d.months[m]),
                "kind": "cap" if cap[m] else "lift",
                "overlay_reading_at_entry": int(d.base[en]),
                # the row of the signal month's second-last session, public before the last
                # session's close, which is where the order goes
                "signal_time": f"{d.days[en - 1]} shares, public before the {d.days[en]} close",
                "entry": {
                    "order_day": d.days[en].isoformat(),
                    "fill_day": d.days[en].isoformat(),
                    "spy_level": float(d.spy[en]),
                    "sso_level": float(d.sso[en]),
                },
                "exit": {
                    "order_day": d.days[ex].isoformat(),
                    "fill_day": d.days[ex].isoformat(),
                    "spy_level": float(d.spy[ex]),
                    "sso_level": float(d.sso[ex]),
                },
                "binding_sessions": int(sess[m]),
                "switches": switches,
                "spy_month_return": float(spy_month[m]),
                "spy_previous_month_return": float(spy_month[m - 1]),
                "rule_return": float(np.expm1(rule + fee[0, paid].sum())),
                "overlay_left_alone_return": float(np.expm1(bench + bfee[0, paid].sum())),
                "trade_excess": float(
                    np.exp(rule + fee[0, paid].sum()) - np.exp(bench + bfee[0, paid].sum())
                ),
                "trade_excess_no_costs": float(np.exp(rule) - np.exp(bench)),
            }
        )
    return out


def evaluate(
    d: Data,
    p: dict[str, Any],
    ap: np.ndarray,
    strata: list[tuple[int, int, int]],
    first: tuple[int, int],
    last: tuple[int, int],
    parts: dict[str, tuple[tuple[int, int], tuple[int, int]]],
) -> tuple[dict[str, Any], Work]:
    """The rule and its 200 placebo accounts over the months ``first`` to ``last`` and over
    each part, every account beside the overlay left alone."""
    a, b = d.span(first, last)
    lo, hi = d.month(first), d.month(last)
    cost = np.full(len(d.days), p["cost_side"])
    cap, lift, sess = binding(d, ap)
    pap = placebo(d, ap, strata)
    e = exposure(d, np.vstack([ap[None], pap]))
    # the engine two ways: the closes at which the rule departs from the reading are the
    # binding sessions counted month by month
    assert int((e[0, a:b] != d.base[a:b]).sum()) == int(sess[lo : hi + 1].sum())
    ret, fee, bret, bfee = run(d, e, a, b, cost)
    acc, ben = paths(ret + fee), paths(bret + bfee)

    def excess(x: int, y: int) -> np.ndarray:
        return points(d, x, y, acc[:, y - a] - acc[:, x - a], ben[:, y - a] - ben[:, x - a])

    whole = excess(a, b)
    share, strict = _share(whole)
    plain = run(d, e[:1], a, b, cost, credit=False)
    trades = month_trades(d, p, ap, lo, hi)

    def trade_stats(own: list[dict[str, Any]]) -> dict[str, Any]:
        return {k: stats([t[k] for t in own]) for k in ("trade_excess", "trade_excess_no_costs")}

    spy_month = np.expm1(np.add.reduceat(d.rs, d.first))[lo : hi + 1]
    state = ap[lo : hi + 1]
    _, _, placebo_sess = zip(*(binding(d, row) for row in pap), strict=True)
    part_rows = {}
    for name, (start, stop) in parts.items():
        x, y = d.span(start, stop)
        m0, m1 = d.month(start), d.month(stop)
        v = excess(x, y)
        inside = [t for t in trades if _label(start) <= t["month"] <= _label(stop)]
        part_rows[name] = {
            **trade_stats(inside),
            "excess": float(v[0]),
            "placebo_share": _share(v)[0],
            "binding_months": int((cap | lift)[m0 : m1 + 1].sum()),
            "binding_sessions": int(sess[m0 : m1 + 1].sum()),
            "drop": drop(acc[0, x - a : y - a + 1]),
            "overlay_left_alone_drop": drop(ben[0, x - a : y - a + 1]),
        }
    rule_drop, bench_drop = drop(acc[0]), drop(ben[0])
    # beside, entering nothing: SSO's return less twice SPY's on the sessions the rule departs
    # from the reading. A missing SSO distribution shows as a day far below zero (2007-12-20:
    # -4.5 points, on a session both accounts held SPY) and would flatter a cap that held SPY.
    departs = np.flatnonzero(e[0, a:b] != d.base[a:b]) + a + 1
    sso_gap = np.expm1(d.rl[departs]) - 2 * np.expm1(d.rs[departs])
    row = {
        "trades": len(trades),
        "window": [d.days[a].isoformat(), d.days[b].isoformat()],
        "capped_months": int((state < 0).sum()),
        "lifted_months": int((state > 0).sum()),
        "binding_capped_months": int(cap[lo : hi + 1].sum()),
        "binding_lifted_months": int(lift[lo : hi + 1].sum()),
        "binding_sessions": int(sess[lo : hi + 1].sum()),
        "placebo_median_binding_sessions": float(
            np.median([s[lo : hi + 1].sum() for s in placebo_sess])
        ),
        "binding_months": [t["month"] for t in trades],
        "rule_switches": int((e[0, a + 1 : b + 1] != e[0, a:b]).sum()),
        "overlay_left_alone_switches": int((d.base[a + 1 : b + 1] != d.base[a:b]).sum()),
        "rule_switches_at_last_close": bool(e[0, b] != e[0, b - 1]),
        "net_return": _yearly(d, acc[0, -1], a, b),
        "overlay_left_alone_return": _yearly(d, ben[0, -1], a, b),
        "overlay_left_alone_return_no_sso_credit": _yearly(d, (plain[2] + plain[3]).sum(), a, b),
        "spy_return": _yearly(d, d.rs[a + 1 : b + 1].sum(), a, b),
        "excess": float(whole[0]),
        "placebo_share": share,
        "placebo_share_strictly_below": strict,
        "placebo_median_excess": float(np.median(whole[1:])),
        "excess_no_costs": float(points(d, a, b, ret[0].sum(), bret[0].sum())),
        "excess_no_sso_credit": float(
            points(d, a, b, (plain[0] + plain[1]).sum(), (plain[2] + plain[3]).sum())
        ),
        "drop": rule_drop,
        "overlay_left_alone_drop": bench_drop,
        "drop_no_deeper": bool(rule_drop <= bench_drop),  # compared without rounding
        "spy_mean_month_return": {
            "capped": float(spy_month[state < 0].mean()) if (state < 0).any() else None,
            "lifted": float(spy_month[state > 0].mean()) if (state > 0).any() else None,
            "other": float(spy_month[state == 0].mean()) if (state == 0).any() else None,
        },
        "sso_less_twice_spy_on_binding_sessions": {
            "sum": float(sso_gap.sum()),
            "days_over_1.5_points": [
                [d.days[t].isoformat(), round(float(g), 4)]
                for t, g in zip(departs, sso_gap, strict=True)
                if abs(g) > 0.015
            ],
        },
        "binding_months_entered_at": {
            f"{at}x": sum(t["overlay_reading_at_entry"] == at for t in trades) for at in (1, 2)
        },
        **trade_stats(trades),
        "parts": part_rows,
    }
    return row, Work(a, b, lo, hi, ap, pap, acc[0], ben[0], cap, lift, sess, trades)


def quick(d: Data, p: dict[str, Any], ap: np.ndarray, w: Work) -> dict[str, Any]:
    """A description's account over the same window: no placebos."""
    cap, lift, sess = binding(d, ap)
    ret, fee, bret, bfee = run(
        d, exposure(d, ap)[None], w.a, w.b, np.full(len(d.days), p["cost_side"])
    )
    return {
        "excess": float(points(d, w.a, w.b, (ret + fee).sum(), (bret + bfee).sum())),
        "capped_months": int((ap[w.lo : w.hi + 1] < 0).sum()),
        "lifted_months": int((ap[w.lo : w.hi + 1] > 0).sum()),
        "binding_months": int((cap | lift)[w.lo : w.hi + 1].sum()),
        "binding_sessions": int(sess[w.lo : w.hi + 1].sum()),
        "months_shared_with_the_rule": int(((ap != 0) & (ap == w.ap))[w.lo : w.hi + 1].sum()),
    }


def paired(d: Data, p: dict[str, Any], w: Work) -> dict[str, Any]:
    """40 histories: each session draws one cost (2 to 18 bps a side) for every account trading
    at its close, and each month-end at which a cap or a lift starts or ends acts at that close
    (4 in 5) or one session later (1 in 5); each rule history is paired with the benchmark and
    with the placebo account of seed 1000 + its own on the same draws."""
    rule, other = [], []
    for seed in PAIRED_SEEDS:
        cost = np.random.default_rng([seed, 7]).uniform(0.0002, 0.0018, len(d.days))
        late = np.random.default_rng([seed, 8]).random(len(d.months) + 1) < 0.2
        e = np.vstack([exposure(d, w.ap, late), exposure(d, w.pap[seed - PAIRED_SEEDS[0]], late)])
        ret, fee, bret, bfee = run(d, e, w.a, w.b, cost)
        both = points(d, w.a, w.b, (ret + fee).sum(axis=1), (bret + bfee).sum(axis=1))
        rule.append(float(both[0]))
        other.append(float(both[1]))
    r, o = np.array(rule), np.array(other)
    return {
        "histories": len(r),
        "median_excess": float(np.median(r)),
        "worst_excess": float(r.min()),
        "best_excess": float(r.max()),
        "share_ahead_of_overlay_left_alone": float((r > 0).mean()),
        "share_ahead_of_paired_placebo": float((r > o).mean()),
        "median_placebo_excess": float(np.median(o)),
    }


def details(d: Data, p: dict[str, Any], w: Work) -> dict[str, Any]:
    """The by-year table, the paired histories, the card's descriptions and the trade list."""
    by_year = {}
    for year in range(d.months[w.lo][0], d.months[w.hi][0] + 1):
        inside = [m for m in range(w.lo, w.hi + 1) if d.months[m][0] == year]
        m0, m1 = inside[0], inside[-1]
        x, y = int(d.last[m0 - 1]) - w.a, int(d.last[m1]) - w.a
        own = [t for t in w.trades if t["month"].startswith(str(year))]
        by_year[year] = {
            "capped_months": int((w.ap[m0 : m1 + 1] < 0).sum()),
            "lifted_months": int((w.ap[m0 : m1 + 1] > 0).sum()),
            "binding_months": int((w.cap | w.lift)[m0 : m1 + 1].sum()),
            "binding_sessions": int(w.sess[m0 : m1 + 1].sum()),
            "return": float(np.expm1(w.acc[y] - w.acc[x])),
            "overlay_left_alone_return": float(np.expm1(w.ben[y] - w.ben[x])),
            "spy_return": float(np.expm1(d.rs[x + w.a + 1 : y + w.a + 1].sum())),
            "excess_points": float(
                100 * (np.exp(w.acc[y] - w.acc[x]) - np.exp(w.ben[y] - w.ben[x]))
            ),
            "trade_excess": stats([t["trade_excess"] for t in own]),
            "trade_excess_no_costs": stats([t["trade_excess_no_costs"] for t in own]),
            "worst_drop": drop(w.acc[x : y + 1]),
            "overlay_left_alone_worst_drop": drop(w.ben[x : y + 1]),
        }
    # descriptions: they enter nothing
    spy_month = np.expm1(np.add.reduceat(d.rs, d.first))
    fell = ranked(-spy_month[1:], 0.25, False, p["min_history"])  # from February 1995
    after_fall = np.concatenate([[0], fell]).astype(np.int8)  # month 0 has no full return
    at_1x = np.concatenate([[0], np.where(d.base[d.last] == 1, -1, 0)]).astype(np.int8)
    caps = [t for t in w.trades if t["kind"] == "cap"]
    return {
        "by_year": by_year,
        "worst_drop": drop(w.acc),
        "overlay_left_alone_worst_drop": drop(w.ben),
        "paired_histories": paired(d, p, w),
        "descriptions": {
            "cap_after_a_bottom_quarter_month_of_spy": quick(d, p, after_fall, w),
            "cap_every_month_the_overlay_enters_at_1x": quick(d, p, at_1x, w),
            "with_the_3x_funds": {
                "funds_in_the_file": [k for k in (*LONG3, *SHORT3) if k in d.shares],
                **quick(d, p, signal(d, p, extra=True)[0], w),
            },
            "binding_caps_after_a_month_spy_fell": stats(
                [t["trade_excess"] for t in caps if t["spy_previous_month_return"] < 0]
            ),
            "binding_caps_after_a_month_spy_rose": stats(
                [t["trade_excess"] for t in caps if t["spy_previous_month_return"] >= 0]
            ),
        },
        "trade_list": w.trades,
    }


def eligibility(row: dict[str, Any]) -> dict[str, bool]:
    return {
        "excess_above_zero": row["excess"] > 0,
        "above_70_percent_of_placebos": row["placebo_share_strictly_below"] >= SHADOW,
        "worst_drop_no_deeper": row["drop_no_deeper"],
    }


def choose(rows: dict[int, dict[str, Any]]) -> int | None:
    """The card's choice: variant 1 if eligible, unless an eligible challenger is strictly ahead
    of it in each half's account excess and in the placebo share (then the highest score, then
    the lowest number); without variant 1, the eligible variant with the highest score; none
    when nothing is eligible."""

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


def tune(trial: Trial) -> dict[str, Any]:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(f"{trial.name} is past tuning (state {trial.state})")
    d = load(trial)
    assert d.newest <= dev_end, f"tuning read {d.newest}, after {dev_end}"
    first, last = TUNE_WINDOW
    a, b = d.span(first, last)
    lo, hi = d.month(first), d.month(last)
    strata = [(0, lo, hi)]
    assert [_ratio(x) for x in ("4", "1:4", "2 for 1", "0.25")] == [4, 4, 2, 0.25]
    # self-checks against the card's counts on data to 2009
    index = reading(d)
    months = np.arange(lo, hi + 1)
    counts = {
        "readings": int(np.isfinite(index).sum()),
        "reading_range_points": [float(100 * np.nanmin(index)), float(100 * np.nanmax(index))],
        "sessions": b - a,
        "sessions_overlay_at_2x": int((d.base[a:b] == 2).sum()),
        "overlay_switches": int((d.base[a : b + 1] != d.base[a - 1 : b]).sum()),
        "months": len(months),
        "months_a_cap_could_bind": int((d.held2[months] > 0).sum()),
        "months_a_lift_could_bind": int((d.sessions[months] > d.held2[months]).sum()),
        **d.checks,
    }
    assert (d.days[a], d.days[b]) == (date(2007, 9, 28), date(2009, 12, 31))
    wanted = {
        "readings": 39,
        "sessions": 569,
        "sessions_overlay_at_2x": 188,
        "overlay_switches": 14,
        "months": 27,
        "months_a_cap_could_bind": 11,
        "months_a_lift_could_bind": 20,
        "splits_checked": 0,
    }
    assert {k: counts[k] for k in wanted} == wanted, counts
    assert [round(v) for v in counts["reading_range_points"]] == [-288, 355], counts

    rows: dict[int, dict[str, Any]] = {}
    works: dict[int, Work] = {}
    for number in VARIANTS:
        p = variant(number)
        ap, _ = signal(d, p)
        row, works[number] = evaluate(d, p, ap, strata, first, last, HALVES)
        seen = (
            row["capped_months"],
            row["binding_capped_months"],
            int(works[number].sess[works[number].cap].sum()),
            row["lifted_months"],
            row["binding_lifted_months"],
            int(works[number].sess[works[number].lift].sum()),
        )
        assert seen == CARD_COUNTS[number], (number, seen, CARD_COUNTS[number])
        row = {"variant": number, "params": p, **row}
        row["eligibility"] = eligibility(row)
        row["eligible"] = all(row["eligibility"].values())
        rows[number] = row
        halves = [row["parts"][h]["excess"] for h in HALVES]
        text = (
            f"{p['change_months']}m top {p['q']:.2f} {'cap+lift' if p['lift'] else 'cap'}: "
            f"{row['trades']} binding months ({row['binding_sessions']} sessions), net "
            f"{row['net_return']['yearly']:+.2%}/yr, overlay left alone "
            f"{row['overlay_left_alone_return']['yearly']:+.2%}/yr (SPY "
            f"{row['spy_return']['yearly']:+.2%}/yr), account excess {row['excess']:+.2f} pts/yr "
            f"(halves {halves[0]:+.2f}, {halves[1]:+.2f}; no costs {row['excess_no_costs']:+.2f}), "
            f"placebos beaten {row['placebo_share']:.0%} (strictly below "
            f"{row['placebo_share_strictly_below']:.0%}), drop "
            f"{row['drop']:.1f} vs {row['overlay_left_alone_drop']:.1f}, eligible {row['eligible']}"
        )
        trial.tune(p, note=f"variant {number}: {text}")
        print(f"{number} {text}", flush=True)
    chosen = choose(rows)
    gate = chosen is not None and rows[chosen]["eligible"]
    shown = chosen or 1  # with nothing eligible the default's details are a description
    out = {
        **HEADER,
        "newest_date_read": d.newest.isoformat(),
        "window": [d.days[a].isoformat(), d.days[b].isoformat()],
        "counts": counts,
        "monthly_reading_points": {
            _label(d.months[m]): round(float(100 * index[m]), 1)
            for m in np.flatnonzero(np.isfinite(index))
        },
        "chosen_variant": chosen,
        "chosen_params": variant(chosen) if chosen else None,
        "gate": "the chosen variant is eligible: on data to 2009 after costs its account excess "
        "over the overlay left alone is above zero and above at least 70% of its 200 placebos "
        "(strictly below it), and its worst drop is no deeper",
        "gate_met": bool(gate),
        "variants": list(rows.values()),
        "details_variant": shown,
        "details": details(d, variant(shown), works[shown]),
    }
    _write("tune.json", out)
    print(
        f"counts {counts}\npaired histories (variant {shown}): "
        f"{out['details']['paired_histories']}\n"
        + (
            f"chosen variant {chosen}; tuning gate met"
            if gate
            else "no variant is eligible: tuning gate NOT met, ended in tuning"
        )
    )
    return out


def sso_yield(d: Data) -> dict[int, float | None]:
    """SSO's measured distribution yield by year from 2016: the pickle's dividend-adjusted
    return less the NAV's, over the sessions after 2016-01-04."""
    out: dict[int, float | None] = {}
    start = d.days.index(SPLICE)
    with np.errstate(invalid="ignore"):
        nav = np.diff(np.log(d.sso_nav), prepend=np.nan)
    for year in range(2016, d.days[-1].year + 1):
        s = np.array([i > start and day.year == year for i, day in enumerate(d.days)])
        ok = np.isfinite(nav[s]).all()
        out[year] = float(np.expm1(d.rl[s].sum()) - np.expm1(nav[s].sum())) if ok else None
    return out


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
            start, end = trial.open_window
            blocks = [block for block in blocks if block["window"][1] != end.isoformat()]
        else:
            start, end = trial.freeze(p)
        d = load(trial)
        assert d.newest <= end and trial.visible_end == end
        first, last = (start.year, start.month), (end.year, 12)
        opened = [(i, lo, hi) for i, (lo, hi) in enumerate(all_blocks) if hi <= end]
        strata = [(i + 1, d.month((lo.year, 1)), d.month((hi.year, 12))) for i, lo, hi in opened]
        parts = {f"{lo.year}-{hi.year}": ((lo.year, 1), (hi.year, 12)) for _, lo, hi in opened}
        if end.year > 2019:  # condition d, on what is visible of 2020-2025
            parts["after_the_paper_2020_on"] = ((2020, 1), last)
        ap, _ = signal(d, p)
        row, w = evaluate(d, p, ap, strata, first, last, parts)
        own = {name: part for name, part in row["parts"].items() if name[:4].isdigit()}
        # a block in which the rule changed nothing is a tie and is not ahead
        ahead = sum(part["excess"] > 0 and part["binding_sessions"] > 0 for part in own.values())
        spy = row["spy_mean_month_return"]
        late = row["parts"].get("after_the_paper_2020_on")
        months = w.hi - w.lo + 1
        other = spy["other"] if spy["other"] is not None else float("nan")  # nan fails both
        capped_below = spy["capped"] is not None and spy["capped"] <= other - ABSOLUTE_MARK
        lifted_above = spy["lifted"] is not None and spy["lifted"] >= other + ABSOLUTE_MARK
        # each mark on what is visible; they decide only at the last block
        marks = {
            "a_excess_half_a_point": row["excess"] >= MIN_EXCESS,
            "b_spy_weaker_in_capped_months": capped_below and (lifted_above or not p["lift"]),
            "c_worst_drop_no_deeper": row["drop_no_deeper"],
            "d_ahead_after_the_paper_sample": late is None or late["excess"] > 0,
            # still reachable while blocks are unopened; 3 of 5 at the last block
            "e_ahead_in_3_of_5_blocks": ahead + len(all_blocks) - len(own) >= 3,
            # pro rata before the last block: 16 binding months in 192
            "f_16_binding_months": row["trades"] * JUDGED_MONTHS >= MIN_BINDING * months,
        }
        measured = sso_yield(d) if d.checks["pickle_open"] else None
        block = {
            "variant": tuned["chosen_variant"],
            "params": p,
            "window": [start.isoformat(), end.isoformat()],
            "newest_date_read": d.newest.isoformat(),
            "result": None,
            "extra_ok": all(marks.values()),
            "extra_marks": marks,
            "blocks_ahead": [ahead, len(own)],
            "checks": d.checks,
            "sso_measured_yield_by_year": measured,
            "sso_yield_above_the_credit": bool(
                measured and any(v is not None and v > SSO_CREDIT for v in measured.values())
            ),
            **row,
            **details(d, p, w),
        }
        blocks.append(block)
        payload = {**HEADER, **block, "blocks": blocks}
        _write("judge.json", payload)  # before the record, so a failed write leaves the block open
        block["result"] = payload["result"] = result = trial.record(
            params=p,
            excess=row["excess"],
            placebo_share=row["placebo_share"],
            extra_ok=block["extra_ok"],
            note=f"variant {tuned['chosen_variant']}: {row['trades']} binding months, ahead in "
            f"{ahead} of {len(own)} blocks, drop {row['drop']:.1f} vs "
            f"{row['overlay_left_alone_drop']:.1f}; marks {marks}; real SPY and SSO prices; kill "
            "rule, cash limit, pre-report block, open fills and whole shares skipped (card); "
            "2010-19 is inside the paper's sample and the signal overlaps the closed fear-index "
            "family",
        )
        _write("judge.json", payload)
        print(
            f"{start} to {end}: {result}: excess {row['excess']:+.2f} pts/yr, placebos beaten "
            f"{row['placebo_share']:.0%} (pass {PASS:.0%}, shadow {SHADOW:.0%}), {row['trades']} "
            f"binding months, extra_ok {block['extra_ok']} {marks}; SSO yield {measured}",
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
        raise SystemExit("usage: python -m trials.leveraged_fund_creation.run tune|judge")
    stage(open_trial())
