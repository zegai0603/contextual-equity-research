from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.backtesting import earnings_drift
from quant_research.backtesting.earnings_drift import (
    DriftSecurity,
    EarningsRelease,
    PriceHistory,
    Reaction,
    Trade,
    benchmark_return,
    build_reactions,
    collect_releases,
    earnings_releases,
    eligible_drift_universe,
    first_exit,
    price_histories,
    reaction_day,
    summarize,
)
from quant_research.config import Settings
from quant_research.db.models import Security
from quant_research.services.market_calendar import NEW_YORK, nth_us_equity_session_after

SETTINGS = Settings(_env_file=None)


def _sessions(start: date, count: int) -> list[date]:
    days = [nth_us_equity_session_after(start - timedelta(days=1), 1)]
    while len(days) < count:
        days.append(nth_us_equity_session_after(days[-1], 1))
    return days


def _history(
    closes: list[float],
    *,
    start: date = date(2024, 1, 2),
    opens: dict[int, float] | None = None,
    lows: dict[int, float] | None = None,
    volumes: dict[int, float] | None = None,
) -> PriceHistory:
    count = len(closes)
    return PriceHistory(
        dates=_sessions(start, count),
        open=[(opens or {}).get(day, close) for day, close in enumerate(closes)],
        high=[close * 1.01 for close in closes],
        low=[(lows or {}).get(day, close * 0.99) for day, close in enumerate(closes)],
        close=list(closes),
        volume=[(volumes or {}).get(day, 1_000_000.0 + day % 3) for day in range(count)],
        raw_close=list(closes),
    )


def _reaction(ticker: str = "AAA", index: int = 24, **overrides: Any) -> Reaction:
    values: dict[str, Any] = {
        "ticker": ticker,
        "accession": f"{ticker}-{index}",
        "day": date(2024, 1, 2),
        "index": index,
        "day_one_return": 0.05,
        "day_one_excess": 0.05,
        "volume_z": 3.0,
        "price": 50.0,
        "atr": 1.0,
        "next_report": None,
        "rank": 0.95,
    }
    return Reaction(**(values | overrides))


def _trade(ticker: str, entry: date, exit_: date, rank: float = 0.9, net: float = 0.01) -> Trade:
    return Trade(ticker, f"{ticker}-{entry}", rank, entry, exit_, "time", net, net, 0.1)


def test_releases_are_primary_item_202_filings_on_the_utc_clock() -> None:
    recent = {
        "accessionNumber": ["a1", "a2", "a3", "a4"],
        "form": ["8-K", "8-K/A", "8-K", "10-Q"],
        "items": ["2.02,9.01", "2.02", "7.01", "2.02"],
        "acceptanceDateTime": ["2024-10-30T16:05:12.000Z"] * 4,
    }
    older = {
        "accessionNumber": ["a0", "a1"],
        "form": ["8-K", "8-K"],
        "items": ["2.02", "2.02,9.01"],
        "acceptanceDateTime": ["2024-07-30T07:00:00.000Z", "2024-10-30T16:05:12.000Z"],
    }

    releases = earnings_releases("AAA", [recent, older])

    assert [release.accession for release in releases] == ["a0", "a1"]
    # 16:05 UTC is 12:05 New York, mid-session: that session reacts, not the next one.
    assert releases[1].accepted_at == datetime(2024, 10, 30, 12, 5, 12, tzinfo=NEW_YORK)
    assert reaction_day(releases[1].accepted_at) == date(2024, 10, 30)


@pytest.mark.parametrize(
    ("accepted", "expected"),
    [
        # Before the open: that session reacts.
        (datetime(2024, 10, 30, 7, tzinfo=NEW_YORK), date(2024, 10, 30)),
        # After the close on a Friday: Monday reacts.
        (datetime(2024, 11, 1, 16, 5, tzinfo=NEW_YORK), date(2024, 11, 4)),
        # During the session: usually filed after a pre-market wire, so that session reacts.
        (datetime(2024, 10, 30, 12, tzinfo=NEW_YORK), date(2024, 10, 30)),
        # Before the open on Thanksgiving: Friday reacts.
        (datetime(2024, 11, 28, 7, tzinfo=NEW_YORK), date(2024, 11, 29)),
    ],
)
def test_reaction_day_is_the_first_session_traded_after_the_release(
    accepted: datetime, expected: date
) -> None:
    assert reaction_day(accepted) == expected


