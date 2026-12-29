"""tender_buyback_return_long: buy a liquid common stock at the open of the first session on or
after the eleventh business day after the expiry date printed in its own tender offer document, paid
for by selling SPY of equal size, and sell it at the close ten sessions later.

The rule, its two tuning variants, the selection rule, the checks, the tuning gate and the pass
mark are fixed in ``card.md`` (written 2026-12-26 before any run); this script implements that card
and nothing else. Backtest only: nothing is sent to any account.

The offer list, its visible-end guard, tests 1 to 5, the repaired prices, the placebo pool and the
extension pattern are ``trials/tender_expiry_short/run.py``'s (card 18), imported unchanged; the
signal summary, trimmed comparison and ranking are ``trials/dividend_cut_short``'s; the exit path is
the S-4 card's; the selection rule and gate are ``trials/private_placement_notice_short``'s.
Written here is what differs: the entry day, the liquidity tests read on the session before it, the
long account (card 18's pair book with the sign turned), the placebo's match, the SPY dividend
patch, the reports, the marks and the seed.

Rule (default): an offer that passes card 18's tests 1 to 5; e = the first session on or after the
eleventh business day after its original expiry date, q = e - 1; a bar on q at $5 or more, 61 bars,
$10 million a day over 60 bars through q. On e: a buy limit at 1.03 x the close of q for 20% of the
account, five slots, one position a company, paid for by selling SPY at its open; sold at the close
of e + 10 back into SPY. 10 bps a side on both legs, the purchase 0.3% to 0.7% over the open.
$15,000, whole shares, no stop. Variants: hold 10 (default), 5.

Pass mark: 2020-25 net of costs: account excess over SPY > 0 on both benchmark readings; beats 90%
of 200 placebo accounts of same-day longs matched on prior 10-session return and 60-session
volatility fifths = pass, 70% = shadow candidate; needs 18+ trades, mean all-signal net slot return
(the stock less SPY) >= 1% an event and above its matched placebo longs, and above the placebo
median with the best three trades removed from both.

Tuning gate: the chosen variant on 2016-19 must have account excess > 0, beat 70% of its 200 placebo
accounts and have a mean all-signal net slot return > 0, or the trial ends in tuning and 2020-25 is
never read.

    uv run python -m trials.tender_buyback_return_long.run checks   (checks.md; reads no return)
    uv run python -m trials.tender_buyback_return_long.run tune
    uv run python -m trials.tender_buyback_return_long.run judge
"""

from __future__ import annotations

import csv
import json
import random
import re
import sys
import time
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from heapq import heappop, heappush
from math import ceil, floor, inf
from statistics import median
from types import SimpleNamespace
from typing import Any

import numpy as np
import polars as pl

from quant_research.backtesting.limit_fills import COST_PER_SIDE, buy_limit_fill
from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common
from trials.acquirer_s4_registration_short import run as eng
from trials.dividend_cut_short.run import (
    BEST,
    Signal,  # its ``r`` is this card's q; its ``cut`` holds the row of the offer list
    ended_note,
    ranked,
    summary,
    trimmed_comparison,
)
from trials.first_13g_infrequent_filer.run import _carry, _epoch, fifth
from trials.insider_cluster_thin.run import _window, _worst_drop
from trials.private_placement_notice_short.run import choose, gate
from trials.tender_expiry_short import run as t18

NAME = "tender-buyback-return-long"
OUT = common.OUT / "tender_buyback_return_long"
QUESTION = (
    "Does buying a liquid common stock at the open of the first session on or after the eleventh "
    "business day after the expiry date printed in its company's own tender offer document, paid "
    "for by selling SPY of equal size, and selling it at the close ten sessions later, earn more "
    "than SPY alone and more than the same purchase of random liquid common stocks of the same "
    "prior 10-session return and volatility on the same days, after trading costs, on a $15,000 "
    "account? Backtest only; nothing is sent to any account."
)
PASS_MARK = (
    "2020-25 net of costs: account (SPY, with up to five 20% slots bought out of it) excess over "
    "SPY > 0 on both benchmark readings; beats 90% of 200 placebo accounts of same-day longs in "
    "liquid common stocks with no tender offer of their own, matched on prior 10-session return "
    "and 60-session volatility fifths = pass, 70% = shadow candidate; needs 18+ trades, mean "
    "all-signal net slot return (the stock less SPY) >= 1% an event and above its matched placebo "
    "longs, and above the placebo median with the best three trades removed from both"
)
MAX_VARIANTS = 2
ACCOUNT = eng.ACCOUNT
VARIANTS = {1: 10, 2: 5}  # the hold in sessions; nothing else varies
SLOTS, SLOT_FRAC, LIMIT_MULT = 5, 0.20, 1.03
PARAMS: dict[str, Any] = {"slots": SLOTS, "slot_frac": SLOT_FRAC, "limit_mult": LIMIT_MULT}
MIN_TUNE_TRADES, MIN_JUDGE_TRADES = 13, 18
MIN_NET = 0.01  # the absolute mark: mean net slot return an event
SEED = 2026122619
CARD_SIGNALS = 27  # the card's count on 2016-19; more than 2 away means a different rule
BAR_DAYS = 11  # business days after the expiry: the first on which the company may buy again
LOOKBACK = 10  # sessions of the prior return the placebo is matched on
PATH = 15  # sessions after e in the reported path
HAIRCUT = 0.30  # the bars-end sale at the last close less this much, as an attack
BIG_MOVE = 0.20
# The SPY file lacks these two dividends (ex-date: the yield, from the card).
MISSING_DIVIDENDS = {"2016-03-18": 0.0051, "2018-06-15": 0.0045}

NO_SESSION = "entry session after the visible end"
NO_BAR, LOW_PRICE = "no bar on q", "under $5 on q"
YOUNG, THIN = "under 61 bars on q", "under $10 million a day on q"
REPEAT = "same stock and entry session as an earlier filing"


def variant(number: int) -> dict[str, Any]:
    return {"hold": VARIANTS[number]} | PARAMS


# The calendar of 17 CFR 240.13e-4(a)(3)


def _nth(year: int, month: int, weekday: int, k: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (k - 1))


def federal_holidays(year: int) -> set[date]:
    """The holidays of 5 U.S.C. 6103 as observed (Saturday: the Friday before; Sunday: the Monday
    after). No Inauguration Day and no closing by executive order."""
    fixed = [date(year, 1, 1), date(year, 7, 4), date(year, 11, 11), date(year, 12, 25)]
    fixed.append(date(year + 1, 1, 1))  # a Saturday New Year is observed on 31 December
    if year >= 2021:
        fixed.append(date(year, 6, 19))
    shift = {5: -1, 6: 1}
    observed = {d + timedelta(days=shift.get(d.weekday(), 0)) for d in fixed}
    return {d for d in observed if d.year == year} | {
        _nth(year, 1, 0, 3),
        _nth(year, 2, 0, 3),
        _nth(year, 6, 0, 1) - timedelta(days=7),  # the last Monday of May
        _nth(year, 9, 0, 1),
        _nth(year, 10, 0, 2),
        _nth(year, 11, 3, 4),
    }


