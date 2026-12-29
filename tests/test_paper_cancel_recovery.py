from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    PaperExecutionEvent,
    PaperExecutionRecord,
)
from quant_research.services.autonomous_recovery import AutonomousCandidateRecovery
from quant_research.services.paper_execution import PaperExecutionError, PaperExecutionService
from quant_research.services.research_workflow import ResearchWorkflow
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _approved_intent,
    _settings,
)


async def _open_target(
    session: Session,
) -> tuple[
    PaperExecutionService,
    FakeExecutionClient,
    FakePortfolioSource,
    dict[str, Any],
    PaperExecutionRecord,
]:
    portfolio = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(autonomous=True), client, portfolio)
    service.set_control(
        action="enable",
        reason="Verify cancellation recovery",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    entry = await service.submit_policy_entry(intent.id)
    client.orders[entry["client_order_id"]].update(
        status="filled",
        filled_qty=entry["quantity"],
        filled_avg_price="8.75",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio.positions["TEST"] = Decimal(entry["quantity"])
    await service.reconcile()
    target = await service.ensure_policy_target_exit(entry["id"])
    record = session.get(PaperExecutionRecord, target["id"])
    assert record is not None
    # Exercise the target-maintenance cancellation caller as well as policy/manual exits.
    record.limit_price = Decimal("15")
    client.orders[record.client_order_id]["limit_price"] = "15"
    session.commit()
    return service, client, portfolio, entry, record


async def _cancel(
    service: PaperExecutionService, entry: dict[str, Any], target: PaperExecutionRecord, caller: str
) -> dict[str, Any]:
    if caller == "manual":
        return await service.cancel(
            target.id, reviewer="tester", typed_confirmation="CANCEL TEST PAPER"
        )
    if caller == "policy":
        return await service.submit_policy_exit(entry["id"], reason="downside_threshold_reached")
    return await service.ensure_policy_target_exit(entry["id"])


@pytest.mark.parametrize("caller", ["manual", "policy", "maintenance"])
async def test_pending_cancel_waits_without_delete_or_replacement(
    session: Session, caller: str
) -> None:
    service, client, _, entry, target = await _open_target(session)
    target.status = "pending_cancel"
    client.orders[target.client_order_id].update(
        status="pending_cancel", updated_at=datetime.now(UTC).isoformat()
    )
    session.commit()
    for _ in range(2):
        result = await _cancel(service, entry, target, caller)
        assert result["status"] == "pending_cancel"
    assert client.cancel_count == 0
    assert client.submit_count == 2
    assert target.reconciliation_error is None
    assert service.control_state()["kill_switch"] == "enabled"


@pytest.mark.parametrize("caller", ["manual", "policy", "maintenance"])
@pytest.mark.parametrize(
    "status,filled", [("pending_cancel", 0), ("pending_cancel", 3), ("canceled", 3), ("filled", -1)]
)
async def test_cancel_422_reconciles_race_before_releasing_quantity(
    session: Session, monkeypatch: pytest.MonkeyPatch, caller: str, status: str, filled: int
) -> None:
    service, client, portfolio, entry, target = await _open_target(session)
    quantity = target.quantity if filled == -1 else Decimal(filled)

    async def reject_cancel(broker_order_id: str) -> bool:
        assert broker_order_id == target.broker_order_id
        client.cancel_count += 1
        client.orders[target.client_order_id].update(
            status=status,
            filled_qty=str(quantity),
            filled_avg_price="15" if quantity else None,
            updated_at=datetime.now(UTC).isoformat(),
        )
        portfolio.positions["TEST"] -= quantity
        request = httpx.Request("DELETE", "https://paper-api.alpaca.markets/v2/orders/test")
        response = httpx.Response(422, request=request, json={"message": "cancel race"})
        raise httpx.HTTPStatusError("cancel race", request=request, response=response)

    monkeypatch.setattr(client, "cancel_order", reject_cancel)
    result = await _cancel(service, entry, target, caller)
    assert target.status == status
    assert target.filled_quantity == quantity
    assert target.reconciliation_error is None
    assert client.cancel_count == 1
    replacement = caller != "manual" and status == "canceled"
    assert client.submit_count == (3 if replacement else 2)
    if replacement:
        assert Decimal(result["quantity"]) == Decimal(entry["quantity"]) - quantity
    else:
        assert result["id"] == target.id
    rejection = session.scalar(
        select(PaperExecutionEvent).where(
            PaperExecutionEvent.event_type.endswith("cancel_rejected")
        )
    )
    assert rejection is not None
    assert rejection.payload["reason"] == "cancel race"


@pytest.mark.parametrize(
    "failure",
    ["active_422", "missing", "identity", "invalid_fill", "read_timeout", "cancel_timeout"],
)
async def test_ambiguous_cancel_never_releases_quantity(
    session: Session, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    service, client, _, entry, target = await _open_target(session)

    async def cancel(broker_order_id: str) -> bool:
        client.cancel_count += 1
        if failure == "cancel_timeout":
            raise httpx.ReadTimeout("cancel response lost")
        if failure == "active_422":
            request = httpx.Request("DELETE", "https://paper-api.alpaca.markets/v2/orders/test")
            response = httpx.Response(422, request=request, json={"message": "not cancelable"})
            raise httpx.HTTPStatusError("not cancelable", request=request, response=response)
        if failure == "missing":
            client.orders.clear()
            return False
        order = client.orders[target.client_order_id]
        order.update(status="canceled", updated_at=datetime.now(UTC).isoformat())
        if failure == "identity":
            order["id"] = "another-order"
        elif failure == "invalid_fill":
            order["filled_qty"] = str(target.quantity + 1)
        elif failure == "read_timeout":
            client.order_read_error = httpx.ReadTimeout("broker unavailable")
        return True

    monkeypatch.setattr(client, "cancel_order", cancel)
    with pytest.raises((PaperExecutionError, httpx.ReadTimeout)):
        await service.ensure_policy_target_exit(entry["id"])
    assert client.submit_count == 2
    if failure not in {"read_timeout", "cancel_timeout"}:
        assert target.status == "reconciliation_required"
        assert service.control_state()["kill_switch"] == "locked"
    else:
        assert target.status == "accepted"


@pytest.mark.parametrize("caller", ["manual", "policy", "maintenance"])
async def test_pending_cancel_reconciles_terminal_partial_fill_without_another_delete(
    session: Session, caller: str
) -> None:
    service, client, portfolio, entry, target = await _open_target(session)
    target.status = "pending_cancel"
    client.orders[target.client_order_id].update(
        status="canceled",
        filled_qty="3",
        filled_avg_price="15",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio.positions["TEST"] -= Decimal("3")
    session.commit()
    result = await _cancel(service, entry, target, caller)
    assert target.status == "canceled"
    assert target.filled_quantity == Decimal("3")
    assert client.cancel_count == 0
    assert client.submit_count == (2 if caller == "manual" else 3)
    if caller != "manual":
        assert Decimal(result["quantity"]) == Decimal(entry["quantity"]) - 3


@pytest.mark.parametrize("status", ["done_for_day", "replaced"])
@pytest.mark.parametrize("reject", [False, True])
async def test_cancel_does_not_release_day_suspended_or_replaced_order(
    session: Session, monkeypatch: pytest.MonkeyPatch, status: str, reject: bool
) -> None:
    service, client, _, entry, target = await _open_target(session)

    async def cancel(broker_order_id: str) -> bool:
        client.orders[target.client_order_id].update(
            status=status,
            updated_at=datetime.now(UTC).isoformat(),
        )
        if reject:
            request = httpx.Request("DELETE", "https://paper-api.alpaca.markets/v2/orders/test")
            response = httpx.Response(422, request=request)
            raise httpx.HTTPStatusError("not cancelable", request=request, response=response)
        return True

    monkeypatch.setattr(client, "cancel_order", cancel)
    with pytest.raises(PaperExecutionError, match="may still execute"):
        await service.ensure_policy_target_exit(entry["id"])
    assert client.submit_count == 2
    assert target.status == "reconciliation_required"
    assert target.reconciliation_error == "cancel_order_quantity_not_released"
    assert service.control_state()["kill_switch"] == "locked"


@pytest.mark.parametrize("status", ["done_for_day", "replaced"])
@pytest.mark.parametrize("caller", ["manual", "policy", "maintenance"])
async def test_existing_nonfinal_sell_cannot_be_skipped_for_new_exit(
    session: Session, status: str, caller: str
) -> None:
    service, client, _, entry, target = await _open_target(session)
    target.status = status
    client.orders[target.client_order_id].update(
        status=status,
        updated_at=datetime.now(UTC).isoformat(),
    )
    session.commit()
    with pytest.raises(PaperExecutionError, match="may still execute"):
        await _cancel(service, entry, target, caller)
    assert client.cancel_count == 0
    assert client.submit_count == 2
    assert target.reconciliation_error == "cancel_order_quantity_not_released"


@pytest.mark.parametrize("status", ["done_for_day", "replaced"])
async def test_existing_nonfinal_buy_blocks_new_security_entry(
    session: Session, status: str
) -> None:
    service, client, _, entry, _ = await _open_target(session)
    existing = session.get(PaperExecutionRecord, entry["id"])
    assert existing is not None
    existing.status = status
    existing.filled_quantity = Decimal("0")
    intent = session.get(ApprovedTradeIntentRecord, existing.trade_intent_id)
    assert intent is not None
    empty = ResearchWorkflow(session).ingest_portfolio(await FakePortfolioSource().get_snapshot())
    session.commit()
    with pytest.raises(PaperExecutionError, match="outstanding paper buy"):
        service.preflight.entry_baseline(intent, empty)
    assert AutonomousCandidateRecovery(session).recover_policy_candidates(datetime.now(UTC)) == []
    assert client.submit_count == 2


@pytest.mark.parametrize("status", ["done_for_day", "replaced"])
async def test_reconcile_keeps_nonfinal_order_visible_and_locks_replacement(
    session: Session, status: str
) -> None:
    service, client, _, _, target = await _open_target(session)
    target.status = status
    client.orders[target.client_order_id].update(
        status=status,
        updated_at=datetime.now(UTC).isoformat(),
    )
    session.commit()
    result = await service.reconcile(allow_recovery_submission=False)
    assert result["checked"] == 1
    assert client.submit_count == 2
    assert client.cancel_count == 0
    if status == "replaced":
        assert result["status"] == "blocked_state"
        assert target.reconciliation_error == "broker_replacement_unreconciled"
        assert service.control_state()["kill_switch"] == "locked"
    else:
        assert result["status"] == "ok"
        assert target.status == "done_for_day"
        assert target.reconciliation_error is None
        client.orders[target.client_order_id].update(
            status="new",
            updated_at=datetime.now(UTC).isoformat(),
        )
        resumed = await service.reconcile(allow_recovery_submission=False)
        assert resumed["status"] == "ok"
        assert target.status == "new"
