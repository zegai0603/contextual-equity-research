from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.config import Settings
from quant_research.db.models import FundamentalSnapshot, PriceBar, Security
from quant_research.services.daily_bars import completed_price_bars
from quant_research.services.entry_priority import (
    calculate_realization_priority,
    corporate_action_adjusted_closes,
    order_queue_items,
)
from quant_research.services.market_calendar import is_us_equity_session
from quant_research.services.paper_strategy import simulate_fifo_counterfactual


def _closes(step: str = "0.01") -> list[Decimal]:
    increment = Decimal(step)
    return [Decimal("10") + increment * index for index in range(21)]


def _priority(
    *,
    base: str,
    score: float = 80,
    closes: list[Decimal] | None = None,
):
    return calculate_realization_priority(
        observed_quote=Decimal("10"),
        base_target=Decimal(base),
        execution_score=score,
        closes=closes if closes is not None else _closes(),
        volatility_lookback=20,
        minimum_net_target_return=0.02,
        round_trip_cost_bps=20,
    )


def test_realization_velocity_settings_default_with_fifo_rollback() -> None:
    settings = Settings(_env_file=None)

    assert settings.autonomous_paper_entry_priority_mode == "realization_velocity"
    assert settings.autonomous_paper_priority_volatility_lookback == 20
    assert settings.autonomous_paper_priority_min_net_return == 0.02
    assert settings.backtest_round_trip_cost_bps == 20
    assert (
        Settings(
            _env_file=None, autonomous_paper_entry_priority_mode="fifo"
        ).autonomous_paper_entry_priority_mode
        == "fifo"
    )


def test_smaller_price_window_has_higher_realization_velocity() -> None:
    faster = _priority(base="10.50")
    slower = _priority(base="11.00")

    assert faster.accelerated is True
    assert slower.accelerated is True
    assert faster.target_window < slower.target_window
    assert faster.realization_velocity_bps is not None
    assert slower.realization_velocity_bps is not None
    assert faster.realization_velocity_bps > slower.realization_velocity_bps


def test_quality_weight_scales_velocity_without_changing_move_time() -> None:
    high_quality = _priority(base="10.50", score=90)
    low_quality = _priority(base="10.50", score=45)

    assert high_quality.move_sessions == low_quality.move_sessions
    assert high_quality.realization_velocity_bps == pytest.approx(
        2 * float(low_quality.realization_velocity_bps or 0)
    )


def test_two_percent_net_floor_is_inclusive() -> None:
    at_floor = _priority(base="10.22")
    below_floor = _priority(base="10.219999")

    assert at_floor.net_target_return == pytest.approx(0.02)
    assert at_floor.accelerated is True
    assert below_floor.accelerated is False
    assert below_floor.fallback_reason == "net_target_return_below_floor"


def test_missing_and_zero_volatility_fall_back_to_fifo() -> None:
    missing = _priority(base="10.50", closes=_closes()[:-1])
    zero = _priority(base="10.50", closes=[Decimal("10")] * 21)

    assert missing.accelerated is False
    assert missing.fallback_reason == "insufficient_daily_returns"
    assert zero.accelerated is False
    assert zero.fallback_reason == "zero_daily_volatility"


