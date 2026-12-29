"""Synthetic source-backed fixtures exercise treasury admission and immutable readback."""

import json
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm.attributes import set_committed_value

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    CapitalStructureSnapshot,
    FundamentalSnapshot,
    ResearchApproval,
    ResearchSnapshot,
    Security,
    ValuationRun,
)
from quant_research.domain.financials import MetricStatus, TargetPriceContract
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.processing.reverse_cash_flows import select_cash_flows
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.pipeline import ResearchPipeline
from quant_research.services.research_valuation import authenticate_cash_capex_contract
from quant_research.services.reverse_expectations_scan import _assess_reverse_quality
from tests.event_candidate_support import reopen_retired_event_entry
from tests.paper_execution_support import FakeExecutionClient, FakePortfolioSource, _settings
from tests.test_event_underwriting import _candidate, _event_text, _fundamentals
from tests.trade_ready_support import _fixture_store


async def _contract(session, *, income):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    _fundamentals(session, security, treasury_income=income)
    day = security.market_data_as_of
    candidate = await _candidate(
        session,
        "earnings_guidance",
        _event_text(
            "earnings_guidance",
            day.strftime("%B %-d, %Y"),
            (day + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    packet = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    contract = TargetPriceContract.model_validate(packet["valuation_contract"])
    fundamental = session.scalar(select(FundamentalSnapshot))
    return contract, fundamental, security


def _authenticate(session, contract, fundamental, security):
    authenticate_cash_capex_contract(
        contract,
        fundamental,
        session=session,
        object_store=_fixture_store(session),
        decision_as_of=contract.scenario.as_of,
        subject_security=security,
        required=True,
    )


@pytest.mark.parametrize("income", [False, True, "gross"])
async def test_reported_cash_assesses_treasury_and_preserves_source_receipt(session, income):
    contract, fundamental, security = await _contract(session, income=income)
    scenario = contract.scenario
    assert scenario.capital_structure.cash.status == MetricStatus.REPORTED
    receipt = json.loads(scenario.source_assumption_snapshot["treasury_income_assessment"])
    assert set(receipt["period_inventory"]) == {"annual", "current_ytd", "prior_ytd"}
    assert all(
        item["income_rows"] and item["operating_cash_rows"]
        for item in receipt["period_inventory"].values()
    )
    if income:
        assert receipt["status"] == "assumed"
        gross = income == "gross"
        assert receipt["method"] == (
            "gross_interest_and_residual_forecast"
            if gross
            else "matched_period_nonoperating_net_accrual"
        )
        assert receipt["interest_treatment"] == "retain_paid_interest"
        deduction = Decimal("1631000" if gross else "1511000")
        assert Decimal(receipt["value"]) == deduction
        assert scenario.selected_cash_flow.status == MetricStatus.ASSUMED
        assert scenario.selected_cash_flow.value == Decimal("276000000") - deduction
        assert "cash" in scenario.selected_cash_flow.assumption_label
        if gross:
            assert receipt["forecast_components"]["other_nonoperating"]["value"] == "120000"
            assert fundamental.metrics["interest_paid_ltm"]["value"] == "12000000"
            assert "not measured cash" in scenario.selected_cash_flow.assumption_label
        else:
            assert "not gross income, cash receipts or a bound" in (
                scenario.selected_cash_flow.assumption_label
            )
        adjustments = [
            a
            for bridge in json.loads(scenario.source_assumption_snapshot["cash_flow_bridges"])
            for a in bridge["adjustments"]
        ]
        assert [
            a["amount"]
            for a in adjustments
            if a["adjustment_id"] == "deduct-assumed-treasury-income"
        ] == [str(-deduction)]
        assert not any(a["adjustment_id"] == "add-back-after-tax-interest" for a in adjustments)
    else:
        assert receipt["status"] == "not_identified"
        assert "value" not in receipt
        assert "treasury_income_forecast" not in scenario.source_assumption_snapshot
    _authenticate(session, contract, fundamental, security)


@pytest.mark.parametrize(
    "defect", [None, "drop_forecast", "changed_forecast", "double_deduct", "restore_interest"]
)
async def test_synthetic_gross_income_flows_through_publication_policy_and_immutable_intent(
    session, persisted_completed_price_bar, monkeypatch, defect
):
    # The intent is built the way the retired event path approved YELP before its retirement.
    reopen_retired_event_entry(monkeypatch)
    # TEST issuer, provider observations and portfolio are all synthetic unit inputs.
    # This is integration coverage, never evidence that PRDO or another issuer qualifies.
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    _fundamentals(session, security, treasury_income="gross")
    day = security.market_data_as_of.strftime("%B %-d, %Y")
    candidate = await _candidate(
        session,
        "gross-income-control",
        "Test Systems (NASDAQ: TEST) completed a share repurchase of $50 million "
        f"for 5 million shares effective {day}.",
    )
    client = FakeExecutionClient()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    assert [
        row.id
        for row in ResearchPipeline(
            session, _fixture_store(session), DeterministicModelProvider()
        ).publish_daily_queue()
    ] == [candidate.id]
    preparation = await service.research.prepare_candidates()
    assert preparation["blocked"] == [], preparation
    assert len(preparation["prepared"]) == 1
    research = session.scalar(select(ResearchSnapshot))
    contract = TargetPriceContract.model_validate(
        research.payload["assumptions"]["valuation_contract"]
    )
    assert contract.scenario.selected_cash_flow.value == Decimal("274369000")
    receipt = json.loads(contract.scenario.source_assumption_snapshot["treasury_income_assessment"])
    assert receipt["method"] == "gross_interest_and_residual_forecast"
    if defect:
        broken = _defective_contract(contract, defect).model_dump(mode="json")
        payload = deepcopy(research.payload)
        payload["assumptions"]["valuation_contract"] = broken
        valuation = session.get(ValuationRun, research.valuation_run_id)
        # Corrupt both matching readback copies in this disposable identity map;
        # immutable persisted rows are not rewritten and no validation is mocked.
        set_committed_value(research, "payload", payload)
        set_committed_value(valuation, "inputs", deepcopy(valuation.inputs) | broken)
        approved, blocked = service.research.approve_ready_candidates()
        assert approved == [] and len(blocked) == 1, (approved, blocked)
        assert blocked[0]["reason"] == "economic_capex_new_approval_source_unreconciled"
        assert session.scalar(select(ResearchApproval)) is None
        assert session.scalar(select(ApprovedTradeIntentRecord)) is None
        assert client.submit_count == client.cancel_count == 0
        return
    approved, blocked = service.research.approve_ready_candidates()
    assert blocked == [] and len(approved) == 1, (approved, blocked)
    approval = session.scalar(select(ResearchApproval))
    intent = session.scalar(select(ApprovedTradeIntentRecord))
    assert approval.approval_mode.value == "policy"
    assert approval.research_snapshot_id == research.id
    assert intent.approval_id == approval.id and intent.executable is False
    assert service.research.approve_ready_candidates() == ([], [])
    assert len(list(session.scalars(select(ResearchApproval)))) == 1
    assert len(list(session.scalars(select(ApprovedTradeIntentRecord)))) == 1
    assert client.submit_count == client.cancel_count == 0


def _defective_contract(contract, defect):
    scenario = contract.scenario
    snapshot = deepcopy(scenario.source_assumption_snapshot)
    updates = {"source_assumption_snapshot": snapshot}
    if defect == "drop_assessment":
        del snapshot["treasury_income_assessment"]
    elif defect == "alter_inventory":
        receipt = json.loads(snapshot["treasury_income_assessment"])
        receipt["period_inventory"]["annual"]["document_id"] = "unrelated"
        snapshot["treasury_income_assessment"] = json.dumps(receipt, sort_keys=True)
    elif defect == "drop_forecast":
        del snapshot["treasury_income_forecast"]
    elif defect == "changed_forecast":
        forecast = json.loads(snapshot["treasury_income_forecast"])
        forecast["value"] = str(Decimal(forecast["value"]) - 1)
        snapshot["treasury_income_forecast"] = json.dumps(forecast, sort_keys=True)
    elif defect == "derived_label":
        updates["selected_cash_flow"] = scenario.selected_cash_flow.model_copy(
            update={"status": MetricStatus.DERIVED}
        )
    else:
        bridges = json.loads(snapshot["cash_flow_bridges"])
        bridge = next(
            b
            for b in bridges
            if any(a["adjustment_id"] == "deduct-assumed-treasury-income" for a in b["adjustments"])
        )
        deduction = next(
            a
            for a in bridge["adjustments"]
            if a["adjustment_id"] == "deduct-assumed-treasury-income"
        )
        extra = deepcopy(deduction)
        if defect == "restore_interest":
            extra["adjustment_id"] = "add-back-after-tax-interest"
            extra["amount"] = "0"
            extra["source_value_factors"] = {key: "0" for key in extra["source_metric_ids"]}
        bridge["adjustments"].append(extra)
        snapshot["cash_flow_bridges"] = json.dumps(bridges)
    return contract.model_copy(update={"scenario": scenario.model_copy(update=updates)})


@pytest.mark.parametrize(
    "defect",
    [
        "drop_assessment",
        "alter_inventory",
        "drop_forecast",
        "changed_forecast",
        "double_deduct",
        "restore_interest",
        "derived_label",
    ],
)
@pytest.mark.parametrize("income", [True, "gross"])
async def test_treasury_assumption_must_reproduce_at_publication_and_new_approval(
    session, defect, income
):
    contract, fundamental, security = await _contract(session, income=income)
    contract = _defective_contract(contract, defect)
    with pytest.raises(ValueError):
        _authenticate(session, contract, fundamental, security)


@pytest.mark.parametrize("status", [None, "assumed", "unresolved", "not_identified"])
def test_reverse_requires_assumption_free_treasury_scope(session, status):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    _fundamentals(session, security)
    fundamental = session.scalar(select(FundamentalSnapshot))
    capital = session.scalar(select(CapitalStructureSnapshot))
    assessment = (
        {"contract": "sec-treasury-income-assessment.v1", "status": status} if status else None
    )
    quality = _assess_reverse_quality(
        fundamental,
        capital,
        select_cash_flows(fundamental.metrics),
        has_source_bounded_sbc_treatment=True,
        common_equity_claims_review_required=False,
        treasury_income_assessment=assessment,
    )
    assert (
        "Treasury income normalization for the endogenous-growth model" in quality.missing_core
    ) == (status != "not_identified")
    assert quality.treasury_income_assessment == assessment


@pytest.mark.parametrize(
    "defect", ["missing_receipt", "changed_receipt", "forecast", "zero_metric"]
)
async def test_not_identified_receipt_cannot_disappear_or_invent_a_cash_zero(session, defect):
    contract, fundamental, security = await _contract(session, income=False)
    snapshot = deepcopy(contract.scenario.source_assumption_snapshot)
    if defect == "missing_receipt":
        del snapshot["treasury_income_assessment"]
    elif defect == "changed_receipt":
        receipt = json.loads(snapshot["treasury_income_assessment"])
        receipt["period_inventory"] = {}
        snapshot["treasury_income_assessment"] = json.dumps(receipt, sort_keys=True)
    elif defect == "forecast":
        snapshot["treasury_income_forecast"] = json.dumps({"status": "reported", "value": "0"})
    else:
        bridges = json.loads(snapshot["cash_flow_bridges"])
        metric = contract.scenario.selected_cash_flow.model_dump(mode="json")
        metric.update(metric_id="treasury-forecast:invented", value="0", status="reported")
        bridges[-1]["source_metrics"].append(metric)
        snapshot["cash_flow_bridges"] = json.dumps(bridges)
    scenario = contract.scenario.model_copy(update={"source_assumption_snapshot": snapshot})
    with pytest.raises(ValueError, match="treasury"):
        _authenticate(
            session, contract.model_copy(update={"scenario": scenario}), fundamental, security
        )
