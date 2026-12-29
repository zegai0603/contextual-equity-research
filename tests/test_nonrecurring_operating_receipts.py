from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from quant_research.clock import utc_now
from quant_research.db.models import FundamentalSnapshot, Security
from quant_research.domain.financials import CashFlowBridge, TreatmentDisposition
from quant_research.processing.financial_metric_payload import typed_metric_payload
from quant_research.processing.reverse_cash_flows import nonrecurring_operating_receipt_metric
from quant_research.processing.reverse_expectations import reverse_expectations_finding
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.fundamentals import build_capital_structure
from quant_research.services.research_errors import ResearchReadinessError
from tests.helpers.historical_inputs import valuation_inputs
from tests.test_event_underwriting import (
    _bounded_test_fundamentals,
    _candidate,
    _event_text,
    _fundamentals,
)
from tests.trade_ready_support import _fixture_store, _workflow


def receipt_payload(operating: dict, value: str = "328000000") -> dict:
    return operating | {
        "value": value,
        "accession": "receipt-filing",
        "tax_treatment": "reported_cash_taxes_retained_no_assumed_reversal",
        "primary_reconciliation": {"accession": "receipt-filing", "cash_incidence": "operating"},
        "components": {"settlement-event": {"receipt": value, "previously_unpaid": True}},
    }


def receipt_metrics() -> dict:
    metrics = {
        key: {
            "value": value,
            "unit": "USD",
            "start": "2025-05-04",
            "end": "2026-05-02",
            "filed": "2026-06-04",
            "accession": "operating-filing",
        }
        for key, value in {
            "operating_cash_flow_ltm": "1786000000",
            "capital_expenditure_ltm": "740000000",
            "interest_paid_ltm": "160000000",
            "stock_based_compensation_ltm": "60000000",
            "cash": "1294000000",
            "debt_total": "2432000000",
        }.items()
    }
    metrics["current_shares"] = {"value": "263037954", "unit": "shares"}
    metrics["share_count_quality"] = {"status": "ok"}
    metrics["capital_expenditure_ltm"] = typed_metric_payload(
        "capital_expenditure_ltm",
        metrics["capital_expenditure_ltm"],
        datetime(2026, 9, 9, tzinfo=UTC),
    )
    metrics["nonrecurring_operating_cash_receipts_ltm"] = receipt_payload(
        metrics["operating_cash_flow_ltm"]
    )
    return metrics


def test_receipt_is_excluded_once_through_owner_unlevered_sbc_and_terminal_cash():
    metrics = receipt_metrics()
    before = deepcopy(metrics)
    now = datetime(2026, 9, 9, tzinfo=UTC)
    receipt = nonrecurring_operating_receipt_metric(metrics, now)
    assert receipt is not None
    shares, price = Decimal("263037954"), Decimal("22.45")
    finding = reverse_expectations_finding(
        security_id=uuid4(),
        as_of=now,
        reference_price=price,
        selected_shares=shares,
        market_cap=price * shares,
        enterprise_value=price * shares + Decimal("1138000000"),
        cash=Decimal("1294000000"),
        debt=Decimal("2432000000"),
        other_senior_claims=Decimal(0),
        operating_cash_flow=Decimal("1786000000"),
        capital_expenditure=Decimal("740000000"),
        interest_paid=Decimal("160000000"),
        stock_based_compensation=Decimal("60000000"),
        nonrecurring_operating_cash_receipts=receipt,
    )
    scenario = finding.preliminary_valuation["valuation_contract"]
    assert Decimal(scenario["selected_cash_flow"]["value"]) == Decimal("778000000")
    assert Decimal(scenario["cash_flow_periods"]["terminal_cash"]["value"]) == Decimal("778000000")
    assert Decimal(
        scenario["cash_flow_periods"]["current_reported_or_guided_cash"]["value"]
    ) == Decimal("1786000000")
    bridges = [
        CashFlowBridge.model_validate(x)
        for x in json.loads(scenario["source_assumption_snapshot"]["cash_flow_bridges"])
    ]
    receipt_adjustment = next(
        x for x in bridges[0].adjustments if receipt.metric_id in x.source_metric_ids
    )
    assert receipt_adjustment.amount == Decimal("-328000000")
    assert receipt_adjustment.source_value_factors == {receipt.metric_id: Decimal(-1)}
    assert receipt_adjustment.recurring is False
    assert (
        bridges[0].output_metric.treatments.litigation.disposition == TreatmentDisposition.DEDUCTED
    )
    assert (
        bridges[0].output_metric.treatments.taxes.disposition
        == TreatmentDisposition.CAPTURED_IN_SOURCE
    )
    assert bridges[-1].output_metric.metric_id == scenario["selected_cash_flow"]["metric_id"]
    assert metrics == before


