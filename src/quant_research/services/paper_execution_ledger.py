from __future__ import annotations

from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

import httpx
import orjson
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from quant_research.adapters.http import ProviderHostResolutionError, is_retryable_http_error
from quant_research.clock import aware_datetime, utc_now
from quant_research.config import Settings
from quant_research.db.models import (
    PaperExecutionEvent,
    PaperExecutionRecord,
)
from quant_research.payload_hash import hash_payload

# Arbitrary constant naming the one paper-control write lock shared by API, CLI and workers.
_CONTROL_WRITE_LOCK = 7_061_706_572


def lock_control_writes(session: Session) -> None:
    """Serialize control-event writers across processes until this transaction ends."""
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _CONTROL_WRITE_LOCK})


def decimal_text(value: Decimal) -> str:
    return format(value.normalize(), "f")


def alpaca_limit_price(value: Decimal) -> Decimal:
    """Normalize a positive equity limit to Alpaca's accepted price increment."""

    increment = Decimal("0.01") if value >= Decimal("1") else Decimal("0.0001")
    return value.quantize(increment, rounding=ROUND_FLOOR)


def alpaca_target_price(value: Decimal) -> Decimal:
    """Round a sell target up so the broker cannot fill below the versioned threshold."""

    increment = Decimal("0.01") if value >= Decimal("1") else Decimal("0.0001")
    return value.quantize(increment, rounding=ROUND_CEILING)


def safe_order(order: dict[str, Any]) -> dict[str, Any]:
    """Persist only bounded, non-secret broker fields."""

    allowed = (
        "id",
        "client_order_id",
        "symbol",
        "asset_class",
        "side",
        "type",
        "time_in_force",
        "qty",
        "filled_qty",
        "filled_avg_price",
        "limit_price",
        "status",
        "created_at",
        "submitted_at",
        "filled_at",
        "canceled_at",
        "expired_at",
        "failed_at",
        "replaced_at",
        "updated_at",
    )
    return {key: str(order[key]) for key in allowed if order.get(key) is not None}


def is_transient_broker_read_error(error: BaseException) -> bool:
    # DNS loss (sleep, network change) is connectivity; non-public answers stay safety errors.
    return is_retryable_http_error(error) or isinstance(
        error, (ConnectionError, TimeoutError, ProviderHostResolutionError)
    )


