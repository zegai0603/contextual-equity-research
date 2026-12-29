"""cef_discount_small_large: hold IWM for a month when closed-end stock funds trade at a discount
wider than their own two-year mean, SPY otherwise.

The rule, its five tuning variants, the choice rule, the tuning gate and the pass mark are fixed in
``card.md`` (written 2026-12-17 before any run); this script implements that card.

Rule (variant 1): on the third-last session of each month take the equal-weighted mean discount
(close / NAV - 1) of the seasoned funds whose NAV has a beta of 0.5 or more to SPY over 252
sessions. When it is below its mean of the previous 24 months, the $15,000 account holds IWM from
the month's last close to the next month's last close, otherwise SPY; whole shares, a fill at the
close, 10 bps a side. Benchmark: SPY bought and held over the same days.

Tuning gate (2016-19): the chosen variant has account excess over SPY above zero, beats at least
70% of its placebos (the smaller of two shares) and has at least 10 signal months in 2 runs; or the
trial ends in tuning and no row after 2019 is read.

Pass mark (2020-25, read once): account excess above zero and above 90% of placebos (70% = shadow
candidate), and all of: IWM at least 0.5 points a month ahead of SPY in signal months; at least 15
signal months in 3 runs; ahead with the best run removed; ahead outside January. Ceiling: a
no-orders shadow.

    uv run python -m trials.cef_discount_small_large.run tune
    uv run python -m trials.cef_discount_small_large.run judge
"""

from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass, field
from datetime import date
from itertools import combinations, product
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common

NAME = "cef-discount-small-large"
OUT = common.OUT / "cef_discount_small_large"
CEF = Path("/data/contextual/artifacts/alpha-2026-11-14/structural/cef")
MAX_VARIANTS = 5
QUESTION = (
    "At each month-end, when the average discount of closed-end stock funds is wider than its own "
    "mean of the previous 24 months, does holding IWM for the next month (SPY otherwise) beat SPY "
    "bought and held over the same days after 10 bps a side?"
)
BENCHMARK = (
    "SPY bought and held over the same days, dividends counted, $15,000 in whole shares; IWM "
    "bought and held printed beside"
)
PASS_MARK = (
    "2020-2025, 10 bps a side: account excess over SPY > 0 and above >= 90% of placebos (the "
    "smaller of two shares: 200 accounts with the same number of IWM months matched on the "
    "market's prior month, 200 with the rule's own runs moved) = pass, >= 70% = shadow candidate; "
    "needs IWM >= 0.5 pts a month ahead of SPY in signal months, >= 15 signal months in >= 3 runs, "
    "ahead with the best run removed, ahead outside January. Ceiling: a no-orders shadow"
)

# Every number of the rule; a variant changes only the keys on its line. This is what is frozen.
RULE: dict[str, Any] = {
    "universe": "stock",  # "stock": NAV beta >= beta_floor; "all": every seasoned fund
    "mean_months": 24,
    "threshold": 0.0,  # 0: any amount wider (R < 0); x > 0: wider by x points (R <= -x)
    "beta_floor": 0.5,
    "beta_window": 252,
    "beta_min_sessions": 200,
    "nav_jump": 0.25,  # a daily NAV change this large either way is dropped
    "seasoning": 252,
    "discount_low": -0.60,
    "discount_high": 1.00,
    "reading_session": 3,  # counted from the month's end
    "cost_bps": 10,
    "account": 15000,
    "tune_min_months": 10,
    "tune_min_runs": 2,
    "tune_placebo_share": 0.70,
    "mark_points": 0.5,
    "mark_min_months": 15,
    "mark_min_runs": 3,
    "placebos": 200,
    "placebo_seeds": [1000, 2000],
    "strata": 3,
    "strata_sessions": 21,
    "enumerate_below": 2000,
    "histories": 40,
}
VARIANTS: dict[int, tuple[dict[str, Any], str]] = {
    1: ({}, "stock funds, 24-month mean, any amount wider"),
    2: ({"mean_months": 12}, "stock funds, 12-month mean, any amount wider"),
    3: ({"threshold": 1.0}, "stock funds, 24-month mean, wider by 1 point"),
    4: ({"universe": "all"}, "all funds, 24-month mean, any amount wider"),
    5: ({"universe": "all", "mean_months": 12}, "all funds, 12-month mean, any amount wider"),
}
# The card's counts on data to 2019: signal months, runs, switches, held in January, by year.
CARD_COUNTS = {
    1: (22, 3, 5, 3, [10, 1, 2, 9]),
    2: (13, 3, 5, 3, [4, 1, 2, 6]),
    3: (11, 3, 5, 2, [5, 0, 2, 4]),
    4: (18, 3, 5, 2, [3, 0, 10, 5]),
    5: (17, 4, 7, 4, [3, 2, 11, 1]),
}
FIRST_BAR = date(2016, 1, 4)


def params(number: int) -> dict[str, Any]:
    return {**RULE, **VARIANTS[number][0]}


# ---------------------------------------------------------------------------------------- data


