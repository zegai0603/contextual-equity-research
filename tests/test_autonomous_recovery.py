from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    CandidateStatusTransition,
    PaperExecutionRecord,
    TradeIntentInvalidation,
)
from quant_research.domain.enums import CandidateStatus
from quant_research.services.autonomous_paper import AutonomousPaperService
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _add_test_security,
    _daily_queue_candidate,
    _settings,
)
from tests.trade_ready_support import _fixture_store


@pytest.mark.asyncio
async def test_fill_drift_reunderwrites_unfilled_candidate_without_reentry(
    session: Session,
) -> None:
    filled_candidate = _daily_queue_candidate(session)
    _add_test_security(session, "NEXT")
    next_candidate = _daily_queue_candidate(session, "NEXT")
    portfolio_source = FakePortfolioSource()
    client = FakeExecutionClient()
    client.price = Decimal("8.50")
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    )
    service.execution.set_control(
        action="enable",
        reason="Verify portfolio-change re-underwriting",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    first_cycle = await service.run_cycle()
    assert len(first_cycle["entries"]) == 1
    first_execution = session.scalar(
        select(PaperExecutionRecord).where(PaperExecutionRecord.symbol == "TEST")
    )
    assert first_execution is not None
    first_order = client.orders[first_execution.client_order_id]
    first_order.update(
        status="filled",
        filled_qty=str(first_execution.quantity),
        filled_avg_price="8.50",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio_source.positions["TEST"] = first_execution.quantity

    second_cycle = await service.run_cycle()
    third_cycle = await service.run_cycle()

    assert any(
        item["candidate_id"] == str(next_candidate.id)
        for item in second_cycle["preparation"]["recovered"]
    )
    assert len(second_cycle["approved"]) == 1
    assert len(second_cycle["entries"]) == 1
    executions = list(
        session.scalars(select(PaperExecutionRecord).order_by(PaperExecutionRecord.created_at))
    )
    assert [(item.symbol, item.side) for item in executions] == [
        ("TEST", "buy"),
        ("TEST", "sell"),
        ("NEXT", "buy"),
    ]
    assert executions[0].filled_quantity > 0
    assert third_cycle["entries"] == []
    assert client.submit_count == 3
    assert filled_candidate.status == CandidateStatus.APPROVED_TRADE_INTENT
    assert next_candidate.status == CandidateStatus.APPROVED_TRADE_INTENT


@pytest.mark.asyncio
async def test_expired_intent_returns_to_underwriting_and_gets_new_intent(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    await service.research.prepare_candidates()
    approved, blocks = service.research.approve_ready_candidates()
    assert len(approved) == 1 and blocks == []
    old_intent = session.scalar(select(ApprovedTradeIntentRecord))
    assert old_intent is not None
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == old_intent.id)
        .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    session.commit()

    preparation = await service.research.prepare_candidates()
    reapproved, blocks = service.research.approve_ready_candidates()

    assert preparation["recovered"][0]["candidate_id"] == str(candidate.id)
    assert len(reapproved) == 1 and blocks == []
    intents = list(
        session.scalars(
            select(ApprovedTradeIntentRecord).order_by(ApprovedTradeIntentRecord.created_at)
        )
    )
    assert len(intents) == 2
    assert intents[0].id == old_intent.id
    assert intents[1].id != old_intent.id
    assert intents[1].expires_at.replace(tzinfo=UTC) > datetime.now(UTC)


@pytest.mark.asyncio
async def test_expired_policy_candidate_recovery_is_audited_and_idempotent(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        workflow_run_id="paper-lifecycle-test-run",
        object_store=_fixture_store(session),
    )
    await service.research.prepare_candidates()
    approved, blocks = service.research.approve_ready_candidates()
    assert len(approved) == 1 and blocks == []
    now = datetime.now(UTC)
    intent = session.scalar(
        select(ApprovedTradeIntentRecord).order_by(ApprovedTradeIntentRecord.created_at.desc())
    )
    assert intent is not None
    candidate.expires_at = now - timedelta(minutes=2)
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(expires_at=now - timedelta(minutes=1))
    )
    session.commit()

    def reject_ledger_write(*_: object) -> None:
        raise RuntimeError("controlled autonomous ledger failure")

    event.listen(CandidateStatusTransition, "before_insert", reject_ledger_write)
    try:
        with pytest.raises(RuntimeError, match="controlled autonomous ledger failure"):
            service.recovery.recover_policy_candidates(now)
    finally:
        event.remove(CandidateStatusTransition, "before_insert", reject_ledger_write)
    session.rollback()
    session.refresh(candidate)
    assert candidate.status == CandidateStatus.APPROVED_TRADE_INTENT

    recovered = service.recovery.recover_policy_candidates(now)

    assert recovered == [
        {
            "candidate_id": str(candidate.id),
            "status": CandidateStatus.EXPIRED.value,
            "reason": "candidate_expired",
        }
    ]
    transition = session.scalar(
        select(CandidateStatusTransition).where(
            CandidateStatusTransition.candidate_id == candidate.id,
            CandidateStatusTransition.new_status == CandidateStatus.EXPIRED,
        )
    )
    assert transition is not None
    assert transition.reason == "candidate_expired"
    assert transition.workflow_name == "paper_lifecycle"
    assert transition.workflow_run_id == "paper-lifecycle-test-run"
    assert transition.expiry_cutoff is not None

    count = session.query(CandidateStatusTransition).count()
    assert service.recovery.recover_policy_candidates(now) == []
    assert session.query(CandidateStatusTransition).count() == count


@pytest.mark.asyncio
async def test_terminal_zero_fill_entry_is_invalidated_and_retried_once(
    session: Session,
) -> None:
    _daily_queue_candidate(session)
    portfolio_source = FakePortfolioSource()
    client = FakeExecutionClient()
    client.price = Decimal("8.50")
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    )
    service.execution.set_control(
        action="enable",
        reason="Verify terminal zero-fill recovery",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    await service.run_cycle()
    first_execution = session.scalar(select(PaperExecutionRecord))
    assert first_execution is not None
    client.orders[first_execution.client_order_id].update(
        status="canceled",
        updated_at=datetime.now(UTC).isoformat(),
    )
    await service.execution.reconcile()

    retry_cycle = await service.run_cycle()
    repeat_cycle = await service.run_cycle()

    executions = list(
        session.scalars(select(PaperExecutionRecord).where(PaperExecutionRecord.side == "buy"))
    )
    assert len(executions) == 2
    assert len({item.trade_intent_id for item in executions}) == 2
    invalidation = session.scalar(
        select(TradeIntentInvalidation).where(
            TradeIntentInvalidation.trade_intent_id == first_execution.trade_intent_id,
            TradeIntentInvalidation.reason == "paper_entry_terminal_without_fill",
        )
    )
    assert invalidation is not None
    assert len(retry_cycle["entries"]) == 1
    assert repeat_cycle["entries"] == []
    assert client.submit_count == 2
