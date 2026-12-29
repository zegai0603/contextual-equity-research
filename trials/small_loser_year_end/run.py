"""small_loser_year_end: the smallest beaten-down US stocks over the turn of the year.

The rule, its twelve tuning variants, the choice rule, the tuning gate and the pass mark are fixed
in ``card.md`` (written 2026-12-17 before any run); this script implements that card.

Rule (default): hold Ken French's value-weighted SMALL LoPRIOR cell (smallest NYSE size fifth,
lowest fifth of return over days -250 to -21) from the close of the last December session to the
close of the 5th January session, and the market for the rest of the year. A turn costs the
round-trip stock cost (1.0% a side in the smallest fifth, 0.5% in the second) x (1 + 2% per extra
session held) + 0.2% for selling and rebuying the market fund, taken off at the exit.

These are paper portfolios of several hundred mostly tiny stocks: no prices, fills, spreads or
whole shares exist in the data, so the cost of the turn stands in for the fill and the most the
trial can support is a no-orders shadow. Benchmark: French's daily market return (Mkt-RF + RF),
a substitute for SPY, whose history on disk starts in 2016.

Tuning gate: the chosen variant on the 26 turns sold 1984-2009 needs mean turn excess > 0, account
excess > 0 and the lower of its two placebo shares at 70% or more, or the trial ends in tuning.

    uv run python -m trials.small_loser_year_end.run tune
    uv run python -m trials.small_loser_year_end.run judge
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np

from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common

NAME = "small-loser-year-end"
OUT = common.OUT / "small_loser_year_end"
RAW = Path(
    "/data/contextual/artifacts/alpha-search-2026-12-07"
    "/structural-events/french_raw"
)
QUESTION = (
    "Do the smallest beaten-down US stocks (French SMALL LoPRIOR, value-weighted), bought at the "
    "end of December and sold in early January, beat the market over the same days after costs?"
)
BENCHMARK = (
    "Ken French daily market return (Mkt-RF + RF), a substitute for SPY; idle months held in "
    "the market"
)
PASS_MARK = (
    "16 turns sold Jan 2010-Jan 2025, after costs (1.0% a side smallest fifth, 0.5% second "
    "fifth, 2% of the portfolio re-traded per extra session, 10 bps a side on the market fund): "
    "account excess over the market > 0; lower of two placebo shares (200 random-date accounts, "
    "200 neighbour-portfolio accounts) >= 90% = pass, >= 70% = shadow candidate; needs 11+ of 16 "
    "turns ahead, mean turn excess > 0 at double stock cost, mean of the last 8 turns > 0. "
    "Ceiling: a no-orders shadow, never an order"
)
MAX_VARIANTS = 12  # the card's own number, under the factory's limit of 20

ACCOUNT = 30_000.0  # nominal: the data is a return series, nothing depends on it
SIDE = {1: 0.010, 2: 0.005}  # stock cost a side, by size fifth
TURNOVER = 0.02  # share of the round-trip stock cost added per session held after the first
MARKET_SIDE = 0.001
CELLS = {"A": ("SMALL LoPRIOR",), "B": ("SMALL LoPRIOR", "ME2 PRIOR1")}
NEIGHBOURS = (
    "ME1 PRIOR2",
    "ME1 PRIOR3",
    "ME1 PRIOR4",
    "SMALL HiPRIOR",
    "ME2 PRIOR2",
    "ME2 PRIOR3",
    "ME2 PRIOR4",
    "ME2 PRIOR5",
)
PICKED = ("ME1 PRIOR2", "ME2 PRIOR1", "ME2 PRIOR2", "ME3 PRIOR1", "BIG LoPRIOR")
DATE_SEEDS = range(1000, 1200)
NEIGHBOUR_SEEDS = range(2000, 2200)
PAIRED_SEEDS = range(40)
TUNE_YEARS = np.arange(1984, 2010)  # turns by the January they are sold in
ERAS = {"1984_1999": (1984, 1999), "2000_2009": (2000, 2009)}
VARIANTS = {
    number: {"portfolio": portfolio, "entry": entry, "exit": leave}
    for number, (portfolio, entry, leave) in enumerate(
        [(pf, e, x) for pf in "AB" for e, x in ((1, 5), (2, 5), (5, 5), (1, 3), (1, 10), (5, 10))],
        start=1,
    )
}


def variant(number: int) -> dict[str, Any]:
    """``entry``: the k-th last December session's close; ``exit``: the j-th January close."""
    return dict(VARIANTS[number])