@dataclass
class Data:
    days: list[date]  # the sessions of CEF/spy.parquet, through visible_end
    keys: list[tuple[int, int]]  # calendar months, oldest first
    sess: list[list[int]]  # each month's session indices
    disc: np.ndarray  # sessions x funds, close / nav - 1, NaN when dropped
    nav_change: np.ndarray  # sessions x funds, NaN when dropped
    seen: np.ndarray  # discounts a fund has had up to and including the session
    spy_adj: np.ndarray  # CEF/spy.parquet adj: the regressor and the market's state
    px: dict[str, np.ndarray]  # adjusted closes of SPY and IWM by session, NaN before FIRST_BAR
    first_bar: int
    newest: date  # the newest date in any frame read
    _beta: dict[tuple[int, int, int], np.ndarray] = field(default_factory=dict)

    def beta(self, s: int, p: dict[str, Any]) -> np.ndarray:
        """Each fund's slope of daily NAV change on SPY's over the window ending at session s."""
        key = (s, p["beta_window"], p["beta_min_sessions"])
        if key not in self._beta:
            y = self.nav_change[s - key[1] + 1 : s + 1]
            x = np.diff(self.spy_adj[s - key[1] : s + 1]) / self.spy_adj[s - key[1] : s]
            ok = ~np.isnan(y)
            n = np.maximum(ok.sum(0), 1)
            xm, ym = np.where(ok, x[:, None], 0).sum(0) / n, np.where(ok, y, 0).sum(0) / n
            cov = np.where(ok, (x[:, None] - xm) * (y - ym), 0).sum(0)
            var = np.where(ok, (x[:, None] - xm) ** 2, 0).sum(0)
            with np.errstate(invalid="ignore", divide="ignore"):
                slope = cov / np.where(var > 0, var, np.nan)
            self._beta[key] = np.where(ok.sum(0) >= key[2], slope, np.nan)
        return self._beta[key]


def _cut(path: Path, end: date) -> pl.DataFrame:
    """A CEF file's rows through ``end``: nothing is parsed, pivoted or computed before the cut."""
    frame = (
        pl.scan_parquet(path)
        .with_columns(pl.col("date").cast(pl.Date))
        .filter(pl.col("date") <= end)
        .collect()
    )
    assert frame.height and frame["date"].max() <= end and frame["date"].max().year < 2026, path
    return frame


def _iwm(trial: Trial) -> pl.DataFrame:
    """IWM read as ``common.benchmark`` reads SPY: same folder, same New York day, same cut."""
    day = pl.col("timestamp").dt.convert_time_zone("America/New_York").dt.date().cast(pl.String)
    return (
        pl.scan_parquet(common.DATA / common.INDEX / "IWM.parquet")
        .select(day.alias("date"), "close")
        .filter(pl.col("date") <= trial.visible_end.isoformat())
        .sort("date")
        .collect()
    )


def load(trial: Trial) -> Data:
    end = trial.visible_end
    assert end <= date(2025, 12, 31), "2026 is never read"
    px, nav, spy = (_cut(CEF / f"{name}.parquet", end) for name in ("px", "nav", "spy"))
    spy = spy.sort("date")
    days = spy["date"].to_list()
    assert days == sorted(set(days))
    bench, iwm = common.benchmark(trial), _iwm(trial)
    bars = [date.fromisoformat(x) for x in bench["date"].to_list()]
    assert bars[0] == FIRST_BAR and bars == [x for x in days if x >= FIRST_BAR], "sessions differ"
    assert iwm["date"].to_list() == bench["date"].to_list(), "IWM lacks a bar on a session"
    newest = max(px["date"].max(), nav["date"].max(), days[-1], bars[-1])
    assert newest <= end and newest.year < 2026, f"read {newest}, after {end}"

    syms = sorted(nav["sym"].unique().to_list())
    rows = pl.DataFrame({"date": days, "row": np.arange(len(days))})
    cols = pl.DataFrame({"sym": syms, "col": np.arange(len(syms))})

    def wide(frame: pl.DataFrame, value: str) -> np.ndarray:
        f = frame.join(rows, on="date").join(cols, on="sym")
        assert f.height == f.unique(["row", "col"]).height, "two rows for one fund and day"
        out = np.full((len(days), len(syms)), np.nan)
        out[f["row"].to_numpy(), f["col"].to_numpy()] = f[value].to_numpy()
        return out

    navs = wide(nav.filter(pl.col("nav") > 0), "nav")
    with np.errstate(invalid="ignore", divide="ignore"):
        disc = wide(px, "close") / navs - 1
        disc[~((disc > RULE["discount_low"]) & (disc < RULE["discount_high"]))] = np.nan
        change = np.full_like(navs, np.nan)
        change[1:] = navs[1:] / navs[:-1] - 1
        change[~(np.abs(change) < RULE["nav_jump"])] = np.nan
    first = days.index(FIRST_BAR)
    keys = sorted({(x.year, x.month) for x in days})
    month = {key: i for i, key in enumerate(keys)}
    sess: list[list[int]] = [[] for _ in keys]
    for s, x in enumerate(days):
        sess[month[(x.year, x.month)]].append(s)
    pad = np.full(first, np.nan)
    return Data(
        days=days,
        keys=keys,
        sess=sess,
        disc=disc,
        nav_change=change,
        seen=np.cumsum(~np.isnan(disc), axis=0),
        spy_adj=spy["adj"].to_numpy(),
        px={
            "SPY": np.concatenate([pad, bench["close"].to_numpy()]),
            "IWM": np.concatenate([pad, iwm["close"].to_numpy()]),
        },
        first_bar=first,
        newest=newest,
    )


