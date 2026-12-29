from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.config import Settings
from quant_research.db.models import (
    PaperExecutionControlEvent,
    PaperExecutionRecord,
    PaperPathKillEvent,
    StrategyPosition,
)
from quant_research.domain.execution_schemas import ActivityResponse
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.services.activity import ACTIVITY_LIMIT, activity_feed
from quant_research.services.market_calendar import previous_us_equity_session
from tests.paper_execution_support import _approved_intent

SETTINGS = Settings(_env_file=None, backtest_round_trip_cost_bps=20)
# Monday 19 Oct 2026, 10:00 in New York.
NOW = datetime(2026, 10, 19, 14, 0, tzinfo=UTC)
FRIDAY = date(2026, 10, 16)
THURSDAY = date(2026, 10, 15)
MONDAY = date(2026, 10, 19)


def _fill(
    intent_id: object, side: str, price: str, at: datetime, **overrides: object
) -> PaperExecutionRecord:
    values: dict[str, object] = {
        "trade_intent_id": intent_id,
        "client_order_id": f"{side}-{at.isoformat()}",
        "broker_order_id": f"broker-{side}-{at.isoformat()}",
        "environment": "paper",
        "symbol": "TEST",
        "side": side,
        "submission_mode": "autonomous_policy",
        "policy_reason": "entry_policy_passed"
        if side == "buy"
        else "base_value_target_resting_limit",
        "attempt_number": 1,
        "baseline_quantity": Decimal("0"),
        "quantity": Decimal("10"),
        "limit_price": Decimal(price),
        "worst_case_notional": Decimal("10") * Decimal(price),
        "filled_quantity": Decimal("10"),
        "filled_avg_price": Decimal(price),
        "request_hash": f"hash-{side}-{at.isoformat()}",
        "status": "filled",
        "submitted_at": at,
        "first_filled_at": at,
        "last_reconciled_at": at,
    }
    return PaperExecutionRecord(**(values | overrides))


def _position(ticker: str, **overrides: object) -> StrategyPosition:
    values: dict[str, object] = {
        "layer": "drift_long",
        "ticker": ticker,
        "sector_ticker": "XLK",
        "accession": f"{ticker}-acc",
        "status": "open",
        "signal_date": THURSDAY,
        "entry_date": FRIDAY,
        "weight": 0.1,
        "details": {"atr": 1.0, "rank": 0.9},
    }
    return StrategyPosition(**(values | overrides))


def test_previous_session_skips_weekends_and_holidays() -> None:
    assert previous_us_equity_session(MONDAY) == FRIDAY
    assert previous_us_equity_session(date(2026, 10, 17)) == FRIDAY
    # Thanksgiving 2026 is Thursday 26 Nov.
    assert previous_us_equity_session(date(2026, 11, 27)) == date(2026, 11, 25)


def test_the_feed_merges_both_accounts_since_fridays_session(session: Session) -> None:
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            # The approval checks portfolio freshness against the wall clock.
            as_of=utc_now(),
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper", "authoritative": True},
        ),
        policy=True,
    )
    friday_morning = datetime(2026, 10, 16, 14, 31, tzinfo=UTC)
    session.add_all(
        [
            _fill(intent.id, "buy", "10", friday_morning),
            _fill(intent.id, "sell", "11", datetime(2026, 10, 16, 19, 50, tzinfo=UTC)),
            _position(
                "ACME",
                details={"atr": 1.0, "entry_price": 18.2, "quantity": 412.0},
            ),
            _position(
                "DONE",
                status="closed",
                entry_date=date(2026, 9, 1),
                exit_date=FRIDAY,
                exit_reason="time",
                net_return=0.031,
                details={"entry_price": 20.0, "exit_price": 20.7, "quantity": 100.0},
            ),
            _position(
                "FOO",
                status="skipped",
                signal_date=FRIDAY,
                entry_date=MONDAY,
                created_at=datetime(2026, 10, 19, 12, 45, tzinfo=UTC),
                details={"skip_reason": "earnings_report_within_2_sessions:2026-10-21"},
            ),
            _position(
                "STALE",
                status="skipped",
                signal_date=date(2026, 10, 14),
                entry_date=THURSDAY,
                details={"skip_reason": "no_free_slot"},
            ),
            # Recorded Friday evening for a trip dated to Wednesday's losing exit.
            PaperPathKillEvent(
                path="drift_long",
                reason="net_excess_floor",
                tripped_at=datetime(2026, 10, 14, 20, 0, tzinfo=UTC),
                created_at=datetime(2026, 10, 16, 21, 0, tzinfo=UTC),
                evidence={},
            ),
            # An automatic lock and its release cover the research account only.
            PaperExecutionControlEvent(
                action="disable",
                reason="automatic lock after reconciliation failure",
                reviewer="system",
                confirmation_hash="1" * 64,
                created_at=datetime(2026, 10, 16, 15, 0, tzinfo=UTC),
            ),
            PaperExecutionControlEvent(
                action="disable",
                reason="broker outage",
                reviewer="zk",
                confirmation_hash="0" * 64,
                created_at=datetime(2026, 10, 19, 13, 0, tzinfo=UTC),
            ),
        ]
    )
    session.flush()

    feed = ActivityResponse.model_validate(activity_feed(session, SETTINGS, NOW))

    assert feed.since == FRIDAY
    assert [(event.kind, event.ticker or event.path) for event in feed.events] == [
        ("stopped", None),
        ("skipped", "FOO"),
        ("killed", "drift_long"),
        # A strategy exit has no time and sorts at the close, after the 15:50 research sale.
        ("sold", "DONE"),
        ("sold", "TEST"),
        ("stopped", None),
        ("bought", "TEST"),
        ("bought", "ACME"),
    ]
    stop, skip, kill, strategy_sale, research_sale, lock, research_buy, strategy_buy = feed.events
    assert (stop.account, stop.actor, stop.reason) == (None, "zk", "broker outage")
    assert (skip.account, skip.session, skip.reason) == (
        "strategy",
        MONDAY,
        "earnings_report_within_2_sessions:2026-10-21",
    )
    assert (kill.account, kill.at) == ("strategy", datetime(2026, 10, 16, 21, 0, tzinfo=UTC))
    assert (lock.account, lock.actor) == ("research", "system")
    assert research_sale.path == "reverse_expectations"
    # The scorecard's own lot: bought at $10, sold at $11, less 20 bps of modelled costs.
    assert research_sale.lot_return == pytest.approx(0.1 - 0.002)
    assert research_sale.reason == "base_value_target_resting_limit"
    assert research_buy.reason is None
    assert (strategy_sale.at, strategy_sale.session, strategy_sale.lot_return) == (
        None,
        FRIDAY,
        0.031,
    )
    # Strategy entries fill at the open.
    assert strategy_buy.at == datetime(2026, 10, 16, 13, 30, tzinfo=UTC)
    assert (strategy_buy.quantity, strategy_buy.price) == (412.0, 18.2)
    assert feed.omitted == 0


def test_the_feed_keeps_the_newest_events_and_counts_the_rest(session: Session) -> None:
    session.add_all(
        _position(
            f"T{index}",
            status="skipped",
            entry_date=MONDAY,
            created_at=NOW - timedelta(minutes=index),
            details={"skip_reason": "no_free_slot"},
        )
        for index in range(ACTIVITY_LIMIT + 3)
    )
    session.flush()

    feed = activity_feed(session, SETTINGS, NOW)

    assert len(feed["events"]) == ACTIVITY_LIMIT
    assert feed["events"][0]["ticker"] == "T0"
    assert feed["omitted"] == 3