def test_reactions_measure_the_session_against_the_sector_and_know_the_next_report() -> None:
    closes = [50.0] * 40
    closes[30:] = [55.0] * 10
    stock = _history(closes, volumes={30: 5_000_000.0})
    sector = _history([100.0] * 30 + [101.0] * 10)
    after_close = datetime.combine(stock.dates[29], datetime.min.time(), NEW_YORK) + timedelta(
        hours=16, minutes=5
    )
    releases = [
        EarningsRelease("AAA", "early", after_close - timedelta(days=30)),
        EarningsRelease("AAA", "q1", after_close),
        # Item 2.02 filings later the same week supplement the event.
        EarningsRelease("AAA", "dup", after_close + timedelta(hours=1)),
        EarningsRelease("AAA", "supplement", after_close + timedelta(days=2)),
        # The next report has no bars yet but still bounds the q1 position.
        EarningsRelease("AAA", "q2", after_close + timedelta(days=60)),
    ]

    reactions = build_reactions(releases, {"AAA": stock, "XLK": sector}, {"AAA": "XLK"})

    by_accession = {reaction.accession: reaction for reaction in reactions}
    # The early release has no 20-session lookback.
    assert set(by_accession) == {"q1"}
    q1 = by_accession["q1"]
    assert (q1.day, q1.index) == (stock.dates[30], 30)
    assert q1.day_one_return == pytest.approx(0.10)
    assert q1.day_one_excess == pytest.approx(0.10 - 0.01)
    assert q1.volume_z is not None and q1.volume_z > 1_000
    # Nineteen quiet sessions of 1.00 range, then a gap from 50 to a 55.55 high.
    assert q1.atr == pytest.approx((19 * 1.0 + 55 * 1.01 - 50) / 20)
    assert q1.next_report == releases[4].accepted_at.date()
    # Too few earlier reactions to rank against.
    assert q1.rank is None


def test_rank_counts_only_earlier_sessions_within_two_seasons() -> None:
    start = date(2023, 1, 3)
    old = [_reaction(f"O{i}", day=start, day_one_excess=10.0, rank=None) for i in range(50)]
    recent = [
        _reaction(f"R{i}", day=start + timedelta(days=100), day_one_excess=i / 100, rank=None)
        for i in range(100)
    ]
    later = start + timedelta(days=200)
    probe = _reaction("P", day=later, day_one_excess=0.5, rank=None)
    same_day = _reaction("S", day=later, day_one_excess=-1.0, rank=None)

    ranked = {
        item.ticker: item for item in earnings_drift._ranked([*old, *recent, probe, same_day])
    }

    # The old reactions fell out of the window and the same-day reaction is not yet known.
    assert ranked["P"].rank == pytest.approx(0.50)
    assert ranked["S"].rank == 0.0
    assert ranked["R0"].rank is None


def test_first_exit_sells_at_the_stop_a_gapped_open_or_the_clock() -> None:
    closes = [50.0] * 31
    sector = _history([100.0] * 31, opens={27: 99.0})
    intraday = _history(closes, lows={27: 47.0})
    gapped = _history(closes, opens={27: 45.0}, lows={27: 44.0})

    assert first_exit(intraday, 25, 48.0, 30) == (27, 48.0, False, "stop")
    assert first_exit(gapped, 25, 48.0, 30) == (27, 45.0, True, "stop")
    assert first_exit(_history(closes), 25, 48.0, 30) == (30, 50.0, False, "time")
    # A window that runs past the data is still open.
    assert first_exit(_history(closes), 25, 48.0, 40) is None
    # A gap fills at the open, so the sector is also read at its open.
    assert benchmark_return(gapped, sector, 25, 27, True) == pytest.approx(-0.01)
    assert benchmark_return(intraday, sector, 25, 27, False) == pytest.approx(0.0)


