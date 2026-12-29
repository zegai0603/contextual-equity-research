from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    PaperExecutionRecord,
    TradeIntentInvalidation,
)
from quant_research.services.paper_execution import (
    PaperExecutionError,
    PaperExecutionService,
)
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _approved_intent,
    _crashed_pending_execution,
    _settings,
)


@pytest.mark.asyncio
async def test_locked_kill_switch_blocks_entry_and_requires_exact_confirmation(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    portfolio = await portfolio_source.get_snapshot()
    intent = _approved_intent(session, portfolio, policy=True)
    service = PaperExecutionService(session, _settings(), FakeExecutionClient(), portfolio_source)
    with pytest.raises(PaperExecutionError, match="kill_switch_locked"):
        await service.submit_policy_entry(intent.id)
    with pytest.raises(PaperExecutionError, match="type exactly"):
        service.set_control(
            action="enable",
            reason="Enable bounded paper verification",
            reviewer="tester",
            typed_confirmation="ENABLE",
        )
    state = service.set_control(
        action="enable",
        reason="Enable bounded paper verification",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    assert state["transmission_ready"] is True


@pytest.mark.asyncio
async def test_policy_entry_is_submitted_once_and_idempotent(session: Session) -> None:
    portfolio_source = FakePortfolioSource()
    portfolio = await portfolio_source.get_snapshot()
    intent = _approved_intent(session, portfolio, policy=True)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Enable bounded paper verification",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    execution = await service.submit_policy_entry(intent.id)
    assert execution["environment"] == "paper"
    assert execution["status"] == "accepted"
    assert Decimal(execution["worst_case_notional"]) <= intent.maximum_notional
    assert client.submit_count == 1
    assert (await service.submit_policy_entry(intent.id))["id"] == execution["id"]
    assert client.submit_count == 1
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 1


@pytest.mark.asyncio
async def test_preflight_blocks_stale_quote_closed_market_and_high_price(session: Session) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Enable bounded paper verification",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    client.market_open = False
    with pytest.raises(PaperExecutionError, match="regular market session"):
        await service.submit_policy_entry(intent.id)
    client.market_open = True
    client.quote_time = datetime.now(UTC) - timedelta(minutes=10)
    with pytest.raises(PaperExecutionError, match="stale"):
        await service.submit_policy_entry(intent.id)
    client.quote_time = datetime.now(UTC)
    client.price = Decimal("100")
    with pytest.raises(PaperExecutionError, match="entry ceiling"):
        await service.submit_policy_entry(intent.id)
    assert client.submit_count == 0


@pytest.mark.asyncio
async def test_unknown_submission_outcome_locks_further_transmission(session: Session) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    client.raise_timeout = True
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Enable bounded paper verification",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    execution = await service.submit_policy_entry(intent.id)
    assert execution["status"] == "reconciliation_required"
    assert service.control_state()["transmission_ready"] is False


@pytest.mark.asyncio
async def test_timeout_after_broker_acceptance_reconciles_without_duplicate(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    client.timeout_after_accept = True
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Enable bounded paper verification",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    execution = await service.submit_policy_entry(intent.id)
    assert execution["status"] == "accepted"
    assert client.submit_count == 1


@pytest.mark.asyncio
async def test_restart_before_submit_recovers_durable_outbox(session: Session) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Enable bounded paper verification",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    client.crash_before_submit = True
    with pytest.raises(SystemExit):
        await service.submit_policy_entry(intent.id)
    persisted = session.scalar(select(PaperExecutionRecord))
    assert persisted is not None and persisted.status == "submission_pending"
    client.crash_before_submit = False
    result = await PaperExecutionService(session, _settings(), client, portfolio_source).reconcile()
    assert result["failures"] == []
    assert persisted.status == "accepted"
    assert client.submit_count == 2  # one crashed before mutation, one recovered


@pytest.mark.asyncio
async def test_locked_read_only_reconciliation_never_recovers_pending_outbox(
    session: Session,
) -> None:
    _, client, service, _ = await _crashed_pending_execution(session)
    service.set_control(
        action="disable",
        reason="Keep broker mutations locked",
        reviewer="tester",
        typed_confirmation="DISABLE PAPER EXECUTION",
    )
    submits_before = client.submit_count

    result = await service.reconcile(allow_recovery_submission=False)
    execution = session.scalar(select(PaperExecutionRecord))

    assert execution is not None and execution.status == "submission_pending"
    assert result["recovery_submissions_allowed"] is False
    assert result["recovery_deferred"] == [str(execution.id)]
    assert result["failures"] == []
    assert client.submit_count == submits_before
    assert client.cancel_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_mode", ["kill_switch", "expired", "invalidated", "closed", "above_ceiling"]
)
async def test_outbox_recovery_repeats_every_send_gate(session: Session, failure_mode: str) -> None:
    _, client, service, intent = await _crashed_pending_execution(session)
    if failure_mode == "kill_switch":
        service.set_control(
            action="disable",
            reason="Lock after the simulated process crash",
            reviewer="tester",
            typed_confirmation="DISABLE PAPER EXECUTION",
        )
    elif failure_mode == "expired":
        session.execute(
            update(ApprovedTradeIntentRecord)
            .where(ApprovedTradeIntentRecord.id == intent.id)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        session.commit()
    elif failure_mode == "invalidated":
        session.add(
            TradeIntentInvalidation(
                trade_intent_id=intent.id,
                reason="test_invalidation",
                observed_hash="a" * 64,
                details={},
            )
        )
        session.commit()
    elif failure_mode == "closed":
        client.market_open = False
    else:
        client.price = Decimal("100")
    result = await service.reconcile()
    execution = session.scalar(select(PaperExecutionRecord))
    assert execution is not None
    assert execution.status == "reconciliation_required"
    assert result["failures"]
    assert client.submit_count == 1
    assert service.control_state()["transmission_ready"] is False
