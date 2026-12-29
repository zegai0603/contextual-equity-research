"""dividend_cut_short: sell short a liquid common stock the session after the ex-date of its first
reduced dividend, paired with an equal purchase of SPY, and cover 60 sessions later.

The rule, its three tuning variants, the selection rule, the checks, the tuning gate and the
pass mark are fixed in ``card.md`` (written 2026-12-22 before any run); this script implements
that card and nothing else. Backtest only: no short order goes to any account.

The engine is that of ``trials/acquirer_s4_registration_short/run.py`` (as used by
``trials/private_placement_notice_short/run.py``, whose selection rule and gate are also this
card's): the limit sale, SPY pair, slots, half-account limit, bars-end rule, placebo accounts and
fee figures are its functions. Written here is what differs: the event, every per-name window by
``security``, the drawn order of same-session signals, the placebo pool, the marks and the seed.

Rule (default): payments are the 0.15% to 15% steps of raw_close / close. A payment 30% or more
under the one before, which matched its own predecessor within 10%, all 60 to 130 days apart, is
a raw cut; a signal needs $5, $10 million a day over 60 bars, an old payment of 0.5% of the price,
no step of 3% in the 250 bars before (repaired and own factor), no raw cut a year earlier, no price
test, a seasoned stock. Next session: a sell-short limit at 0.97 x the last close for 5% of the
account, ten slots, open shorts at most half the account, each paired with SPY; cover at the
close 60 sessions later. 10 bps a side on both legs, the sale 0.3% to 0.7% under the open and the
cover the same over the close, a borrow fee of 1% a year. $15,000, whole shares, no stop.
Variants: hold 60 (default), 40, 20.

Pass mark: 2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over
SPY > 0; beats 90% of 200 placebo accounts of same-day shorts in liquid dividend payers matched on
60-session return and volatility fifths = pass, 70% = shadow candidate; needs 29+ trades, mean
all-signal net slot return (SPY less the stock) >= 2% an event and above its matched placebo
shorts, above the placebo median with the best three trades removed from both, and account excess
> 0 at a 5% borrow fee.

Tuning gate: the chosen variant on 2016-19 at a 1% borrow fee must have account excess > 0, beat
70% of its 200 placebo accounts and have a mean all-signal net slot return > 0, or the trial ends
in tuning and 2020-25 is never read.

    uv run python -m trials.dividend_cut_short.run checks   (writes checks.md; reads no return)
    uv run python -m trials.dividend_cut_short.run tune
    uv run python -m trials.dividend_cut_short.run judge
"""

from __future__ import annotations

import csv
import json
import random
import sys
import time
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import floor
from statistics import median
from typing import Any, NamedTuple

import numpy as np
import polars as pl

from quant_research.backtesting.limit_fills import COST_PER_SIDE
from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common
from trials.acquirer_s4_registration_short import run as eng
from trials.first_13g_infrequent_filer.run import _carry, _epoch, fifth
from trials.insider_cluster_thin.run import _window, _worst_drop, repair_factors
from trials.private_placement_notice_short.run import choose, gate

NAME = "dividend-cut-short"
OUT = common.OUT / "dividend_cut_short"
RENAMES = common.DATA / "alpaca-name-changes-2015-2025" / "name_changes.parquet"
QUESTION = (
    "Does selling a liquid common stock short at the open of the session after the ex-date of "
    "its first reduced payment, paired with an equal purchase of SPY, and covering 60 sessions "
    "later, earn more than SPY alone and more than the same short in random liquid dividend "
    "payers of the same recent return and volatility over the same days, after trading costs and "
    "a borrow fee, on a $15,000 account? Backtest only; no short order goes to any account."
)
PASS_MARK = (
    "2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over SPY "
    "> 0; beats 90% of 200 placebo accounts of same-day shorts in liquid dividend payers matched "
    "on 60-session return and volatility fifths = pass, 70% = shadow candidate; needs 29+ "
    "trades, mean all-signal net slot return (SPY less the stock) >= 2% an event and above its "
    "matched placebo shorts, above the placebo median with the best three trades removed from "
    "both, and account excess > 0 at a 5% borrow fee"
)
MAX_VARIANTS = 3
VARIANTS = {1: 60, 2: 40, 3: 20}  # the hold in sessions; nothing else varies
MIN_TUNE_TRADES, MIN_JUDGE_TRADES = 20, 29
MIN_NET = 0.02  # the absolute mark: mean net slot return an event
BEST = 3  # trades removed in the trimmed comparison
SEED = 20261222
LARGE = 25_000_000.0  # dollars a day; reported split only

LOW, SPECIAL, SPLIT = 0.0015, 0.03, 0.15  # steps: the least payment, a large step, a split
CUT, REGULAR, GAP_DAYS = 0.70, 0.10, (60, 130)
OLD_STEP = 0.005  # the old payment as a share of the price
YEAR_AGO = (335, 395)
WINDOW = 250  # bars (and, for a placebo's own raw cut, sessions)
FILE_START = "2016-01-04"
CARD_SIGNALS = 39  # the card's count on 2016-19; more than 3 away means a different rule
YEARLY = "flagged a year earlier"
FEE, FEES, BUMPS = eng.FEE, eng.FEES, eng.BUMPS


def variant(number: int) -> dict[str, Any]:
    return {"hold": VARIANTS[number]} | eng.PARAMS


class Signal(NamedTuple):
    """One raw cut that passed every test. ``filed`` (the ex-date) and the last four fields are
    names the engine reads."""

    r: int  # reference session: the ex-date
    sym: int  # row of the security
    filed: str
    u: float  # the trade's fill distance
    q: int  # fifth of the 60-bar return on r among the session's placebo pool
    vq: int  # fifth of the 60-bar volatility
    cut: dict[str, Any]
    company: str
    cik: str = ""
    accessions: tuple[str, ...] = ()
    lag: int | None = None