def test_completed_bar_selector_excludes_incomplete_future_and_non_sessions(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    start = date(2026, 7, 10)
    price = Decimal("10")
    for offset in range(40):
        day = start + timedelta(days=offset)
        price += Decimal("0.01")
        session.add(
            PriceBar(
                security_id=security.id,
                timestamp=datetime(day.year, day.month, day.day, 20, tzinfo=UTC),
                open=price,
                high=price,
                low=price,
                close=price,
                volume=1000,
                feed="iex",
                delay_seconds=0,
                created_at=datetime(day.year, day.month, day.day, 23, tzinfo=UTC),
            )
        )
    # A later observation for the same completed session deterministically wins.
    session.add(
        PriceBar(
            security_id=security.id,
            timestamp=datetime(2026, 8, 11, 21, tzinfo=UTC),
            open=Decimal("99"),
            high=Decimal("99"),
            low=Decimal("99"),
            close=Decimal("99"),
            volume=1000,
            feed="sip",
            delay_seconds=0,
            created_at=datetime(2026, 8, 11, 23, tzinfo=UTC),
        )
    )
    session.commit()

    bars = completed_price_bars(
        session,
        security.id,
        as_of=datetime(2026, 8, 12, 14, tzinfo=UTC),
        sessions=21,
    )

    assert len(bars) == 21
    assert all(is_us_equity_session(bar.timestamp.date()) for bar in bars)
    assert max(bar.timestamp.date() for bar in bars) == date(2026, 8, 11)
    assert bars[-1].close == Decimal("99")


def test_corporate_action_adjusted_closes_use_processed_split_and_dividend(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    bars = [
        PriceBar(
            security_id=security.id,
            timestamp=datetime(2026, 8, 10, 20, tzinfo=UTC),
            open=Decimal("10"),
            high=Decimal("10"),
            low=Decimal("10"),
            close=Decimal("10"),
            volume=100,
            feed="sip",
            delay_seconds=0,
        ),
        PriceBar(
            security_id=security.id,
            timestamp=datetime(2026, 8, 11, 20, tzinfo=UTC),
            open=Decimal("20"),
            high=Decimal("20"),
            low=Decimal("20"),
            close=Decimal("20"),
            volume=100,
            feed="sip",
            delay_seconds=0,
        ),
    ]
    session.add_all(bars)
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=datetime(2026, 8, 12, 12, tzinfo=UTC),
            fiscal_period="latest_available",
            metrics={
                "share_actions_coverage": {
                    "contract": "share-actions.v1",
                    "complete": True,
                    "source": "alpaca_corporate_actions",
                    "availability_basis": "historical_public_source",
                    "observed_at": "2026-08-12T12:00:00Z",
                    "start": "2026-08-01",
                    "end": "2026-08-12",
                    "actions": [
                        {
                            "id": "split-1",
                            "source_reference": "fixture:split-1",
                            "type": "forward_splits",
                            "effective_date": "2026-08-11",
                            "process_date": "2026-08-10",
                            "new_rate": "2",
                            "old_rate": "1",
                        },
                        {
                            "id": "dividend-1",
                            "source_reference": "fixture:dividend-1",
                            "type": "cash_dividends",
                            "currency": "USD",
                            "retrieved_at": "2026-08-12T12:00:00Z",
                            "effective_date": "2026-08-11",
                            "process_date": "2026-08-10",
                            "cash": "1",
                        },
                    ],
                }
            },
            calculation_version="test",
        )
    )
    session.commit()
    assert corporate_action_adjusted_closes(
        session, security.id, bars, as_of=datetime(2026, 8, 12, 14, tzinfo=UTC)
    ) == [Decimal("4"), Decimal("20")]


def test_corporate_action_adjusted_closes_preserve_raw_on_unknown_coverage(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    bar = PriceBar(
        security_id=security.id,
        timestamp=datetime(2026, 8, 11, 20, tzinfo=UTC),
        open=Decimal("10"),
        high=Decimal("10"),
        low=Decimal("10"),
        close=Decimal("10"),
        volume=100,
        feed="sip",
        delay_seconds=0,
    )
    session.add_all(
        [
            bar,
            FundamentalSnapshot(
                security_id=security.id,
                as_of=datetime(2026, 8, 12, 12, tzinfo=UTC),
                fiscal_period="latest_available",
                metrics={"share_actions_coverage": {"complete": False}},
                calculation_version="test",
            ),
        ]
    )
    session.commit()
    assert (
        corporate_action_adjusted_closes(
            session, security.id, [bar], as_of=datetime(2026, 8, 12, 14, tzinfo=UTC)
        )
        == []
    )
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=datetime(2026, 8, 12, 13, tzinfo=UTC),
            fiscal_period="latest_available",
            metrics={
                "share_actions_coverage": {
                    "contract": "share-actions.v1",
                    "complete": True,
                    "source": "alpaca_corporate_actions",
                    "availability_basis": "historical_public_source",
                    "observed_at": "2026-08-12T12:00:00Z",
                    "start": "2026-08-01",
                    "end": "2026-08-12",
                    "actions": [],
                }
            },
            calculation_version="test",
        )
    )
    session.commit()
    assert corporate_action_adjusted_closes(
        session, security.id, [bar], as_of=datetime(2026, 8, 12, 14, tzinfo=UTC)
    ) == [Decimal("10")]


