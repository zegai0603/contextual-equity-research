"""Reported debt without a cash-interest-paid tag takes a zero add-back at quarter size.

Every input here is a synthetic control of the receipt, screen, publication and sizing
contracts; no issuer's filing is claimed.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from quant_research.domain.financials import (
    CashFlowBridge,
    MetricStatus,
    TargetPriceContract,
    TreatmentDisposition,
)
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.reverse_cash_flows import CashFlowSelection
from quant_research.processing.reverse_expectations import reverse_expectations_finding
from quant_research.services.autonomous_assumptions import deterministic_research_assumptions
from quant_research.services.fundamentals import (
    UNTAGGED_CASH_INTEREST_LABEL,
    cash_interest_assessment_supports_valuation,
    paid_interest_retained_in_reported_ocf,
    untagged_cash_interest_assessment,
)
from quant_research.services.portfolio_risk import (
    cash_interest_assessment_status,
    evaluate_risk_proposal,
)
from quant_research.services.research_policy import policy_uncertainty_multiplier
from quant_research.services.research_valuation import _validate_untagged_cash_interest
from quant_research.services.reverse_expectations_scan import _assess_reverse_quality

AS_OF = datetime(2026, 8, 1, 21, tzinfo=UTC)
ACCESSION = "0000123456-26-000002"
DEBT = "200000000"
OPERATING_KEY = "operating_cash_flow_ltm"


def _metrics(**changes: object) -> dict:
    metrics = {
        OPERATING_KEY: {
            "concept": "LTM(NetCashProvidedByUsedInOperatingActivities)",
            "gaap_status": "gaap",
            "value": "150000000",
            "unit": "currency",
            "currency": "USD",
            "accession": ACCESSION,
            "start": "2025-07-01",
            "end": "2026-06-30",
        },
        "debt_total": {
            "metric_id": f"sec:debt_total:LongTermDebt:2026-06-30:{ACCESSION}",
            "concept": "LongTermDebt",
            "value": DEBT,
            "unit": "currency",
            "currency": "USD",
            "accession": ACCESSION,
            "end": "2026-06-30",
            "status": "reported",
        },
        "cash": {"value": "300000000", "status": "reported"},
        "financial_reporting_framework": {
            "contract": "sec-financial-framework.v1",
            "status": "selected",
            "framework": "us-gaap",
        },
    }
    for key, value in changes.items():
        if value is None:
            metrics.pop(key, None)
        else:
            metrics[key] = value
    return metrics


def _fundamentals(**changes: object) -> SimpleNamespace:
    return SimpleNamespace(
        as_of=AS_OF,
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        metrics=_metrics(**changes),
    )


def _assessment(**changes: object) -> dict | None:
    return untagged_cash_interest_assessment(_fundamentals(**changes), OPERATING_KEY)


def test_untagged_interest_with_reported_debt_is_an_explicit_zero_add_back():
    first = _assessment()
    assert first == untagged_cash_interest_assessment(
        SimpleNamespace(**vars(_fundamentals()) | {"metrics": deepcopy(_metrics())}),
        OPERATING_KEY,
    )
    assert first == {
        "contract": "untagged-cash-interest-assessment.v1",
        "status": "assumed_zero_add_back",
        "interest_metric": "interest_paid_ltm",
        "operating_cash_flow_metric": OPERATING_KEY,
        "after_tax_interest_add_back": "0",
        "interest_classification": "operating_activities_us_gaap",
        "assumption_label": UNTAGGED_CASH_INTEREST_LABEL,
        "operating_cash_flow": {
            "concept": "LTM(NetCashProvidedByUsedInOperatingActivities)",
            "accession": ACCESSION,
            "start": "2025-07-01",
            "end": "2026-06-30",
        },
        "debt_source": {
            "metric": "debt_total",
            "metric_id": f"sec:debt_total:LongTermDebt:2026-06-30:{ACCESSION}",
            "concept": "LongTermDebt",
            "accession": ACCESSION,
            "end": "2026-06-30",
            "value": DEBT,
            "status": "reported",
        },
    }
    assert cash_interest_assessment_supports_valuation(first, Decimal(DEBT))
    assert not cash_interest_assessment_supports_valuation(first, Decimal("1"))
    for field, value in (
        ("status", "unresolved"),
        ("after_tax_interest_add_back", "1"),
        ("interest_classification", "financing_activities"),
        ("assumption_label", "other"),
        ("contract", "other.v1"),
    ):
        assert not cash_interest_assessment_supports_valuation(first | {field: value})


def test_no_assumption_when_interest_is_tagged_or_no_debt_is_reported():
    operating = _metrics()[OPERATING_KEY]
    tagged = {"value": "9000000", "start": operating["start"], "end": operating["end"]}
    assert _assessment(interest_paid_ltm=tagged) is None
    assert _assessment(debt_total=_metrics()["debt_total"] | {"value": "0"}) is None
    assert _assessment(debt_total=None) is None


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        (
            {"financial_reporting_coverage": {"accounting_basis": "IFRS"}},
            "operating_cash_flow_not_consolidated_us_gaap",
        ),
        (
            {"financial_reporting_framework": {"status": "selected", "framework": "ifrs-full"}},
            "operating_cash_flow_not_consolidated_us_gaap",
        ),
        (
            {"interest_paid_financing": {"value": "9000000", "accounting_basis": "IFRS"}},
            "operating_cash_flow_not_consolidated_us_gaap",
        ),
        (
            {
                OPERATING_KEY: _metrics()[OPERATING_KEY]
                | {"concept": "ifrs-full:CashFlowsFromUsedInOperatingActivities"}
            },
            "operating_cash_flow_not_consolidated_us_gaap",
        ),
        (
            {
                OPERATING_KEY: _metrics()[OPERATING_KEY]
                | {"concept": "LTM(NetCashProvidedByUsedInOperatingActivitiesContinuingOperations)"}
            },
            "operating_cash_flow_not_consolidated_us_gaap",
        ),
        (
            {OPERATING_KEY: _metrics()[OPERATING_KEY] | {"gaap_status": "non_gaap"}},
            "operating_cash_flow_not_consolidated_us_gaap",
        ),
        (
            {"interest_paid_ltm": {"value": "9000000", "start": "2025-04-01", "end": "2026-03-31"}},
            "cash_interest_period_differs_from_operating_cash_flow",
        ),
        (
            {"debt_total": _metrics()["debt_total"] | {"status": "assumed"}},
            "reported_debt_source_unavailable",
        ),
        (
            {"debt_total": _metrics()["debt_total"] | {"currency": "EUR"}},
            "reported_debt_source_unavailable",
        ),
    ],
)
def test_ifrs_other_classification_and_unsourced_debt_keep_the_hold(changes, reason):
    receipt = _assessment(**changes)
    assert receipt is not None
    assert receipt["status"] == "unresolved"
    assert receipt["reason"] == reason
    assert not cash_interest_assessment_supports_valuation(receipt)


def test_shared_ocf_predicate_matches_the_event_underwriting_scope():
    assert paid_interest_retained_in_reported_ocf(_metrics(), OPERATING_KEY)
    assert paid_interest_retained_in_reported_ocf(
        _metrics(financial_reporting_framework=None), OPERATING_KEY
    )
    assert not paid_interest_retained_in_reported_ocf(
        _metrics(interest_paid_operating={"value": "1"}), OPERATING_KEY
    )
    assert not paid_interest_retained_in_reported_ocf(
        _metrics(**{OPERATING_KEY: _metrics()[OPERATING_KEY] | {"accounting_basis": "IFRS"}}),
        OPERATING_KEY,
    )


def _quality(assessment: object, debt: str = DEBT, **metric_changes: object):
    flows = CashFlowSelection(
        selected_keys=(OPERATING_KEY, "capital_expenditure_ltm"),
        operating_cash=Decimal("150000000"),
        capex=Decimal("30000000"),
        interest_paid_value=None,
        interest_paid=Decimal("0"),
        restructuring_value=Decimal("0"),
        restructuring=Decimal("0"),
        tra_value=Decimal("0"),
        tra_payments=Decimal("0"),
        sbc_value=None,
    )
    return _assess_reverse_quality(
        _fundamentals(**metric_changes),
        SimpleNamespace(debt=Decimal(debt)),
        flows,
        has_source_bounded_sbc_treatment=True,
        common_equity_claims_review_required=False,
        capex_coverage={"status": "ppe_only"},
        treasury_income_assessment={
            "contract": "sec-treasury-income-assessment.v1",
            "status": "not_identified",
        },
        cash_interest_assessment=assessment,
    )


def test_screen_accepts_only_the_exact_zero_add_back_receipt():
    accepted = _quality(_assessment())
    assert accepted is not None
    assert accepted.cash_bridge_unreconciled is False
    assert "Current cash-interest add-back" not in accepted.missing_core
    assert "untagged_cash_interest_zero_add_back" in accepted.adjustments
    assert accepted.untagged_cash_interest == _assessment()
    ifrs = _assessment(financial_reporting_coverage={"accounting_basis": "IFRS"})
    for receipt, debt in (
        (None, DEBT),
        (ifrs, DEBT),
        (_assessment() | {"status": "unresolved"}, DEBT),
        (_assessment() | {"after_tax_interest_add_back": "7500000"}, DEBT),
        # The receipt must name the debt the capital snapshot values.
        (_assessment(), "250000000"),
    ):
        blocked = _quality(receipt, debt)
        assert blocked is not None and blocked.cash_bridge_unreconciled is True
        assert "Current cash-interest add-back" in blocked.missing_core
        assert blocked.untagged_cash_interest is None


def _policy_contract(assessment: dict | None, *, sbc: Decimal | None = None):
    shares, price = Decimal("100000000"), Decimal("10")
    cash, debt = Decimal("300000000"), Decimal(DEBT)
    finding = reverse_expectations_finding(
        security_id=uuid4(),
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
        interest_paid=Decimal("0"),
        stock_based_compensation=sbc,
        untagged_interest_label=assessment["assumption_label"] if assessment else None,
    )
    preliminary = deepcopy(finding.preliminary_valuation)
    preliminary["valuation_contract"]["source_assumption_snapshot"] |= {
        "cash_flow_bridges": json.dumps(preliminary["cash_flow_bridges"], sort_keys=True),
        # The screen records the exact receipt it applied (reverse_expectations_scan).
        **(
            {"cash_interest_assessment": json.dumps(assessment, sort_keys=True)}
            if assessment
            else {}
        ),
    }
    candidate = SimpleNamespace(
        id=uuid4(), expires_at=None, research_priority={"preliminary_valuation": preliminary}
    )
    security = SimpleNamespace(last_price=price, market_data_as_of=AS_OF)
    assumptions = deterministic_research_assumptions(candidate, security)
    return preliminary, TargetPriceContract.model_validate(assumptions["valuation_contract"])


@pytest.mark.parametrize("sbc", [None, Decimal("5000000")])
def test_contract_records_zero_add_back_and_publication_binds_it(sbc):
    assessment = _assessment()
    assert assessment is not None
    preliminary, contract = _policy_contract(assessment, sbc=sbc)
    assert preliminary["after_tax_interest_added_back"] == "0"
    assert preliminary["untagged_cash_interest"] == "assumed_zero_add_back"
    bridges = [CashFlowBridge.model_validate(item) for item in preliminary["cash_flow_bridges"]]
    assert not any(
        item.adjustment_id == "add-back-after-tax-interest"
        for bridge in bridges
        for item in bridge.adjustments
    )
    unlevered = next(
        bridge.output_metric
        for bridge in bridges
        if bridge.bridge_id.endswith(":owner-cash-to-unlevered-cash")
    )
    owner = next(
        bridge.output_metric
        for bridge in bridges
        if bridge.bridge_id.endswith(":ocf-to-owner-cash")
    )
    assert unlevered.value == owner.value == Decimal("120000000")
    assert unlevered.status == MetricStatus.ASSUMED
    assert unlevered.assumption_label == UNTAGGED_CASH_INTEREST_LABEL
    assert unlevered.treatments.interest.disposition == TreatmentDisposition.CAPTURED_IN_SOURCE
    # Levered owner cash already carries interest paid and needs no assumption.
    assert owner.status == MetricStatus.DERIVED
    lineage = contract.dcf_calculation_lineage
    assert lineage is not None
    for scenario in (contract.scenario, lineage.scenario):
        _validate_untagged_cash_interest(scenario, assessment)
        assert scenario.source_assumption_snapshot["conservative_cash_proxy"] == (
            UNTAGGED_CASH_INTEREST_LABEL
        )
    assert UNTAGGED_CASH_INTEREST_LABEL in lineage.scenario.selected_cash_flow.assumption_label
    # A different or missing receipt does not reproduce.
    with pytest.raises(ValueError, match="does not reproduce"):
        _validate_untagged_cash_interest(lineage.scenario, assessment | {"interest_metric": "x"})
    with pytest.raises(ValueError, match="does not reproduce"):
        _validate_untagged_cash_interest(lineage.scenario, None)


def test_publication_rejects_an_interest_add_back_under_the_receipt():
    assessment = _assessment()
    assert assessment is not None
    plain_preliminary, plain = _policy_contract(None)
    # An ordinary contract still adds the (zero) reported interest back.
    assert any(
        item["adjustment_id"] == "add-back-after-tax-interest"
        for bridge in plain_preliminary["cash_flow_bridges"]
        for item in bridge["adjustments"]
    )
    lineage = plain.dcf_calculation_lineage
    assert lineage is not None
    _validate_untagged_cash_interest(lineage.scenario, None)
    relabeled = lineage.scenario.model_copy(
        update={
            "source_assumption_snapshot": lineage.scenario.source_assumption_snapshot
            | {"cash_interest_assessment": json.dumps(assessment, sort_keys=True)}
        }
    )
    with pytest.raises(ValueError, match="credits an interest add-back"):
        _validate_untagged_cash_interest(relabeled, assessment)


def _risk(*, treasury: str | None = None, interest: str | None = None):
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
        treasury_income_method=treasury,
        cash_interest_status=interest,
    )


def test_zero_add_back_quarters_notional_once_without_stacking():
    full = _risk()
    interest = _risk(interest="assumed_zero_add_back")
    both = _risk(treasury="cash_balance_yield_bound", interest="assumed_zero_add_back")
    assert full.uncertainty_multiplier == _risk(interest="unresolved").uncertainty_multiplier == 1
    assert interest.uncertainty_multiplier == both.uncertainty_multiplier == Decimal("0.25")
    assert interest.proposed_max_notional == both.proposed_max_notional
    assert interest.proposed_max_notional == full.proposed_max_notional * Decimal("0.25")
    assert interest.binding_constraint == "policy_evidence_uncertainty"
    assert policy_uncertainty_multiplier(
        [], treasury_cash_yield_fallback=True, untagged_cash_interest=True
    ) == Decimal("0.25")


def test_cash_interest_status_is_read_from_the_published_valuation():
    def run(snapshot: dict) -> SimpleNamespace:
        return SimpleNamespace(inputs={"scenario": {"source_assumption_snapshot": snapshot}})

    assert cash_interest_assessment_status(None) is None
    assert cash_interest_assessment_status(run({})) is None
    assert (
        cash_interest_assessment_status(
            run({"cash_interest_assessment": json.dumps(_assessment(), sort_keys=True)})
        )
        == "assumed_zero_add_back"
    )


def test_risk_proposal_records_the_cash_interest_quarter_size_reason(
    session: Session, monkeypatch
) -> None:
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
    assert "cash_interest_sizing" not in full.constraints
    # Synthetic control: valuation runs are immutable, so the reader pinned above is replaced
    # to model a published zero-add-back valuation that also takes the treasury haircut.
    monkeypatch.setattr(
        portfolio_risk, "cash_interest_assessment_status", lambda valuation: "assumed_zero_add_back"
    )
    monkeypatch.setattr(
        portfolio_risk,
        "treasury_income_forecast_method",
        lambda valuation: "cash_balance_yield_bound",
    )
    quarter = workflow.create_risk_proposal(candidate.id)
    assert quarter.proposed_max_notional == full.proposed_max_notional * Decimal("0.25")
    assert quarter.constraints["policy_uncertainty_multiplier"] == "0.25"
    sizing = quarter.constraints["cash_interest_sizing"]
    assert sizing["status"] == "assumed_zero_add_back"
    assert sizing["multiplier"] == "0.25"
    assert "no after-tax add-back" in sizing["reason"]
    assert quarter.constraints["treasury_income_sizing"]["multiplier"] == "0.25"