@dataclass
class Market(eng.Market):
    """The engine's grid with one row per security; ``symbols`` holds each row's ticker."""

    cuts: list[dict[str, Any]] = field(default_factory=list)  # every raw cut, tests failed
    cuts_unrepaired: list[dict[str, Any]] = field(default_factory=list)
    payments: list[str] = field(default_factory=list)  # the ex-date of every payment


def measures(bars: pl.DataFrame) -> pl.DataFrame:
    """Per-bar measures, each window by security, never by symbol, and ending at the bar itself
    except ``big_before``."""
    s = "security"
    f = pl.col("raw_close") / pl.col("close")
    before = pl.col("close").shift(1).over(s)
    bars = bars.sort(s, "date").with_columns(
        step=(1 - f / f.shift(1).over(s)).fill_null(0.0),
        prev_adj=before,
        nbar=pl.col("date").cum_count().over(s),
        first_bar=pl.col("date").first().over(s),
        dv=(pl.col("raw_close") * pl.col("volume")).rolling_median(eng.BARS).over(s),
        p60=pl.col("close") / pl.col("close").shift(eng.BARS).over(s) - 1,
        change=pl.col("close") / before - 1,
        price_test=(pl.col("low") / before - 1 <= eng.PRICE_TEST).fill_null(False),
    )
    small = (pl.col("step") > LOW) & (pl.col("step") < SPECIAL)
    return bars.with_columns(
        v60=pl.col("change").rolling_std(eng.BARS).over(s),
        pays=(pl.col("step") > LOW) & (pl.col("step") < SPLIT) & (pl.col("kind") == "common"),
        big_before=pl.col("step").abs().shift(1).rolling_max(WINDOW, min_samples=1).over(s),
        big_through=pl.col("step").abs().rolling_max(WINDOW, min_samples=1).over(s),
        small_pays=small.cast(pl.Int32).rolling_sum(WINDOW, min_samples=1).over(s),
        seasoned=(pl.col("nbar") >= WINDOW) | (pl.col("first_bar") == FILE_START),
    )


def raw_cuts(frame: pl.DataFrame, last_session: str) -> list[dict[str, Any]]:
    """Every raw cut with the tests it fails, in the card's order; none failed is a signal."""
    s = "security"
    paid = frame.filter("pays").with_columns(
        amt=pl.col("step") * pl.col("prev_adj"), day=pl.col("date").str.to_date()
    )
    gap = (pl.col("day") - pl.col("day").shift(1).over(s)).dt.total_days()
    paid = paid.with_columns(
        a1=pl.col("amt").shift(1).over(s),
        a2=pl.col("amt").shift(2).over(s),
        s1=pl.col("step").shift(1).over(s),
        g1=gap,
    ).with_columns(g2=pl.col("g1").shift(1).over(s))
    cuts = paid.filter(
        pl.col("g1").is_between(*GAP_DAYS),
        pl.col("g2").is_between(*GAP_DAYS),
        (pl.col("a1") / pl.col("a2") - 1).abs() < REGULAR,
        pl.col("amt") < CUT * pl.col("a1"),
    ).sort("date", "symbol")
    days: dict[str, list[date]] = {}
    for security, day in cuts.select(s, "day").iter_rows():
        days.setdefault(security, []).append(day)
    out = []
    for cut in cuts.iter_rows(named=True):
        liquid = cut["nbar"] > eng.BARS and (cut["dv"] or 0.0) >= eng.MIN_DV
        ages = [(cut["day"] - day).days for day in days[cut[s]]]
        tests = {
            "under $5": cut["raw_close"] < eng.MIN_PRICE,
            "under $10 million a day": not liquid,
            "old payment under 0.5% of the price": cut["s1"] < OLD_STEP,
            "a step of 3% in the prior 250 bars, repaired factor": (cut["big_before"] or 0.0)
            >= SPECIAL,
            "a step of 3% in the prior 250 bars, the file's factor": (cut["big_before_file"] or 0.0)
            >= SPECIAL,
            YEARLY: any(YEAR_AGO[0] <= age <= YEAR_AGO[1] for age in ages),
            "no next session": cut["date"] >= last_session,
            "price test in force": cut["price_test"],
            "not seasoned": not cut["seasoned"],
        }
        out.append(cut | {"failed": [name for name, failed in tests.items() if failed]})
    return out


