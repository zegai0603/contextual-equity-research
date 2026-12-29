"""Prospective controls reuse approved terms without rewriting approval history."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from quant_research.db.models import ApprovedTradeIntentRecord
from quant_research.domain.falsifiers import executable_falsifiers, underwritten_falsifiers
from quant_research.payload_hash import hash_payload


def approved_monitoring_controls(
    intent: ApprovedTradeIntentRecord | None,
) -> dict[str, Any] | None:
    """Preview the sole supported adoption; its digest is explicit reviewer consent."""

    if intent is None:
        return None
    constraints = intent.risk_constraints or {}
    strategy = constraints.get("strategy", {})
    exit_policy = strategy.get("exit", {}) if isinstance(strategy, dict) else {}
    if not isinstance(exit_policy, dict) or executable_falsifiers(exit_policy.get("falsifiers")):
        # Existing executable controls must not be replaced or weakened by this repair.
        return None
    try:
        downside = Decimal(str(exit_policy.get("downside_review_price")))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not downside.is_finite() or downside <= 0:
        return None
    proposal = {
        "source": "approved_exit_terms",
        "trade_intent_id": str(intent.id),
        "approval_id": str(intent.approval_id),
        "security_id": str(intent.security_id),
        "approved_exit_policy_hash": hash_payload(exit_policy),
        "price_basis": "approved_research_market_price",
        "frozen_downside_price": str(downside),
        "falsifiers": underwritten_falsifiers(downside),
    }
    return {**proposal, "hash": hash_payload(proposal)}


def effective_monitoring_controls(
    intent: ApprovedTradeIntentRecord | None,
    review_payload: object = None,
) -> tuple[object, dict[str, Any] | None]:
    """Resolve validated adopted controls independently of acknowledgement freshness."""

    proposal = approved_monitoring_controls(intent)
    adopted = (
        review_payload.get("monitoring_controls") if isinstance(review_payload, dict) else None
    )
    if proposal is not None and adopted == proposal:
        return proposal["falsifiers"], proposal
    constraints = intent.risk_constraints if intent is not None else {}
    strategy = (constraints or {}).get("strategy", {})
    exit_policy = strategy.get("exit", {}) if isinstance(strategy, dict) else {}
    return (exit_policy.get("falsifiers", []) if isinstance(exit_policy, dict) else []), None