@pytest.mark.parametrize(
    "change",
    [
        {"unit": "EUR"},
        {"currency": "EUR"},
        {"end": "2026-04-30"},
        {"start": "2025-01-01"},
        {"filed": "2027-01-01"},
        {"value": "-1"},
        {"value": "NaN"},
        {"value": None},
        {"filed": None},
        {"accession": ""},
        {"primary_reconciliation": None},
        {"primary_reconciliation": {}},
        {"tax_treatment": "assumed_tax_reversal"},
    ],
)
def test_present_receipt_requires_compatible_source_and_cash_treatment(change):
    metrics = receipt_metrics()
    metrics["nonrecurring_operating_cash_receipts_ltm"].update(change)
    with pytest.raises(ValueError):
        nonrecurring_operating_receipt_metric(metrics, datetime(2026, 9, 9, tzinfo=UTC))


def test_historical_builder_applies_receipt_without_a_missing_receipt_gate():
    metrics = receipt_metrics()
    no_receipt = {
        k: v for k, v in metrics.items() if k != "nonrecurring_operating_cash_receipts_ltm"
    }
    security = SimpleNamespace(security_id=uuid4())
    now = datetime(2026, 9, 9, tzinfo=UTC)
    assert valuation_inputs(security, no_receipt, Decimal("22.45"), now) is not None
    adjusted = valuation_inputs(security, metrics, Decimal("22.45"), now)
    assert adjusted is not None
    assert Decimal(
        adjusted[1][0].preliminary_valuation["normalized_unlevered_cash_flow"]
    ) == Decimal("778000000")


@pytest.mark.parametrize(
    "event_route", ["capital_allocation", "corporate_action", "bounded_merger"]
)
async def test_event_receipt_exclusion_preserves_complete_source_bridge(session, event_route):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    if event_route == "bounded_merger":
        _bounded_test_fundamentals(session, security)
    else:
        _fundamentals(session, security)
    day = security.market_data_as_of.strftime("%B %-d, %Y")
    close = (security.market_data_as_of + timedelta(days=20)).strftime("%B %-d, %Y")
    family = "corporate_action" if event_route == "bounded_merger" else event_route
    candidate = await _candidate(session, "cash-receipt", _event_text(family, day, close))
    before = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    original = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == security.id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    metrics = original.metrics | {
        "nonrecurring_operating_cash_receipts_ltm": receipt_payload(
            original.metrics["operating_cash_flow_ltm"], "10000000"
        )
    }
    successor = FundamentalSnapshot(
        security_id=security.id,
        # Observed now: later than the original snapshot, never after the decision clock.
        as_of=utc_now(),
        period_end=original.period_end,
        fiscal_period=original.fiscal_period,
        metrics=metrics,
        source_document_ids=original.source_document_ids,
        calculation_version=original.calculation_version,
    )
    session.add(successor)
    session.flush()
    assert build_capital_structure(session, security, successor, successor.as_of)
    session.flush()
    after = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert Decimal(before["sensitivities"]["base_fcff"]) - Decimal(
        after["sensitivities"]["base_fcff"]
    ) == Decimal("10000000")
    scenario = after["valuation_contract"]["scenario"]
    bridges = [
        CashFlowBridge.model_validate(x)
        for x in json.loads(scenario["source_assumption_snapshot"]["cash_flow_bridges"])
    ]
    assert bridges[-1].output_metric.value == Decimal(after["sensitivities"]["base_fcff"])
    assert bridges[-1].output_metric.metric_id == scenario["selected_cash_flow"]["metric_id"]
    research = _workflow(session).create_research_snapshot(candidate.id, after)
    assert research.valuation_run_id is not None
    assert sum(
        x.amount for x in bridges[0].adjustments if "nonrecurring" in x.adjustment_id
    ) == Decimal("-10000000")
    successor.metrics = metrics | {
        "nonrecurring_operating_cash_receipts_coverage": {"status": "partial"}
    }
    with pytest.raises(ResearchReadinessError, match="receipts_source_reconciliation"):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )
    successor.metrics = metrics | {
        "current_financing_claim_review": {"status": "current_lease_split_unreconciled"}
    }
    with pytest.raises(ResearchReadinessError, match="current_financing_claim_model_unsupported"):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