# ------------------------------------------------------------------------------------ the rule


@dataclass
class Draw:
    """What a paired history varies; ``base`` is the card's fixed case."""

    cost: np.ndarray  # per side, by session
    ks: np.ndarray  # each month's reading session, counted from the month's end
    t: np.ndarray  # trade sessions: t[0] the first close, t[h] sets holding month h, t[H] the last
    floor: float
    keep: np.ndarray  # funds in the file for this history


def window(d: Data, first: tuple[int, int], last: tuple[int, int]) -> tuple[int, np.ndarray]:
    """The first holding month's index and the trade sessions of the months first..last."""
    h0, h1 = d.keys.index(first), d.keys.index(last)
    start = max(d.sess[h0 - 1][-1], d.first_bar)  # the prior month's last close, or the first bar
    return h0, np.array([start] + [d.sess[i][-1] for i in range(h0, h1 + 1)])


def base(d: Data, p: dict[str, Any], t: np.ndarray, bps: float | None = None, k: int = 0) -> Draw:
    cost = np.full(len(d.days), (p["cost_bps"] if bps is None else bps) / 1e4)
    ks = np.full(len(d.keys), k or p["reading_session"])
    return Draw(cost, ks, t, p["beta_floor"], np.ones(d.disc.shape[1], bool))


def level(d: Data, p: dict[str, Any], s: int, dr: Draw, universe: str) -> tuple[float, int]:
    """The average discount, in points, on session s and the number of funds in it."""
    ok = ~np.isnan(d.disc[s]) & (d.seen[s] >= p["seasoning"]) & dr.keep
    if universe != "all":
        with np.errstate(invalid="ignore"):
            b = d.beta(s, p)
            ok &= (b >= dr.floor) if universe == "stock" else (b < dr.floor)
    return (float(d.disc[s][ok].mean()) * 100 if ok.any() else np.nan), int(ok.sum())


def signal(
    d: Data, p: dict[str, Any], h0: int, dr: Draw, universe: str | None = None
) -> tuple[np.ndarray, np.ndarray, np.ndarray, list[int]]:
    """For each holding month: IWM or not, the reading R, its session, and the funds averaged."""
    months, span = len(dr.t) - 1, p["mean_months"]
    first = h0 - 1 - span  # the oldest month in the first reading's mean
    assert first >= 0
    rs = np.array([d.sess[i][-dr.ks[i]] for i in range(first, h0 - 1 + months)])
    got = [level(d, p, int(s), dr, universe or p["universe"]) for s in rs]
    lev = np.array([x for x, _ in got])
    # holding month h is read in month h0 - 1 + h; the current month is not in its mean
    r = np.array([lev[span + h] - lev[h : span + h].mean() for h in range(months)])
    assert not np.isnan(r).any(), "a month has no reading"
    hold = r < 0 if p["threshold"] == 0 else r <= -p["threshold"]
    return hold, r, rs[span:], [n for _, n in got[span:]]


def spans(hold: np.ndarray) -> list[tuple[int, int]]:
    """The runs of consecutive signal months as (first, one past the last)."""
    edge = np.flatnonzero(np.diff(np.concatenate([[0], hold.astype(int), [0]])))
    return [(int(i), int(j)) for i, j in zip(edge[::2], edge[1::2], strict=True)]


# ---------------------------------------------------------------------------------- the engine


@dataclass
class Account:
    equity: np.ndarray  # after the day's trade, each session from t[0] to t[H]
    pre: np.ndarray  # value before trading at t[h]; pre[H] is the last close, no sale charged
    paid: np.ndarray  # the fraction of pre[h] paid in costs at t[h]
    fills: list[tuple[int, int, str, str, float, float]]  # month, session, side, fund, shares, px


