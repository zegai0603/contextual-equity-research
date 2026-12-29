"""Fixture builders kept from the removed replay backtest.

The live SEC, companyfacts and valuation tests used these to put original documents and
metrics in front of production code at a historical cutoff. They are test-only copies.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from typing import Any, cast
from uuid import NAMESPACE_URL, uuid5

from quant_research.domain.enums import DetectorMaturity
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.capital import selected_capital_metric
from quant_research.processing.companyfacts.facts import (
    financial_component_source_metrics,
    financial_source_metric,
)
from quant_research.processing.reverse_cash_flows import (
    nonrecurring_operating_receipt_metric,
    select_cash_flows,
)
from quant_research.processing.reverse_expectations import (
    parent_earnings_finding,
    reverse_expectations_finding,
)
from quant_research.processing.valuation import ReverseDCFOutOfBoundsError
from quant_research.services.autonomous_assumptions import (
    automatic_underwritten_research_assumptions,
)
from quant_research.services.fundamentals import listed_share_count
from quant_research.services.research_candidates import finding_qualifies_for_candidate
from quant_research.services.research_errors import ResearchReadinessError


class FixedPortfolioSource:
    """A portfolio source that always returns one snapshot."""

    def __init__(self, snapshot: PortfolioSnapshotInput) -> None:
        self.snapshot = snapshot

    async def get_snapshot(self) -> PortfolioSnapshotInput:
        return self.snapshot


def public_reconstruction_financial_document(raw: RawDocument, cutoff: datetime) -> RawDocument:
    """Treat a captured filing as first seen when it became public, keeping capture clocks."""

    available = max(raw.published_at, raw.effective_at)
    if available > cutoff:
        raise ValueError("historical financial source is not publicly available at cutoff")
    return raw.model_copy(
        update={
            "first_seen_at": available,
            "retrieved_at": available,
            "provider_metadata": raw.provider_metadata
            | {
                "replay_availability_basis": "historically_public_reconstruction",
                "captured_first_seen_at": raw.first_seen_at.isoformat(),
                "captured_retrieved_at": raw.retrieved_at.isoformat(),
                "archive_raw_source_sha256": sha256(raw.raw_bytes).hexdigest(),
            },
        }
    )


def _metric(metrics: dict[str, Any], name: str) -> Decimal:
    item = (
        selected_capital_metric(metrics, name)
        if name in {"cash", "current_shares", "debt_total"}
        else metrics.get(name)
    )
    return Decimal(str(item["value"])) if isinstance(item, dict) and "value" in item else Decimal(0)


def _screen_assumptions(decision: datetime) -> dict[str, Any]:
    return {
        "valuation_contract": {},
        "valuation_role": "screen_diagnostic",
        "falsifiers": [],
        "catalyst_or_evidence_window": "60 trading sessions after the filing",
        "evidence_deadline_at": (decision + timedelta(days=90)).isoformat(),
        "decision_sensitivities": [],
    }


def valuation_inputs(
    security: Any,
    metrics: dict[str, Any],
    price: Decimal,
    decision: datetime,
) -> tuple[dict[str, Any], Any] | None:
    """Run the production reverse-expectations or parent-earnings finding on raw metrics."""

    if (
        metrics.get("sec_native_parent_sources", {}).get("contract")
        == "sec-native-parent-forecast.v1"
    ):
        reason = metrics.get("current_capital_reconciliation", {}).get("reason")
        raise ResearchReadinessError(str(reason or "native_parent_current_funding_review"))
    flows = select_cash_flows(metrics)
    shares = listed_share_count(
        cast(Any, SimpleNamespace(security_type="common_stock")), _metric(metrics, "current_shares")
    )
    quality = metrics.get("share_count_quality")
    if (
        (flows is None and metrics.get("parent_common_earnings", {}).get("status") != "supported")
        or shares is None
        or shares <= 0
        or not isinstance(quality, dict)
        or quality.get("status") != "ok"
    ):
        return None
    if any(
        not isinstance(metrics.get(name), dict) or "value" not in metrics[name]
        for name in ("cash", "debt_total")
    ):
        raise ResearchReadinessError("missing_sourced_cash_or_total_debt")
    cash = _metric(metrics, "cash")
    debt = _metric(metrics, "debt_total")
    market_cap = price * shares
    if metrics.get("parent_common_earnings", {}).get("status") == "supported":
        finding = parent_earnings_finding(
            security_id=security.security_id,
            as_of=decision,
            reference_price=price,
            selected_shares=shares,
            cash=cash,
            debt=debt,
            other_senior_claims=Decimal(0),
            model=metrics["parent_common_earnings"]["model"],
            maturity=DetectorMaturity.MATURE,
        )
    else:
        assert flows is not None
        capex_source = metrics[flows.selected_keys[1]]
        sbc_source = metrics.get(flows.selected_keys[-1])
        economic_sbc_source = (
            sbc_source
            if flows.selected_keys[-1].startswith("stock_based_compensation_economic")
            and isinstance(sbc_source, dict)
            else None
        )
        try:
            receipts = nonrecurring_operating_receipt_metric(metrics, decision)
        except ValueError as error:
            raise ResearchReadinessError(
                f"nonrecurring_operating_receipts_source_reconciliation:{error}"
            ) from error
        try:
            finding = reverse_expectations_finding(
                security_id=security.security_id,
                as_of=decision,
                reference_price=price,
                selected_shares=shares,
                market_cap=market_cap,
                enterprise_value=market_cap + debt - cash,
                cash=cash,
                debt=debt,
                other_senior_claims=Decimal("0"),
                operating_cash_flow=flows.operating_cash,
                capital_expenditure=flows.capex,
                capital_expenditure_source=financial_source_metric(capex_source),
                capital_expenditure_source_metrics=financial_component_source_metrics(
                    capex_source, decision
                ),
                interest_paid=flows.interest_paid,
                stock_based_compensation=flows.sbc_value or Decimal("0"),
                stock_based_compensation_source=(
                    financial_source_metric(economic_sbc_source) if economic_sbc_source else None
                ),
                stock_based_compensation_source_metrics=(
                    financial_component_source_metrics(economic_sbc_source, decision)
                    if economic_sbc_source
                    else ()
                ),
                noncontrolling_ownership=(
                    metrics["noncontrolling_ownership"]
                    if isinstance(metrics.get("noncontrolling_ownership"), dict)
                    else None
                ),
                current_financing_claim_review=(
                    metrics["current_financing_claim_review"]
                    if isinstance(metrics.get("current_financing_claim_review"), dict)
                    else None
                ),
                nonrecurring_operating_cash_receipts=receipts,
                evidence=(),
                missing_core_evidence=(),
                maturity=DetectorMaturity.MATURE,
            )
        except ReverseDCFOutOfBoundsError as error:
            raise ResearchReadinessError(str(error)) from error
    if not finding_qualifies_for_candidate(finding):
        raise ResearchReadinessError("below_production_candidate_threshold")
    if finding.preliminary_valuation.get("status") in {
        "blocked_unreconciled_common_equity_ownership",
        "blocked_unreconciled_current_financing_claims",
    }:
        assumptions = _screen_assumptions(decision)
        assumptions["catalyst_or_evidence_window"] = (
            "Current financing-claim reconciliation is outside automatic model coverage."
            if finding.preliminary_valuation.get("status")
            == "blocked_unreconciled_current_financing_claims"
            else "Parent ownership valuation is outside automatic model coverage."
        )
        return assumptions, (finding, flows)
    candidate_id = uuid5(NAMESPACE_URL, f"reverse:{security.security_id}:{decision.isoformat()}")
    assumptions = automatic_underwritten_research_assumptions(
        cast(
            Any,
            SimpleNamespace(
                id=candidate_id,
                expires_at=decision + timedelta(days=7),
                research_priority=finding.model_dump(mode="json"),
            ),
        ),
        cast(Any, SimpleNamespace(last_price=price, market_data_as_of=decision)),
    )
    return assumptions, (finding, flows)
