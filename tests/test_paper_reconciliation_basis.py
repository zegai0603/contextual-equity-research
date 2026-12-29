from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    FundamentalSnapshot,
    PaperExecutionRecord,
)
from quant_research.domain.execution_schemas import PaperExecutionResponse
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.market_calendar import is_us_equity_session
from quant_research.services.paper_execution import PaperExecutionService
from quant_research.services.paper_execution_read_model import PaperExecutionReadModel
from quant_research.services.price_basis import (
    _share_actions_coverage_at_cutoff,
    current_open_position_quantity,
)
from tests.paper_execution_support import FakeExecutionClient, FakePortfolioSource, _settings
from tests.share_basis_support import share_basis_metrics
from tests.test_paper_execution_orders import _open_reviewable_entry
from tests.trade_ready_support import _fixture_store


def test_share_coverage_projects_latest_object_without_snapshot_history(session):
    entry = _open_reviewable_entry(session)
    intent = session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
    cutoff = datetime.now(UTC) - timedelta(days=2)
    expected = {"source_reference": "fixture:last-known"}
    session.add(
        FundamentalSnapshot(
            security_id=intent.security_id,
            as_of=cutoff - timedelta(days=1),
            fiscal_period="known-coverage",
            metrics={"share_actions_coverage": expected},
            source_document_ids=[],
            calculation_version="fixture.v1",
        )
    )
    for index in range(90):
        session.add(
            FundamentalSnapshot(
                security_id=intent.security_id,
                as_of=cutoff - timedelta(minutes=100 - index),
                fiscal_period="unrelated-diagnostics",
                metrics={
                    "share_actions_coverage": [None, [], False, "invalid"][index % 4],
                    "diagnostics": "x" * 10_000,
                },
                source_document_ids=[],
                calculation_version="fixture.v1",
            )
        )
    session.commit()
    session.expunge_all()
    selected = []

    def observe(state):
        result = state.invoke_statement().freeze()
        selected.extend(result.data)
        return result()

    event.listen(session, "do_orm_execute", observe, retval=True)
    try:
        assert _share_actions_coverage_at_cutoff(session, intent, cutoff) == expected
    finally:
        event.remove(session, "do_orm_execute", observe)
    assert len(selected) == 1
    assert len(repr(selected)) < 100
    assert not session.identity_map


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        "closed",
        "partial",
        "pending_cancel",
        "error",
        "unreconciled",
        "missing_identity",
        "oversold",
        "incomplete_source",
        "conversion",
        "later_conversion",
        "split_close",
        "zero_cancel_clock_skew",
        "zero_cancel_future_event",
        "zero_cancel_future_reconciliation",
        "zero_cancel_unknown_send",
        "zero_cancel_pending",
        "zero_cancel_missing_reconciliation",
        "zero_cancel_missing_identity",
        "zero_cancel_missing_event",
        "zero_cancel_error",
        "zero_cancel_prior_fill",
        "positive_fill_clock_skew",
        "positive_cancel_clock_skew",
    ],
)
async def test_historical_close_requires_exact_reconciled_source_units(session, state):
    now = datetime.now(UTC)
    entered = (now - timedelta(days=10)).replace(hour=15, minute=0, second=0, microsecond=0)
    closed = entered + timedelta(days=4)
    entry = _open_reviewable_entry(session, filled_at=entered)
    entry.last_broker_event_at = entered
    entry.last_reconciled_at = entered + timedelta(seconds=1)
    intent = session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
    sell_quantity = Decimal(
        "5"
        if state == "partial"
        else "11"
        if state == "oversold"
        else "20"
        if state == "split_close"
        else "10"
    )
    sell = PaperExecutionRecord(
        trade_intent_id=entry.trade_intent_id,
        client_order_id="reconciled-close",
        broker_order_id=None if state == "missing_identity" else "broker-close",
        symbol="TEST",
        side="sell",
        quantity=sell_quantity,
        filled_quantity=sell_quantity,
        baseline_quantity=sell_quantity,
        limit_price=Decimal("9"),
        worst_case_notional=sell_quantity * 9,
        request_hash="closed",
        status="pending_cancel" if state == "pending_cancel" else "filled",
        first_filled_at=closed,
        last_broker_event_at=closed,
        last_reconciled_at=None if state == "unreconciled" else closed + timedelta(seconds=1),
        reconciliation_error="quantity_mismatch" if state == "error" else None,
    )
    if state in {"positive_fill_clock_skew", "positive_cancel_clock_skew"}:
        sell.last_broker_event_at = closed + timedelta(seconds=2)
        if state == "positive_cancel_clock_skew":
            sell.status = "canceled"
            sell.quantity = sell_quantity * 2
    sells = [sell]
    if state.startswith("zero_cancel_"):
        canceled = PaperExecutionRecord(
            trade_intent_id=entry.trade_intent_id,
            client_order_id="old-zero-fill-cancel",
            broker_order_id=None if state == "zero_cancel_missing_identity" else "broker-cancel",
            symbol="TEST",
            side="sell",
            attempt_number=2,
            quantity=Decimal("10"),
            filled_quantity=Decimal("0"),
            limit_price=Decimal("12"),
            worst_case_notional=Decimal("120"),
            request_hash="old-cancel",
            status=(
                "submission_unknown"
                if state == "zero_cancel_unknown_send"
                else "pending_cancel"
                if state == "zero_cancel_pending"
                else "canceled"
            ),
            first_filled_at=entered if state == "zero_cancel_prior_fill" else None,
            last_broker_event_at=(
                None
                if state == "zero_cancel_missing_event"
                else closed + timedelta(seconds=1)
                if state == "zero_cancel_future_event"
                else closed - timedelta(days=1) + timedelta(seconds=55)
            ),
            last_reconciled_at=(
                None
                if state == "zero_cancel_missing_reconciliation"
                else closed + timedelta(seconds=1)
                if state == "zero_cancel_future_reconciliation"
                else closed - timedelta(days=1)
            ),
            reconciliation_error="cancel_ambiguous" if state == "zero_cancel_error" else None,
        )
        session.add(canceled)
        sells.append(canceled)
    metrics = share_basis_metrics(closed - timedelta(seconds=1), price_as_of=closed)
    coverage = metrics["share_actions_coverage"]
    coverage["complete"] = state != "incomplete_source"
    if state in {"conversion", "split_close"}:
        action_day = entered.date() + timedelta(days=2)
        coverage["actions"] = [
            {
                "id": "source-action",
                "type": "stock_mergers" if state == "conversion" else "forward_splits",
                "effective_date": action_day.isoformat(),
                "process_date": action_day.isoformat(),
                "new_rate": "2",
                "old_rate": "1",
                "source_reference": "fixture:source-action",
                "retrieved_at": entered.isoformat(),
            }
        ]
    session.add(
        FundamentalSnapshot(
            security_id=intent.security_id,
            as_of=closed - timedelta(seconds=1),
            fiscal_period="closed-basis",
            metrics=metrics,
            source_document_ids=[],
            calculation_version="fixture.closed-basis.v1",
        )
    )
    # Current coverage is stale; a later conversion must not reopen a proven close.
    latest_coverage = dict(coverage)
    if state == "later_conversion":
        latest_coverage["actions"] = [
            {
                "id": "later-merger",
                "type": "stock_mergers",
                "effective_date": (closed.date() + timedelta(days=1)).isoformat(),
                "process_date": (closed.date() + timedelta(days=1)).isoformat(),
                "source_reference": "fixture:later-merger",
                "new_rate": "2",
                "old_rate": "1",
                "retrieved_at": now.isoformat(),
            }
        ]
    session.add(
        FundamentalSnapshot(
            security_id=intent.security_id,
            as_of=now + timedelta(seconds=1),
            fiscal_period="stale-current-basis",
            metrics={"share_actions_coverage": latest_coverage},
            source_document_ids=[],
            calculation_version="fixture.stale-basis.v1",
        )
    )
    session.add(sell)
    session.commit()
    remaining = current_open_position_quantity(
        session, intent, entry, sells, basis_cutoff=now + timedelta(seconds=2)
    )
    if state in {"closed", "later_conversion", "split_close", "zero_cancel_clock_skew"}:
        assert remaining == 0
        client = FakeExecutionClient()
        service = AutonomousPaperService(
            session,
            _settings(autonomous=True),
            client,
            FakePortfolioSource(),
            object_store=_fixture_store(session),
        )
        assert await service.trading.process_exits() == []
        assert client.submit_count == 0
        payload = PaperExecutionReadModel(session).execution_payload(entry)
        PaperExecutionResponse.model_validate(payload)
        check = payload["case_check"]
        assert check["status"] == "closed"
        assert check["review_required"] is False
        assert check["recommended_monitoring_decision"] is None
        assert check["current_review_price"] is None
        assert check["paper_mark_price"] is None
        assert check["entry_expectations"] is None
        assert check["outcome"] is None
        assert check["evidence_overdue"] is False
        assert check["data_quality"]["missing_fields"] == []
        assert check["paper_mark"]["quantity"] is None
        if state == "closed":
            history = PaperExecutionReadModel(session).list_executions(limit=1)
            assert [row["id"] for row in history] == [sell.id]
            monitor = PaperExecutionReadModel(session).list_executions(limit=1, include_active=True)
            assert {row["id"] for row in monitor} == {entry.id, sell.id}
            assert (
                next(row for row in monitor if row["side"] == "buy")["case_check"]["status"]
                == "closed"
            )
    else:
        assert remaining is None
        assert (
            PaperExecutionReadModel(session).execution_payload(entry)["case_check"]["status"]
            != "closed"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("source_complete", [True, False])
async def test_delayed_canceled_fill_reconciles_baseline_and_fill_share_units(
    session, source_complete
):
    now = datetime.now(UTC)
    before_split = (now - timedelta(days=10)).replace(hour=15, minute=0, second=0, microsecond=0)
    while not is_us_equity_session(before_split.date()):
        before_split -= timedelta(days=1)
    split_day = before_split.date() + timedelta(days=1)
    while not is_us_equity_session(split_day):
        split_day += timedelta(days=1)
    entry = _open_reviewable_entry(session, filled_at=before_split)
    snapshot = session.scalar(
        select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc())
    )
    coverage = dict(snapshot.metrics["share_actions_coverage"])
    coverage.update(
        complete=source_complete,
        observed_at=now.isoformat(),
        actions=[
            {
                "id": "sourced-split",
                "type": "forward_splits",
                "effective_date": split_day.isoformat(),
                "process_date": split_day.isoformat(),
                "retrieved_at": now.isoformat(),
                "new_rate": "2",
                "old_rate": "1",
                "source_reference": "fixture:provider-action/sourced-split",
            }
        ],
    )
    session.add(
        FundamentalSnapshot(
            security_id=snapshot.security_id,
            as_of=datetime.now(UTC),
            fiscal_period="split-reconciliation",
            metrics={**snapshot.metrics, "share_actions_coverage": coverage},
            source_document_ids=["fixture:provider-action/sourced-split"],
            calculation_version="fixture.split-reconciliation.v1",
        )
    )
    execution = PaperExecutionRecord(
        trade_intent_id=entry.trade_intent_id,
        client_order_id="delayed-presplit-target",
        broker_order_id="remote-target",
        environment="paper",
        symbol="TEST",
        side="sell",
        submission_mode="autonomous_policy",
        policy_reason="base_value_target_resting_limit",
        attempt_number=1,
        baseline_quantity=Decimal("10"),
        quantity=Decimal("10"),
        limit_price=Decimal("14"),
        worst_case_notional=Decimal("140"),
        filled_quantity=Decimal("0"),
        request_hash="a" * 64,
        status="accepted",
        submitted_at=before_split,
        last_broker_event_at=before_split,
    )
    session.add(execution)
    session.commit()
    client, portfolio = FakeExecutionClient(), FakePortfolioSource()
    portfolio.positions["TEST"] = Decimal("16")
    client.orders[execution.client_order_id] = {
        "id": "remote-target",
        "client_order_id": execution.client_order_id,
        "symbol": "TEST",
        "side": "sell",
        "qty": "10",
        "limit_price": "14",
        "status": "canceled",
        "filled_qty": "2",
        "filled_avg_price": "14",
        "submitted_at": before_split.isoformat(),
        "filled_at": (before_split + timedelta(hours=1)).isoformat(),
        "updated_at": (before_split + timedelta(hours=2)).isoformat(),
    }
    result = await PaperExecutionService(
        session, _settings(autonomous=True), client, portfolio
    ).reconcile(allow_recovery_submission=False)
    if source_complete:
        assert result["status"] != "blocked_state"
        assert execution.status == "canceled"
        assert execution.reconciliation_error is None
        assert execution.quantity == Decimal("10")
        assert execution.filled_quantity == Decimal("2")
    else:
        assert result["status"] == "blocked_state"
        assert execution.reconciliation_error == "paper_fill_share_basis_unavailable"