def cost(cell: str, held: Any, mult: Any = 1.0) -> Any:
    """Cost of a turn in one cell; ``mult`` scales the stock side only."""
    fifth = 1 if cell.startswith(("SMALL", "ME1")) else 2
    assert fifth == 1 or cell.startswith("ME2"), f"no cost is fixed for {cell}"
    return mult * 2 * SIDE[fifth] * (1 + TURNOVER * (held - 1)) + 2 * MARKET_SIDE


class Series:
    """Daily returns with compounding over any run of sessions; a missing day in a run fails."""

    def __init__(self, r: np.ndarray) -> None:
        self.r = r
        self._log = np.nancumsum(np.log1p(r))
        self._bad = np.cumsum(np.isnan(r))

    def growth(self, e: Any, x: Any) -> Any:
        """Growth over the sessions after the close of ``e`` through the close of ``x``."""
        if np.any(self._bad[x] != self._bad[e]):
            raise ValueError("a missing return inside a holding window")
        return np.exp(self._log[x] - self._log[e])


@dataclass
class Data:
    dates: list[str]  # YYYYMMDD, the portfolio file's sessions
    vw: dict[str, Series]
    ew: dict[str, Series]
    mkt: Series
    rf: Series
    month: dict[tuple[int, int], tuple[int, int]]  # (year, month) -> first and last session
    newest: str  # the newest date parsed from any frame

    def day(self, i: Any) -> str:
        text = self.dates[int(i)]
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"


def _daily(lines: list[str], end: str) -> tuple[list[str], np.ndarray]:
    # Rows are kept by their date string before any number is parsed.
    kept = [line for line in lines if line[:8].isdigit() and line[:8] <= end]
    dates = [line[:8] for line in kept]
    assert dates == sorted(set(dates)) and dates[-1] <= end and dates[-1] < "2026"
    values = np.array([[float(v) for v in line.split(",")[1:]] for line in kept])
    return dates, np.where(values <= -99, np.nan, values / 100)


def load(trial: Trial) -> Data:
    assert trial.visible_end <= date(2025, 12, 31), "2026 is never read"
    end = trial.visible_end.strftime("%Y%m%d")
    lines = (RAW / "25_Portfolios_ME_Prior_12_2_Daily.csv").read_text().splitlines()
    marks = [i for i, line in enumerate(lines) if "Weighted Returns -- Daily" in line]
    assert len(marks) == 2 and "Value" in lines[marks[0]] and "Equal" in lines[marks[1]]
    names = [name.strip() for name in lines[marks[0] + 1].split(",")[1:]]
    assert names == [name.strip() for name in lines[marks[1] + 1].split(",")[1:]]
    dates, vw = _daily(lines[marks[0] + 2 : marks[1]], end)
    ew_dates, ew = _daily(lines[marks[1] + 2 :], end)
    assert dates == ew_dates and vw.shape == ew.shape == (len(dates), 25)

    lines = (RAW / "F-F_Research_Data_Factors_daily.csv").read_text().splitlines()
    head = next(i for i, line in enumerate(lines) if line.replace(" ", "") == ",Mkt-RF,SMB,HML,RF")
    f_dates, factors = _daily(lines[head + 1 :], end)
    row = {day: i for i, day in enumerate(f_dates)}
    at = [row[day] for day in dates]  # KeyError: a portfolio day without a market row
    mkt, rf = factors[at, 0] + factors[at, 3], factors[at, 3]
    assert not np.isnan(mkt).any()

    month: dict[tuple[int, int], tuple[int, int]] = {}
    for i, day in enumerate(dates):
        key = (int(day[:4]), int(day[4:6]))
        month[key] = (month.get(key, (i, i))[0], i)
    newest = max(dates[-1], f_dates[-1])
    assert newest <= end
    return Data(
        dates,
        {name: Series(vw[:, j]) for j, name in enumerate(names)},
        {name: Series(ew[:, j]) for j, name in enumerate(names)},
        Series(mkt),
        Series(rf),
        month,
        newest,
    )


@dataclass
class Turns:
    years: np.ndarray  # the January each turn is sold in
    e: np.ndarray  # session of the entry close
    x: np.ndarray  # session of the exit close
    lo: np.ndarray  # first February session of the sale year (random-date placebo)
    hi: np.ndarray  # last November session of the sale year
    w0: int  # the account window: the first counted turn's entry close ...
    w1: int  # ... to the first uncounted turn's entry close, a whole number of years