def business_day_after(day: str, count: int) -> str:
    d = date.fromisoformat(day)
    while count:
        d += timedelta(days=1)
        count -= d.weekday() < 5 and d not in federal_holidays(d.year)
    return d.isoformat()


# Data


@dataclass
class Market(t18.Market):
    """Card 18's grid with the day's low, and SPY with its two missing dividends put back."""

    lo: np.ndarray = field(default_factory=lambda: np.zeros(0))
    plain_spy: tuple[np.ndarray, np.ndarray] = field(default=(np.zeros(0), np.zeros(0)))


def patched(dates: list[str], prices: np.ndarray) -> np.ndarray:
    out = prices.copy()
    for day, paid in MISSING_DIVIDENDS.items():
        out[bisect_left(dates, day) :] /= 1 - paid
    return out


def event_failed(row: dict[str, Any]) -> str | None:
    """Card 18's tests 1 to 5 on an offer; its later tests, read on r, are switched off."""
    return t18.failed(row | {"raw_close": inf, "nbar": sys.maxsize, "dv": inf, "price_test": False})


def load(trial: Trial) -> Market:
    base = t18.load(trial)
    dates = base.dates
    # Card 18's grid has no low. Its rows are the securities in sorted order; the repair scales a
    # bar's four prices alike, so the repaired low is the repaired close x the file's low / close.
    raw = common.bars(trial)
    index = {security: i for i, security in enumerate(sorted(raw["security"].unique()))}
    assert len(index) == len(base.symbols)
    si = raw["security"].replace_strict(index, return_dtype=pl.Int64).to_numpy()
    at = {day: i for i, day in enumerate(dates)}
    ti = raw["date"].replace_strict(at, return_dtype=pl.Int64).to_numpy()
    assert (np.array(base.symbols)[si] == raw["symbol"].to_numpy()).all(), "rows out of step"
    lo = np.full(base.c.shape, np.nan)
    lo[si, ti] = base.c[si, ti] * (raw["low"] / raw["close"]).to_numpy()
    m = Market(**vars(base), lo=lo, plain_spy=(base.spy_o, base.spy_c))
    m.spy_o, m.spy_c = patched(dates, base.spy_o), patched(dates, base.spy_c)

    trail = json.loads((t18.TENDER / "amendments.json").read_text())  # looked up for m.rows only
    bars_so_far = np.cumsum(m.has, axis=1)  # a row is one security, so never across companies
    seen: set[tuple[int, int]] = set()
    for row in sorted(m.rows, key=lambda row: (row["day"], row["accession"])):  # filed first
        row["b"] = business_day_after(row["expiry"], BAR_DAYS)
        row["e"] = e = bisect_left(dates, row["b"])
        row["why"] = event_failed(row)
        if row["why"]:
            continue
        s, q = row["sym"], e - 1
        row["dutch"] = row["low"] < row["high"]
        if e >= len(dates):
            row["why"] = NO_SESSION
            continue
        row["raw_q"] = float(m.rc[s, q]) if q >= 0 and m.has[s, q] else None
        row["dv_q"] = float(m.dv[s, q]) if q >= 0 else np.nan
        if row["raw_q"] is None:
            row["why"] = NO_BAR
        elif row["raw_q"] < eng.MIN_PRICE:
            row["why"] = LOW_PRICE
        elif bars_so_far[s, q] <= eng.BARS:
            row["why"] = YOUNG
        elif not row["dv_q"] >= eng.MIN_DV:
            row["why"] = THIN
        elif (s, e) in seen:
            row["why"] = REPEAT
        if row["why"]:
            continue
        seen.add((s, e))
        r = row["r"]
        row["fell"] = bool(m.c[s, q] / m.c[s, r] < m.spy_c[q] / m.spy_c[r])
        row["same_session"] = e == row["n"] + 10  # the look's entry: the eleventh session after E
        row["extension"], row["extension_note"] = t18.extension(row, trail)
    signals_ = [row for row in m.rows if row["why"] is None]
    assert all(dates[row["e"]] <= trial.visible_end.isoformat() for row in signals_)
    assert all(row["expiry"] < row["b"] <= dates[row["e"]] for row in signals_)
    return m


def in_window(m: Market, start: int, end: int) -> list[dict[str, Any]]:
    """An offer belongs to the window that holds its entry session; one whose entry session is past
    the data (counted, never a signal) is shown with the last window."""
    assert end == len(m.dates) - 1
    return [row for row in m.rows if row["e"] >= start]


def funnel(m: Market, start: int, end: int) -> dict[str, int]:
    found = in_window(m, start, end)
    dropped = Counter(row["why"] for row in found if row["why"])
    return {
        "offers with an expiry date": len(found),
        **{f"- {name}": count for name, count in dropped.most_common()},
        "signals": sum(row["why"] is None for row in found),
    }


def cells(m: Market, q: int) -> tuple[np.ndarray, ...]:
    """The session's placebo pool (card 18's, with a bar 10 sessions earlier), each member's fifth
    of the prior 10-session return and of the 60-bar volatility, and the two sorted measures."""
    members = np.flatnonzero(m.pool[:, q] & m.has[:, q - LOOKBACK])
    p, v = m.c[members, q] / m.c[members, q - LOOKBACK] - 1, m.v60[members, q]
    ps, vs = np.sort(p), np.sort(v)
    return members, fifth(ps, p), fifth(vs, v), ps, vs


def signals(m: Market, start: int, end: int) -> list[Signal]:
    """The window's signals in the order of entry session and symbol, each with its fill distance
    drawn in that order. ``base_order`` puts them in trading order."""
    rng, out = random.Random(SEED), []
    kept = [row for row in in_window(m, start, end) if row["why"] is None]
    for row in sorted(kept, key=lambda row: (row["e"], row["ticker"])):
        s, q = row["sym"], row["e"] - 1
        _, _, _, ps, vs = cells(m, q)
        row["p10"] = float(m.c[s, q] / m.lc[s, q - LOOKBACK] - 1)
        p5, v5 = int(fifth(ps, row["p10"])), int(fifth(vs, m.v60[s, q]))
        u, names = rng.uniform(*eng.U_RANGE), (row["accession"],)
        out.append(Signal(q, s, row["expiry"], u, p5, v5, row, row["company"], accessions=names))
    return out