def load(trial: Trial) -> Market:
    bench = common.benchmark(trial)
    dates = bench["date"].to_list()
    raw = common.bars(trial)
    fixed, repairs, factor_steps_left = repair_factors(raw)
    if not set(raw["date"].unique()) <= set(dates):
        raise ValueError("a stock bar falls on a day SPY did not trade")
    # securities(): only kind and name are read (first, last and bars describe the future)
    kinds = common.securities().select("security", "kind", "name")
    own = measures(raw.join(kinds, on="security", how="left"))
    of_file = own.select(
        "security", "date", big_before_file="big_before", big_through_file="big_through"
    )
    frame = measures(fixed.join(kinds, on="security", how="left"))
    assert len(raw) == len(own) == len(frame), "a join changed the rows"
    frame = frame.join(of_file, on=["security", "date"], how="left", maintain_order="left")
    # No window crosses from one company to the next under a ticker: every security starts anew.
    young = frame.filter(pl.col("nbar") < eng.BARS)
    assert young["dv"].is_null().all() and young["p60"].is_null().all()
    assert (frame.filter(pl.col("nbar") == 1)["step"] == 0).all(), "a step across two securities"

    cuts = raw_cuts(frame, dates[-1])
    unrepaired = raw_cuts(own.join(of_file, on=["security", "date"], how="left"), dates[-1])

    rows = frame.group_by("security", maintain_order=True).agg(
        pl.col("symbol").first(), pl.col("name").first(), n=pl.col("symbol").n_unique()
    )
    assert rows["n"].max() == 1, "a security with two tickers"
    index = {security: i for i, security in enumerate(rows["security"])}
    si = frame["security"].replace_strict(index, return_dtype=pl.Int64).to_numpy()
    at = {day: i for i, day in enumerate(dates)}
    ti = frame["date"].replace_strict(at, return_dtype=pl.Int64).to_numpy()
    shape = (len(rows), len(dates))

    def dense(column: str) -> np.ndarray:
        out = np.full(shape, np.nan)
        out[si, ti] = frame[column].to_numpy()
        return out

    def flags(column: str | pl.Series) -> np.ndarray:
        out = np.zeros(shape, dtype=bool)
        out[si, ti] = (frame[column] if isinstance(column, str) else column).to_numpy()
        return out

    able = frame.select(
        (
            (pl.col("kind") == "common")
            & (pl.col("raw_close") >= eng.MIN_PRICE)
            & (pl.col("nbar") > eng.BARS)
            & (pl.col("dv") >= eng.MIN_DV)
            & pl.col("seasoned")
            & (pl.col("small_pays") >= 2)
            & (pl.col("big_through") < SPECIAL)
            & (pl.col("big_through_file") < SPECIAL)
            & ~pl.col("price_test")
            & pl.col("p60").is_not_null()
            & pl.col("v60").is_not_null()
        ).fill_null(False)
    ).to_series()
    pool = flags(able)
    for cut in cuts:
        cut["sym"], cut["r"] = index[cut["security"]], at[cut["date"]]
        pool[cut["sym"], cut["r"] : cut["r"] + WINDOW] = False  # a raw cut in the 250 sessions
    c = dense("close")
    has, lc, run = _carry(c)
    return Market(
        dates=dates,
        days=np.array([_epoch(day) for day in dates]),
        symbols=rows["symbol"].to_list(),
        o=dense("open"),
        h=dense("high"),
        c=c,
        rc=dense("raw_close"),
        v=dense("volume"),
        has=has,
        lc=lc,
        run=run,
        dv=dense("dv"),
        p60=dense("p60"),
        v60=dense("v60"),
        price_test=flags("price_test"),
        pool=pool,
        bank=np.zeros(0, dtype=bool),  # this and the next blanks: the S-4 card's, not used here
        spy_o=bench["open"].to_numpy(),
        spy_c=bench["close"].to_numpy(),
        events=[],
        funnel={},
        notes={
            "newest": {"bars": frame["date"].max(), "SPY": dates[-1]},
            "tickers of more than one security": int(
                (rows["symbol"].value_counts()["count"] > 1).sum()
            ),
        },
        structure={},
        names={},
        newest=max(frame["date"].max(), dates[-1]),
        repairs=repairs,
        factor_steps_left=factor_steps_left,
        reach_mismatch=0,
        cuts=cuts,
        cuts_unrepaired=unrepaired,
        payments=frame.filter("pays")["date"].to_list(),
    )


