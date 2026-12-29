"""Full synthetic original-source cash authority; no native financial action."""

import json
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from quant_research.clock import SimulationClock, use_clock, utc_now
from quant_research.db.models import (
    CapitalStructureSnapshot,
    FundamentalSnapshot,
    ResearchApproval,
    Security,
    ValuationRun,
)
from quant_research.domain.enums import DecisionType, DetectorMaturity
from quant_research.domain.research_schemas import PortfolioSnapshotInput, ResearchDecisionRequest
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.fundamentals import capital_bridge_at_price
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_valuation import prepare_valuation_contract
from quant_research.services.review import ReviewService
from tests.event_candidate_support import reopen_retired_event_entry
from tests.test_event_underwriting import _candidate, _event_text, _fundamentals
from tests.trade_ready_support import _fixture_store, _workflow


async def cash_case(session, *, annual):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    # Leave room for the annual-only successor without creating a future observation.
    with use_clock(SimulationClock(utc_now() - timedelta(seconds=1))):
        _fundamentals(session, security, annual=annual)
    fundamental = session.scalar(
        select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
    )
    if annual:
        fundamental = FundamentalSnapshot(
            security_id=security.id,
            as_of=fundamental.as_of + timedelta(seconds=1),
            period_end=fundamental.period_end,
            fiscal_period=fundamental.fiscal_period,
            calculation_version=fundamental.calculation_version,
            source_document_ids=fundamental.source_document_ids,
            metrics={
                key: deepcopy(value)
                for key, value in fundamental.metrics.items()
                if not key.endswith("_ltm")
            },
        )
        session.add(fundamental)
        session.flush()
    day = security.market_data_as_of.strftime("%B %-d, %Y")
    candidate = await _candidate(
        session, "reported-cash-authority", _event_text("capital_allocation", day, day)
    )
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["valuation_role"] == "underwritten_target"
    capital = session.scalar(
        select(CapitalStructureSnapshot)
        .where(CapitalStructureSnapshot.security_id == security.id)
        .order_by(CapitalStructureSnapshot.as_of.desc())
    )
    return security, fundamental, capital, candidate, assumptions


def prepare(session, case, assumptions):
    security, fundamental, capital, _, _ = case
    readiness = []
    result = prepare_valuation_contract(
        assumptions,
        current_price=security.last_price,
        capital_structure=capital,
        current_capital=capital_bridge_at_price(capital, security.last_price),
        readiness=readiness,
        fundamental_snapshot=fundamental,
        session=session,
        object_store=_fixture_store(session),
        decision_as_of=utc_now(),
    )
    assert readiness == []
    return result


def shifted_cash(assumptions):
    hostile = deepcopy(assumptions)
    scenario = hostile["valuation_contract"]["scenario"]
    snapshot = scenario["source_assumption_snapshot"]
    bridges = json.loads(snapshot["cash_flow_bridges"])
    for bridge in bridges:
        for key in ("starting_metric", "output_metric"):
            bridge[key]["value"] = str(Decimal(bridge[key]["value"]) + Decimal("90000000"))
    snapshot["cash_flow_bridges"] = json.dumps(bridges, sort_keys=True)
    scenario["selected_cash_flow"]["value"] = str(
        Decimal(scenario["selected_cash_flow"]["value"]) + Decimal("90000000")
    )
    return hostile


@pytest.mark.parametrize("annual", [False, True])
@pytest.mark.parametrize("damage", [False, True])
async def test_publication_binds_reported_bridge_to_unchanged_source(session, annual, damage):
    case = await cash_case(session, annual=annual)
    packet = shifted_cash(case[4]) if damage else case[4]
    if damage:
        with pytest.raises(ValueError, match="economic capex"):
            prepare(session, case, packet)
    else:
        assert prepare(session, case, packet)[0] is not None


