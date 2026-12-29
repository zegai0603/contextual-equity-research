from __future__ import annotations

from quant_research.backtesting.limit_fills import COST_PER_SIDE, buy_limit_fill, sell_limit_fill


def test_a_gap_through_the_limit_fills_at_the_open() -> None:
    assert buy_limit_fill(10.0, open=9.5, low=9.4, volume=10_000, shares=100) == (100, 9.5)
    assert sell_limit_fill(10.0, open=10.5, high=10.6, volume=10_000, shares=100) == (100, 10.5)


def test_a_touch_does_not_fill_and_a_trade_through_fills_at_the_limit() -> None:
    assert buy_limit_fill(10.0, open=10.2, low=10.0, volume=10_000, shares=100) == (0, 0.0)
    assert buy_limit_fill(10.0, open=10.2, low=9.995, volume=10_000, shares=100) == (0, 0.0)
    assert buy_limit_fill(10.0, open=10.2, low=9.98, volume=10_000, shares=100) == (100, 10.0)
    assert buy_limit_fill(10.0, open=10.2, low=9.995, volume=10_000, shares=100, through=0) == (
        100,
        10.0,
    )


def test_a_fill_takes_at_most_its_share_of_the_days_volume() -> None:
    assert buy_limit_fill(10.0, open=9.5, low=9.4, volume=1_010, shares=100) == (50, 9.5)
    assert buy_limit_fill(
        10.0, open=9.5, low=9.4, volume=1_010, shares=100, participation=0.01
    ) == (10, 9.5)
    assert sell_limit_fill(10.0, open=9.8, high=10.2, volume=1_010, shares=100) == (50, 10.0)


def test_no_volume_or_too_little_for_one_share_fills_nothing() -> None:
    assert buy_limit_fill(10.0, open=9.5, low=9.4, volume=0, shares=100) == (0, 0.0)
    assert buy_limit_fill(10.0, open=9.5, low=9.4, volume=19, shares=100) == (0, 0.0)
    assert sell_limit_fill(10.0, open=10.5, high=10.6, volume=0, shares=100) == (0, 0.0)


def test_sell_mirrors_buy() -> None:
    assert sell_limit_fill(10.0, open=9.8, high=10.0, volume=10_000, shares=100) == (0, 0.0)
    assert sell_limit_fill(10.0, open=9.8, high=10.005, volume=10_000, shares=100) == (0, 0.0)
    assert sell_limit_fill(10.0, open=9.8, high=10.02, volume=10_000, shares=100) == (100, 10.0)
    assert COST_PER_SIDE == 0.001