def test_queue_ties_are_deterministic_and_fallbacks_follow_accelerated() -> None:
    common = {
        "state": "accelerated",
        "realization_velocity_bps": 12.0,
        "target_window": 0.05,
        "candidate_final_score": 80.0,
        "execution_quality_score": 60.0,
        "intent_created_at": "2026-08-12T00:00:00+00:00",
        "fifo_rank": 2,
    }
    items = [
        common | {"intent_id": "b"},
        common | {"intent_id": "a", "fifo_rank": 3},
        {
            "intent_id": "fallback",
            "state": "fifo_fallback",
            "fifo_rank": 1,
        },
    ]

    ordered = order_queue_items(items, "realization_velocity")

    assert [item["intent_id"] for item in ordered] == ["a", "b", "fallback"]
    assert [item["velocity_rank"] for item in ordered] == [1, 2, 3]
    assert all("rank" not in item and "velocity_rank" not in item for item in items)
    fifo = order_queue_items(items, "fifo")
    assert [item["intent_id"] for item in fifo] == ["fallback", "b", "a"]


def test_fifo_counterfactual_uses_downside_first_on_same_session(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    bar = PriceBar(
        security_id=security.id,
        timestamp=datetime(2026, 8, 11, 20, tzinfo=UTC),
        open=Decimal("10"),
        high=Decimal("11"),
        low=Decimal("9"),
        close=Decimal("10.50"),
        volume=1000,
        feed="iex",
        delay_seconds=0,
    )

    outcome = simulate_fifo_counterfactual(
        entry_price=Decimal("10"),
        base_target=Decimal("11"),
        downside_value=Decimal("9"),
        maximum_holding_days=20,
        future_bars=[bar],
        round_trip_cost_bps=20,
    )

    assert outcome["reason"] == "downside_threshold_reached"
    assert Decimal(outcome["modeled_net_pnl_per_share"]) == Decimal("-1.020")


def test_priority_requires_complete_action_window_and_uses_provider_dividend_rate():
    from quant_research.services.entry_priority import adjust_closes_for_corporate_actions

    as_of = datetime(2026, 8, 12, 14, tzinfo=UTC)
    dates = [date(2026, 8, 10), date(2026, 8, 11)]
    coverage = {
        "contract": "share-actions.v1",
        "complete": True,
        "source": "alpaca_corporate_actions",
        "availability_basis": "historical_public_source",
        "observed_at": as_of.isoformat(),
        "start": "2026-08-01",
        "end": "2026-08-12",
        "actions": [
            {
                "id": "dividend",
                "source_reference": "alpaca:dividend",
                "type": "cash_dividends",
                "currency": "USD",
                "retrieved_at": "2026-08-12T12:00:00Z",
                "effective_date": "2026-08-11",
                "process_date": "2026-08-10",
                "rate": "1",
            }
        ],
    }
    assert adjust_closes_for_corporate_actions(
        [Decimal(100), Decimal(99)], dates, coverage, as_of=as_of
    ) == [Decimal(99), Decimal(99)]
    for invalid in (
        coverage | {"end": "2026-08-10"},
        coverage | {"start": "2026-08-11"},
        coverage | {"actions": [None]},
    ):
        assert (
            adjust_closes_for_corporate_actions(
                [Decimal(100), Decimal(99)], dates, invalid, as_of=as_of
            )
            == []
        )


def test_priority_cash_adjustment_requires_currency_but_not_future_payment() -> None:
    from quant_research.services.entry_priority import adjust_closes_for_corporate_actions

    as_of = datetime(2026, 6, 10, 22, tzinfo=UTC)
    dates = [date(2026, 6, 8), date(2026, 6, 9), date(2026, 6, 10)]
    action = {
        "id": "cash",
        "source_reference": "fixture:cash",
        "type": "cash_dividends",
        "effective_date": "2026-06-09",
        "process_date": "2026-06-30",
        "retrieved_at": "2026-06-08T12:00:00Z",
        "currency": "USD",
        "cash": "1",
    }
    coverage = {
        "contract": "share-actions.v1",
        "complete": True,
        "source": "alpaca_corporate_actions",
        "availability_basis": "observed",
        "observed_at": "2026-06-10T21:00:00Z",
        "start": "2026-06-01",
        "end": "2026-06-10",
        "actions": [action],
    }
    closes = [Decimal(100), Decimal(99), Decimal(99)]
    assert (
        adjust_closes_for_corporate_actions(closes, dates, coverage, as_of=as_of)
        == [Decimal(99)] * 3
    )
    for invalid in [
        action | {"currency": None},
        action | {"currency": "CAD"},
        action | {"retrieved_at": "2026-06-11T12:00:00Z"},
    ]:
        assert (
            adjust_closes_for_corporate_actions(
                closes,
                dates,
                coverage | {"actions": [invalid]},
                as_of=as_of,
            )
            == []
        )
