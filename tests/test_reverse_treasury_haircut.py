"""Unreconciled treasury income takes a stated cash-yield haircut instead of a hold.

Every input here is a synthetic control. The authentic end-to-end WGO case is pinned in
test_cash_capex_preparation_category.test_authentic_unresolved_treasury_haircut_reaches_capex_hold.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from quant_research.domain.financials import CashFlowBridge, TargetPriceContract
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.reverse_cash_flows import CashFlowSelection
from quant_research.processing.reverse_expectations import (
    REVERSE_EXPECTATIONS_BASE_GROWTH,
    reverse_expectations_finding,
)
from quant_research.services import sec_evidence_resolution
from quant_research.services.autonomous_assumptions import deterministic_research_assumptions
from quant_research.services.portfolio_risk import (
    evaluate_risk_proposal,
    treasury_income_forecast_method,
)
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_valuation import _validate_assumed_cash_deduction
from quant_research.services.reverse_expectations_scan import (
    _assess_reverse_quality,
    assumed_treasury_forecast_metric,
)
from quant_research.services.sec_evidence_resolution import (
    TREASURY_CASH_YIELD_FALLBACK_LABEL,
    resolved_treasury_income_assessment,
)

AS_OF = datetime(2026, 8, 1, 21, tzinfo=UTC)
ACCESSION = "0000123456-26-000002"
CASH = "300000000"


def _document(document_id: str) -> SimpleNamespace:
    observed = AS_OF - timedelta(days=3)
    return SimpleNamespace(
        id=document_id,
        canonical_url=f"https://www.sec.gov/Archives/edgar/data/123456/{ACCESSION}.htm",
        published_at=observed,
        first_seen_at=observed,
        retrieved_at=observed,
    )


def _fundamentals(**cash_changes: object) -> SimpleNamespace:
    cash = {
        "metric_id": f"sec:cash:CashAndCashEquivalentsAtCarryingValue:2026-06-30:{ACCESSION}",
        "metric_name": "cash",
        "concept": "CashAndCashEquivalentsAtCarryingValue",
        "value": CASH,
        "currency": "USD",
        "end": "2026-06-30",
        "accession": ACCESSION,
        "status": "reported",
    } | cash_changes
    return SimpleNamespace(
        as_of=AS_OF - timedelta(days=1),
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        metrics={
            "cash": {key: value for key, value in cash.items() if value is not None},
            "sec_filing_evidence_manifest": {
                "documents": [
                    {"accession": ACCESSION, "document_id": "doc-q", "status": "persisted"},
                    {"accession": "0000123456-26-000001", "document_id": "doc-k"},
                ]
            },
        },
    )


DOCUMENTS = {"doc-q": _document("doc-q"), "doc-k": _document("doc-k")}


def _resolve(monkeypatch: pytest.MonkeyPatch, fundamentals: SimpleNamespace, reader):
    monkeypatch.setattr(sec_evidence_resolution, "authenticated_treasury_income_forecast", reader)
    return resolved_treasury_income_assessment(
        fundamentals, DOCUMENTS, "0000123456", AS_OF, object_store=object()
    )


def _unresolved(*args, **kwargs):
    return {
        "contract": "sec-treasury-income-assessment.v1",
        "status": "unresolved",
        "reason": "treasury primary statement unavailable or ambiguous",
    }


def _fallback(monkeypatch: pytest.MonkeyPatch) -> dict:
    return _resolve(monkeypatch, _fundamentals(), _unresolved)


def test_fallback_is_a_deterministic_five_percent_cash_haircut(monkeypatch):
    first = _fallback(monkeypatch)
    second = _resolve(monkeypatch, deepcopy(_fundamentals()), _unresolved)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert first == {
        "contract": "sec-treasury-income-assessment.v1",
        "status": "assumed",
        "method": "cash_balance_yield_bound",
        "interest_treatment": "retain_paid_interest",
        "currency": "USD",
        "value": "15000000.00",
        "annual_yield": "0.05",
        "cash_balance": CASH,
        "assumption_label": TREASURY_CASH_YIELD_FALLBACK_LABEL,
        "source": {
            "metric": "cash",
            "accession": ACCESSION,
            "metric_id": _fundamentals().metrics["cash"]["metric_id"],
            "concept": "CashAndCashEquivalentsAtCarryingValue",
            "end": "2026-06-30",
            "value": CASH,
            "status": "reported",
            "source_url": DOCUMENTS["doc-q"].canonical_url,
        },
        "document_id": "doc-q",
        "document_ids": ["doc-q"],
        "fallback_from": {
            "status": "unresolved",
            "reason": "treasury primary statement unavailable or ambiguous",
        },
    }
    assert Decimal(first["value"]) == Decimal(CASH) * Decimal("0.05")


@pytest.mark.parametrize("error", [ValueError, ResearchReadinessError])
def test_reader_failure_records_its_reason_in_the_fallback(monkeypatch, error):
    def failing(*args, **kwargs):
        raise error("treasury forecast source membership differs")

    receipt = _resolve(monkeypatch, _fundamentals(), failing)
    assert receipt["method"] == "cash_balance_yield_bound"
    assert receipt["fallback_from"] == {
        "status": "unresolved",
        "reason": "treasury forecast source membership differs",
    }


@pytest.mark.parametrize(
    "cash_changes",
    [
        {"value": None},
        {"value": "0"},
        {"value": "-5"},
        {"status": "assumed"},
        {"currency": "EUR"},
        {"accession": "0000123456-26-999999"},
    ],
)
def test_fallback_refuses_missing_assumed_or_nonpositive_cash(monkeypatch, cash_changes):
    receipt = _resolve(monkeypatch, _fundamentals(**cash_changes), _unresolved)
    assert receipt["status"] == "unresolved"
    assert "method" not in receipt


def test_fallback_refuses_cash_without_source_observed_by_cutoff(monkeypatch):
    late = dict(DOCUMENTS, **{"doc-q": _document("doc-q")})
    late["doc-q"].retrieved_at = AS_OF + timedelta(minutes=1)
    monkeypatch.setattr(
        sec_evidence_resolution, "authenticated_treasury_income_forecast", _unresolved
    )
    receipt = resolved_treasury_income_assessment(_fundamentals(), late, "0000123456", AS_OF)
    assert receipt["status"] == "unresolved"


@pytest.mark.parametrize(
    "reader_result",
    [
        {"contract": "sec-treasury-income-assessment.v1", "status": "not_identified"},
        {
            "contract": "sec-treasury-income-assessment.v1",
            "status": "assumed",
            "method": "matched_period_nonoperating_net_accrual",
        },
    ],
)
def test_resolved_primary_assessments_pass_through_unchanged(monkeypatch, reader_result):
    receipt = _resolve(monkeypatch, _fundamentals(), lambda *a, **k: deepcopy(reader_result))
    assert receipt == reader_result


def _quality(treasury: object, **metrics: object):
    fundamentals = SimpleNamespace(
        as_of=AS_OF,
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        metrics={"cash": {"value": CASH, "status": "reported"}} | metrics,
    )
    flows = CashFlowSelection(
        selected_keys=("operating_cash_flow_ltm", "capital_expenditure_ltm"),
        operating_cash=Decimal("150000000"),
        capex=Decimal("30000000"),
        interest_paid_value=Decimal("0"),
        interest_paid=Decimal("0"),
        restructuring_value=Decimal("0"),
        restructuring=Decimal("0"),
        tra_value=Decimal("0"),
        tra_payments=Decimal("0"),
        sbc_value=None,
    )
    return _assess_reverse_quality(
        fundamentals,
        SimpleNamespace(debt=Decimal("0")),
        flows,
        has_source_bounded_sbc_treatment=True,
        common_equity_claims_review_required=False,
        capex_coverage={"status": "ppe_only"},
        treasury_income_assessment=treasury,
    )


def test_screen_deducts_assumed_treasury_instead_of_blocking(monkeypatch):
    fallback = _fallback(monkeypatch)
    parsed = fallback | {
        "method": "matched_period_nonoperating_net_accrual",
        "assumption_label": "Source-reconciled matched-period forecast",
    }
    not_identified = {"contract": "sec-treasury-income-assessment.v1", "status": "not_identified"}
    for treasury, adjustment in (
        (fallback, "treasury_income_cash_yield_fallback_deducted"),
        (parsed, "treasury_income_assumed_forecast_deducted"),
        (not_identified, None),
    ):
        quality = _quality(treasury)
        assert quality is not None
        assert quality.cash_bridge_unreconciled is False
        assert "Treasury income normalization for the endogenous-growth model" not in (
            quality.missing_core
        )
        assert (
            (adjustment in quality.adjustments)
            if adjustment
            else not any(item.startswith("treasury_income") for item in quality.adjustments)
        )


def test_screen_still_blocks_unusable_treasury_and_other_cash_bridge_triggers(monkeypatch):
    fallback = _fallback(monkeypatch)
    for treasury in (
        _unresolved(),
        {"status": "unresolved", "reason": "raised"},
        fallback | {"method": "unsupported_method"},
        fallback | {"interest_treatment": "add_back_paid_interest"},
        fallback | {"value": "0"},
        None,
    ):
        quality = _quality(treasury)
        assert quality is not None and quality.cash_bridge_unreconciled is True
        assert "treasury_income_requires_endogenous_model_reconciliation" in quality.adjustments
    other = _quality(fallback, cash_flow_quality={"status": "normalization_required"})
    assert other is not None and other.cash_bridge_unreconciled is True
    assert "reported_ocf_requires_normalization" in other.adjustments
    assert "treasury_income_requires_endogenous_model_reconciliation" not in other.adjustments
    assumed_cash = _quality(fallback, cash={"value": CASH, "status": "assumed"})
    assert assumed_cash is not None and assumed_cash.cash_bridge_unreconciled is True


def _policy_contract(forecast: dict | None, sbc: Decimal | None):
    security_id = uuid4()
    shares, price = Decimal("100000000"), Decimal("10")
    cash, debt = Decimal(CASH), Decimal("200000000")
    finding = reverse_expectations_finding(
        security_id=security_id,
        as_of=AS_OF,
        reference_price=price,
        selected_shares=shares,
        market_cap=price * shares,
        enterprise_value=price * shares + debt - cash,
        cash=cash,
        debt=debt,
        other_senior_claims=Decimal("0"),
        operating_cash_flow=Decimal("150000000"),
        capital_expenditure=Decimal("30000000"),
        interest_paid=Decimal("10000000"),
        stock_based_compensation=sbc,
        treasury_income_forecast=(
            assumed_treasury_forecast_metric(forecast, AS_OF) if forecast else None
        ),
    )
    preliminary = deepcopy(finding.preliminary_valuation)
    if forecast:
        # The screen records the exact receipt it deducted (reverse_expectations_scan).
        preliminary["valuation_contract"]["source_assumption_snapshot"] |= {
            "treasury_income_assessment": json.dumps(forecast, sort_keys=True),
            "treasury_income_forecast": json.dumps(forecast, sort_keys=True),
        }
    candidate = SimpleNamespace(
        id=uuid4(), expires_at=None, research_priority={"preliminary_valuation": preliminary}
    )
    security = SimpleNamespace(last_price=price, market_data_as_of=AS_OF)
    assumptions = deterministic_research_assumptions(candidate, security)
    return preliminary, TargetPriceContract.model_validate(assumptions["valuation_contract"])


@pytest.mark.parametrize("sbc", [None, Decimal("5000000")])
def test_reverse_contract_deducts_forecast_once_and_bridge_validates(monkeypatch, sbc):
    forecast = _fallback(monkeypatch)
    preliminary, contract = _policy_contract(forecast, sbc)
    plain_preliminary, plain = _policy_contract(None, sbc)
    assert preliminary["assumed_treasury_income_deduction"] == "15000000.00"
    assert preliminary["after_tax_interest_added_back"] == "0"
    lineage = contract.dcf_calculation_lineage
    assert lineage is not None and lineage.base_growth == REVERSE_EXPECTATIONS_BASE_GROWTH
    assert lineage.downside_growth <= Decimal("-0.10")
    plain_lineage = plain.dcf_calculation_lineage
    assert plain_lineage is not None
    # Deducting income and retaining paid interest lowers the reproduced DCF values.
    assert contract.base_equity_value.value < plain.base_equity_value.value
    for scenario in (contract.scenario, lineage.scenario):
        bridges = _validate_assumed_cash_deduction(
            scenario,
            forecast,
            snapshot_key="treasury_income_forecast",
            metric_id=f"treasury-forecast:{ACCESSION}",
            adjustment_id="deduct-assumed-treasury-income",
            value_key="value",
            source_documents="doc-q",
        )
        assert scenario.source_assumption_snapshot["conservative_cash_proxy"] == (
            scenario.selected_cash_flow.assumption_label
        )
        assert TREASURY_CASH_YIELD_FALLBACK_LABEL in scenario.selected_cash_flow.assumption_label
        assert not any(
            item.adjustment_id == "add-back-after-tax-interest"
            for bridge in bridges
            for item in bridge.adjustments
        )
    owner = next(
        CashFlowBridge.model_validate(item)
        for item in preliminary["cash_flow_bridges"]
        if item["bridge_id"].endswith(":ocf-to-owner-cash")
    )
    assert owner.output_metric.value == Decimal("150000000") - Decimal("30000000") - Decimal(
        "15000000.00"
    )
    # Without an assumed deduction the ordinary after-tax interest add-back is unchanged.
    assert any(
        item["adjustment_id"] == "add-back-after-tax-interest"
        for bridge in plain_preliminary["cash_flow_bridges"]
        for item in bridge["adjustments"]
    )


def test_reverse_contract_rejects_a_changed_forecast(monkeypatch):
    forecast = _fallback(monkeypatch)
    _, contract = _policy_contract(forecast, None)
    with pytest.raises(ValueError, match="treasury_income_forecast"):
        _validate_assumed_cash_deduction(
            contract.scenario,
            forecast | {"value": "1"},
            snapshot_key="treasury_income_forecast",
            metric_id=f"treasury-forecast:{ACCESSION}",
            adjustment_id="deduct-assumed-treasury-income",
            value_key="value",
            source_documents="doc-q",
        )


def _risk(method: str | None):
    decision_at = datetime(2026, 1, 5, 22, tzinfo=UTC)
    return evaluate_risk_proposal(
        readiness_failures=[],
        now=decision_at,
        portfolio_as_of=decision_at,
        current_price=Decimal("10"),
        valuation_entry_ceiling=Decimal("10"),
        valuation_downside_value=Decimal("7.5"),
        has_held_position=False,
        nav=Decimal("100000"),
        cash=Decimal("100000"),
        average_daily_dollar_volume=Decimal("10000000"),
        sector_exposure=Decimal("0"),
        experimental=False,
        decision_sensitivity={},
        treasury_income_method=method,
    )


def test_cash_yield_fallback_quarters_notional_and_parsed_forecasts_keep_full_size():
    full = _risk(None)
    parsed = _risk("matched_period_nonoperating_net_accrual")
    fallback = _risk("cash_balance_yield_bound")
    assert full.uncertainty_multiplier == parsed.uncertainty_multiplier == Decimal("1")
    assert parsed.proposed_max_notional == full.proposed_max_notional > 0
    assert fallback.uncertainty_multiplier == Decimal("0.25")
    assert fallback.proposed_max_notional == (full.proposed_max_notional * Decimal("0.25"))
    assert fallback.binding_constraint == "policy_evidence_uncertainty"


def test_treasury_method_is_read_from_the_published_valuation(monkeypatch):
    forecast = _fallback(monkeypatch)

    def run(snapshot: dict) -> SimpleNamespace:
        return SimpleNamespace(inputs={"scenario": {"source_assumption_snapshot": snapshot}})

    assert treasury_income_forecast_method(None) is None
    assert treasury_income_forecast_method(run({})) is None
    assert (
        treasury_income_forecast_method(
            run({"treasury_income_forecast": json.dumps(forecast, sort_keys=True)})
        )
        == "cash_balance_yield_bound"
    )


def test_risk_proposal_records_the_quarter_size_reason(session: Session, monkeypatch) -> None:
    from quant_research.domain.enums import DetectorMaturity
    from quant_research.services import portfolio_risk
    from tests.trade_ready_support import (
        _capital_structure,
        _finding,
        _security,
        _valuation_assumptions,
        _workflow,
    )

    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    research = workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))
    assert research.readiness_failures == []
    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    full = workflow.create_risk_proposal(candidate.id)
    assert full.constraints["policy_uncertainty_multiplier"] == "1"
    assert "treasury_income_sizing" not in full.constraints
    # Synthetic control: valuation runs are immutable, so the published valuation's method
    # reader (pinned above) is replaced to model a cash-yield fallback valuation.
    monkeypatch.setattr(
        portfolio_risk,
        "treasury_income_forecast_method",
        lambda valuation: "cash_balance_yield_bound",
    )
    quarter = workflow.create_risk_proposal(candidate.id)
    assert quarter.id != full.id
    assert quarter.proposed_max_notional == full.proposed_max_notional * Decimal("0.25")
    assert quarter.constraints["policy_uncertainty_multiplier"] == "0.25"
    assert quarter.binding_constraint == "policy_evidence_uncertainty"
    assert quarter.constraints["treasury_income_sizing"]["method"] == "cash_balance_yield_bound"
    assert "5% yield on reported cash" in quarter.constraints["treasury_income_sizing"]["reason"]