def turns(d: Data, p: dict[str, Any], years: np.ndarray) -> Turns:
    def entry(year: int) -> int:
        first, last = d.month[year - 1, 12]
        assert last - first >= p["entry"]  # room for an entry one session earlier
        return last - (p["entry"] - 1)

    def leave(year: int) -> int:
        first, last = d.month[year, 1]
        assert last - first >= p["exit"]  # room for an exit one session later
        return first + p["exit"] - 1

    return Turns(
        years,
        np.array([entry(y) for y in years]),
        np.array([leave(y) for y in years]),
        np.array([d.month[y, 2][0] for y in years]),
        np.array([d.month[y, 11][1] for y in years]),
        entry(int(years[0])),
        entry(int(years[-1]) + 1),
    )


def growth(
    d: Data, cells: Any, e: Any, x: Any, mult: Any = 1.0, book: dict[str, Series] | None = None
) -> Any:
    """Growth of a turn after costs, each cell compounded and charged on its own share;
    ``mult=None`` is before all costs."""
    book = book or d.vw
    return np.mean(
        [book[c].growth(e, x) * (1 if mult is None else 1 - cost(c, x - e, mult)) for c in cells],
        axis=0,
    )


def account_excess(d: Data, t: Turns, ratio: Any) -> Any:
    """Points a year over the market of an account that holds the market except in its turns;
    ``ratio`` is each turn's growth after costs over the market's on the same sessions."""
    n, market = len(t.years), d.mkt.growth(t.w0, t.w1)
    return 100 * ((market * np.prod(ratio, axis=-1)) ** (1 / n) - market ** (1 / n))


def _random_dates(t: Turns, held: Any, u: Any) -> tuple[Any, Any]:
    # entry close and every held session between the first February and last November session
    e = t.lo + np.floor(u * (t.hi - held - t.lo + 1)).astype(int)
    return e, e + held


def evaluate(d: Data, p: dict[str, Any], years: np.ndarray) -> dict[str, Any]:
    t, cells, n = turns(d, p, years), CELLS[p["portfolio"]], len(years)
    held = t.x - t.e
    mkt = d.mkt.growth(t.e, t.x)
    net, gross = growth(d, cells, t.e, t.x), growth(d, cells, t.e, t.x, None)
    excess = net - mkt
    market = d.mkt.growth(t.w0, t.w1)
    acct = float(account_excess(d, t, net / mkt))

    u = np.array([np.random.default_rng(seed).random(n) for seed in DATE_SEEDS])
    pe, px = _random_dates(t, held, u)
    by_date = account_excess(d, t, growth(d, cells, pe, px) / d.mkt.growth(pe, px))
    cell = np.array([growth(d, [c], t.e, t.x) for c in NEIGHBOURS]) / mkt
    pick = np.array(
        [np.random.default_rng(seed).integers(0, len(NEIGHBOURS), n) for seed in NEIGHBOUR_SEEDS]
    )
    by_cell = account_excess(d, t, cell[pick, np.arange(n)])
    shares = {
        "random_dates": float(np.mean(by_date < acct)),
        "neighbour_cells": float(np.mean(by_cell < acct)),
    }
    total = market * float(np.prod(net / mkt))
    return {
        "trades": n,
        "sessions_held": int(held[0]),
        "cost_of_turn": float(np.mean([cost(c, held[0]) for c in cells])),
        "net_return": total - 1,
        "net_return_a_year": total ** (1 / n) - 1,
        "market_return": market - 1,
        "market_return_a_year": market ** (1 / n) - 1,
        "excess": acct,  # account excess, points a year
        "placebo_shares": shares,
        "placebo_share": min(shares.values()),
        "placebo_median_excess": {
            "random_dates": float(np.median(by_date)),
            "neighbour_cells": float(np.median(by_cell)),
        },
        "mean_turn_excess": float(excess.mean()),
        "median_turn_excess": float(np.median(excess)),
        "turns_ahead": int((excess > 0).sum()),
        "worst_turn_excess": float(excess.min()),
        "mean_turn_excess_no_costs": float((gross - mkt).mean()),
        "median_turn_excess_no_costs": float(np.median(gross - mkt)),
        "turns_ahead_no_costs": int((gross > mkt).sum()),
        "mean_turn_excess_double_cost": float((growth(d, cells, t.e, t.x, 2.0) - mkt).mean()),
        # one cost for the whole turn at which the mean turn excess is zero
        "break_even_cost_of_turn": float(1 - mkt.mean() / gross.mean()),
        "turn_excess_by_year": {int(y): float(v) for y, v in zip(years, excess, strict=True)},
    }