@pytest.mark.parametrize("include_metric", [False, True])
def test_partial_known_receipt_requires_source_reconciliation(include_metric):
    metrics = receipt_metrics()
    if not include_metric:
        del metrics["nonrecurring_operating_cash_receipts_ltm"]
    metrics["nonrecurring_operating_cash_receipts_coverage"] = {"status": "partial"}
    now = datetime(2026, 9, 9, tzinfo=UTC)
    with pytest.raises(ValueError, match="complete source reconciliation"):
        nonrecurring_operating_receipt_metric(metrics, now)
    with pytest.raises(ResearchReadinessError, match="receipts_source_reconciliation"):
        valuation_inputs(SimpleNamespace(security_id=uuid4()), metrics, Decimal("22.45"), now)


@pytest.mark.parametrize("review_status", [None, "reconciled", "current_lease_split_unreconciled"])
@pytest.mark.parametrize("outside_ownership", [False, True])
def test_conditional_financing_claim_screen_keeps_research_without_invented_claim(
    review_status, outside_ownership
):
    metrics = receipt_metrics()
    if review_status:
        metrics["current_financing_claim_review"] = {
            "status": review_status,
            "current_parent": "2677000000",
            "historical_finance_child": "11000000",
        }
    if outside_ownership:
        metrics["noncontrolling_ownership"] = {"status": "reported_interests"}
    result = valuation_inputs(
        SimpleNamespace(security_id=uuid4()),
        metrics,
        Decimal("22.45"),
        datetime(2026, 9, 9, tzinfo=UTC),
    )
    assert result is not None
    assumptions, (finding, _) = result
    screen = finding.preliminary_valuation
    if review_status == "current_lease_split_unreconciled":
        assert screen["status"] == "blocked_unreconciled_current_financing_claims"
        assert screen["method"] == "consolidated_enterprise_financing_claim_screen"
        assert assumptions["valuation_role"] == "screen_diagnostic"
        assert not assumptions["valuation_contract"]
        assert "valuation_contract" not in screen
        assert "reverse_dcf_result" not in screen
        assert screen["current_financing_claim_review"] == metrics["current_financing_claim_review"]
        capacity = (
            Decimal(screen["flat_case_consolidated_enterprise_value"])
            - Decimal(screen["selected_net_claims_excluding_unresolved_financing_claims"])
            - Decimal(screen["parent_market_cap"])
        )
        assert Decimal(screen["financing_claim_capacity"]).quantize(
            Decimal("0.01")
        ) == capacity.quantize(Decimal("0.01"))
        assert screen["policy_assumptions"]["unresolved_financing_claims_value_floor"] == "0"
        assert (
            screen["policy_assumptions"]["unresolved_financing_claims_floor_status"]
            == "assumed_for_research_ranking"
        )
        assert (
            "outside ownership" in finding.economic_mechanism
            if outside_ownership
            else "ownership" not in finding.economic_mechanism
        )
        assert "unresolved current financing claims" in finding.economic_mechanism
        assert "financing-claim" in assumptions["catalyst_or_evidence_window"]
    elif outside_ownership:
        assert screen["status"] == "blocked_unreconciled_common_equity_ownership"
    else:
        assert assumptions["valuation_role"] == "underwritten_target"
        assert assumptions["valuation_contract"]