def run(
    d: Data,
    hold: np.ndarray,
    dr: Draw,
    fee: np.ndarray | None = None,
    whole: bool = True,
    account: float = RULE["account"],
) -> Account:
    """One slot, IWM or SPY, switched at the close of ``dr.t[h]``. With ``fee`` the account pays
    that fraction of its value at each t[h] and nothing for its own trades (the first placebo)."""
    t, months = dr.t, len(hold)
    equity, pre = np.empty(t[-1] - t[0] + 1), np.empty(months + 1)
    paid, fills = np.zeros(months), []
    cash, shares, held = float(account), 0.0, ""
    for h in range(months):
        s, want = int(t[h]), "IWM" if hold[h] else "SPY"
        pre[h] = value = cash + (shares * d.px[held][s] if held else 0.0)
        c = 0.0 if fee is not None else float(dr.cost[s])
        due = 0.0 if fee is None else float(fee[h]) * value
        if want != held:
            if held:
                fills.append((h, s, "sell", held, shares, float(d.px[held][s])))
                cash += shares * d.px[held][s] * (1 - c)
            cash -= due
            price = float(d.px[want][s])
            shares = cash / (price * (1 + c))
            shares = float(math.floor(shares)) if whole else shares
            cash -= shares * price * (1 + c)
            held = want
            fills.append((h, s, "buy", want, shares, price))
        elif due:
            cash -= due
            if cash < 0:  # no cash for the charge: sell the fewest shares that cover it
                sold = -cash / d.px[held][s]
                sold = float(math.ceil(sold)) if whole else sold
                shares, cash = shares - sold, cash + sold * d.px[held][s]
        assert cash > -1e-6 and shares >= 0, (cash, shares, d.days[s])
        paid[h] = 1 - (cash + shares * d.px[held][s]) / value
        equity[s - t[0] : t[h + 1] - t[0] + 1] = cash + shares * d.px[held][s : t[h + 1] + 1]
    assert np.isfinite(equity).all(), "a bar is missing on a needed session"
    pre[months] = equity[-1]
    return Account(equity, pre, paid, fills)


def yearly(d: Data, acct: Account, t: np.ndarray, i: int = 0, j: int = -1) -> float:
    """Compound return a year, in points, between the closes of t[i] and t[j]."""
    years = (d.days[t[j]] - d.days[t[i]]).days / 365.25
    return 100 * float((acct.pre[j] / acct.pre[i]) ** (1 / years) - 1)


def share_below(placebos: list[float], rule: float) -> float:
    """The share of placebo accounts behind the rule, a tie counting half."""
    x = np.array(placebos)
    tie = np.isclose(x, rule, rtol=0, atol=1e-9)
    return float(((x < rule) & ~tie).mean() + 0.5 * tie.mean())


# -------------------------------------------------------------------------------- the placebos


def matched(hold: np.ndarray, state: np.ndarray, p: dict[str, Any], seed: int, n: int) -> Any:
    """Accounts with as many IWM months as the rule in each third of the market's prior month
    (ties to the earlier month); every distinct account when there are fewer than the floor."""
    assert len(hold) % p["strata"] == 0
    thirds = np.split(np.argsort(state, kind="stable"), p["strata"])
    counts = [int(hold[third].sum()) for third in thirds]
    distinct = math.prod(math.comb(len(third), k) for third, k in zip(thirds, counts, strict=True))
    if n > 1 and distinct < p["enumerate_below"]:
        picks: Any = product(
            *(combinations(third, k) for third, k in zip(thirds, counts, strict=True))
        )
        picks = [np.concatenate([np.array(part, int) for part in pick]) for pick in picks]
    else:
        rngs = [np.random.default_rng(seed + j) for j in range(n)]
        picks = [
            np.concatenate(
                [
                    rng.choice(third, k, replace=False)
                    for third, k in zip(thirds, counts, strict=True)
                ]
            )
            for rng in rngs
        ]
    for pick in picks:
        out = np.zeros(len(hold), bool)
        out[pick.astype(int)] = True
        yield out


def moved(hold: np.ndarray, seed: int, n: int, edges: bool = True) -> Any:
    """Accounts holding IWM in runs of the rule's own lengths, in random order, at random places
    with at least one SPY month between runs. With ``edges`` a run starts the window if the rule
    starts in IWM (and likewise ends it), so that the number of switches is the rule's own."""
    lengths = [j - i for i, j in spans(hold)]
    for a in range(n):
        rng = np.random.default_rng(seed + a)
        out = np.zeros(len(hold), bool)
        if lengths:
            order = rng.permutation(lengths)
            least = np.ones(len(order) + 1, int)  # gaps before, between and after the runs
            fixed = np.zeros(len(order) + 1, bool)
            for end, at in ((0, hold[0]), (-1, hold[-1])):
                least[end], fixed[end] = (0, True) if (at and edges) else (int(edges), False)
            free, spare = np.flatnonzero(~fixed), len(hold) - sum(lengths) - int(least.sum())
            assert spare >= 0 and (len(free) or spare == 0)
            if len(free):  # a uniform composition of the spare months over the free gaps
                cuts = np.sort(rng.choice(spare + len(free) - 1, len(free) - 1, replace=False))
                least[free] += np.diff(np.concatenate([[-1], cuts, [spare + len(free) - 1]])) - 1
            at = 0
            for gap, length in zip(least, order, strict=False):
                out[at + gap : at + gap + length] = True
                at += gap + length
            assert out.sum() == hold.sum() and len(spans(out)) == len(lengths)
        yield out


# ------------------------------------------------------------------------------------- reports


def stats(x: np.ndarray) -> dict[str, Any]:
    if not len(x):
        return {"n": 0}
    return {
        "n": len(x),
        "mean": float(x.mean()),
        "median": float(np.median(x)),
        "share_above_zero": float((x > 0).mean()),
        "worst": float(x.min()),
    }