def base_order(m: Market, start: int, end: int) -> list[Signal]:
    sigs, rng = signals(m, start, end), random.Random(SEED)
    return ranked(sigs, [rng.random() for _ in sigs])


def placebo_pools(m: Market, sigs: list[Signal]) -> tuple[list[np.ndarray], int]:
    """For each signal the securities a placebo may draw: the pool of q in the signal's return and
    volatility fifths. Returns them and how many fell back to the return fifth alone."""
    pools, fallback = [], 0
    for g in sigs:
        members, p5, v5, _, _ = cells(m, g.r)
        free = ~np.isin(members, [o.sym for o in sigs if o.r == g.r])
        cell = members[free & (p5 == g.q) & (v5 == g.vq)]
        if len(cell) < eng.MIN_CELL:
            cell = members[free & (p5 == g.q)]
            fallback += 1
        pools.append(cell)
    return pools, fallback


# Engine


@dataclass
class Long:
    """One filled purchase. Prices are adjusted; a share is worth ``ratio`` adjusted shares, so the
    count is in the raw shares of session ``r`` (the card's q)."""

    i: int  # the signal it trades or shadows
    sym: int
    r: int
    shares: int
    ratio: float
    paid: float  # before the 10 bps
    at_open: bool
    x: int | None  # exit session; None: still held at the window's end
    sale: float  # price received, before the 10 bps (window's end: the last close)
    ended: bool  # sold because the bars ended
    u: float

    @property
    def e(self) -> int:
        return self.r + 1

    @property
    def value(self) -> float:
        return self.shares * self.ratio * self.paid


def buy(m: Any, s: int, q: int, shares: int, u: float) -> tuple[int, float, bool]:
    """(shares bought, price paid, filled at the open) for the limit resting on session q + 1 at
    1.03 x the close of q; (0, 0.0, False) when nothing fills."""
    e = q + 1
    if not m.has[s, e]:
        return 0, 0.0, False
    limit, opened = LIMIT_MULT * m.c[s, q], float(m.o[s, e])
    filled, price = buy_limit_fill(
        limit, open=opened, low=float(m.lo[s, e]), volume=float(m.v[s, e]), shares=shares
    )
    if filled and opened <= limit:  # the open plus the fill distance, never more than the limit
        return filled, min(opened * (1 + u), limit), True
    return filled, price, False


def long(
    m: Any, i: int, s: int, q: int, shares: int, u: float, hold: int, end: int, haircut: float
) -> Long | None:
    filled, paid, at_open = buy(m, s, q, shares, u)
    if not filled:
        return None
    x, last, _, ended = eng.path(m, s, q + 1, hold, end)
    sale = last * (1 - haircut if ended else 1.0)
    return Long(i, s, q, filled, m.rc[s, q] / m.c[s, q], paid, at_open, x, sale, ended, u)


def slot_return(m: Any, pos: Long) -> tuple[float, float]:
    """(net slot return, before costs) of a sold position: the stock from the price paid (before
    costs: the open) to its sale, less SPY from its open on e to its close on x, less 4 x 10 bps."""
    spy = m.spy_c[pos.x] / m.spy_o[pos.e] - 1
    opened = m.o[pos.sym, pos.e] if pos.at_open else pos.paid
    net = pos.sale / pos.paid - 1 - spy - 4 * COST_PER_SIDE
    return float(net), float(pos.sale / opened - 1 - spy)


