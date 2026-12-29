import json
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.db.models import Document, FundamentalSnapshot, Security
from quant_research.domain.financials import TargetPriceContract
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.processing.companyfacts.facts import (
    financial_component_source_metrics,
    financial_source_metric,
)
from quant_research.processing.reverse_cash_flows import select_cash_flows
from quant_research.processing.reverse_expectations import reverse_expectations_finding
from quant_research.processing.valuation import MODERATE_RISK_POLICY, reward_risk_entry_ceiling
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.coverage_authentication import (
    claims_coverage_screen,
    resolved_capex_coverage,
)
from quant_research.services.event_underwriting import _event_flow_inputs
from quant_research.services.fundamentals import build_capital_structure
from quant_research.services.research_errors import ResearchReadinessError
from tests.test_event_underwriting import (
    _bounded_test_fundamentals,
    _candidate,
    _event_text,
    _fundamentals,
)
from tests.trade_ready_support import _fixture_store, _workflow


@pytest.mark.parametrize("defect", [None, "malformed", "negative", "nonfinite", "wrong_period"])
def test_deliberate_interest_omission_still_validates_a_present_metric(session, defect):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    _fundamentals(session, security)
    fundamentals = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == security.id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    fundamentals.metrics = deepcopy(fundamentals.metrics)
    documents = {str(item.id): item for item in session.scalars(select(Document))}
    screen, _ = claims_coverage_screen(security, fundamentals, utc_now(), documents)
    coverage = resolved_capex_coverage(
        security,
        fundamentals,
        select_cash_flows(fundamentals.metrics),
        screen,
        documents,
        utc_now(),
        object_store=_fixture_store(session),
        review_cash=True,
    )
    metric = fundamentals.metrics["interest_paid_ltm"]
    if defect == "wrong_period":
        metric["start"] = "1900-01-01"
    elif defect:
        metric["value"] = {"malformed": "bad", "negative": "-1", "nonfinite": "NaN"}[defect]
    before = deepcopy(metric)
    if defect:
        with pytest.raises(ResearchReadinessError):
            _event_flow_inputs(
                fundamentals, utc_now(), omit_interest_addback=True, capex_coverage=coverage
            )
    else:
        values = _event_flow_inputs(
            fundamentals, utc_now(), omit_interest_addback=True, capex_coverage=coverage
        )
        assert values[3] == 0
    assert fundamentals.metrics["interest_paid_ltm"] == before


def _without_interest(session: Session, security: Security) -> FundamentalSnapshot:
    prior = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == security.id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    assert prior is not None
    metrics = deepcopy(prior.metrics)
    metrics.pop("interest_paid_ltm")
    metrics.pop("interest_paid")
    current = FundamentalSnapshot(
        security_id=security.id,
        # Observed now: later than the prior snapshot, never after the decision clock.
        as_of=utc_now(),
        period_end=prior.period_end,
        fiscal_period=prior.fiscal_period,
        metrics=metrics,
        source_document_ids=prior.source_document_ids,
        calculation_version=prior.calculation_version,
    )
    session.add(current)
    session.flush()
    assert build_capital_structure(session, security, current, current.as_of) is not None
    return current