def details(d: Data, p: dict[str, Any], years: np.ndarray) -> dict[str, Any]:
    """Everything reported beside the record; none of it enters the ledger."""
    t, cells, n = turns(d, p, years), CELLS[p["portfolio"]], len(years)
    mkt = d.mkt.growth(t.e, t.x)
    net, gross = growth(d, cells, t.e, t.x), growth(d, cells, t.e, t.x, None)

    # The account day by day: the market, the portfolio on held sessions, the cost at the exit.
    daily = d.mkt.r[t.w0 + 1 : t.w1 + 1].copy()
    bills = d.rf.r[t.w0 + 1 : t.w1 + 1].copy()
    for e, x in zip(t.e, t.x, strict=True):
        path = np.mean(
            [
                np.cumprod(1 + d.vw[c].r[e + 1 : x + 1])
                * np.r_[np.ones(x - e - 1), 1 - cost(c, x - e)]
                for c in cells
            ],
            axis=0,
        )
        daily[e - t.w0 : x - t.w0] = bills[e - t.w0 : x - t.w0] = path / np.r_[1.0, path[:-1]] - 1
    level = np.r_[1.0, np.cumprod(1 + daily)]  # level[s - w0]: the account at the close of s
    market = np.r_[1.0, np.cumprod(1 + d.mkt.r[t.w0 + 1 : t.w1 + 1])]
    # self-check: the day-by-day account is the one the record is computed from
    assert np.isclose(level[-1], market[-1] * np.prod(net / mkt), rtol=1e-9)
    starts = np.r_[t.e, t.w1] - t.w0
    prior = np.array(
        [d.mkt.growth(d.month[y - 2, 12][1], d.month[y - 1, 12][1]) - 1 for y in years]
    )
    trade_list = [
        {
            "sold": int(y),
            # the calendar fixes the entry session in advance; nothing is read from prices
            "signal_time": f"{d.day(e - 1)} close (calendar rule)",
            "order_day": d.day(e),
            "fill_day": d.day(e),
            "fill_price": None,  # the cells have no prices: the fill is the close, costs stand in
            "exit_day": d.day(x),
            "sessions": int(x - e),
            "return_before_costs": float(g - 1),
            "cost": float(1 - r / g),
            "return": float(r - 1),
            "market_return": float(m - 1),
            "excess": float(r - m),
            "account_year": float(level[starts[i + 1]] / level[starts[i]] - 1),
            "market_year": float(market[starts[i + 1]] / market[starts[i]] - 1),
            "market_prior_calendar_year": float(prior[i]),
        }
        for i, (y, e, x, g, r, m) in enumerate(zip(years, t.e, t.x, gross, net, mkt, strict=True))
    ]

    histories = []
    for seed in PAIRED_SEEDS:
        u = np.random.default_rng(seed).random((n, 4))
        mult = 0.5 + 1.5 * u[:, 0]
        # shortcut: an entry drawn one session before the first counted entry lies a day outside
        # the account window; the ratio form still swaps that day's market for the portfolio.
        e = t.e - (u[:, 1] < 0.5)
        x = t.x + np.floor(3 * u[:, 2]).astype(int) - 1
        pe, px = _random_dates(t, x - e, u[:, 3])
        histories.append(
            {
                "seed": seed,
                "excess": float(
                    account_excess(d, t, growth(d, cells, e, x, mult) / d.mkt.growth(e, x))
                ),
                "placebo_excess": float(
                    account_excess(d, t, growth(d, cells, pe, px, mult) / d.mkt.growth(pe, px))
                ),
            }
        )
    rule = np.array([h["excess"] for h in histories])
    placebo = np.array([h["placebo_excess"] for h in histories])

    def split(mask: np.ndarray) -> dict[str, Any]:
        ex = (net - mkt)[mask]
        return {
            "turns": int(mask.sum()),
            "mean_turn_excess": float(ex.mean()) if len(ex) else None,
            "turns_ahead": int((ex > 0).sum()),
        }

    ew_net, ew_gross = (growth(d, cells, t.e, t.x, m, d.ew) for m in (1.0, None))
    table = {}
    for c in d.vw:
        ex = d.vw[c].growth(t.e, t.x) - mkt
        table[c] = {"mean_turn_excess_no_costs": float(ex.mean()), "ahead": int((ex > 0).sum())}
    return {
        "by_year": trade_list,
        "worst_drawdown": float((level / np.maximum.accumulate(level) - 1).min()),
        "market_worst_drawdown": float((market / np.maximum.accumulate(market) - 1).min()),
        "worst_turn": float(net.min() - 1),
        "market_worst_turn": float(mkt.min() - 1),
        "account_return_a_year_idle_in_bills": float(np.prod(1 + bills) ** (1 / n) - 1),
        "paired_histories": {
            "count": len(histories),
            "median_excess": float(np.median(rule)),
            "worst_excess": float(rule.min()),
            "share_ahead_of_market": float(np.mean(rule > 0)),
            "share_ahead_of_paired_placebo": float(np.mean(rule > placebo)),
            "histories": histories,
        },
        "after_market_down_year": split(prior < 0),
        "after_market_up_year": split(prior >= 0),
        "equal_weighted_description": {
            "mean_turn_excess": float((ew_net - mkt).mean()),
            "mean_turn_excess_no_costs": float((ew_gross - mkt).mean()),
        },
        "same_windows_all_cells": table,
        "picked_cells": {c: table[c] for c in PICKED},
        "trade_list": trade_list,
    }