def run_account(
    m: Any,
    sigs: list[Signal],
    hold: int,
    start: int,
    end: int,
    *,
    haircut: float = 0.0,
    pools: list[np.ndarray] | None = None,
    draws: np.ndarray | None = None,
    curve: bool = False,
) -> dict[str, Any]:
    """The account from the close of ``start`` to the close of ``end``; with ``pools`` it buys a
    drawn stock in place of each signal's. A position's fill and exit depend only on its own bars
    once its size is set, so each is simulated when its order is placed and its cash is booked on
    the entry and exit sessions; sizing and slots read nothing after session q. The SPY held is
    ``base`` less ``given``, the shares given up for the open positions, reset to their entry cost
    at each entry and sale. An entry on ``start`` itself trades at that session's open as any other,
    so its slot adds the same amount to the account's excess."""
    cost = COST_PER_SIDE
    base = floor(ACCOUNT / m.spy_c[start])  # as the benchmark: no cost on the first purchase
    idle = cash = ACCOUNT - base * m.spy_c[start]
    bench_shares = base
    given, entry_cost, trimmed = 0, 0.0, 0
    due: list[tuple[int, int, int, Long]] = []  # (session, 0 buy at the open / 1 sell, ...)
    steps = [(start, cash, base)]
    active: list[Long] = []
    trades: list[Long] = []
    skipped: Counter[str] = Counter()

    def settle(upto: int) -> None:
        """Book every purchase and sale through the close of session ``upto``."""
        nonlocal cash, base, given, entry_cost, trimmed
        while due and due[0][0] <= upto:
            t, selling, _, pos = heappop(due)
            price = float(m.spy_c[t] if selling else m.spy_o[t])
            if selling:
                cash += pos.shares * pos.ratio * pos.sale * (1 - cost)
                entry_cost -= pos.value
                want = floor(max(entry_cost, 0.0) / price + 0.5)
            else:  # never borrows: no more shares than the cash and the SPY held can pay for
                funds = cash + (base - given) * price * (1 - cost)
                most = floor(funds / (pos.paid * pos.ratio * (1 + cost)) + 1e-9)
                trimmed += most < pos.shares
                pos.shares = min(pos.shares, most)
                cash -= pos.value * (1 + cost)
                entry_cost += pos.value
                want = max(given, floor(entry_cost / price + 0.5))
            want = min(base, want)
            cash += (want - given) * price - abs(want - given) * price * cost
            given = want
            if cash < 0:
                k = ceil(-cash / (price * (1 - cost)) - 1e-9)
                base, cash = base - k, cash + k * price * (1 - cost)
            elif selling and cash >= price * (1 + cost):
                k = floor(cash / (price * (1 + cost)))
                base, cash = base + k, cash - k * price * (1 + cost)
            assert base >= given >= 0 and cash > -0.01, "the account borrowed or was short SPY"
            steps.append((t, cash, base - given))

    at_q, unfilled = -1, 0  # this session's orders that did not fill
    for i, sig in enumerate(sigs):
        q = sig.r
        settle(q)
        if q != at_q:
            at_q, unfilled = q, 0
        active = [pos for pos in active if pos.x is None or pos.x > q]
        if len(active) + unfilled >= SLOTS:  # a slot is taken when the order is placed
            skipped["no free slot"] += 1
            continue
        held = {pos.sym for pos in active}
        if pools is None:
            s = sig.sym
        else:  # the same draw as the slot-free set; a name the account holds is left out
            pool = pools[i]
            if held:
                pool = pool[~np.isin(pool, list(held))]
            s = int(pool[int(draws[i] * len(pool))]) if len(pool) else None
        if s is None or s in held:
            skipped["already held" if s is not None else "empty pool"] += 1
            continue
        stocks = sum(p.shares * p.ratio * m.lc[p.sym, q] for p in active if p.e <= q)
        shares = floor(SLOT_FRAC * (cash + (base - given) * m.spy_c[q] + stocks) / m.rc[s, q])
        if shares <= 0:
            skipped["zero shares"] += 1
            continue
        pos = long(m, i, s, q, shares, sig.u, hold, end, haircut)
        if pos is None:
            skipped["unfilled limit"] += 1
            unfilled += 1
            continue
        assert m.days[pos.e] > _epoch(sig.filed), "a purchase on or before the expiry day"
        heappush(due, (pos.e, 0, len(trades), pos))
        if pos.x is not None:
            heappush(due, (pos.x, 1, len(trades), pos))
        active.append(pos)
        trades.append(pos)
    settle(end)
    still = [pos for pos in trades if pos.x is None]
    # positions open on the last day are closed there: the close, 10 bps, and SPY bought back
    final = (
        cash
        + (base - given) * m.spy_c[end]
        + sum(p.shares * p.ratio * m.lc[p.sym, end] * (1 - cost) for p in still)
        - (given * m.spy_c[end] * cost if still else 0.0)
    )
    years = (m.days[end] - m.days[start]) / 365.25
    annual = (final / ACCOUNT) ** (1 / years) - 1
    bench = (bench_shares * m.spy_c[end] + idle) / ACCOUNT
    price_only = m.spy_c[end] / m.spy_c[start]
    out = {
        "orders": len(trades) + skipped["unfilled limit"],
        "trades": sum(pos.shares > 0 for pos in trades),
        "open_at_end": len(still),
        "bars_ended": sum(pos.ended for pos in trades),
        "orders_cut_to_what_the_account_could_pay": trimmed,
        "skipped": dict(skipped),
        "net_return": final / ACCOUNT - 1,
        "net_return_per_year": annual,
        "spy_return": bench - 1,  # the benchmark: whole shares bought at the first close
        "spy_return_per_year": bench ** (1 / years) - 1,
        "spy_price_return": price_only - 1,  # with no cash left over
        "excess": 100 * (annual - (bench ** (1 / years) - 1)),  # points a year
        "excess_over_spy_price": 100 * (annual - (price_only ** (1 / years) - 1)),
        "positions": trades,
    }
    if curve:
        equity, money, spy = np.zeros((3, end - start + 1))
        for at, cash_then, held_then in steps:  # in session order; later ones overwrite
            spy[at - start :] = held_then * m.spy_c[at : end + 1]
            money[at - start :] = cash_then
        equity[:] = spy + money
        for pos in trades:
            last = end + 1 if pos.x is None else pos.x
            equity[pos.e - start : last - start] += (
                pos.shares * pos.ratio * m.lc[pos.sym, pos.e : last]
            )
        equity[-1] = final
        out["curve"] = equity
        out["benchmark_curve"] = bench_shares * m.spy_c[start : end + 1] + idle
        out["cash_share_of_equity"] = {
            "lowest": float((money / equity).min()),
            "highest": float((money / equity).max()),
        }
        out["lowest_spy_holding"] = {
            "shares": int(min(held_then for _, _, held_then in steps)),
            "share_of_equity": float((spy / equity).min()),
        }
    return out


def _numbers(result: dict[str, Any]) -> dict[str, Any]:
    drop = ("positions", "curve", "benchmark_curve")
    return {k: v for k, v in result.items() if k not in drop}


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
    runs = [
        run_account(
            m, sigs, hold, start, end, pools=pools, draws=eng._draws(seed, len(sigs)), **how
        )
        for seed in eng.PLACEBO_SEEDS
    ]
    return np.array([run["excess"] for run in runs])


def alone(m: Market, sigs: list[Signal], hold: int, end: int) -> list[Long]:
    """Every signal that fills and is sold in the window as its own position, slots ignored."""
    found = [long(m, i, g.sym, g.r, 1, g.u, hold, end, 0.0) for i, g in enumerate(sigs)]
    return [pos for pos in found if pos is not None and pos.x is not None]


def signal_table(
    m: Market, sigs: list[Signal], hold: int, end: int, pools: list[np.ndarray], haircut: float = 0
) -> eng.Table:
    """The engine's table (every signal as its own slot, no share rounding, and the stock each of
    the 200 placebo sets drew for it); its borrow-fee columns are zero for a long."""
    done: dict[tuple[int, int], tuple[float, float]] = {}

    def one(i: int, s: int) -> tuple[float, float]:
        if (i, s) not in done:
            pos = long(m, i, s, sigs[i].r, 1, sigs[i].u, hold, end, haircut)
            sold = pos is not None and pos.x is not None
            done[i, s] = slot_return(m, pos) if sold else (np.nan, np.nan)
        return done[i, s]

    own = np.array([one(i, g.sym) for i, g in enumerate(sigs)]).reshape(len(sigs), 2)
    shape = (len(eng.PLACEBO_SEEDS), len(sigs))
    drawn, drawn_sym = np.full(shape, np.nan), np.full(shape, -1)
    for k, seed in enumerate(eng.PLACEBO_SEEDS):
        draws = eng._draws(seed, len(sigs))
        for i, pool in enumerate(pools):
            if len(pool):
                drawn_sym[k, i] = s = int(pool[int(draws[i] * len(pool))])
                drawn[k, i] = one(i, s)[0]
    month = [m.dates[g.r + 1][:7] for g in sigs]
    no_fee = np.zeros(len(sigs))
    return eng.Table(own[:, 0], no_fee, own[:, 1], month, drawn, np.zeros(shape), drawn_sym)


# Reports


def stock_path(m: Market, sigs: list[Signal], end: int) -> dict[str, Any]:
    """The stock less SPY, before costs: the fall the rule waits out, the gap it does not get, then
    from the open of e to each close through e + 15."""
    legs: dict[str, list[float]] = {}
    for g in sigs:
        s, q, r, e = g.sym, g.r, g.cut["r"], g.r + 1
        if not m.has[s, e]:
            continue
        legs.setdefault("close of r to close of q", []).append(
            m.c[s, q] / m.c[s, r] - m.spy_c[q] / m.spy_c[r]  # the two -1 cancel
        )
        legs.setdefault("close of q to open of e", []).append(
            m.o[s, e] / m.c[s, q] - m.spy_o[e] / m.spy_c[q]
        )
        for k in range(min(PATH, end - e) + 1):
            legs.setdefault(f"open of e to close of e+{k}", []).append(
                m.lc[s, e + k] / m.o[s, e] - m.spy_c[e + k] / m.spy_o[e]
            )
    return {
        name: {"n": len(x), "mean": float(np.mean(x)), "median": float(np.median(x))}
        for name, x in legs.items()
    }