def test_summary_scores_trades_with_the_paper_gate_and_kill_rule() -> None:
    day = date(2024, 3, 4)
    # One position at a time, so the path's invested capital peaks at one 10% slot.
    losers = [
        _trade(f"L{i}", day + timedelta(days=2 * i), day + timedelta(days=2 * i + 1), net=-0.004)
        for i in range(20)
    ]

    summary = summarize(losers, SETTINGS, path="earnings_drift")

    assert (summary["realized_exit_lots"], Decimal(summary["capital_base"])) == (
        20,
        Decimal("0.1"),
    )
    assert float(summary["drawdown_to_capital"]) == pytest.approx(0.08)
    assert float(summary["net_excess_to_capital"]) == pytest.approx(-0.08)
    assert summary["net_excess_return_lower_bound"] == pytest.approx(-0.004)
    assert summary["profit_gate"]["status"] == "insufficient_sample"
    # Excess passes the -5% floor at lot 13, but the rule waits for 20 lots.
    assert summary["kill_rule"]["reason"] == "cumulative_net_excess_below_floor"
    assert summary["kill_rule"]["tripped_at"] == datetime.combine(
        day + timedelta(days=39), time(16), NEW_YORK
    )


async def test_releases_read_older_submission_pages_only_when_needed(tmp_path: Path) -> None:
    columns = {
        "accessionNumber": ["new", "old"],
        "form": ["8-K", "8-K"],
        "items": ["2.02", "2.02"],
        "acceptanceDateTime": ["2024-10-30T16:05:00.000Z", "2017-10-30T16:05:00.000Z"],
    }
    pages = {
        "CIK0000000001.json": {
            "filings": {
                "recent": columns,
                "files": [
                    {"name": "page-1.json", "filingFrom": "2010-01-01", "filingTo": "2017-12-31"},
                    {"name": "page-2.json", "filingFrom": "2018-01-01", "filingTo": "2019-06-30"},
                ],
            }
        },
        "page-2.json": columns
        | {
            "accessionNumber": ["mid", "older"],
            "acceptanceDateTime": ["2018-10-30T16:05:00.000Z", "2016-10-30T16:05:00.000Z"],
        },
    }
    fetched: list[str] = []

    async def fetch_json(url: str) -> dict[str, Any]:
        fetched.append(url)
        return pages[url.rsplit("/", 1)[1]]

    universe = [DriftSecurity("AAA", "0000000001", "XLK")]
    for _ in range(2):
        releases = await collect_releases(
            universe, fetch_json, start=date(2018, 1, 1), cache=tmp_path
        )
        assert [release.accession for release in releases] == ["mid", "new"]

    # The current page is always fresh; the older page comes from the cache the second time.
    assert [url.rsplit("/", 1)[1] for url in fetched] == [
        "CIK0000000001.json",
        "page-2.json",
        "CIK0000000001.json",
    ]


def test_histories_join_raw_closes_for_the_price_floor() -> None:
    def frame(rows: list[tuple[str, date, float]]) -> pl.DataFrame:
        return pl.DataFrame(
            [
                {"ticker": t, "date": d, "open": c, "high": c, "low": c, "close": c, "volume": 1.0}
                for t, d, c in rows
            ],
            schema=earnings_drift._BAR_SCHEMA,
        )

    first, second = date(2024, 1, 3), date(2024, 1, 2)
    histories = price_histories(
        frame([("AAA", first, 2.0), ("AAA", second, 1.0), ("BBB", second, 3.0)]),
        frame([("AAA", second, 10.0)]),
    )

    assert histories["AAA"].dates == [second, first]
    assert list(histories["AAA"].raw_close) == [10.0, 0.0]
    assert list(histories["BBB"].close) == [3.0]


def test_universe_is_todays_eligible_issuers_with_their_sector_benchmark(
    session: Session,
) -> None:
    primary = session.scalars(select(Security)).one()
    copied = {
        column.key: getattr(primary, column.key)
        for column in Security.__table__.columns
        if column.key not in {"id", "ticker", "avg_daily_dollar_volume"}
    }
    # A second, less liquid share class of the same issuer would double count its reports.
    session.add(Security(**copied, ticker="TESTB", avg_daily_dollar_volume=Decimal("9000000")))
    session.flush()

    universe = eligible_drift_universe(session, datetime.now(NEW_YORK))

    assert universe == [DriftSecurity("TEST", "0000123456", "XLK")]