def choose(rows: dict[int, dict[str, Any]]) -> int:
    """The card's choice: the default unless a challenger beats it on both era means and the
    26-turn median, with a lower placebo share not below the default's."""
    keys = ("mean_turn_excess_1984_1999", "mean_turn_excess_2000_2009", "median_turn_excess")
    default = rows[1]
    better = [
        number
        for number, row in rows.items()
        if number != 1
        and all(row[key] > default[key] for key in keys)
        and row["placebo_share"] >= default["placebo_share"]
    ]
    return min(better, key=lambda number: (-rows[number]["median_turn_excess"], number), default=1)


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


HEADER = {
    "trial": NAME,
    "benchmark": "Ken French daily market return (Mkt-RF + RF): a substitute for SPY, whose "
    "file on disk starts in 2016",
    "units": "excess = account excess in points a year; turn figures and returns are fractions",
    "account": ACCOUNT,
    "not_modelled": "whole shares, slots, limit orders, bars ending, the kill rule, the cash "
    "limit and the pre-report entry block: the data is paper portfolios without prices",
}


def tune(trial: Trial) -> dict[str, Any]:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(f"{trial.name} is past tuning (state {trial.state})")
    d = load(trial)
    assert d.newest <= dev_end.strftime("%Y%m%d"), f"tuning read {d.newest}, after {dev_end}"
    # self-check against the card's cost table and its counts on data to 2009
    assert [round(100 * cost("SMALL LoPRIOR", h), 2) for h in (3, 5, 14)] == [2.28, 2.36, 2.72]
    assert round(100 * cost("SMALL LoPRIOR", 5, 2.0), 2) == 4.52
    assert len(d.dates) == 22026 and d.dates[0] == "19261103", (len(d.dates), d.dates[0])

    rows = {}
    for number in VARIANTS:
        p = variant(number)
        rows[number] = row = {"variant": number, "params": p, **evaluate(d, p, TUNE_YEARS)}
        for era, (first, last) in ERAS.items():
            inside = [v for y, v in row["turn_excess_by_year"].items() if first <= y <= last]
            row[f"mean_turn_excess_{era}"] = float(np.mean(inside))
            row[f"turns_{era}"] = len(inside)
        text = (
            f"{p['portfolio']} L{p['entry']} J{p['exit']}: turn excess mean "
            f"{row['mean_turn_excess']:+.2%} (84-99 {row['mean_turn_excess_1984_1999']:+.2%}, "
            f"00-09 {row['mean_turn_excess_2000_2009']:+.2%}) median "
            f"{row['median_turn_excess']:+.2%}, ahead {row['turns_ahead']}/{row['trades']}; "
            f"account {row['excess']:+.2f} pts/yr; placebos dates "
            f"{row['placebo_shares']['random_dates']:.0%} cells "
            f"{row['placebo_shares']['neighbour_cells']:.0%}"
        )
        trial.tune(p, note=f"variant {number}: {text}")
        print(f"{number:>2} {text}", flush=True)
    chosen = choose(rows)
    row = rows[chosen]
    gate = row["mean_turn_excess"] > 0 and row["excess"] > 0 and row["placebo_share"] >= SHADOW

    old = turns(d, variant(1), np.arange(1927, 1984))  # no placebos: early cells have gaps
    before = dict(
        zip(
            old.years,
            growth(d, CELLS["A"], old.e, old.x) - d.mkt.growth(old.e, old.x),
            strict=True,
        )
    )
    out = {
        **HEADER,
        "newest_date_read": d.newest,
        "sessions": len(d.dates),
        "tuning_turns": "sold January 1984 to January 2009",
        "chosen_variant": chosen,
        "chosen_params": variant(chosen),
        "gate": "chosen variant on the 26 turns after base costs: mean turn excess > 0, account "
        "excess > 0, lower of the two placebo shares >= 70%",
        "gate_met": bool(gate),
        "variants": list(rows.values()),
        "chosen_details": details(d, variant(chosen), TUNE_YEARS),
        # context only, chooses nothing: the default's turns before the 1983 papers, base costs
        "default_before_1984_mean_turn_excess": {
            "sold 1927-1963": float(np.mean([v for y, v in before.items() if y <= 1963])),
            "sold 1964-1983": float(np.mean([v for y, v in before.items() if y > 1963])),
        },
    }
    _write("tune.json", out)
    print(f"chosen variant {chosen}; tuning gate {'met' if gate else 'NOT met: ended in tuning'}")
    return out