def not_filled(m: Market, sigs: list[Signal], hold: int, end: int) -> list[dict[str, Any]]:
    """The signals whose order did not fill, and what each would have earned bought at the open."""
    out = []
    for g in sigs:
        if buy(m, g.sym, g.r, 1, g.u)[0]:
            continue
        s, e, net = g.sym, g.r + 1, None
        if m.has[s, e]:
            x, last, _, _ = eng.path(m, s, e, hold, end)
            if x is not None:
                paid = float(m.o[s, e]) * (1 + g.u)
                net = slot_return(m, Long(0, s, g.r, 1, 1.0, paid, True, x, last, False, g.u))[0]
        out.append(
            {
                "symbol": m.symbols[s],
                "entry_session": m.dates[e],
                "open_over_close_of_q": float(m.o[s, e] / m.c[s, g.r] - 1),
                "net_slot_return_bought_at_the_open": net,
            }
        )
    return out


def gate_figures(
    m: Market, sigs: list[Signal], hold: int, start: int, end: int, pools: list[np.ndarray]
) -> dict[str, Any]:
    base = run_account(m, sigs, hold, start, end)
    others = placebo_accounts(m, sigs, hold, start, end, pools)
    return {
        "trades": base["trades"],
        "excess": base["excess"],
        "excess_over_spy_price": base["excess_over_spy_price"],
        "placebo_share": float(np.mean(others < base["excess"])),
        "all_signals": {"all": summary(signal_table(m, sigs, hold, end, pools))},
    }


def evaluate(m: Market, hold: int, start: int, end: int) -> dict[str, Any]:
    """One hold: the base account, its 200 placebo accounts, the all-signals table and
    everything the card reports beside them."""
    sigs = base_order(m, start, end)
    pools, fallback = placebo_pools(m, sigs)
    base = run_account(m, sigs, hold, start, end, curve=True)
    placebo = placebo_accounts(m, sigs, hold, start, end, pools)
    table = signal_table(m, sigs, hold, end, pools)
    net = table.net()
    bought = np.array([buy(m, g.sym, g.r, 1, g.u)[0] > 0 for g in sigs], dtype=bool)

    def where(test: Any) -> np.ndarray:
        return np.array([test(g.cut) for g in sigs], dtype=bool)

    everyone = np.ones(len(sigs), dtype=bool)
    extended = where(lambda row: row["extension"] == "extended")
    unknown = where(lambda row: row["extension"] == "unknown")
    dutch, fell = where(lambda row: row["dutch"]), where(lambda row: row["fell"])
    same = where(lambda row: row["same_session"])
    groups = {
        "all": everyone,
        "dutch_auction": dutch,
        "fixed_price": ~dutch,
        "extended": extended,
        "not_extended": ~extended & ~unknown,
        "extension_unknown": unknown,
        "fell_against_spy_from_r_to_q": fell,
        "rose_against_spy_from_r_to_q": ~fell,
        "entered_on_the_eleventh_session": same,
        "entered_on_another_session": ~same,
    }
    entry_year = np.array([month[:4] for month in table.month], dtype=str)
    placed, sold = np.zeros((2, len(sigs)), dtype=bool)
    placed[[p.i for p in base["positions"] if p.shares]] = True
    sold[[p.i for p in base["positions"] if p.shares and p.x is not None]] = True

    def tables(keep: np.ndarray) -> dict[str, Any]:
        by_year = {}
        for year in sorted(set(entry_year.tolist())):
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

    def account_of(keep: np.ndarray) -> dict[str, Any]:
        """The account and its placebos without some of the signals (an attack, not a rule)."""
        some = [i for i in range(len(sigs)) if keep[i]]
        return gate_figures(m, [sigs[i] for i in some], hold, start, end, [pools[i] for i in some])

    moves = {p.i: eng._moves(m, p, end) for p in alone(m, sigs, hold, end)}
    jumped = np.array([i in moves and np.abs(moves[i]).max() >= BIG_MOVE for i in range(len(sigs))])
    cut = run_account(m, sigs, hold, start, end, haircut=HAIRCUT)["excess"]
    cut_others = placebo_accounts(m, sigs, hold, start, end, pools, haircut=HAIRCUT)
    slot = np.sort(net[sold])
    plain = replace(m, spy_o=m.plain_spy[0], spy_c=m.plain_spy[1])
    return {
        "hold": hold,
        "params": {"hold": hold} | PARAMS,
        "first_close": m.dates[start],
        "last_close": m.dates[end],
        "signals": len(sigs),
        **_numbers(base),
        "placebo_share": float(np.mean(placebo < base["excess"])),
        "placebo_excess_median": float(np.median(placebo)),
        "placebo_fallback_signals": fallback,
        "placebo_pool_sizes": {
            "smallest": min(map(len, pools)),
            "median": float(np.median([len(pool) for pool in pools])),
        },
        "account_trades": {
            **tables(sold),
            "worst_slot": float(slot[0]) if len(slot) else 0.0,
            "mean_of_worst_3": float(slot[:3].mean()) if len(slot) else 0.0,
            "open_across_a_missing_spy_dividend": {
                day: [
                    m.symbols[p.sym]
                    for p in base["positions"]
                    if p.e < bisect_left(m.dates, day) <= (end if p.x is None else p.x)
                ]
                for day in MISSING_DIVIDENDS
            },
        },
        "all_signals": {
            **tables(everyone),
            "unfilled": int((~bought).sum()),
            "exit_after_the_window": int(bought.sum() - (~np.isnan(net)).sum()),
        },
        "orders_that_did_not_fill": not_filled(m, sigs, hold, end),
        "stock_less_spy_path": stock_path(m, sigs, end),
        "without_best_trades": trimmed_comparison(table),
        "without_extended_offers": account_of(~extended),
        "without_extended_or_unknown_offers": account_of(~extended & ~unknown),
        "one_day_moves_of_20pct_or_more": {
            "signals": [
                f"{m.symbols[sigs[i].sym]} "
                f"{m.dates[sigs[i].r + 1 + int(np.abs(moves[i]).argmax())]}"
                f" {moves[i][np.abs(moves[i]).argmax()]:+.1%}"
                for i in np.flatnonzero(jumped).tolist()
            ],
            "result_without_them": account_of(~jumped) if jumped.any() else None,
        },
        "bars_ended_sale_30pct_lower": {
            "signals": [ended_note(m, sigs, p) for p in alone(m, sigs, hold, end) if p.ended],
            "excess": cut,
            "placebo_share": float(np.mean(cut_others < cut)),
            "all_signals_mean": summary(signal_table(m, sigs, hold, end, pools, HAIRCUT)).get(
                "mean"
            ),
        },
        "spy_dividend_patch_off": gate_figures(plain, sigs, hold, start, end, pools),
        "worst_drop": _worst_drop(base["curve"]),
        "spy_worst_drop": _worst_drop(base["benchmark_curve"]),
        "placebo_excess": placebo.tolist(),
    }