class PaperExecutionLedger:
    """Canonical durable event and broker-state mutation boundary."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        *,
        error_type: type[RuntimeError],
        broker_statuses: set[str],
        terminal_statuses: set[str],
        resting_target_reason: str,
    ) -> None:
        self.session = session
        self.settings = settings
        self.error_type = error_type
        self.broker_statuses = broker_statuses
        self.terminal_statuses = terminal_statuses
        self.resting_target_reason = resting_target_reason

    def apply_broker_order(
        self, execution: PaperExecutionRecord, order: dict[str, Any], event_type: str
    ) -> bool:
        safe = safe_order(order)
        broker_id = safe.get("id")
        status = safe.get("status") or "unknown"
        if status not in self.broker_statuses:
            self.mark_reconciliation_required(execution, f"unknown_broker_status:{status}")
            return True
        if execution.status in self.terminal_statuses and status != execution.status:
            self.mark_reconciliation_required(execution, "broker_status_regressed_after_terminal")
            return True
        filled_qty = Decimal(safe.get("filled_qty", str(execution.filled_quantity)))
        filled_avg = (
            Decimal(safe["filled_avg_price"])
            if safe.get("filled_avg_price") is not None
            else execution.filled_avg_price
        )
        if filled_qty < 0 or filled_qty > execution.quantity:
            self.mark_reconciliation_required(execution, "broker_fill_outside_order_quantity")
            return True
        if filled_qty < execution.filled_quantity:
            self.mark_reconciliation_required(execution, "broker_fill_quantity_regressed")
            return True
        if execution.filled_quantity > 0 and status in {
            "accepted",
            "accepted_for_bidding",
            "new",
            "pending_new",
        }:
            self.mark_reconciliation_required(execution, "broker_status_regressed_after_fill")
            return True
        if filled_avg is not None and filled_avg <= 0:
            self.mark_reconciliation_required(execution, "invalid_broker_fill_average")
            return True
        if status == "filled" and filled_qty != execution.quantity:
            self.mark_reconciliation_required(execution, "filled_status_quantity_mismatch")
            return True
        if status == "partially_filled" and not Decimal("0") < filled_qty < execution.quantity:
            self.mark_reconciliation_required(execution, "partial_status_quantity_mismatch")
            return True
        first_fill_at = execution.first_filled_at
        if execution.filled_quantity == 0 and filled_qty > 0:
            first_fill_at = self.first_fill_time(safe)
            if first_fill_at is None:
                self.mark_reconciliation_required(execution, "broker_first_fill_time_missing")
                return True
        broker_event_at = self.broker_event_time(safe)
        stored_broker_event_at = (
            aware_datetime(execution.last_broker_event_at)
            if execution.last_broker_event_at is not None
            else None
        )
        if stored_broker_event_at is not None and broker_event_at is None:
            self.mark_reconciliation_required(execution, "broker_event_time_missing")
            return True
        if (
            stored_broker_event_at is not None
            and broker_event_at is not None
            and aware_datetime(broker_event_at) < stored_broker_event_at
        ):
            self.mark_reconciliation_required(execution, "broker_event_time_regressed")
            return True
        changed = (
            execution.status != status
            or execution.broker_order_id != broker_id
            or execution.reconciliation_error is not None
            or execution.filled_quantity != filled_qty
            or execution.filled_avg_price != filled_avg
            or stored_broker_event_at != broker_event_at
            or execution.first_filled_at != first_fill_at
        )
        execution.status = status
        execution.broker_order_id = broker_id or execution.broker_order_id
        execution.last_reconciled_at = utc_now()
        execution.reconciliation_error = None
        execution.filled_quantity = filled_qty
        execution.filled_avg_price = filled_avg
        execution.first_filled_at = first_fill_at
        execution.last_broker_event_at = broker_event_at
        submitted = safe.get("submitted_at")
        if submitted and execution.submitted_at is None:
            execution.submitted_at = datetime.fromisoformat(submitted.replace("Z", "+00:00"))
        if changed:
            self.append_event(execution, event_type, status, safe)
        self.session.commit()
        return changed

    @staticmethod
    def first_fill_time(order: dict[str, str]) -> datetime | None:
        """Return the broker timestamp that first proves this order has a fill."""

        for key in ("filled_at", "updated_at"):
            if order.get(key):
                return aware_datetime(datetime.fromisoformat(order[key].replace("Z", "+00:00")))
        return None

    @staticmethod
    def broker_event_time(order: dict[str, str]) -> datetime | None:
        for key in (
            "updated_at",
            "filled_at",
            "canceled_at",
            "expired_at",
            "failed_at",
            "submitted_at",
            "created_at",
        ):
            if order.get(key):
                return datetime.fromisoformat(order[key].replace("Z", "+00:00"))
        return None

    def request_from_execution(self, execution: PaperExecutionRecord) -> dict[str, Any]:
        request = {
            "symbol": execution.symbol,
            "qty": decimal_text(execution.quantity),
            "side": execution.side,
            "type": "limit",
            "time_in_force": (
                "gtc" if execution.policy_reason == self.resting_target_reason else "day"
            ),
            "limit_price": decimal_text(execution.limit_price),
            "extended_hours": False,
            "client_order_id": execution.client_order_id,
        }
        if hash_payload(request) != execution.request_hash:
            raise self.error_type("persisted paper outbox request hash does not match")
        return request

    def mark_reconciliation_required(self, execution: PaperExecutionRecord, reason: str) -> None:
        changed = (
            execution.status != "reconciliation_required"
            or execution.reconciliation_error != reason
        )
        execution.status = "reconciliation_required"
        execution.reconciliation_error = reason[:500]
        execution.last_reconciled_at = utc_now()
        if changed:
            self.append_event(
                execution,
                "reconciliation_required",
                None,
                {"reason": reason[:500], "environment": "paper"},
            )
        self.session.commit()

    def mark_submission_rejected(
        self,
        execution: PaperExecutionRecord,
        error: httpx.HTTPStatusError,
    ) -> None:
        try:
            response_payload = error.response.json()
            reason = str(response_payload.get("message") or response_payload.get("code"))
        except (ValueError, AttributeError):
            reason = error.response.text[:300] or "broker_request_rejected"
        execution.status = "rejected"
        execution.reconciliation_error = None
        execution.last_reconciled_at = utc_now()
        self.append_event(
            execution,
            "submission_rejected",
            "rejected",
            {
                "status_code": error.response.status_code,
                "reason": reason[:300],
                "environment": "paper",
            },
        )
        self.session.commit()

    def append_event(
        self,
        execution: PaperExecutionRecord,
        event_type: str,
        broker_status: str | None,
        payload: dict[str, Any],
    ) -> bool:
        safe_payload = dict(payload)
        encoded = orjson.dumps(safe_payload, default=str)
        if len(encoded) > 16_384:
            raise self.error_type("execution audit payload exceeds 16 KiB")
        digest = hash_payload(
            {
                "execution_id": str(execution.id),
                "event_type": event_type,
                "broker_status": broker_status,
                "payload": safe_payload,
            }
        )
        exists = self.session.scalar(
            select(PaperExecutionEvent.id).where(
                PaperExecutionEvent.execution_id == execution.id,
                PaperExecutionEvent.event_hash == digest,
            )
        )
        if not exists:
            self.session.add(
                PaperExecutionEvent(
                    execution_id=execution.id,
                    event_hash=digest,
                    event_type=event_type,
                    broker_status=broker_status,
                    event_at=utc_now(),
                    payload=safe_payload,
                )
            )
            return True
        return False