def judge(trial: Trial) -> None:
    tuned = json.loads((OUT / "tune.json").read_text())
    if not tuned["gate_met"]:
        raise SystemExit("the tuning gate is not met: the trial ended in tuning, nothing is frozen")
    p = variant(tuned["chosen_variant"])
    assert p == tuned["chosen_params"]
    blocks: list[dict[str, Any]] = []
    while trial.state in ("developing", "open"):
        if trial.state == "open":  # a judge run that died after its freeze: finish that block
            first, last = trial.open_window
        else:
            first, last = trial.freeze(p)
        d = load(trial)
        assert d.newest <= last.strftime("%Y%m%d")
        years = np.arange(first.year, last.year + 1)
        row = evaluate(d, p, years)
        late = [v for y, v in row["turn_excess_by_year"].items() if y >= 2018]
        marks = {
            # pro rata before the last block: 11 of 16 turns ahead
            "turns_ahead": row["turns_ahead"] * 16 >= 11 * row["trades"],
            "double_cost": row["mean_turn_excess_double_cost"] > 0,
            # turns sold from January 2018; met by default while none is open
            "latest_turns": not late or float(np.mean(late)) > 0,
        }
        block = {
            "variant": tuned["chosen_variant"],
            "params": p,
            "window": [first.isoformat(), last.isoformat()],
            "newest_date_read": d.newest,
            "result": None,
            "extra_ok": all(marks.values()),
            "extra_marks": marks,
            "mean_turn_excess_from_2018": float(np.mean(late)) if late else None,
            **row,
            **details(d, p, years),
        }
        blocks.append(block)
        payload = {**HEADER, **block, "blocks": blocks}
        _write("judge.json", payload)  # before the record, so a failed write leaves the block open
        block["result"] = payload["result"] = result = trial.record(
            params=p,
            excess=row["excess"],
            placebo_share=row["placebo_share"],
            extra_ok=block["extra_ok"],
            note=f"variant {tuned['chosen_variant']}: {row['trades']} turns, "
            f"{row['turns_ahead']} ahead, mean turn excess {row['mean_turn_excess']:+.2%} "
            f"({row['mean_turn_excess_double_cost']:+.2%} at double cost); kill rule, cash limit "
            "and pre-report block skipped (paper portfolios); benchmark is French's market",
        )
        _write("judge.json", payload)
        print(
            f"{first} to {last}: {result}: excess {row['excess']:+.2f} pts/yr, lower placebo "
            f"share {row['placebo_share']:.0%} (pass {PASS:.0%}, shadow {SHADOW:.0%}), "
            f"{row['turns_ahead']}/{row['trades']} turns ahead, extra_ok {block['extra_ok']}",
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
        raise SystemExit("usage: python -m trials.small_loser_year_end.run tune|judge")
    stage(open_trial())