def marks(row: dict[str, Any]) -> dict[str, bool]:
    """The card's ``extra_ok`` conditions (the judged window's; in tuning they are reported)."""
    everything = row["all_signals"]["all"]
    return {
        "excess > 0 against SPY's price alone too": bool(row["excess_over_spy_price"] > 0),
        "18+ trades": row["trades"] >= MIN_JUDGE_TRADES,
        "mean all-signal net slot return >= 1%": everything.get("mean", 0.0) >= MIN_NET,
        "mean matched excess > 0": everything.get("mean_matched_excess", 0.0) > 0,
        "above the placebo median without the best three": row["without_best_trades"]["ok"],
    }


def eligible(row: dict[str, Any]) -> bool:
    return row["trades"] >= MIN_TUNE_TRADES and row["all_signals"]["all"].get("mean", 0.0) > 0


def _trade_row(m: Market, sigs: list[Signal], pos: Long, end: int) -> dict[str, Any]:
    offer, sold, moves = sigs[pos.i].cut, pos.x is not None, eng._moves(m, pos, end)
    big = int(np.abs(moves).argmax())
    net, plain = slot_return(m, pos) if sold else (None, None)
    columns = ("day", "low", "high", "before_filing", "raw_q", "dv_q", "p10", "dutch", "fell")
    return {
        "symbol": m.symbols[pos.sym],
        "company": offer["company"],
        "accession": offer["accession"],
        "expiry": offer["expiry"],
        "eleventh_business_day": offer["b"],
        "signal_day": m.dates[pos.r],
        "signal_time": "the close of signal_day, the session before the entry session: the entry "
        "date follows from the expiry date printed in the offer document",
        "order_day": m.dates[pos.e],  # a buy limit good for this session only
        "limit": float(LIMIT_MULT * m.c[pos.sym, pos.r]),
        "fill_distance": pos.u,
        "shares": pos.shares,
        "raw_per_adjusted": float(pos.ratio),  # dollars = shares x price x this
        "fill_day": m.dates[pos.e],
        "fill_price": float(pos.paid),
        "filled_at_the_open": pos.at_open,
        "exit_day": m.dates[pos.x] if sold else None,
        "exit_price": float(pos.sale) if sold else None,
        "bars_ended": pos.ended,
        "open_at_end": not sold,
        "net_slot_return": net,
        "before_costs": plain,
        "spy_return": float(m.spy_c[pos.x] / m.spy_o[pos.e] - 1) if sold else None,
        "largest_day_move": [m.dates[pos.r + 1 + big], float(moves[big])],
        **{k: offer[k] for k in (*columns, "same_session", "extension", "extension_note")},
    }


def details(m: Market, hold: int, start: int, end: int) -> dict[str, Any]:
    """The by-year table, the paired histories and the trade list of the chosen variant."""
    sigs = base_order(m, start, end)
    base = run_account(m, sigs, hold, start, end, curve=True)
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
                "trades_entered": sum(m.dates[p.e][:4] == year for p in base["positions"]),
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
        rule = run_account(m, drawn, hold, start, end)["excess"]
        other = run_account(m, drawn, hold, start, end, pools=pools, draws=rng.random(len(drawn)))[
            "excess"
        ]
        paired.append({"seed": seed, "excess": rule, "placebo_excess": other})
    excess = [row["excess"] for row in paired]
    ahead = sum(row["excess"] > row["placebo_excess"] for row in paired)
    return {
        "by_year": by_year,
        "paired_histories": {
            "draw": "u uniform on 0.3% to 0.7% a trade, a random 10% of signals missed and the "
            "ranks of same-session signals, numpy default_rng(seed), seeds 0 to 39; the placebo "
            "history shares all three",
            "median_excess": median(excess),
            "worst_excess": min(excess),
            "share_ahead_of_spy": sum(x > 0 for x in excess) / len(excess),
            "share_ahead_of_paired_placebo": ahead / len(paired),
            "histories": paired,
        },
        "trade_list": [_trade_row(m, sigs, pos, end) for pos in base["positions"]],
    }


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def selfcheck() -> None:
    """The calendar's asserts, the fills, and the account on hand-made stocks (card, check 5)."""
    assert business_day_after("2019-09-27", BAR_DAYS) == "2019-10-15"  # Columbus Day skipped
    assert business_day_after("2018-03-14", BAR_DAYS) == "2018-03-29"  # Good Friday counts
    assert business_day_after("2018-05-16", BAR_DAYS) == "2018-06-01"  # Memorial Day skipped
    assert date(2021, 12, 31) in federal_holidays(2021)  # New Year's Day 2022 is a Saturday
    assert date(2021, 6, 18) in federal_holidays(2021) and len(federal_holidays(2019)) == 10
    cost, u, hold, end = COST_PER_SIDE, 0.005, 10, 19

    def market(c: np.ndarray, spy: np.ndarray, o: Any = None, lo: Any = None) -> Any:
        has, lc, run = _carry(c)
        m = SimpleNamespace(c=c, rc=c * 2, has=has, lc=lc, run=run, v=np.full(c.shape, 1e6))
        m.o, m.lo, m._paths = c if o is None else o, c if lo is None else lo, {}
        m.spy_o = m.spy_c = spy
        m.days = np.arange(c.shape[1]) + _epoch("2017-01-02")
        return m

    def sig(s: int) -> Signal:
        return Signal(1, s, "2017-01-01", u, 1, 1, {}, "X")

    # bought on session 2, sold at the close of session 12
    for stock, index in ((10.0, 1.0), (11.0, 1.0), (10.0, 1.1)):
        c, spy = np.full((1, end + 1), 10.0), np.ones(end + 1)
        c[0, 2 + hold :], spy[2 + hold :] = stock, index
        m = market(c, spy)
        out = run_account(m, [sig(0)], hold, 0, end, curve=True)
        (pos,) = out["positions"]
        assert pos.shares == floor(SLOT_FRAC * ACCOUNT / 20) == 150 and pos.x == 2 + hold
        gain = (out["net_return"] - out["spy_return"]) * ACCOUNT
        paid = 3000 * (1 + u)
        legs = 3000 * stock / 10 * (1 - cost) - paid * (1 + cost) - paid * (index - 1)
        # the SPY sold and bought back at 10 bps; within $2 for SPY shares sold to pay the costs
        assert abs(gain - (legs - paid * cost * (1 + index))) < 2.0, (gain, legs)
        net, plain = slot_return(m, pos)
        assert abs(net - (stock / 10 / (1 + u) - 1 - (index - 1) - 4 * cost)) < 1e-12
        assert abs(plain - (stock / 10 - index)) < 1e-12
        assert out["lowest_spy_holding"]["shares"] > 0

    # six orders on one session: five slots, wholly in stocks, nothing borrowed (asserted inside)
    out = run_account(
        market(np.full((6, end + 1), 10.0), np.ones(end + 1)),
        [sig(s) for s in range(6)],
        hold,
        0,
        end,
        curve=True,
    )
    assert out["trades"] == 5 and out["skipped"] == {"no free slot": 1}
    assert out["orders_cut_to_what_the_account_could_pay"] == 1
    assert 0 <= out["lowest_spy_holding"]["shares"] < 25

    # the fills: at the open plus u, capped at the limit, at the limit, nothing
    for opened, low, want in (
        (10.0, 9.9, (5, 10 * (1 + u), True)),
        (10.28, 10.2, (5, 10.3, True)),
        (10.5, 10.2, (5, 10.3, False)),
        (10.5, 10.3, (0, 0.0, False)),  # a touch fills nothing
    ):
        c = np.full((1, 4), 10.0)
        o, lo = c.copy(), c.copy()
        o[0, 2], lo[0, 2] = opened, low
        got = buy(market(c, np.ones(4), o, lo), 0, 1, 5, u)
        assert got[0] == want[0] and abs(got[1] - want[1]) < 1e-9 and got[2] == want[2], got

    # bars end on session 5: sold on the fifth session without a bar at the last close
    c = np.full((1, 15), 10.0)
    c[0, 5:] = np.nan
    pos = long(market(c, np.ones(15)), 0, 0, 1, 5, u, hold, 14, HAIRCUT)
    assert pos.ended and pos.x == 9 and abs(pos.sale - 7.0) < 1e-12