def trade_excess(
    diff: np.ndarray, hold: np.ndarray, labels: list[tuple[int, int]], p: dict[str, Any]
) -> dict[str, Any]:
    """IWM's return less SPY's over each signal month, in points, and the pass mark's conditions."""
    runs = spans(hold)
    net = diff.copy()
    for i, j in runs:  # 0.4% a run (two sides in, two out) spread over its months
        net[i:j] -= 0.4 / (j - i)
    jan = np.array([m == 1 for _, m in labels])
    name = "{0[0]}-{0[1]:02d}".format
    rest = hold.copy()
    if runs:
        i, j = max(runs, key=lambda run: diff[run[0] : run[1]].sum())
        rest[i:j] = False
    mean = float(diff[hold].mean()) if hold.any() else float("nan")
    marks = {
        "a_mean_at_least_mark": bool(hold.any() and mean >= p["mark_points"]),
        "b_months_and_runs": bool(
            hold.sum() >= p["mark_min_months"] and len(runs) >= p["mark_min_runs"]
        ),
        "c_ahead_without_best_run": bool(rest.any() and diff[rest].mean() > 0),
        "d_ahead_outside_january": bool((hold & ~jan).any() and diff[hold & ~jan].mean() > 0),
    }
    return {
        "before_costs": stats(diff[hold]),
        "after_run_costs": stats(net[hold]),
        "other_months_before_costs": stats(diff[~hold]),
        "january": stats(diff[hold & jan]),
        "not_january": stats(diff[hold & ~jan]),
        "without_best_run": stats(diff[rest]),
        "by_run": [
            {
                "from": name(labels[i]),
                "to": name(labels[j - 1]),
                "months": j - i,
                "sum": float(diff[i:j].sum()),
                "mean": float(diff[i:j].mean()),
            }
            for i, j in runs
        ],
        "by_year": {
            str(y): stats(diff[hold & np.array([year == y for year, _ in labels])])
            for y in sorted({year for year, _ in labels})
        },
        "marks": marks,
        "extra_ok": all(marks.values()),
    }