@pytest.mark.parametrize("policy", [False, True])
@pytest.mark.parametrize("damage", [None, "shifted", "manual_prefix"])
async def test_new_cached_reported_cash_mismatch_is_nonwaivable(
    session, monkeypatch, persisted_completed_price_bar, policy, damage
):
    # The cash case is an event candidate; the cash authority it checks is the one every new
    # approval still runs, so the retired event entry guard is lifted for the fixture only.
    reopen_retired_event_entry(monkeypatch)
    case = await cash_case(session, annual=True)
    _, _, _, candidate, assumptions = case
    candidate.detector_status = DetectorMaturity.MATURE.value
    session.flush()
    workflow = _workflow(session)
    now = utc_now()
    # Admission control only; source/financial readers and risk math remain real.
    monkeypatch.setattr(ReviewService, "case_completeness_failures", lambda *_: [])
    with use_clock(SimulationClock(now)):
        snapshot = workflow.create_research_snapshot(candidate.id, assumptions)
        assert snapshot.readiness_failures == []
        workflow.ingest_portfolio(
            PortfolioSnapshotInput(as_of=now, nav=Decimal("100000"), cash=Decimal("100000"))
        )
        risk = workflow.create_risk_proposal(candidate.id)
        assert risk.readiness_failures == []
        if damage:
            hostile = shifted_cash(assumptions)
            if damage == "manual_prefix":
                hostile["valuation_contract"]["scenario"]["scenario_id"] = "manual-cached-cash"
            snapshot.payload["assumptions"]["valuation_contract"] = hostile["valuation_contract"]
            valuation = session.get(ValuationRun, snapshot.valuation_run_id)
            valuation.inputs.update(hostile["valuation_contract"])
            assert snapshot not in session.dirty and valuation not in session.dirty
        request = ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            typed_ticker="TEST",
            rationale="Private synthetic admission mechanism",
            waived_gates={"economic_capex_new_approval_source_unreconciled": "Cannot waive"},
        )
        if damage:
            with pytest.raises(
                ResearchReadinessError, match="^economic_capex_new_approval_source_unreconciled$"
            ):
                workflow.decide(candidate.id, request, policy=policy)
            assert session.scalar(select(ResearchApproval)) is None
        else:
            assert workflow.decide(candidate.id, request, policy=policy)[1] is not None


@pytest.mark.parametrize("damage", [None, "derived_forecast", "disconnected", "reported_forecast"])
def test_explicit_manual_forecast_retains_source_anchor_and_target(session, damage):
    from tests.trade_ready_support import _capital_structure, _security, _valuation_assumptions

    security = _security(session)
    _capital_structure(session, security)
    fundamental = session.scalar(
        select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
    )
    capital = session.scalar(
        select(CapitalStructureSnapshot).where(CapitalStructureSnapshot.security_id == security.id)
    )
    assumptions = _valuation_assumptions(security)
    scenario = assumptions["valuation_contract"]["scenario"]
    snapshot = scenario["source_assumption_snapshot"]
    bridges = json.loads(snapshot["cash_flow_bridges"])
    assert Decimal(bridges[0]["starting_metric"]["value"]) == Decimal("360000000")
    assert Decimal(bridges[0]["adjustments"][0]["amount"]) == Decimal("-200000000")
    assert Decimal(bridges[1]["output_metric"]["value"]) == Decimal("100000000")
    if damage == "disconnected":
        bridges = bridges[1:]
    elif damage in {"derived_forecast", "reported_forecast"}:
        status = "derived" if damage == "derived_forecast" else "reported"
        bridges[0]["output_metric"]["status"] = status
        bridges[1]["starting_metric"]["status"] = status
        for source in bridges[1]["source_metrics"]:
            if source["metric_id"] == bridges[1]["starting_metric"]["metric_id"]:
                source["status"] = status
    snapshot["cash_flow_bridges"] = json.dumps(bridges, sort_keys=True)
    case = (security, fundamental, capital, None, assumptions)
    if damage in {"disconnected", "reported_forecast"}:
        with pytest.raises(ValueError, match="economic capex"):
            prepare(session, case, assumptions)
    else:
        assert prepare(session, case, assumptions)[1:] == (Decimal("14"), Decimal("7"))


@pytest.mark.parametrize("damage", ["currency", "unit", "period", "assumed", "disconnected"])
async def test_reported_anchor_identity_cannot_be_relabelled(session, damage):
    case = await cash_case(session, annual=False)
    packet = deepcopy(case[4])
    snapshot = packet["valuation_contract"]["scenario"]["source_assumption_snapshot"]
    bridges = json.loads(snapshot["cash_flow_bridges"])
    root = bridges[0]["starting_metric"]
    if damage == "currency":
        root["currency"] = "EUR"
    elif damage == "unit":
        root["unit"] = "ratio"
    elif damage == "period":
        root["fiscal_period"] = "foreign-source-period"
    elif damage == "assumed":
        root["status"] = "assumed"
        root["assumption_label"] = "Cannot relabel reported authority"
    else:
        # A correct but disconnected standalone bridge cannot authenticate hostile cash.
        packet = shifted_cash(case[4])
        snapshot = packet["valuation_contract"]["scenario"]["source_assumption_snapshot"]
        hostile = json.loads(snapshot["cash_flow_bridges"])
        bridges = [bridges[0], *hostile]
    snapshot["cash_flow_bridges"] = json.dumps(bridges, sort_keys=True)
    with pytest.raises(ValueError, match="economic capex"):
        prepare(session, case, packet)