def _describe(m: Market, row: dict[str, Any]) -> str:
    before = "none" if row["before_filing"] is None else f"{row['before_filing']:.2f}"
    entry = m.dates[row["e"]] if row["e"] < len(m.dates) else "none"
    note = f" ({row['extension_note']})" if row.get("extension_note") else ""
    return (
        f"{entry} {row['ticker']:<6} {row['company'][:32]:<32} | {(row['name'] or '')[:44]} filed "
        f"{row['day']} E {row['expiry']} B {row['b']} range {row['low']:g}-{row['high']:g} close "
        f"before filing {before}, on q {row.get('raw_q') or 0:.2f} dv60 "
        f"${(row.get('dv_q') or 0) / 1e6:.0f}m {'dutch' if row['low'] < row['high'] else 'fixed'} "
        f"{row.get('extension', '')}{note}"
    )


def checks(trial: Trial) -> None:
    """The card's checks before tuning: counts, calendar, names and fills; no return is read."""
    m = load(trial)
    start, end = _window(m, date(2016, 1, 1), trial.visible_end)
    sigs, order = signals(m, start, end), base_order(m, start, end)
    lines = ["# tender_buyback_return_long: checks before tuning", ""]
    lines += ["No return of the rule is read here.", "", "## 1. Counts", ""]
    lines += [f"- {k}: {v}" for k, v in funnel(m, start, end).items()]
    years = eng._by_year(m.dates[g.r + 1][:4] for g in sigs)
    lines.append(f"- signals by entry year {years} (card 4, 5, 9, 9), companies ")
    lines[-1] += (
        f"{len({g.sym for g in sigs})} (21), Dutch {sum(g.cut['dutch'] for g in sigs)} (24)"
    )
    bought: dict[tuple[int, int], int] = {}
    for hold in VARIANTS.values():
        out = run_account(m, order, hold, start, end)
        bought = {(p.r, p.sym): p.shares for p in out["positions"]}
        lines.append(
            f"- hold {hold}: orders {out['orders']} (27), filled {out['trades']}, skipped "
            f"{out['skipped']}, open at the end {out['open_at_end']}, bars ended "
            f"{out['bars_ended']}, orders cut to the account's money "
            f"{out['orders_cut_to_what_the_account_could_pay']}"
        )
    pools, fallback = placebo_pools(m, sigs)
    whole, sizes = [len(cells(m, g.r)[0]) for g in sigs], [len(pool) for pool in pools]
    lines += [
        f"- placebo pool on q: median {median(whole)}, smallest {min(whole)} (1,718 and 1,602); "
        f"the signal's cell: median {median(sizes)}, smallest {min(sizes)} (70 and 36); "
        f"fallbacks {fallback} (0)",
        f"- signals by fifth of prior 10-session return {eng._by_year(g.q for g in sigs)} "
        f"(11, 6, 4, 1, 5), of volatility {eng._by_year(g.vq for g in sigs)} (4, 4, 9, 8, 2)",
        f"- repair: {len(m.repairs)} factors changed, {m.factor_steps_left} unconfirmed left",
        "",
        "## 2. The calendar",
        "",
        "- the card's three asserts passed",
    ]
    for year in range(2016, 2020):
        days = ", ".join(d.isoformat() for d in sorted(federal_holidays(year)))
        lines.append(f"- Federal holidays {year}: {days}")
    for g in sigs:
        row = g.cut
        eleventh = m.dates[row["n"] + 10]
        lines.append(
            f"- {row['ticker']}: E {row['expiry']}, B {row['b']}, entry {m.dates[row['e']]}, "
            f"eleventh session after E {eleventh}{'' if row['same_session'] else ' DIFFERS'}"
        )
    mine = {g.cut["accession"] for g in sigs}
    theirs = {row["accession"]: row for row in m.rows if row["failed"] is None}
    checked = (common.OUT / "tender_expiry_short" / "checks.md").read_text()
    by_hand = set(re.findall(r"^- (\d{10}-\d{2}-\d{6}) ", checked, re.MULTILINE))
    lines += ["", "## 3. The documents", ""]
    lines += [
        f"- card 18's signals {len(theirs)}, all in the hand-checked list of its checks.md: "
        f"{set(theirs) == by_hand}; this card's not among them: {sorted(mine - set(theirs))}; "
        "card 18's not here: "
        f"{[(theirs[a]['ticker'], theirs[a]['why']) for a in sorted(set(theirs) - mine)]}",
        "",
        "## 4. Extended offers",
        "",
        f"- groups {dict(Counter(g.cut['extension'] for g in sigs))} (card: 2 extended, both HLF)",
    ]
    for g in sigs:
        if g.cut["extension"] == "extended":
            new = g.cut["extension_note"].split(" to ")[1]
            lines.append(
                f"- {_describe(m, g.cut)}; the company may buy from "
                f"{business_day_after(new, BAR_DAYS)}"
            )
    lines += ["", "## 5. Engine self-checks", "", "- passed (asserts, run before every stage)"]
    lines += ["", "## 6. Every fill", ""]
    for g in sigs:
        s, q, e = g.sym, g.r, g.r + 1
        filled, price, at_open = buy(m, s, q, 1, g.u)
        how = "NOT FILLED" if not filled else "open plus u" if at_open else "limit"
        lines.append(
            f"- {m.symbols[s]} q {m.dates[q]} close {m.c[s, q]:.4f} limit "
            f"{LIMIT_MULT * m.c[s, q]:.4f} u {g.u:.5f} | {m.dates[e]} open {m.o[s, e]:.4f} low "
            f"{m.lo[s, e]:.4f} volume {m.v[s, e]:,.0f} | {price:.4f} ({how}; open x (1 + u) = "
            f"{m.o[s, e] * (1 + g.u):.4f}); shares bought by the account {bought.get((q, s), 0)} "
            f"({floor(SLOT_FRAC * ACCOUNT / m.rc[s, q])} at $15,000)"
        )
    lines += [
        "",
        "## 7. The data cut",
        "",
        f"- newest dates read {m.notes['newest']}; newest entry session "
        f"{max(m.dates[g.r + 1] for g in sigs)}; visible end {trial.visible_end}",
        "- windows by security: asserted in card 18's load; the bar count here runs along the "
        "grid's rows, one a security",
        "",
        "## 8. SPY with the two dividends put back",
        "",
    ]
    for year in ("2018", "2019"):
        a, b = bisect_left(m.dates, year) - 1, bisect_left(m.dates, year + "~") - 1
        put_back, plain = (float(p[b] / p[a] - 1) for p in (m.spy_c, m.plain_spy[1]))
        lines.append(f"- {year}: {put_back:+.2%} (unpatched {plain:+.2%})")
    assert m.newest <= trial.visible_end.isoformat()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "checks.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    if abs(len(sigs) - CARD_SIGNALS) > 2:
        raise SystemExit(f"{len(sigs)} signals against the card's {CARD_SIGNALS}: stop and report")