def evaluate(
    d: Data, p: dict[str, Any], first: tuple[int, int], last: tuple[int, int], histories: bool
) -> dict[str, Any]:
    h0, t = window(d, first, last)
    months = len(t) - 1
    labels = d.keys[h0 : h0 + months]
    dr = base(d, p, t)
    hold, r, rs, funds = signal(d, p, h0, dr)
    assert (rs < t[:-1]).all(), "a reading is not public before its order"
    rule, spy, iwm = (run(d, x, dr) for x in (hold, np.zeros(months, bool), np.ones(months, bool)))

    def excess(acct: Account, bench: Account = spy, i: int = 0, j: int = -1) -> float:
        return yearly(d, acct, t, i, j) - yearly(d, bench, t, i, j)

    def alone(flags: np.ndarray, draw: Draw = dr) -> dict[str, Any]:
        flat = run(d, np.zeros(months, bool), draw)
        return {
            "excess": yearly(d, run(d, flags, draw), t) - yearly(d, flat, t),
            "months": int(flags.sum()),
            "switches": int((flags[1:] != flags[:-1]).sum()),
            "same_months_as_rule": int((flags == hold).sum()),
        }

    def lowest(score: np.ndarray) -> np.ndarray:  # as many months as the rule, lowest score first
        out = np.zeros(months, bool)
        out[np.argsort(np.where(np.isnan(score), np.inf, score), kind="stable")[: hold.sum()]] = 1
        return out

    def prior(series: np.ndarray, at: np.ndarray = rs) -> np.ndarray:
        with np.errstate(invalid="ignore"):
            return series[at] / series[at - p["strata_sessions"]] - 1

    state = prior(d.spy_adj)
    seeds, n = p["placebo_seeds"], p["placebos"]
    first_placebo = [
        excess(run(d, x, dr, fee=rule.paid)) for x in matched(hold, state, p, seeds[0], n)
    ]
    second = [excess(run(d, x, dr)) for x in moved(hold, seeds[1], n)]
    free = [excess(run(d, x, dr)) for x in moved(hold, seeds[1], n, edges=False)]
    shares = {
        "matched": share_below(first_placebo, excess(rule)),
        "moved": share_below(second, excess(rule)),
    }
    diff = 100 * (
        d.px["IWM"][t[1:]] / d.px["IWM"][t[:-1]] - d.px["SPY"][t[1:]] / d.px["SPY"][t[:-1]]
    )
    runs = spans(hold)
    switches = int((hold[1:] != hold[:-1]).sum())
    years = sorted({y for y, _ in labels})
    bounds = {y: (labels.index((y, 1)), labels.index((y, 12)) + 1) for y in years}
    other = "all" if p["universe"] == "stock" else "stock"
    out: dict[str, Any] = {
        "window": [d.days[t[0]], d.days[t[-1]]],
        "holding_months": months,
        "signal_months": int(hold.sum()),
        "runs": len(runs),
        "switches": switches,
        "trades": switches,
        "orders": len(rule.fills),
        "held_in_january": int(sum(hold[i] for i, (_, m) in enumerate(labels) if m == 1)),
        "signal_months_by_year": [int(hold[slice(*bounds[y])].sum()) for y in years],
        "share_of_months_in_iwm": float(hold.mean()),
        "funds_averaged": [min(funds), max(funds)],
        "net_return_pct": 100 * float(rule.pre[-1] / rule.pre[0] - 1),
        "spy_return_pct": 100 * float(spy.pre[-1] / spy.pre[0] - 1),
        "iwm_return_pct": 100 * float(iwm.pre[-1] / iwm.pre[0] - 1),
        "yearly": {
            name: yearly(d, x, t) for name, x in (("rule", rule), ("spy", spy), ("iwm", iwm))
        },
        "excess": excess(rule),
        "iwm_bought_and_held_excess": excess(iwm),
        "placebo": {
            **shares,
            "accounts": [len(first_placebo), len(second)],
            "matched_median_excess": float(np.median(first_placebo)),
            "moved_median_excess": float(np.median(second)),
            # A description: the second placebo with runs free to touch or leave the window's
            # edges, so its switches differ from the rule's by up to two. Enters nothing.
            "moved_edges_free": share_below(free, excess(rule)),
        },
        "placebo_share": min(shares.values()),
        "trade_excess": trade_excess(diff, hold, labels, p),
        "worst_drawdown_pct": {
            name: 100 * float((x.equity / np.maximum.accumulate(x.equity) - 1).min())
            for name, x in (("rule", rule), ("spy", spy), ("iwm", iwm))
        },
        "by_year": {
            str(y): {
                "rule_pct": 100 * float(rule.pre[j] / rule.pre[i] - 1),
                "spy_pct": 100 * float(spy.pre[j] / spy.pre[i] - 1),
                "iwm_pct": 100 * float(iwm.pre[j] / iwm.pre[i] - 1),
                "signal_months": int(hold[i:j].sum()),
            }
            for y, (i, j) in bounds.items()
        },
        "beside": {
            "no_cost": alone(hold, base(d, p, t, bps=0))["excess"],
            "20_bps_a_side": alone(hold, base(d, p, t, bps=20))["excess"],
            "fractional_shares": yearly(d, run(d, hold, dr, whole=False), t)
            - yearly(d, run(d, np.zeros(months, bool), dr, whole=False), t),
        },
        "descriptions": {
            "market_fall_in_place_of_discount": alone(lowest(state)),
            # IWM has no bar before 2016-01-04, so a month whose 21 sessions reach back past it
            # has no lag and is never picked.
            "small_stock_lag_in_place_of_discount": alone(
                lowest(prior(d.px["IWM"]) - prior(d.px["SPY"]))
            ),
            "mirror": alone(~hold),
            f"{other}_fund_reading": alone(signal(d, p, h0, dr, other)[0]),
            "low_beta_fund_reading": alone(signal(d, p, h0, dr, "low")[0]),
            # The last session's NAV is published after that close: not a rule one could trade.
            **{
                f"read_on_session_{k}_from_month_end": alone(
                    signal(d, p, h0, base(d, p, t, k=k))[0]
                )
                for k in (1, 2, 5)
            },
        },
        "months": [
            {
                "month": f"{y}-{m:02d}",
                "reading_session": d.days[rs[h]],
                "reading": float(r[h]),
                "funds": funds[h],
                "holds": "IWM" if hold[h] else "SPY",
                "iwm_less_spy_pts": float(diff[h]),
                "spy_prior_21_sessions_pct": 100 * float(state[h]),
            }
            for h, (y, m) in enumerate(labels)
        ],
        # The reading's NAVs are published the evening of the signal session; the order is a
        # marketable limit in the last minutes of the order day, filled at that close.
        "trade_list": [
            {
                "signal_session": d.days[rs[h]],
                "order_day": d.days[s],
                "fill_day": d.days[s],
                "side": side,
                "fund": fund,
                "shares": shares_,
                "fill_price": price,
            }
            for h, s, side, fund, shares_, price in rule.fills
        ],
    }
    if years[0] + 3 == years[-1]:  # the tuning halves, read off the same two accounts
        half = bounds[years[2]][0]
        out["halves"] = {
            f"{years[0]}-{years[1]}": excess(rule, spy, 0, half),
            f"{years[2]}-{years[3]}": excess(rule, spy, half, -1),
        }
    if histories:
        out["paired_histories"] = paired(d, p, h0, t)
    return out


