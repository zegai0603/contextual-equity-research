from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.adapters.alpaca import AlpacaPaperExecutionClient
from quant_research.api.main import app
from quant_research.db.models import (
    PaperExecutionEvent,
    PaperExecutionRecord,
    PortfolioSnapshot,
    TradeIntentInvalidation,
)
from quant_research.services.autonomous_paper import (
    AutonomousPaperService,
)
from quant_research.services.paper_execution import (
    RESTING_TARGET_REASON,
    TERMINAL_STATUSES,
    PaperExecutionError,
    PaperExecutionService,
)
from quant_research.services.research_workflow import ResearchWorkflow
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _approved_intent,
    _settings,
)
from tests.trade_ready_support import _fixture_store


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_recovery_submission", [False, True])
async def test_reconcile_observes_account_without_open_fills(
    session: Session, monkeypatch, allow_recovery_submission: bool
) -> None:
    source = FakePortfolioSource()
    read = AsyncMock(wraps=source.get_snapshot)
    monkeypatch.setattr(source, "get_snapshot", read)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, source)

    result = await service.reconcile(allow_recovery_submission=allow_recovery_submission)

    assert result["status"] == "ok"
    assert result["checked"] == result["changed"] == 0
    read.assert_awaited_once()
    assert session.scalar(select(func.count()).select_from(PortfolioSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(PaperExecutionEvent)) == 0
    assert client.submit_count == client.cancel_count == 0


@pytest.mark.asyncio
async def test_account_read_outage_without_fills_defers_and_preserves_old_observation(
    session: Session, monkeypatch
) -> None:
    source = FakePortfolioSource()
    service = PaperExecutionService(session, _settings(), FakeExecutionClient(), source)
    before = ResearchWorkflow(session).ingest_portfolio(await source.get_snapshot())
    monkeypatch.setattr(source, "get_snapshot", AsyncMock(side_effect=httpx.ReadTimeout("offline")))
    result = await service.reconcile(allow_recovery_submission=False)

    assert result["status"] == "deferred_connectivity"
    assert result["failures"] == []
    assert result["connectivity_failures"] == ["portfolio_sync:ReadTimeout"]
    assert session.scalar(select(func.count()).select_from(PortfolioSnapshot)) == 1
    assert session.get(PortfolioSnapshot, before.id).as_of == before.as_of


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_ticker", [False, True])
async def test_invalid_account_without_fills_blocks_without_persisting_partial_state(
    session: Session, monkeypatch, unknown_ticker: bool
) -> None:
    source = FakePortfolioSource()
    if unknown_ticker:
        source.positions["UNKNOWN"] = Decimal("1")
    else:
        monkeypatch.setattr(source, "get_snapshot", AsyncMock(side_effect=ValueError("invalid")))
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, source)
    result = await service.reconcile(allow_recovery_submission=False)

    assert result["status"] == "blocked_state"
    assert len(result["failures"]) == 1
    assert result["connectivity_failures"] == []
    assert service.control_state()["kill_switch"] == "locked"
    assert session.scalar(select(func.count()).select_from(PortfolioSnapshot)) == 0
    assert client.submit_count == client.cancel_count == 0


@pytest.mark.asyncio
async def test_orphan_and_fill_mismatch_lock_reconciliation(session: Session) -> None:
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
    execution = await service.submit_policy_entry(intent.id)
    order = client.orders[execution["client_order_id"]]
    order["filled_qty"] = str(Decimal(execution["quantity"]) + 1)
    client.orders["contextual-orphan"] = {
        "id": "orphan",
        "client_order_id": "contextual-orphan",
        "status": "accepted",
    }
    result = await service.reconcile()
    assert any("orphan_broker_order" in item for item in result["failures"])
    assert session.get(PaperExecutionRecord, execution["id"]).status == "reconciliation_required"
    assert service.control_state()["kill_switch"] == "locked"