def _line(number: int, row: dict[str, Any]) -> str:
    everything = row["all_signals"]["all"]
    return (
        f"variant {number} hold {row['hold']}: signals {row['signals']}, trades {row['trades']}, "
        f"net {row['net_return']:+.2%}, SPY {row['spy_return']:+.2%}, excess {row['excess']:+.2f} "
        f"pts/yr (over SPY's price {row['excess_over_spy_price']:+.2f}), ahead of "
        f"{row['placebo_share']:.1%} of placebos (median {row['placebo_excess_median']:+.2f}) | "
        f"all signals n {everything['n']}, mean {everything['mean']:+.2%}, median "
        f"{everything['median']:+.2%}, without the best {BEST} "
        f"{everything['mean_without_best_3']:+.2%}, before costs "
        f"{everything['mean_before_costs']:+.2%}, matched {everything['mean_matched_excess']:+.2%}"
        f", t {everything['t_by_month']:+.1f} | eligible {row['eligible']}"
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
    assert abs(len(signals(m, start, end)) - CARD_SIGNALS) <= 2, "not the card's rule"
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
            "newest_date_read_by_file": m.notes["newest"],
            "funnel": funnel(m, start, end),
            "factor_repairs": len(m.repairs),
            "fill_distance": f"one u a signal, uniform on 0.3% to 0.7%, random.Random({SEED}), in "
            "the order of entry session and symbol; a second generator of that seed ranks "
            "same-session signals",
            "spy_dividends": f"put back: {MISSING_DIVIDENDS}; see spy_dividend_patch_off",
            "chosen_variant": chosen,
            "chosen_params": variant(chosen) if chosen else None,
            "gate": gated,
            "gate_met": met,
            "gate_with_the_spy_patch_off": gate(rows[chosen]["spy_dividend_patch_off"])
            if chosen
            else None,
            # the judged window's conditions on the tuning years: reported, not part of the gate
            "pass_mark_conditions_on_tuning_years": marks(rows[chosen]) if chosen else None,
            "variants": list(rows.values()),
            "chosen_details": details(m, VARIANTS[chosen], start, end) if chosen else None,
            "seconds": round(time.time() - began),
        },
    )
    print(f"chosen variant {chosen}; gate {gated}: {'met' if met else 'NOT met: ended in tuning'}")


def list_events(m: Market, start: int, end: int) -> None:
    """The judged signals by name, written and printed before any return is computed; then the
    priced rows with a ticker that the currency, parse, price, history or volume test dropped."""
    found = sorted(in_window(m, start, end), key=lambda row: (row["e"], row["ticker"] or ""))
    kept = [row for row in found if row["why"] is None]
    tests = (t18.FOREIGN, t18.PARSE_TEST, NO_BAR, LOW_PRICE, YOUNG, THIN)
    dropped = [row for row in found if row["why"] in tests]
    columns = ["entry", "ticker", "company", "name", "day", "expiry", "b", "low", "high"]
    columns += ["before_filing", "raw_q", "dv_q", "dutch", "extension", "extension_note"]
    columns += ["accession", "why"]
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "events_2020_25.csv").open("w", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(columns)
        for row in kept + dropped:
            entry = m.dates[row["e"]] if row["e"] < len(m.dates) else None
            out.writerow([(row | {"entry": entry}).get(k) for k in columns])
    print("signals:")
    for row in kept:
        print(" ", _describe(m, row))
    print("priced rows with a ticker dropped by tests 2, 5, 7 or 8:")
    for row in dropped:
        print(" ", _describe(m, row), "|", row["why"])
    print("funnel", funnel(m, start, end))
    print("signals by entry year", eng._by_year(m.dates[row["e"]][:4] for row in kept), flush=True)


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
        "factor_steps_left": m.factor_steps_left,
        "factor_repairs": len(m.repairs),
        "funnel": funnel(m, start, end),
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
        raise SystemExit("usage: python -m trials.tender_buyback_return_long.run checks|tune|judge")
    selfcheck()
    stage(open_trial())