def in_window(m: Market, start: int, end: int, cuts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [cut for cut in cuts if m.dates[start] <= cut["date"] <= m.dates[end]]


def funnel(m: Market, start: int, end: int, cuts: list[dict[str, Any]]) -> dict[str, int]:
    found = in_window(m, start, end, cuts)
    first = Counter(cut["failed"][0] for cut in found if cut["failed"])
    return {
        "payments of common stocks": sum(m.dates[start] <= d <= m.dates[end] for d in m.payments),
        "raw cuts": len(found),
        **{f"- {name}": count for name, count in first.most_common()},
        "signals": sum(not cut["failed"] for cut in found),
    }


def signals(m: Market, start: int, end: int) -> list[Signal]:
    """The window's signals in the order of entry session and symbol, each with its fill distance
    drawn in that order. ``ranked`` puts them in trading order."""
    rng, out = random.Random(SEED), []
    for cut in in_window(m, start, end, m.cuts):  # sorted by date and symbol
        if cut["failed"] or cut["r"] >= end:  # an order needs a later session in the window
            continue
        _, _, _, p, v = m.cells(cut["r"])
        q, vq = int(fifth(p, cut["p60"])), int(fifth(v, cut["v60"]))
        u = rng.uniform(*eng.U_RANGE)
        out.append(Signal(cut["r"], cut["sym"], cut["date"], u, q, vq, cut, cut["name"] or ""))
    return out


def ranked(sigs: list[Signal], draws: Any) -> list[Signal]:
    """Trading order: entry session, then the lowest draw."""
    order = sorted(range(len(sigs)), key=lambda i: (sigs[i].r, draws[i]))
    return [sigs[i] for i in order]


def base_order(m: Market, start: int, end: int) -> list[Signal]:
    sigs, rng = signals(m, start, end), random.Random(SEED)
    return ranked(sigs, [rng.random() for _ in sigs])


def placebo_pools(m: Market, sigs: list[Signal]) -> tuple[list[np.ndarray], int]:
    """For each signal the securities a placebo may draw: the session's pool in the signal's
    return and volatility fifths. Returns them and how many fell back to volatility alone."""
    pools, fallback = [], 0
    for g in sigs:
        members, q, vq, _, _ = m.cells(g.r)
        cell = members[(q == g.q) & (vq == g.vq)]
        if len(cell) < eng.MIN_CELL:
            cell = members[vq == g.vq]
            fallback += 1
        pools.append(cell)
    return pools, fallback


def without_best(values: np.ndarray) -> float:
    return float(np.sort(values)[:-BEST].mean()) if len(values) > BEST else 0.0


def summary(table: eng.Table, keep: Any = None) -> dict[str, Any]:
    out = eng.summary(table, keep)
    if out["n"]:
        net = table.net()
        kept = ~np.isnan(net) & (True if keep is None else keep)
        del out["mean_without_best_2pct"]
        out["mean_without_best_3"] = without_best(net[kept])
    return out


def trimmed_comparison(table: eng.Table) -> dict[str, Any]:
    """The rule's mean net slot return against each placebo set's, the best three removed."""
    net = table.net()
    rule = without_best(net[~np.isnan(net)])
    means = np.array([without_best(row[~np.isnan(row)]) for row in table.drawn()])
    return {
        "rule_mean_without_best_3": rule,
        "placebo_sets_median_without_best_3": float(np.median(means)),
        "share_of_placebo_sets_below": float(np.mean(means < rule)),
        "ok": bool(rule > np.median(means)),
    }


def alone(m: Market, sigs: list[Signal], hold: int, end: int) -> list[eng.Short]:
    """Every signal that fills and is covered in the window as its own short, slots ignored."""
    found = [eng.short(m, i, g.sym, g.r, 1, g.u, hold, end, 0.0) for i, g in enumerate(sigs)]
    return [sh for sh in found if sh is not None and sh.x is not None]


def yearly_repeats_kept(m: Market, sigs: list[Signal], hold: int, end: int, start: int) -> dict:
    """The all-signal mean with the yearly-repeat test switched off (reported only). The added
    trades get the middle fill distance, so the other signals keep theirs."""
    added = [
        Signal(cut["r"], cut["sym"], cut["date"], sum(eng.U_RANGE) / 2, 0, 0, cut, cut["name"])
        for cut in in_window(m, start, end, m.cuts)
        if cut["failed"] == [YEARLY] and cut["r"] < end
    ]

    def net(group: list[Signal]) -> list[float]:
        legs = [eng.slot_return(m, sh) for sh in alone(m, group, hold, end)]
        return [a - b * FEE for a, b, _ in legs]

    extra, every = net(added), net(sigs + added)
    return {
        "added": [f"{g.cut['symbol']} {g.filed}" for g in added],
        "added_mean": float(np.mean(extra)) if extra else None,
        "n": len(every),
        "mean": float(np.mean(every)) if every else 0.0,
    }


def ended_note(m: Market, sigs: list[Signal], sh: eng.Short) -> str:
    """A short whose bars ended: its last close and, as a label only, a rename at that time."""
    last, ticker = m.dates[sh.x - eng.GAP], m.symbols[sh.sym]
    until = min(m.dates[-1], (date.fromisoformat(last) + timedelta(days=10)).isoformat())
    renames = pl.scan_parquet(RENAMES).filter(
        pl.col("process_date") <= until,
        pl.col("process_date") >= last,
        pl.col("old_symbol") == ticker,
    )
    new = renames.collect()["new_symbol"].to_list()
    raw = m.rc[sh.sym, sh.x - eng.GAP]
    return (
        f"{ticker} {sigs[sh.i].company}: last close {raw:.2f} on {last}, "
        f"{'renamed to ' + new[0] if new else 'no rename on file (bought or failed)'}"
    )


def evaluate(m: Market, hold: int, start: int, end: int) -> dict[str, Any]:
    """One hold: the base account, its 200 placebo accounts, the all-signals table and
    everything the card reports beside them."""
    sigs = base_order(m, start, end)
    pools, fallback = placebo_pools(m, sigs)
    base = eng.run_account(m, sigs, hold, start, end, curve=True)
    placebo = eng.placebo_accounts(m, sigs, hold, start, end, pools)
    table = eng.signal_table(m, sigs, hold, end, pools)
    net = table.net()
    filled = ~np.isnan(net)
    sold = np.array([eng.sell(m, g.sym, g.r, 1, g.u)[0] > 0 for g in sigs], dtype=bool)

    entry = np.array(table.month, dtype=str)  # the entry session's year and month
    entry_year = np.array([month[:4] for month in table.month], dtype=str)
    years = sorted(set(table.month and entry_year.tolist()))
    ratio = np.array([g.cut["amt"] / g.cut["a1"] for g in sigs])
    dvs = np.array([g.cut["dv"] for g in sigs])
    everyone = np.ones(len(sigs), dtype=bool)
    groups = {
        "all": everyone,
        "cut_30_to_50pct": ratio >= 0.5,
        "cut_50pct_or_more": ratio < 0.5,
        "dv_25m_or_more": dvs >= LARGE,
        "dv_10m_to_25m": dvs < LARGE,
        "without_2020_entries": entry_year != "2020",
    }
    placed, taken = np.zeros((2, len(sigs)), dtype=bool)
    placed[[sh.i for sh in base["shorts"]]] = True  # shorted, and of those covered in the window
    taken[[sh.i for sh in base["shorts"] if sh.x is not None]] = True

    def tables(keep: np.ndarray) -> dict[str, Any]:
        by_year = {}
        for year in years:
            inside = entry_year == year
            by_year[year] = {
                "signals": int(inside.sum()),
                "trades": int((placed & inside).sum()),
                "skipped": int((~placed & inside).sum()),
                **summary(table, keep & inside),
            }
        means = [row["mean"] for row in by_year.values() if row["n"]]
        return {
            **{name: summary(table, keep & group) for name, group in groups.items()},
            "by_entry_year": by_year,
            "mean_of_yearly_means": float(np.mean(means)) if means else 0.0,
        }

    slot = np.sort(net[taken])
    dollars = [  # the stock leg alone, in dollars
        sh.value * (1 - COST_PER_SIDE) - sh.shares * sh.cover * sh.ratio * (1 + COST_PER_SIDE)
        for sh in base["shorts"]
        if sh.x is not None
    ]
    by_fee = {f: eng.run_account(m, sigs, hold, start, end, fee=f)["excess"] for f in FEES}
    mean_a, mean_b = float(table.a[filled].mean()), float(table.b[filled].mean())
    attacks = {}
    for bump in BUMPS:
        own = eng.run_account(m, sigs, hold, start, end, bump=bump)
        others = eng.placebo_accounts(m, sigs, hold, start, end, pools, bump=bump)
        attacks[f"+{bump:.0%}"] = {
            "excess": own["excess"],
            "placebo_share": float(np.mean(others < own["excess"])),
            "placebo_excess_median": float(np.median(others)),
            "all_signals_mean": summary(
                eng.signal_table(m, sigs, hold, end, pools, bump), everyone
            ).get("mean"),
        }
    dividend = bisect_left(m.dates, "2018-06-15")  # the SPY file lacks this dividend
    return {
        "hold": hold,
        "params": {"hold": hold} | eng.PARAMS,
        "first_close": m.dates[start],
        "last_close": m.dates[end],
        "signals": len(sigs),
        "share_of_signals_entered_march_to_august_2020": float(
            np.mean((entry >= "2020-03") & (entry <= "2020-08"))
        ),
        **eng._numbers(base),
        "placebo_share": float(np.mean(placebo < base["excess"])),
        "placebo_excess_median": float(np.median(placebo)),
        "placebo_fallback_signals": fallback,
        "placebo_pool_sizes": {
            "smallest": min(map(len, pools)),
            "median": float(np.median([len(pool) for pool in pools])),
        },
        "account_trades": {
            **tables(taken),
            "worst_slot": float(slot[0]) if len(slot) else 0.0,
            "mean_of_worst_3": float(slot[:3].mean()) if len(slot) else 0.0,
            "largest_stock_leg_loss_dollars": float(min(dollars, default=0.0)),
            "open_across_2018-06-15": [
                m.symbols[sh.sym]
                for sh in base["shorts"]
                if sh.n < dividend <= (end if sh.x is None else sh.x)
            ],
            "bars_ended": [ended_note(m, sigs, sh) for sh in base["shorts"] if sh.ended],
        },
        "all_signals": {
            **tables(everyone),
            "unfilled": int((~sold).sum()),
            "cover_after_the_window": int(sold.sum() - filled.sum()),
            "with_yearly_repeats_kept": yearly_repeats_kept(m, sigs, hold, end, start),
        },
        "without_best_trades": trimmed_comparison(table),
        "borrow_fee": {
            "account_excess_by_fee": {f"{f:.0%}": by_fee[f] for f in FEES},
            "all_signals_mean_by_fee": {f"{f:.0%}": mean_a - mean_b * f for f in FEES},
            "break_even_all_signals": mean_a / mean_b,
            "break_even_account": eng._zero_fee(by_fee),
        },
        "bars_end_cover": attacks,
        "worst_drop": _worst_drop(base["curve"]),
        "spy_worst_drop": _worst_drop(base["benchmark_curve"]),
        "placebo_excess": placebo.tolist(),
    }


def marks(row: dict[str, Any]) -> dict[str, bool]:
    """The card's ``extra_ok`` conditions (the judged window's; in tuning they are reported)."""
    everything = row["all_signals"]["all"]
    return {
        "29+ trades": row["trades"] >= MIN_JUDGE_TRADES,
        "mean all-signal net slot return >= 2%": everything.get("mean", 0.0) >= MIN_NET,
        "mean matched excess > 0": everything.get("mean_matched_excess", 0.0) > 0,
        "above the placebo median without the best three": row["without_best_trades"]["ok"],
        "account excess > 0 at a 5% borrow fee": bool(
            row["borrow_fee"]["account_excess_by_fee"]["5%"] > 0
        ),
    }


def eligible(row: dict[str, Any]) -> bool:
    return row["trades"] >= MIN_TUNE_TRADES and row["all_signals"]["all"].get("mean", 0.0) > 0


def details(m: Market, hold: int, start: int, end: int) -> dict[str, Any]:
    """The by-year table, the paired histories and the trade list of the chosen variant."""
    sigs = base_order(m, start, end)
    base = eng.run_account(m, sigs, hold, start, end, curve=True)
    curve, bench = base["curve"], base["benchmark_curve"]
    by_year = []
    for year in sorted({day[:4] for day in m.dates[start : end + 1]}):
        inside = [t - start for t in range(start, end + 1) if m.dates[t][:4] == year]
        first, last = max(inside[0] - 1, 0), inside[-1]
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

    paired, plain = [], signals(m, start, end)
    for seed in eng.PAIRED_SEEDS:
        rng = np.random.default_rng(seed)
        us = rng.uniform(*eng.U_RANGE, len(plain))
        missed = rng.random(len(plain)) < eng.MISSED
        ranks = rng.random(len(plain))
        kept = [i for i in range(len(plain)) if not missed[i]]
        drawn = ranked([plain[i]._replace(u=float(us[i])) for i in kept], ranks[kept])
        pools, _ = placebo_pools(m, drawn)
        rule = eng.run_account(m, drawn, hold, start, end)["excess"]
        other = eng.run_account(
            m, drawn, hold, start, end, pools=pools, draws=rng.random(len(drawn))
        )["excess"]
        paired.append({"seed": seed, "excess": rule, "placebo_excess": other})
    excess = [row["excess"] for row in paired]

    trades = []
    for sh in base["shorts"]:
        row, cut = eng._trade_row(m, sigs, sh, end), sigs[sh.i].cut
        for name in ("company_number", "accessions", "days_since_first_425"):  # the S-4 card's
            del row[name]
        row["signal_time"] = "the close of the ex-date (signal_day): tradable the next session"
        row |= {k: cut[k] for k in ("a2", "a1", "amt", "s1", "step", "raw_close", "dv")}
        trades.append(row)
    # A spin-off reads as a fall, a false gain for a short: listed for every filled signal.
    singles = alone(m, sigs, hold, end)
    falls = [(sh, eng._moves(m, sh, end)) for sh in singles]
    return {
        "by_year": by_year,
        "paired_histories": {
            "draw": "u uniform on 0.3% to 0.7% a trade, a random 10% of signals missed and the "
            "ranks of same-session signals, numpy default_rng(seed), seeds 0 to 39; the placebo "
            "history shares all three",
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
            f"{row['symbol']} {row['company']} {row['largest_day_fall']:+.1%}"
            for row in trades
            if row["largest_day_fall"] <= eng.BIG_FALL
        ],
        "all_signals_one_day_falls_of_20pct_or_more": [
            f"{m.symbols[sh.sym]} {m.dates[sh.r + 1 + int(moves.argmin())]} {moves.min():+.1%}"
            for sh, moves in falls
            if moves.min() <= eng.BIG_FALL
        ],
        "all_signals_bars_ended": [ended_note(m, sigs, sh) for sh in singles if sh.ended],
        "trade_list": trades,
    }


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def selfcheck() -> None:
    """The engine's own checks (a flat slot loses exactly its costs, a stock up 10% loses 10%
    more, the fills, the bars-end cover), then the payment reader, the trim and the ranking."""
    eng.selfcheck()

    def cuts_of(amounts: list[float], split_at: int | None = None, reuse: bool = False) -> list:
        """A $50 stock paying ``amounts`` every 63 bars; its bars as the file would hold them."""
        n = 63 * (len(amounts) + 1)
        days = [d for d in (date(2016, 1, 4) + timedelta(days=i) for i in range(2 * n))]
        days = [d.isoformat() for d in days if d.weekday() < 5][:n]
        factor = np.ones(n)  # adjusted / raw
        for k, amount in enumerate(amounts):
            factor[: 63 * (k + 1)] *= 1 - amount / 50
        raw = np.full(n, 50.0)
        if split_at is not None:
            raw[split_at:] /= 2
            factor[:split_at] /= 2
        owner = np.where(np.arange(n) < 63 * 3, "X#0", "X#1") if reuse else np.full(n, "X#0")
        close = raw * factor
        frame = measures(
            pl.DataFrame(
                {"symbol": "X", "security": owner, "date": days, "kind": "common", "low": close}
                | {"close": close, "raw_close": raw, "volume": 1e6}
            )
        ).with_columns(big_before_file="big_before")
        return raw_cuts(frame, "2099-01-01")

    (cut,) = cuts_of([0.5, 0.5, 0.5, 0.25, 0.25])
    assert abs(cut["amt"] / cut["a1"] - 0.5) < 0.02 and not cut["failed"]
    assert not cuts_of([0.5, 0.5, 0.5, 0.36]) and not cuts_of([0.5, 0.3, 0.2])
    assert not cuts_of([0.5] * 5, split_at=200), "a split read as a cut"
    assert not cuts_of([0.5, 0.5, 0.25], reuse=True), "a cut across two companies"
    (cut,) = cuts_of([0.5, 0.5, 2.0, 0.5, 0.5, 0.25])
    assert cut["failed"][0].startswith("a step of 3%"), "a special within 250 bars"
    assert abs(without_best(np.array([5.0, 1, 9, 2, 7])) - 1.5) < 1e-12
    pair = [Signal(r, s, "", 0.0, 1, 1, {}, "") for r, s in ((2, 0), (2, 1), (1, 2))]
    assert [g.sym for g in ranked(pair, [0.9, 0.1, 0.99])] == [2, 1, 0]


def _describe(cut: dict[str, Any]) -> str:
    return (
        f"{cut['date']} {cut['symbol']:<6} {(cut['name'] or '')[:38]:<38} a2 {cut['a2']:.4f} a1 "
        f"{cut['a1']:.4f} amt {cut['amt']:.4f} ({cut['amt'] / cut['a1'] - 1:+.0%}) steps "
        f"{cut['s1']:.4f} > {cut['step']:.4f} raw {cut['raw_close']:.2f} dv "
        f"${(cut['dv'] or 0) / 1e6:.0f}m bars {cut['nbar']}"
    )


def repair_effect(m: Market, start: int, end: int) -> dict[str, list[str]]:
    with_it, without = (
        {f"{c['symbol']} {c['date']}" for c in in_window(m, start, end, cuts) if not c["failed"]}
        for cuts in (m.cuts, m.cuts_unrepaired)
    )
    return {"added": sorted(with_it - without), "removed": sorted(without - with_it)}


def checks(trial: Trial) -> None:
    """The card's checks before tuning: counts, names and fills only; no return is printed."""
    lines = ["# dividend_cut_short: checks before tuning", "", "No return is read here.", ""]
    m = load(trial)
    start, end = _window(m, date(2016, 1, 1), trial.visible_end)
    sigs = signals(m, start, end)
    order = base_order(m, start, end)
    by_year = eng._by_year(g.filed[:4] for g in sigs)
    lines += ["## 1. Counts", ""]
    lines += [f"- {k}: {v}" for k, v in funnel(m, start, end, m.cuts).items()]
    lines.append(f"- signals by year {by_year} (card: 5, 9, 11, 14)")
    for hold in VARIANTS.values():
        out = eng.run_account(m, order, hold, start, end)
        lines.append(
            f"- hold {hold}: orders {out['orders']}, filled {out['trades']} "
            f"{eng._by_year(m.dates[sh.n][:4] for sh in out['shorts'])}, skipped "
            f"{out['skipped']}, open at the end {out['open_at_end']}, bars ended "
            f"{out['bars_ended']}"
        )
    pools, fallback = placebo_pools(m, sigs)
    whole, sizes = [len(m.cells(g.r)[0]) for g in sigs], [len(pool) for pool in pools]
    lines += [
        f"- placebo pool on signal days: median {np.median(whole):.0f}, smallest {min(whole)}; "
        f"the signal's cell: median {np.median(sizes):.0f}, smallest {min(sizes)}; fallbacks "
        f"{fallback}",
        f"- signals by return fifth {eng._by_year(g.q for g in sigs)}, by volatility fifth "
        f"{eng._by_year(g.vq for g in sigs)}",
        "",
        "## 2. The repair",
        "",
        f"- {len(m.repairs)} factors changed (49 expected), {m.factor_steps_left} unconfirmed left",
        f"- raw cuts without the repair {len(m.cuts_unrepaired)}; signals the repair added or "
        f"removed: {repair_effect(m, start, end)}",
        "",
        "## 3. The tuning list by name (the audit adds the headlines)",
        "",
    ]
    lines += [f"- {_describe(g.cut)}" for g in sigs]
    lines += ["", "Dropped raw cuts that pass the price and dollar-volume tests:", ""]
    lines += [
        f"- {_describe(cut)}: {'; '.join(cut['failed'])}"
        for cut in m.cuts
        if cut["failed"] and not cut["failed"][0].startswith("under")
    ]
    lines += ["", "## 4. Engine self-checks", "", "- passed (asserts, run before every stage)"]
    lines += ["", "## 5. Ten fills", ""]
    for g in random.Random(SEED).sample(sigs, 10):
        s, n = g.sym, g.r + 1
        shares = floor(eng.SLOT_FRAC * eng.ACCOUNT / m.rc[s, g.r])
        filled, price, at_open = eng.sell(m, s, g.r, shares, g.u)
        lines.append(
            f"- {m.symbols[s]} r {m.dates[g.r]} close {m.c[s, g.r]:.4f} limit "
            f"{eng.LIMIT_MULT * m.c[s, g.r]:.4f} u {g.u:.5f} | {m.dates[n]} open "
            f"{m.o[s, n]:.4f} high {m.h[s, n]:.4f} volume {m.v[s, n]:,.0f} | {filled} of {shares} "
            f"at {price:.4f} ({'open less u' if at_open else 'limit'}; open x (1 - u) = "
            f"{m.o[s, n] * (1 - g.u):.4f})"
        )
    lines += [
        "",
        "## 6. The data cut",
        "",
        f"- newest dates read {m.notes['newest']}; visible end {trial.visible_end}",
        f"- windows by security: asserted in load; {m.notes['tickers of more than one security']} "
        "tickers here belong to more than one security",
    ]
    assert m.newest <= trial.visible_end.isoformat()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "checks.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    if abs(len(sigs) - CARD_SIGNALS) > 3:
        raise SystemExit(f"{len(sigs)} signals against the card's {CARD_SIGNALS}: stop and report")


def _line(number: int, row: dict[str, Any]) -> str:
    everything, fees = row["all_signals"]["all"], row["borrow_fee"]
    return (
        f"variant {number} hold {row['hold']}: signals {row['signals']}, trades {row['trades']}, "
        f"net {row['net_return']:+.2%}, SPY {row['spy_return']:+.2%}, excess {row['excess']:+.2f} "
        f"pts/yr, ahead of {row['placebo_share']:.1%} of placebos (median "
        f"{row['placebo_excess_median']:+.2f}) | all signals n {everything['n']}, mean "
        f"{everything['mean']:+.2%}, median {everything['median']:+.2%}, without the best 3 "
        f"{everything['mean_without_best_3']:+.2%}, matched "
        f"{everything['mean_matched_excess']:+.2%}, t {everything['t_by_month']:+.1f} | at a 5% "
        f"fee {fees['account_excess_by_fee']['5%']:+.2f}, break-even fee "
        f"{fees['break_even_all_signals']:.1%} | eligible {row['eligible']}"
    )


def tune(trial: Trial) -> None:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(f"{trial.name} is past tuning (state {trial.state})")
    if not (OUT / "checks.md").exists():
        raise SystemExit("run checks first (card, Checks before tuning)")
    began = time.time()
    m = load(trial)
    assert m.newest <= dev_end.isoformat(), f"tuning read {m.newest}, after {dev_end}"
    assert not m.factor_steps_left, f"{m.factor_steps_left} factor steps left unconfirmed"
    start, end = _window(m, date(2016, 1, 1), dev_end)
    assert abs(len(signals(m, start, end)) - CARD_SIGNALS) <= 3, "not the card's rule"
    rows = {}
    for number, hold in VARIANTS.items():
        rows[number] = row = {"variant": number, **evaluate(m, hold, start, end)}
        row["eligible"] = eligible(row)
        everything = row["all_signals"]["all"]
        trial.tune(
            variant(number),
            note=f"variant {number}: {row['trades']} trades, excess {row['excess']:+.2f} pts/yr, "
            f"ahead of {row['placebo_share']:.1%} of placebos, mean all-signal net slot return "
            f"{everything['mean']:+.2%}, matched excess {everything['mean_matched_excess']:+.2%}",
        )
        print(_line(number, row), flush=True)
    chosen = choose(rows)
    gated = gate(rows[chosen]) if chosen else {"a variant is eligible": False}
    met = all(gated.values())
    _write(
        "tune.json",
        {
            "trial": NAME,
            "newest_date_read": m.newest,
            "funnel": funnel(m, start, end, m.cuts),
            "factor_repairs": len(m.repairs),
            "fill_distance": f"one u a signal, uniform on 0.3% to 0.7%, random.Random({SEED}), in "
            "the order of entry session and symbol; a second generator of that seed ranks "
            "same-session signals",
            "spy_dividends": "the SPY file lacks the dividends of 2016-03-18 and 2018-06-15; not "
            "put back (card): against the rule for pair shares open across 2018-06-15, tuning "
            "years only; see account_trades.open_across_2018-06-15",
            "chosen_variant": chosen,
            "chosen_params": variant(chosen) if chosen else None,
            "gate": gated,
            "gate_met": met,
            # the judged window's conditions on the tuning years: reported, not part of the gate
            "pass_mark_conditions_on_tuning_years": marks(rows[chosen]) if chosen else None,
            "variants": list(rows.values()),
            "chosen_details": details(m, VARIANTS[chosen], start, end) if chosen else None,
            "seconds": round(time.time() - began),
        },
    )
    print(f"chosen variant {chosen}; gate {gated}: {'met' if met else 'NOT met: ended in tuning'}")


def list_events(m: Market, start: int, end: int) -> None:
    """The judged signals by name, written and printed before any return is computed."""
    found = in_window(m, start, end, m.cuts)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "events_2020_25.csv").open("w", newline="") as handle:
        out = csv.writer(handle)
        columns = ["name", "symbol", "date", "a2", "a1", "amt"]
        rest = ["s1", "step", "raw_close", "dv", "nbar"]
        out.writerow([*columns, "cut_pct", *rest, "dropped_by"])
        for cut in sorted(found, key=lambda cut: bool(cut["failed"])):  # the signals first
            cut_pct = round(100 * (1 - cut["amt"] / cut["a1"]), 1)
            out.writerow(
                [cut[k] for k in columns]
                + [cut_pct]
                + [cut[k] for k in rest]
                + ["; ".join(cut["failed"])]
            )
    print("signals:")
    for cut in found:
        if not cut["failed"]:
            print(" ", _describe(cut))
    print("raw cuts dropped:")
    for cut in found:
        if cut["failed"]:
            print(" ", _describe(cut), "|", "; ".join(cut["failed"]))
    print("funnel", funnel(m, start, end, m.cuts))
    print("signals the repair added or removed", repair_effect(m, start, end))
    print(
        "signals by entry month",
        eng._by_year(m.dates[g.r + 1][:7] for g in signals(m, start, end)),
        flush=True,
    )