@pytest.mark.asyncio
async def test_cancel_is_separate_typed_and_idempotent(session: Session) -> None:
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
    execution = await service.submit_policy_entry(intent.id)
    order = client.orders[execution["client_order_id"]]
    order.update(
        status="partially_filled",
        filled_qty="10",
        filled_avg_price="8.70",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio_source.positions["TEST"] = Decimal("10")
    await service.reconcile()
    with pytest.raises(PaperExecutionError, match="type exactly"):
        await service.cancel(execution["id"], reviewer="tester", typed_confirmation="CANCEL")
    canceled = await service.cancel(
        execution["id"], reviewer="tester", typed_confirmation="CANCEL TEST PAPER"
    )
    assert canceled["status"] == "canceled"
    assert Decimal(canceled["filled_quantity"]) == Decimal("10")
    await service.cancel(execution["id"], reviewer="tester", typed_confirmation="CANCEL TEST PAPER")
    assert client.cancel_count == 1


@pytest.mark.asyncio
async def test_cancel_missing_order_is_ambiguous_and_locks(session: Session) -> None:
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
    execution = await service.submit_policy_entry(intent.id)
    client.cancel_missing = True
    with pytest.raises(PaperExecutionError, match="ambiguous"):
        await service.cancel(
            execution["id"], reviewer="tester", typed_confirmation="CANCEL TEST PAPER"
        )
    record = session.get(PaperExecutionRecord, execution["id"])
    assert record is not None and record.status == "reconciliation_required"
    assert service.control_state()["kill_switch"] == "locked"


@pytest.mark.asyncio
async def test_stale_or_terminal_broker_snapshot_cannot_regress_zero_fill_state(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Verify broker event ordering",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    execution = await service.submit_policy_entry(intent.id)
    order = client.orders[execution["client_order_id"]]
    terminal_at = datetime.now(UTC) + timedelta(seconds=2)
    order.update(status="canceled", filled_qty="0", updated_at=terminal_at.isoformat())
    reconciled = await service.reconcile()
    record = session.get(PaperExecutionRecord, execution["id"])
    assert reconciled["failures"] == []
    assert record is not None and record.status == "canceled"

    stale_at = terminal_at - timedelta(seconds=1)
    order.update(status="accepted", updated_at=stale_at.isoformat())
    assert service.ledger.apply_broker_order(record, order, "stale_snapshot") is True
    assert record.status == "reconciliation_required"
    assert record.reconciliation_error == "broker_status_regressed_after_terminal"
    assert record.last_broker_event_at is not None
    assert record.last_broker_event_at.replace(tzinfo=UTC) == terminal_at

    record.status = "accepted"
    record.reconciliation_error = None
    session.commit()
    assert service.ledger.apply_broker_order(record, order, "out_of_order_snapshot") is True
    assert record.status == "reconciliation_required"
    assert record.reconciliation_error == "broker_event_time_regressed"
    assert record.last_broker_event_at.replace(tzinfo=UTC) == terminal_at


@pytest.mark.asyncio
async def test_partial_fills_are_monotonic_audited_state_changes(
    session: Session, monkeypatch
) -> None:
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
    execution = await service.submit_policy_entry(intent.id)
    order = client.orders[execution["client_order_id"]]
    first_fill_at = datetime.now(UTC)
    order.update(
        status="partially_filled",
        filled_qty="100",
        filled_avg_price="8.70",
        updated_at=first_fill_at.isoformat(),
    )
    portfolio_source.positions["TEST"] = Decimal("100")
    first = await service.reconcile()
    record = session.get(PaperExecutionRecord, execution["id"])
    assert record is not None
    assert record.filled_quantity == Decimal("100")
    assert record.filled_avg_price == Decimal("8.70")
    assert record.first_filled_at is not None
    assert record.first_filled_at.replace(tzinfo=UTC) == first_fill_at
    events_after_first = session.scalar(select(func.count()).select_from(PaperExecutionEvent))
    order.update(
        filled_qty="200",
        filled_avg_price="8.72",
        updated_at=(datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
    )
    portfolio_source.positions["TEST"] = Decimal("200")
    account_capture = await portfolio_source.get_snapshot()
    monkeypatch.setattr(portfolio_source, "get_snapshot", AsyncMock(return_value=account_capture))
    second = await service.reconcile()
    events_after_second = session.scalar(select(func.count()).select_from(PaperExecutionEvent))
    assert first["failures"] == second["failures"] == []
    assert record.filled_quantity == Decimal("200")
    assert record.filled_avg_price == Decimal("8.72")
    assert record.first_filled_at is not None
    assert record.first_filled_at.replace(tzinfo=UTC) == first_fill_at
    assert events_after_second > events_after_first
    replay = await service.reconcile()
    assert replay["changed"] == 0
    assert (
        session.scalar(select(func.count()).select_from(PaperExecutionEvent)) == events_after_second
    )
    authority = {column.name: getattr(intent, column.name) for column in intent.__table__.columns}
    later_capture = account_capture.model_copy(update={"as_of": datetime.now(UTC)})
    monkeypatch.setattr(portfolio_source, "get_snapshot", AsyncMock(return_value=later_capture))
    observed = await service.reconcile()
    assert observed["changed"] == 1
    latest_event = session.scalar(
        select(PaperExecutionEvent).order_by(PaperExecutionEvent.event_at.desc())
    )
    assert latest_event.event_type == "portfolio_synced"
    assert (
        session.scalar(select(func.count()).select_from(PaperExecutionEvent))
        == events_after_second + 1
    )
    assert {
        column.name: getattr(intent, column.name) for column in intent.__table__.columns
    } == authority
    assert record.filled_quantity == Decimal("200")
    assert record.first_filled_at.replace(tzinfo=UTC) == first_fill_at
    assert client.submit_count == 1 and client.cancel_count == 0
    order.update(
        status="new",
        filled_qty="200",
        updated_at=(datetime.now(UTC) + timedelta(seconds=2)).isoformat(),
    )
    status_regressed = await service.reconcile()
    assert status_regressed["failures"]
    assert record.status == "reconciliation_required"
    assert record.filled_quantity == Decimal("200")
    order.update(
        status="partially_filled",
        filled_qty="150",
        updated_at=(datetime.now(UTC) + timedelta(seconds=3)).isoformat(),
    )
    regressed = await service.reconcile()
    assert regressed["failures"]
    assert record.status == "reconciliation_required"
    assert record.filled_quantity == Decimal("200")


@pytest.mark.asyncio
async def test_partial_fill_growth_replaces_target_with_exact_remaining_coverage(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    settings = _settings(autonomous=True)
    execution_service = PaperExecutionService(session, settings, client, portfolio_source)
    execution_service.set_control(
        action="enable",
        reason="Verify partial-fill target synchronization",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    buy = await execution_service.submit_policy_entry(intent.id)
    buy_order = client.orders[buy["client_order_id"]]
    buy_order.update(
        status="partially_filled",
        filled_qty="100",
        filled_avg_price="8.70",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio_source.positions["TEST"] = Decimal("100")
    await execution_service.reconcile()
    autonomous = AutonomousPaperService(
        session, settings, client, portfolio_source, object_store=_fixture_store(session)
    )
    await autonomous.trading.process_exits()

    first_target = session.scalar(
        select(PaperExecutionRecord).where(PaperExecutionRecord.side == "sell")
    )
    assert first_target is not None and first_target.quantity == Decimal("100")

    buy_order.update(
        filled_qty="200",
        filled_avg_price="8.72",
        updated_at=(datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
    )
    portfolio_source.positions["TEST"] = Decimal("200")
    reconciled = await execution_service.reconcile()
    actions = await autonomous.trading.process_exits()

    sells = list(
        session.scalars(
            select(PaperExecutionRecord)
            .where(PaperExecutionRecord.side == "sell")
            .order_by(PaperExecutionRecord.attempt_number)
        )
    )
    active = [sell for sell in sells if sell.status not in TERMINAL_STATUSES]
    assert reconciled["failures"] == []
    assert [sell.status for sell in sells] == ["canceled", "accepted"]
    assert len(active) == 1
    assert active[0].quantity - active[0].filled_quantity == Decimal("200")
    assert actions[0]["reason"] == RESTING_TARGET_REASON
    assert client.cancel_count == 1
    assert client.submit_count == 3


@pytest.mark.asyncio
async def test_material_event_flags_reunderwriting_and_preserves_protective_target(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    settings = _settings(autonomous=True)
    execution_service = PaperExecutionService(session, settings, client, portfolio_source)
    execution_service.set_control(
        action="enable",
        reason="Verify material-event re-underwriting",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    buy = await execution_service.submit_policy_entry(intent.id)
    buy_order = client.orders[buy["client_order_id"]]
    buy_order.update(
        status="filled",
        filled_qty=buy_order["qty"],
        filled_avg_price="8.70",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio_source.positions["TEST"] = Decimal(str(buy_order["qty"]))
    await execution_service.reconcile()
    autonomous = AutonomousPaperService(
        session, settings, client, portfolio_source, object_store=_fixture_store(session)
    )
    await autonomous.trading.process_exits()
    target = session.scalar(select(PaperExecutionRecord).where(PaperExecutionRecord.side == "sell"))
    entry = session.get(PaperExecutionRecord, buy["id"])
    assert target is not None and entry is not None
    session.add(
        TradeIntentInvalidation(
            trade_intent_id=intent.id,
            reason="new_material_filing_or_event",
            observed_hash="material-event-fixture",
            details={"classification": "unresolved"},
            created_at=entry.created_at + timedelta(seconds=1),
        )
    )
    session.add(
        TradeIntentInvalidation(
            trade_intent_id=intent.id,
            reason="research_snapshot_changed",
            observed_hash="benign-reunderwriting-refresh",
            details={"classification": "benign_refresh"},
            created_at=entry.created_at + timedelta(seconds=2),
        )
    )
    session.commit()
    submits_before = client.submit_count
    cancels_before = client.cancel_count

    first = await autonomous.trading.process_exits()
    duplicate_cycle = await autonomous.trading.process_exits()

    session.refresh(target)
    assert first[0]["status"] == "reunderwriting_required"
    assert first[0]["reason"] == "material_event_reunderwriting_required"
    assert duplicate_cycle[0]["status"] == "reunderwriting_required"
    assert target.status == "accepted"
    assert client.submit_count == submits_before
    assert client.cancel_count == cancels_before
    with pytest.raises(PaperExecutionError, match="approved_intent_invalidated"):
        await execution_service.submit_policy_entry(intent.id)


@pytest.mark.asyncio
async def test_locked_cycle_reconciles_fills_without_any_fake_broker_mutation(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    settings = _settings(autonomous=True)
    execution_service = PaperExecutionService(session, settings, client, portfolio_source)
    execution_service.set_control(
        action="enable",
        reason="Create deterministic fake order",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    buy = await execution_service.submit_policy_entry(intent.id)
    record = session.get(PaperExecutionRecord, buy["id"])
    assert record is not None
    remote = client.orders[buy["client_order_id"]]
    remote.update(
        status="filled",
        filled_qty=remote["qty"],
        filled_avg_price="8.70",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio_source.positions["TEST"] = Decimal(str(remote["qty"]))
    execution_service.set_control(
        action="disable",
        reason="Observe while locked",
        reviewer="tester",
        typed_confirmation="DISABLE PAPER EXECUTION",
    )
    before = (
        client.submit_count,
        client.cancel_count,
        client.order_read_count,
        client.order_list_count,
    )

    result = await AutonomousPaperService(
        session, settings, client, portfolio_source, object_store=_fixture_store(session)
    ).run_cycle()
    session.refresh(record)

    assert result["status"] == "emergency_stopped"
    assert result["reconciliation"]["recovery_submissions_allowed"] is False
    assert record.status == "filled"
    assert record.filled_quantity == Decimal(str(remote["qty"]))
    assert client.submit_count == before[0]
    assert client.cancel_count == before[1]
    assert client.order_read_count > before[2]
    assert client.order_list_count > before[3]


@pytest.mark.asyncio
async def test_terminal_partial_fill_always_syncs_authoritative_portfolio(
    session: Session,
) -> None:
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
    execution = await service.submit_policy_entry(intent.id)
    order = client.orders[execution["client_order_id"]]
    order.update(
        status="canceled",
        filled_qty="100",
        filled_avg_price="8.70",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio_source.positions["TEST"] = Decimal("100")
    result = await service.reconcile()
    record = session.get(PaperExecutionRecord, execution["id"])
    assert result["failures"] == []
    assert record is not None and record.status == "canceled"
    assert record.filled_quantity == Decimal("100")
    event_types = list(
        session.scalars(
            select(PaperExecutionEvent.event_type).where(
                PaperExecutionEvent.execution_id == record.id
            )
        )
    )
    assert "portfolio_synced" in event_types


@pytest.mark.asyncio
async def test_reconciliation_persists_only_state_changes(session: Session) -> None:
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
    await service.submit_policy_entry(intent.id)
    before = session.scalar(select(func.count()).select_from(PaperExecutionEvent))
    first = await service.reconcile()
    after_first = session.scalar(select(func.count()).select_from(PaperExecutionEvent))
    second = await service.reconcile()
    after_second = session.scalar(select(func.count()).select_from(PaperExecutionEvent))
    assert first["failures"] == second["failures"] == []
    assert before == after_first == after_second


@pytest.mark.asyncio
async def test_connectivity_outage_defers_without_mutating_or_locking_execution(
    session: Session,
) -> None:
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
    execution = await service.submit_policy_entry(intent.id)
    client.order_read_error = httpx.ConnectError("device is offline")
    client.order_listing_error = httpx.ReadTimeout("connection dropped")

    deferred = await service.reconcile()
    record = session.get(PaperExecutionRecord, execution["id"])

    assert deferred["status"] == "deferred_connectivity"
    assert deferred["failures"] == []
    assert len(deferred["connectivity_failures"]) == 2
    assert record is not None and record.status == "accepted"
    assert record.reconciliation_error is None
    assert service.control_state()["transmission_ready"] is True

    client.order_read_error = None
    client.order_listing_error = None
    recovered = await service.reconcile()
    assert recovered["status"] == "ok"
    assert recovered["failures"] == recovered["connectivity_failures"] == []
    assert service.control_state()["transmission_ready"] is True


@pytest.mark.asyncio
async def test_autonomous_cycle_defers_all_trading_during_connectivity_outage(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    client = FakeExecutionClient()
    client.order_listing_error = httpx.ConnectError("device is offline")
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    )
    service.execution.set_control(
        action="enable",
        reason="Enable bounded paper verification",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    result = await service.run_cycle()

    assert result["status"] == "deferred_connectivity"
    assert result["reconciliation"]["failures"] == []
    assert "entries" not in result
    assert "exits" not in result
    assert service.execution.control_state()["transmission_ready"] is True


def test_api_exposes_no_arbitrary_or_live_order_route() -> None:
    paths = set(app.openapi()["paths"])
    assert not any("live" in path or path in {"/orders", "/broker/orders"} for path in paths)


def test_execution_client_rejects_non_paper_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(AlpacaPaperExecutionClient, "base_url", "https://api.alpaca.markets")
    with pytest.raises(ValueError, match="not allowlisted"):
        AlpacaPaperExecutionClient("key", "secret")