@pytest.mark.parametrize(
    "family",
    ["earnings_guidance", "restructuring", "capital_allocation", "financing", "corporate_action"],
)
async def test_missing_interest_uses_lower_event_values_without_a_reported_zero(
    session: Session, family: str
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    day = security.market_data_as_of
    candidate = await _candidate(
        session,
        family,
        _event_text(
            family,
            day.strftime("%B %-d, %Y"),
            (day + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    measured = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    current = _without_interest(session, security)
    proxy = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    before, after = (
        TargetPriceContract.model_validate(item["valuation_contract"]) for item in (measured, proxy)
    )
    assert Decimal(proxy["sensitivities"]["base_fcff"]) == 276_000_000
    assert Decimal(proxy["sensitivities"]["downside_fcff"]) == 220_800_000
    assert before.base_equity_value.value >= after.base_equity_value.value
    assert before.downside_equity_value.value > after.downside_equity_value.value > 0
    ceilings = [
        reward_risk_entry_ceiling(
            item.base_equity_value.value / item.scenario.share_schedule.projected_shares.value,
            item.downside_equity_value.value / item.scenario.share_schedule.projected_shares.value,
        )
        for item in (before, after)
    ]
    assert ceilings[1] < ceilings[0]
    for name in ("gross_debt", "cash", "other_senior_claims"):
        assert (
            getattr(after.scenario.capital_structure, name).value
            == getattr(before.scenario.capital_structure, name).value
        )
    cash = after.scenario.selected_cash_flow
    assert cash.status.value == "assumed"
    assert cash.assumption_label and "not reported zero" in cash.assumption_label
    assert not any("interest" in key for key in cash.source_metric_ids)
    assert "interest_paid_ltm" not in current.metrics
    assert "interest_paid" not in current.metrics
    assert proxy["sensitivities"]["base_after_tax_interest_addback"] == "0.00"
    snapshot = _workflow(session).create_research_snapshot(candidate.id, proxy)
    assert snapshot.valuation_run_id is not None
    workflow = _workflow(session)
    portfolio = workflow.ingest_portfolio(
        PortfolioSnapshotInput(as_of=utc_now(), nav="100000", cash="100000")
    )
    risk = workflow.create_risk_proposal(candidate.id, snapshot.id, portfolio.id)
    assert risk.constraints["loss_budget_reference"] == "entry_ceiling"
    assert risk.proposed_max_notional > 0
    # Debt without a cash-interest tag records the screen's zero-add-back receipt and sizes
    # the proposal at a quarter, like the reverse screen.
    receipt = json.loads(after.scenario.source_assumption_snapshot["cash_interest_assessment"])
    assert receipt["status"] == "assumed_zero_add_back"
    assert (
        Decimal(receipt["debt_source"]["value"])
        == after.scenario.capital_structure.gross_debt.value
    )
    assert "cash_interest_assessment" not in before.scenario.source_assumption_snapshot
    assert risk.constraints["policy_uncertainty_multiplier"] == "0.25"
    assert risk.constraints["cash_interest_sizing"]["status"] == "assumed_zero_add_back"
    quantity = Decimal(risk.constraints["executable_quantity"])
    downside_price = after.downside_equity_value.value / (
        after.scenario.share_schedule.projected_shares.value
    )
    assert quantity * (risk.entry_ceiling - downside_price) <= (
        portfolio.nav * MODERATE_RISK_POLICY.experimental_loss_budget
    )


@pytest.mark.parametrize(
    "defect",
    [
        "ifrs",
        "continuing",
        "unknown",
        "non_gaap",
        "malformed_interest",
        "wrong_period",
        "negative",
        "nonfinite",
        "stale",
        "future",
    ],
)
async def test_interest_proxy_does_not_hide_invalid_sources(session: Session, defect: str) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    current = _without_interest(session, security)
    metrics = deepcopy(current.metrics)
    operating = metrics["operating_cash_flow_ltm"]
    if defect == "ifrs":
        metrics["financial_reporting_coverage"] = {"accounting_basis": "IFRS"}
    elif defect == "continuing":
        operating["concept"] = "LTM(NetCashProvidedByUsedInOperatingActivitiesContinuingOperations)"
    elif defect == "unknown":
        operating["concept"] = "IssuerCashProxy"
    elif defect == "non_gaap":
        operating["gaap_status"] = "non_gaap"
    else:
        interest = metrics["interest_paid_ltm"] = operating | {"value": "12000000"}
        if defect == "malformed_interest":
            interest.pop("value")
        elif defect == "wrong_period":
            interest["end"] = "2026-03-31"
        elif defect == "nonfinite":
            interest["value"] = "NaN"
        elif defect == "stale":
            interest["end"] = "2020-06-30"
        elif defect == "future":
            interest["filed"] = "2099-01-01"
        else:
            interest["value"] = "-1"
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=utc_now(),
            period_end=current.period_end,
            fiscal_period=current.fiscal_period,
            metrics=metrics,
            source_document_ids=current.source_document_ids,
            calculation_version=current.calculation_version,
        )
    )
    session.flush()
    day = security.market_data_as_of.strftime("%B %-d, %Y")
    candidate = await _candidate(session, defect, _event_text("capital_allocation", day, day))
    with pytest.raises(ResearchReadinessError, match="interest_paid_ltm|cash_interest"):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


@pytest.mark.parametrize("defect", ["hash", "endpoint", "model", "reverse", "reverse_lineage"])
async def test_bounded_event_publication_rejects_altered_model_or_proof(
    session: Session, defect: str
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _bounded_test_fundamentals(session, security)
    day = security.market_data_as_of.strftime("%B %-d, %Y")
    candidate = await _candidate(session, defect, _event_text("capital_allocation", day, day))
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    contract = assumptions["valuation_contract"]
    scenario = contract["scenario"]
    proof = scenario["source_assumption_snapshot"]
    if defect == "hash":
        proof["capital_debt_evidence_hash"] = "0" * 64
    elif defect == "endpoint":
        points = json.loads(proof["capital_debt_endpoints"])
        points[0]["base_equity_value"] = str(Decimal(points[0]["base_equity_value"]) + 1)
        proof["capital_debt_endpoints"] = json.dumps(points)
    elif defect == "model":
        proof["bounded_capital_event_contract"] = "unverified_model"
    else:
        fundamental = session.scalar(
            select(FundamentalSnapshot)
            .where(FundamentalSnapshot.security_id == security.id)
            .order_by(FundamentalSnapshot.as_of.desc())
        )
        assert fundamental is not None
        capex_source = fundamental.metrics["capital_expenditure_ltm"]
        capital = scenario["capital_structure"]
        price = Decimal(scenario["reference_price"]["value"])
        shares = Decimal(scenario["share_schedule"]["current_shares"]["value"])
        debt, cash = (Decimal(capital[key]["value"]) for key in ("gross_debt", "cash"))
        reverse = reverse_expectations_finding(
            security_id=security.id,
            as_of=security.market_data_as_of,
            reference_price=price,
            selected_shares=shares,
            market_cap=price * shares,
            enterprise_value=price * shares + debt - cash,
            cash=cash,
            debt=debt,
            other_senior_claims=Decimal("0"),
            operating_cash_flow=Decimal("360000000"),
            capital_expenditure=Decimal("60000000"),
            interest_paid=Decimal("12000000"),
            stock_based_compensation=Decimal("24000000"),
            capital_expenditure_source=financial_source_metric(capex_source),
            capital_expenditure_source_metrics=financial_component_source_metrics(
                capex_source, security.market_data_as_of
            ),
        ).preliminary_valuation["valuation_contract"]
        for key in ("reference_price", "share_schedule", "capital_structure"):
            reverse[key] = deepcopy(scenario[key])
        reverse["source_assumption_snapshot"].update(
            {key: value for key, value in proof.items() if key != "cash_flow_bridges"}
        )
        if defect == "reverse":
            contract["scenario"] = reverse
        else:
            contract["dcf_calculation_lineage"] = {
                "scenario": reverse,
                "base_growth": "0",
                "downside_growth": "-0.2",
            }
        # The adversarial contract remains well typed and copies valid additive endpoints.
        TargetPriceContract.model_validate(contract)
    with pytest.raises(ValueError, match="bounded capital requires"):
        _workflow(session).create_research_snapshot(candidate.id, assumptions)


@pytest.mark.parametrize("payment", [Decimal("0"), Decimal("3")])
def test_unused_payment_details_remain_retained_without_dangling_reported_sources(payment):
    from uuid import uuid4

    from quant_research.processing.reverse_cash_flows import build_reverse_cash_flows

    flows = build_reverse_cash_flows(
        security_id=uuid4(),
        as_of=utc_now(),
        operating_cash_flow=Decimal("100"),
        capital_expenditure=Decimal("20"),
        interest_paid=Decimal("0"),
        assumed_tax_rate=Decimal("0"),
        restructuring_cash=payment,
        tra_payments=payment,
        restructuring_in_cfo=True,
        tra_in_cfo=True,
    )
    bridge = flows.owner_cash_bridge
    assert bridge.output_metric.value == Decimal("80") + payment * 2
    dependencies = {metric.metric_id for metric in bridge.source_metrics}
    for treatment in (
        bridge.output_metric.treatments.restructuring,
        bridge.output_metric.treatments.tra_payments,
    ):
        if payment:
            assert treatment.disposition.value == "added_back"
            assert set(treatment.source_metric_ids) <= dependencies
        else:
            assert treatment.disposition.value == "captured_in_source"
            assert treatment.recurring is None
            assert not treatment.source_metric_ids
    assert not any(
        metric.value == 0 and "cash_payment" in metric.metric_name
        for metric in bridge.source_metrics
    )