def judge(trial: Trial) -> None:
    tuned = json.loads((OUT / "tune.json").read_text())
    if not tuned["gate_met"]:
        raise SystemExit("the tuning gate is not met: the trial ended in tuning, nothing is frozen")
    number = tuned["chosen_variant"]
    if trial.state == "open":  # a run that died after its freeze: the same block
        first, last = trial.open_window
    else:
        first, last = trial.freeze(variant(number))
    m = load(trial)
    assert m.newest <= last.isoformat(), f"judging read {m.newest}, after {last}"
    start, end = _window(m, first, last)
    list_events(m, start, end)
    row = evaluate(m, VARIANTS[number], start, end)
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
        # the verdict must say so when a dearer bars-end cover puts the share across a mark
        "bars_end_cover_crosses_a_mark": any(
            eng._tier(attack["placebo_share"]) != eng._tier(row["placebo_share"])
            for attack in row["bars_end_cover"].values()
        ),
        "factor_steps_left": m.factor_steps_left,
        "factor_repairs": len(m.repairs),
        "repair_effect_on_signals": repair_effect(m, start, end),
        "funnel": funnel(m, start, end, m.cuts),
        **row,
        **details(m, VARIANTS[number], start, end),
    }
    _write("judge.json", payload)  # before the record, so a failed write leaves the block open
    payload["result"] = result = trial.record(
        params=variant(number),
        excess=row["excess"],
        placebo_share=row["placebo_share"],
        extra_ok=extra_ok,
        note=f"variant {number}: {row['trades']} trades, mean all-signal net slot return "
        f"{row['all_signals']['all'].get('mean', 0.0):+.2%}, extra {extra}",
    )
    _write("judge.json", payload)
    print(_line(number, row | {"eligible": "n/a"}))
    print(f"{result}: extra_ok {extra_ok} {extra}")


def open_trial() -> Trial:
    try:
        return Trial(NAME, common.LEDGER)
    except ValueError:
        return Trial.register(
            NAME,
            common.LEDGER,
            question=QUESTION,
            benchmark="SPY",
            pass_mark=PASS_MARK,
            protocol="recent",
            max_variants=MAX_VARIANTS,
        )


if __name__ == "__main__":
    stages = {"checks": checks, "tune": tune, "judge": judge}
    stage = stages.get(sys.argv[1] if len(sys.argv) == 2 else "")
    if stage is None:
        raise SystemExit("usage: python -m trials.dividend_cut_short.run checks|tune|judge")
    selfcheck()
    stage(open_trial())