def paired(d: Data, p: dict[str, Any], h0: int, t: np.ndarray) -> dict[str, Any]:
    """The card's paired histories: each varies costs, reading day, trade day, beta floor and the
    fund list, and pairs the rule with SPY and one account of the first placebo on those draws."""
    months, funds = len(t) - 1, d.disc.shape[1]
    rows = []
    for seed in range(p["histories"]):
        rng = np.random.default_rng(seed)
        cost = rng.uniform(2e-4, 18e-4, len(d.days))
        ks = rng.choice([3, 2, 5], len(d.keys), p=[0.6, 0.2, 0.2])
        late = rng.random(months + 1) < 0.2
        late[[0, -1]] = False  # the window's first and last closes are fixed
        floor = float(rng.choice([0.4, 0.5, 0.6]))
        keep = np.zeros(funds, bool)
        keep[rng.permutation(funds)[: round(0.8 * funds)]] = True
        dr = Draw(cost, ks, t + late, floor, keep)
        hold, _, rs, _ = signal(d, p, h0, dr)
        assert (rs < dr.t[:-1]).all()
        rule, spy = run(d, hold, dr), run(d, np.zeros(months, bool), dr)
        state = d.spy_adj[rs] / d.spy_adj[rs - p["strata_sessions"]] - 1
        twin = next(matched(hold, state, p, p["placebo_seeds"][0] + seed, 1))
        base_ = yearly(d, spy, dr.t)
        rows.append(
            {
                "seed": seed,
                "excess": yearly(d, rule, dr.t) - base_,
                "placebo_excess": yearly(d, run(d, twin, dr, fee=rule.paid), dr.t) - base_,
                "signal_months": int(hold.sum()),
                "beta_floor": floor,
            }
        )
    x, y = (np.array([row[key] for row in rows]) for key in ("excess", "placebo_excess"))
    return {
        "median_excess": float(np.median(x)),
        "worst_excess": float(x.min()),
        "best_excess": float(x.max()),
        "share_ahead_of_spy": float((x > 0).mean()),
        "share_ahead_of_paired_placebo": float((x > y).mean() + 0.5 * (x == y).mean()),
        "histories": rows,
    }


# -------------------------------------------------------------------------------------- stages


def eligible(row: dict[str, Any], p: dict[str, Any]) -> bool:
    return bool(
        row["excess"] > 0
        and row["placebo_share"] >= p["tune_placebo_share"]
        and row["signal_months"] >= p["tune_min_months"]
        and row["runs"] >= p["tune_min_runs"]
    )


def choose(rows: dict[int, dict[str, Any]]) -> int | None:
    """Variant 1 if eligible, unless an eligible challenger is strictly ahead of it in each half
    and in the placebo share; without variant 1, the eligible variant with the highest score."""
    pool = [n for n, row in rows.items() if row["eligible"]]
    if 1 in pool:
        one = rows[1]
        ahead = [
            n
            for n in pool
            if n != 1
            and rows[n]["placebo_share"] > one["placebo_share"]
            and all(rows[n]["halves"][half] > one["halves"][half] for half in one["halves"])
        ]
        pool = ahead or [1]
    return max(pool, key=lambda n: (rows[n]["excess"], -n)) if pool else None


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)

    def plain(o: Any) -> Any:
        return o.isoformat() if isinstance(o, date) else o.tolist()

    (OUT / name).write_text(json.dumps(payload, indent=1, default=plain))


def self_check(d: Data, t: np.ndarray) -> None:
    """The engine against cases with a known answer."""
    dr = base(d, RULE, t)
    months = len(t) - 1
    flat = run(d, np.zeros(months, bool), dr)
    shares = math.floor(RULE["account"] / (d.px["SPY"][t[0]] * 1.001))
    cash = RULE["account"] - shares * d.px["SPY"][t[0]] * 1.001
    assert math.isclose(flat.pre[-1], shares * d.px["SPY"][t[-1]] + cash) and len(flat.fills) == 1
    flip = np.arange(months) % 2 == 1  # no cost, fractional shares: the product of the returns
    free = run(d, flip, base(d, RULE, t, bps=0), whole=False)
    legs = [
        d.px["IWM" if x else "SPY"][t[h + 1]] / d.px["IWM" if x else "SPY"][t[h]]
        for h, x in enumerate(flip)
    ]
    assert math.isclose(free.pre[-1], RULE["account"] * math.prod(legs))
    paying = run(d, flip, dr)
    assert len(paying.fills) == 2 * months - 1 and paying.pre[-1] < free.pre[-1]
    # two sides of 10 bps, less the whole-share remainder that is not traded
    assert np.allclose(paying.paid[1:], 0.002, atol=5e-5) and paying.paid[0] <= 0.001
    twin = run(d, flip, dr, fee=paying.paid)  # the first placebo on the rule's own months
    assert abs(twin.pre[-1] / paying.pre[-1] - 1) < 5e-3
    for hold in (flip, np.zeros(months, bool), np.arange(months) < 5, np.arange(months) >= 40):
        for edges in (True, False):
            for x in moved(hold, 7, 20, edges):
                assert not edges or (x[1:] != x[:-1]).sum() == (hold[1:] != hold[:-1]).sum()
    state = np.arange(months, dtype=float)
    assert all(
        [x[third].sum() for third in np.split(np.arange(months), 3)] == [5, 0, 0]
        for x in matched(np.arange(months) < 5, state, RULE, 1000, 20)
    )


def tune(trial: Trial) -> None:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(
            f"{NAME}: a block is open (visible to {trial.visible_end}); tuning is over"
        )
    d = load(trial)
    assert d.newest <= dev_end and d.days[-1] == dev_end, f"tuning read {d.newest}"
    assert len(d.days) - d.first_bar == 1006, len(d.days) - d.first_bar
    first, last = (2016, 1), (2019, 12)
    h0, t = window(d, first, last)
    assert (d.days[t[0]], d.days[t[-1]], len(t) - 1) == (FIRST_BAR, dev_end, 48)
    for number in VARIANTS:  # the card's counts must reproduce before any return is computed
        hold = signal(d, params(number), h0, base(d, params(number), t))[0]
        by_year = [int(hold[i : i + 12].sum()) for i in range(0, 48, 12)]
        got = (int(hold.sum()), len(spans(hold)), int((hold[1:] != hold[:-1]).sum()))
        got = (*got, int(hold[::12].sum()), by_year)
        assert got == CARD_COUNTS[number], f"variant {number}: {got}, card {CARD_COUNTS[number]}"
    self_check(d, t)

    rows: dict[int, dict[str, Any]] = {}
    for number, (_, text) in VARIANTS.items():
        p = params(number)
        row = evaluate(d, p, first, last, histories=False)
        row = {"variant": number, "text": text, "eligible": eligible(row, p), **row, "params": p}
        rows[number] = row
        trial.tune(
            p,
            note=f"variant {number}: {text}; excess {row['excess']:+.2f} pts/yr, placebo share "
            f"{row['placebo_share']:.3f}, {row['signal_months']} signal months in {row['runs']} "
            f"runs, eligible {row['eligible']}",
        )
        ph = row["placebo"]
        print(
            f"{number} {text:<46} months {row['signal_months']:>2} runs {row['runs']} switches "
            f"{row['switches']} | rule {row['net_return_pct']:+6.1f}% SPY "
            f"{row['spy_return_pct']:+6.1f}% excess {row['excess']:+5.2f}/yr halves "
            f"{' '.join(f'{x:+5.2f}' for x in row['halves'].values())} | placebos matched "
            f"{ph['matched']:.3f} moved {ph['moved']:.3f} | eligible {row['eligible']}",
            flush=True,
        )
    chosen = choose(rows)
    payload: dict[str, Any] = {
        "trial": NAME,
        "stage": "tune",
        "newest_date_read": d.newest,
        "chosen": chosen,
        "gate_met": chosen is not None,
        "chosen_params": params(chosen) if chosen else None,
        "variants": rows,
    }
    if chosen:
        payload["paired_histories"] = paired(d, params(chosen), h0, t)
    _write("tune.json", payload)
    print(f"chosen: {chosen}; tuning gate met: {chosen is not None}; wrote {OUT / 'tune.json'}")


def judge(trial: Trial) -> None:
    tuned = json.loads((OUT / "tune.json").read_text())
    if not tuned["gate_met"]:
        raise SystemExit(f"{NAME}: the tuning gate is not met; the trial ended in tuning")
    p = tuned["chosen_params"]
    assert p == params(tuned["chosen"]), "tune.json does not hold this script's parameters"
    if trial.state == "open":  # a run that froze and died before recording reads the block again
        lo, hi = trial.open_window
    else:
        lo, hi = trial.freeze(p)
    d = load(trial)
    assert trial.visible_end == hi and d.newest <= hi and d.days[-1] == hi, (d.newest, hi)
    first, last = (lo.year, lo.month), (hi.year, hi.month)
    h0, t = window(d, first, last)
    assert (d.days[t[0]], d.days[t[-1]], len(t) - 1) == (trial.protocol.dev_end, hi, 72)
    row = evaluate(d, p, first, last, histories=True)
    payload = {"trial": NAME, "stage": "judge", "window": [lo, hi], "params": p, **row}
    payload["extra_ok"] = row["trade_excess"]["extra_ok"]
    payload["marks"] = {"pass": PASS, "shadow": SHADOW}
    _write("judge.json", payload)  # kept even if the ledger write below fails
    payload["result"] = result = trial.record(
        params=p,
        excess=row["excess"],
        placebo_share=row["placebo_share"],
        extra_ok=payload["extra_ok"],
        note=f"variant {tuned['chosen']}; {row['signal_months']} signal months in {row['runs']} "
        f"runs; IWM less SPY in signal months {row['trade_excess']['before_costs'].get('mean')} "
        f"pts; kill rule, cash limit, slots, report block and open fills skipped (card)",
    )
    _write("judge.json", payload)
    print(
        f"{result}: excess {row['excess']:+.2f} pts/yr, placebo share {row['placebo_share']:.3f}, "
        f"extra_ok {payload['extra_ok']}; wrote {OUT / 'judge.json'}"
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
    stage = {"tune": tune, "judge": judge}.get(sys.argv[1] if len(sys.argv) == 2 else "")
    if stage is None:
        raise SystemExit("usage: python -m trials.cef_discount_small_large.run tune|judge")
    stage(open_trial())
