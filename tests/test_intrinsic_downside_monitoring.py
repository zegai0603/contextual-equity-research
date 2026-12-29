"""Prospective monitoring policy, exercised through the ordinary approval workflow.

Financial balances are controlled fixtures; this suite does not establish issuer merit.
"""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from quant_research.api.paper_execution_routes import get_paper_entry_queue
from quant_research.clock import utc_now
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    FundamentalSnapshot,
    PaperExecutionRecord,
    ResearchApproval,
    ResearchSnapshot,
    RiskProposal,
    Security,
    TradeIntentInvalidation,
)
from quant_research.domain.execution_schemas import PaperExecutionResponse
from quant_research.domain.falsifiers import (
    INTRINSIC_DOWNSIDE_MONITORING,
    automatic_monitoring_policy,
    underwritten_falsifiers,
)
from quant_research.domain.research_schemas import PortfolioPositionInput, PortfolioSnapshotInput
from quant_research.services.autonomous_recovery import AutonomousCandidateRecovery
from quant_research.services.autonomous_research import AutonomousResearchPolicy
from quant_research.services.autonomous_trading import PositionExitPolicy
from quant_research.services.entry_priority import PaperEntryQueueService
from quant_research.services.fundamentals import _record_decision_input_change
from quant_research.services.paper_case_checks import append_case_monitoring_observation
from quant_research.services.paper_execution import PaperExecutionError, PaperExecutionService
from quant_research.services.paper_execution_read_model import PaperExecutionReadModel
from quant_research.services.paper_position_reviews import PaperPositionReviewService
from quant_research.services.paper_strategy import simulate_fifo_counterfactual
from quant_research.services.research_intents import authenticated_exit_policy
from tests.event_candidate_support import reopen_retired_event_entry
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _approved_intent,
    _settings,
)
from tests.share_basis_support import share_basis_metrics
from tests.test_completed_period_repurchase import _source
from tests.test_event_underwriting import _candidate, _fundamentals
from tests.trade_ready_support import _fixture_store, _workflow


async def _automatic_intent(session, *, explicit_stop=False):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    _fundamentals(session, security)
    fundamental = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == security.id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    metrics = deepcopy(fundamental.metrics)
    coverage = share_basis_metrics(utc_now())["share_actions_coverage"]
    # The fixed filing share date must stay inside the rolling 90-day replacement ledger.
    coverage["start"] = min(coverage["start"], metrics["current_shares"]["end"])
    metrics["share_actions_coverage"] = coverage
    # Supply a current synthetic empty action ledger before the fixture is underwritten.
    session.execute(
        update(FundamentalSnapshot)
        .where(FundamentalSnapshot.id == fundamental.id)
        .values(metrics=metrics)
    )
    session.commit()
    session.expire_all()
    source = _source("XRAY")
    text = "Test Systems (NASDAQ: TEST)\n" + source["text"].replace(source["issuer"], security.name)
    candidate = await _candidate(session, "prospective-monitoring", text)
    portfolio_source = FakePortfolioSource()
    policy = AutonomousResearchPolicy(
        session,
        portfolio_source,
        AutonomousCandidateRecovery(session),
        object_store=_fixture_store(session),
    )
    # An authored rule enters before publication, never by altering a frozen intent.
    from quant_research.services import event_underwriting

    original = event_underwriting.event_underwritten_falsifiers

    def controls(**kwargs):
        rules = original(**kwargs)
        if explicit_stop:
            rules += underwritten_falsifiers(Decimal("1"))[:1]
        return rules

    # The intent is built the way the retired event path approved YELP before its retirement.
    with pytest.MonkeyPatch.context() as patch:
        reopen_retired_event_entry(patch)
        patch.setattr(event_underwriting, "event_underwritten_falsifiers", controls)
        prepared = await policy.prepare_candidates()
        assert prepared["prepared"], prepared
        approved, blocked = policy.approve_ready_candidates()
    assert approved and not blocked, blocked
    approval = session.scalar(
        select(ResearchApproval).where(ResearchApproval.candidate_id == candidate.id)
    )
    intent = session.scalar(
        select(ApprovedTradeIntentRecord).where(
            ApprovedTradeIntentRecord.approval_id == approval.id
        )
    )
    research = session.get(ResearchSnapshot, approval.research_snapshot_id)
    return intent, research, portfolio_source


@pytest.mark.parametrize("relative_price", ["0.9", "1", "1.01"])
async def test_new_automatic_intrinsic_value_is_not_an_entry_or_exit_stop(
    session,
    persisted_completed_price_bar,
    relative_price,
):
    intent, research, portfolio_source = await _automatic_intent(session)
    policy = authenticated_exit_policy(intent)
    assert policy["monitoring_policy"] == INTRINSIC_DOWNSIDE_MONITORING
    downside = Decimal(policy["downside_review_price"])
    client = FakeExecutionClient()
    client.price = downside * Decimal(relative_price)
    assert client.price < intent.entry_ceiling
    queue = await PaperEntryQueueService(session, _settings(), client).publish()
    api_queue = get_paper_entry_queue(session)
    assert api_queue.items[0].exit_policy == queue["items"][0]["exit_policy"]
    assert api_queue.items[0].price_basis_factor == "1"
    item = queue["items"][0]
    assert item["state"] != "blocked", str(item)
    assert Decimal(item["downside_value"]) == downside
    assert item["exit_policy"] == policy
    assert item["price_basis_factor"] == "1"
    approval = session.get(ResearchApproval, intent.approval_id)
    risk = session.get(RiskProposal, approval.risk_proposal_id)
    security = session.get(Security, intent.security_id)
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    result = await service.preflight.live_preflight(intent, risk, security)
    assert Decimal(result["entry_ceiling"]) == intent.entry_ceiling
    assert Decimal(result["maximum_notional"]) == intent.maximum_notional
    quantity = Decimal(risk.constraints["executable_quantity"])
    assert quantity * (intent.entry_ceiling - downside) <= Decimal("500")
    entry = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="policy-test-entry",
        environment="paper",
        symbol="TEST",
        side="buy",
        submission_mode="autonomous_policy",
        attempt_number=1,
        baseline_quantity=0,
        quantity=10,
        limit_price=client.price,
        worst_case_notional=client.price * 10,
        filled_quantity=10,
        filled_avg_price=client.price,
        request_hash="9" * 64,
        status="filled",
        first_filled_at=utc_now(),
    )
    session.add(entry)
    session.commit()
    assert await PositionExitPolicy(session, _settings(), client)._exit_reason(entry) is None
    assert client.submit_count == 0


@pytest.mark.parametrize("defect", ["marker", "controls", "source_controls"])
async def test_prospective_policy_rejects_frozen_control_or_source_mutation(
    session,
    persisted_completed_price_bar,
    defect,
):
    intent, research, _ = await _automatic_intent(session)
    if defect == "source_controls":
        assumptions = deepcopy(research.payload["assumptions"])
        assumptions["falsifiers"] = assumptions["falsifiers"][:1]
        with pytest.raises(ValueError):
            automatic_monitoring_policy(assumptions)
        return
    constraints = deepcopy(intent.risk_constraints)
    if defect == "controls":
        constraints["strategy"]["exit"]["falsifiers"] = []
    else:
        constraints["approval_lineage"]["research_evidence_hash"] = "0" * 64
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(risk_constraints=constraints)
    )
    session.expire_all()
    with pytest.raises(ValueError, match="automatic monitoring"):
        authenticated_exit_policy(intent)


def _filled_entry(session, intent, price):
    entry = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="policy-test-entry",
        environment="paper",
        symbol="TEST",
        side="buy",
        submission_mode="autonomous_policy",
        attempt_number=1,
        baseline_quantity=0,
        quantity=10,
        limit_price=price,
        worst_case_notional=price * 10,
        filled_quantity=10,
        filled_avg_price=price,
        request_hash="9" * 64,
        status="filled",
        first_filled_at=utc_now(),
    )
    session.add(entry)
    session.commit()
    _workflow(session).ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=utc_now(),
            nav="100000",
            cash=str(Decimal("100000") - price * 10),
            positions=(
                PortfolioPositionInput(ticker="TEST", quantity=10, market_value=price * 10),
            ),
            source_metadata={
                "source": "alpaca_paper",
                "environment": "paper",
                "authoritative": True,
            },
        )
    )
    return entry


async def test_authored_price_stop_still_blocks_new_policy_entry_and_exit(
    session,
    persisted_completed_price_bar,
):
    intent, _, portfolio_source = await _automatic_intent(session, explicit_stop=True)
    client = FakeExecutionClient()
    client.price = Decimal("1")
    queue = await PaperEntryQueueService(session, _settings(), client).publish()
    assert queue["items"][0]["blocker"] == "explicit_price_stop_triggered:downside_price_break"
    approval = session.get(ResearchApproval, intent.approval_id)
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    with pytest.raises(PaperExecutionError, match="explicit approved price stop"):
        await service.preflight.live_preflight(
            intent,
            session.get(RiskProposal, approval.risk_proposal_id),
            session.get(Security, intent.security_id),
        )
    entry = _filled_entry(session, intent, client.price)
    assert (
        await PositionExitPolicy(session, _settings(), client)._exit_reason(entry)
        == "structured_falsifier_triggered:downside_price_break"
    )
    assert client.submit_count == 0


@pytest.mark.parametrize("marker", [None, "unrecognized-future-policy"])
async def test_old_or_unknown_policy_retains_original_downside_stop(session, marker):
    intent = _approved_intent(
        session, PortfolioSnapshotInput(as_of=utc_now(), nav="100000", cash="100000"), policy=True
    )
    if marker:
        constraints = deepcopy(intent.risk_constraints)
        constraints["strategy"]["exit"]["monitoring_policy"] = marker
        session.execute(
            update(ApprovedTradeIntentRecord)
            .where(ApprovedTradeIntentRecord.id == intent.id)
            .values(risk_constraints=constraints)
        )
        session.expire_all()
    client = FakeExecutionClient()
    client.price = Decimal("7")
    queue = await PaperEntryQueueService(session, _settings(), client).publish()
    assert queue["items"][0]["state"] == "blocked"
    approval = session.get(ResearchApproval, intent.approval_id)
    service = PaperExecutionService(session, _settings(), client, FakePortfolioSource())
    with pytest.raises(PaperExecutionError, match="downside threshold"):
        await service.preflight.live_preflight(
            intent,
            session.get(RiskProposal, approval.risk_proposal_id),
            session.get(Security, intent.security_id),
        )
    entry = _filled_entry(session, intent, client.price)
    assert (
        await PositionExitPolicy(session, _settings(), client)._exit_reason(entry)
        == "downside_threshold_reached"
    )


def test_adding_new_marker_cannot_reinterpret_a_frozen_old_intent(session):
    intent = _approved_intent(
        session, PortfolioSnapshotInput(as_of=utc_now(), nav="100000", cash="100000")
    )
    constraints = deepcopy(intent.risk_constraints)
    constraints["strategy"]["exit"]["monitoring_policy"] = INTRINSIC_DOWNSIDE_MONITORING
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(risk_constraints=constraints)
    )
    session.expire_all()
    with pytest.raises(ValueError, match="frozen approval source"):
        authenticated_exit_policy(intent)


@pytest.mark.parametrize("outcome", ["keep", "watch"])
async def test_keep_watch_below_intrinsic_value_preserves_real_source_review_and_break(
    session,
    persisted_completed_price_bar,
    outcome,
):
    intent, research, _ = await _automatic_intent(session)
    client = FakeExecutionClient()
    client.price = Decimal(authenticated_exit_policy(intent)["downside_review_price"]) * Decimal(
        "0.9"
    )
    entry = _filled_entry(session, intent, client.price)
    reader = PaperExecutionReadModel(session)
    payload = reader.execution_payload(entry)
    assert PaperExecutionResponse.model_validate(payload).case_check is not None
    check = payload["case_check"]
    assert check["recommended_monitoring_decision"] != "break", check["reasons"]
    assert not check["review_eligibility_failures"], str(check["review_eligibility_failures"])
    service = PaperPositionReviewService(session)
    reviewed = service.review(
        entry.id,
        outcome=outcome,
        rationale="Source-backed controls remain valid below intrinsic scenario value.",
        typed_ticker="TEST",
        expected_review_input_hash=check["review_input_hash"],
        next_evidence_deadline_at=utc_now() + timedelta(days=2),
        reviewer="test-reviewer",
    )
    assert reviewed["case_check"]["latest_position_review"]["outcome"] == outcome
    _record_decision_input_change(
        session,
        security=session.get(Security, intent.security_id),
        reason="fundamental_snapshot_changed",
        observed_hash="a" * 64,
        observed={"fundamental_snapshot_id": "new-disclosure"},
        event_at=utc_now(),
    )
    session.commit()
    assert (
        session.scalar(
            select(TradeIntentInvalidation).where(
                TradeIntentInvalidation.trade_intent_id == intent.id
            )
        )
        is not None
    )
    refreshed = reader.execution_payload(entry)["case_check"]
    assert refreshed["review_required"] is True
    assert refreshed["recommended_monitoring_decision"] == "review"
    assert refreshed["latest_position_review"]["superseded"] is True
    assert await PositionExitPolicy(session, _settings(), client).exit_reason(entry) is None
    with pytest.raises(PaperExecutionError, match="predates|observation|latest|current"):
        service.review_automatically(entry.id, research_snapshot_id=research.id)
    append_case_monitoring_observation(
        session,
        entry,
        trigger="event_source_status_failed",
        observed={"status": "withdrawn"},
        decision="break",
    )
    session.commit()
    broken = reader.execution_payload(entry)["case_check"]
    assert broken["recommended_monitoring_decision"] == "break"
    assert (
        await PositionExitPolicy(session, _settings(), client).exit_reason(entry)
        == "case_monitoring_break:event_source_status_failed"
    )
    with pytest.raises(PaperExecutionError, match="triggered break"):
        service.review(
            entry.id,
            outcome=outcome,
            rationale="A source failure cannot be overridden.",
            typed_ticker="TEST",
            expected_review_input_hash=broken["review_input_hash"],
            next_evidence_deadline_at=utc_now() + timedelta(days=2),
            reviewer="test-reviewer",
        )


async def test_held_event_position_is_reunderwritten_by_the_cycle_but_never_reentered(
    session,
    persisted_completed_price_bar,
    monkeypatch,
):
    # YELP's path: the entry guards are in force, yet the held review still re-runs event
    # underwriting for the open capital-allocation position and records an automatic review.
    intent, _, portfolio_source = await _automatic_intent(session)
    entry = _filled_entry(session, intent, Decimal("9"))
    portfolio_source.positions["TEST"] = Decimal("10")
    policy = AutonomousResearchPolicy(
        session,
        portfolio_source,
        AutonomousCandidateRecovery(session),
        object_store=_fixture_store(session),
    )
    from quant_research.services import autonomous_assumptions

    underwritten = []
    original = autonomous_assumptions.event_underwritten_research_assumptions

    def underwrite(session, candidate, *args, **kwargs):
        underwritten.append(candidate.id)
        return original(session, candidate, *args, **kwargs)

    monkeypatch.setattr(
        autonomous_assumptions, "event_underwritten_research_assumptions", underwrite
    )
    prepared = await policy.prepare_candidates()
    assert prepared["prepared"] == [], prepared
    [item] = prepared["review_prepared"]
    assert item["entry_execution_id"] == str(entry.id)
    approval = session.get(ResearchApproval, intent.approval_id)
    assert underwritten == [approval.candidate_id]
    reviewed, blocked = policy.review_prepared_positions([item])
    assert blocked == [], blocked
    assert reviewed[0]["review"]["outcome"] in {"keep", "watch"}
    assert policy.approve_ready_candidates()[0] == []
    assert len(list(session.scalars(select(ResearchApproval)))) == 1


def test_ohlc_counterfactual_abstains_when_source_policy_cannot_be_replayed():
    result = simulate_fifo_counterfactual(
        entry_price=Decimal("9"),
        base_target=Decimal("14"),
        downside_value=Decimal("10"),
        maximum_holding_days=252,
        future_bars=[],
        round_trip_cost_bps=20,
        exit_policy={"monitoring_policy": INTRINSIC_DOWNSIDE_MONITORING},
    )
    assert result == {
        "status": "unavailable",
        "reason": "source_monitoring_requires_evidence_replay",
    }


@pytest.mark.parametrize("defect", ["unrecorded", "manual", "lineage", "financial_gap"])
async def test_review_detector_waiver_never_waives_missing_authority_or_financial_evidence(
    session,
    persisted_completed_price_bar,
    defect,
):
    from quant_research.domain.enums import ApprovalMode
    from quant_research.services.research_intents import approved_position_review_waivers

    intent, research, _ = await _automatic_intent(session)
    entry = _filled_entry(session, intent, Decimal("9"))
    approval = session.get(ResearchApproval, intent.approval_id)
    gate = "experimental_detector_below_historical_gate"
    if defect == "unrecorded":
        session.execute(
            update(ResearchApproval)
            .where(ResearchApproval.id == approval.id)
            .values(waived_gates=[])
        )
    elif defect == "manual":
        session.execute(
            update(ResearchApproval)
            .where(ResearchApproval.id == approval.id)
            .values(approval_mode=ApprovalMode.OVERRIDE)
        )
    elif defect == "lineage":
        constraints = deepcopy(intent.risk_constraints)
        constraints["approval_lineage"]["approval_input_hash"] = "b" * 64
        session.execute(
            update(ApprovedTradeIntentRecord)
            .where(ApprovedTradeIntentRecord.id == intent.id)
            .values(risk_constraints=constraints)
        )
    else:
        session.execute(
            update(ResearchSnapshot)
            .where(ResearchSnapshot.id == research.id)
            .values(readiness_failures=[gate, "missing_current_common_equity_bridge"])
        )
    session.commit()
    session.expire_all()
    waivers = approved_position_review_waivers(entry, intent)
    if defect != "financial_gap":
        assert not waivers
    else:
        assert [waiver["gate"] for waiver in waivers] == [gate]
        check = PaperExecutionReadModel(session).execution_payload(entry)["case_check"]
        assert "missing_current_common_equity_bridge" in check["review_eligibility_failures"]
        assert gate not in check["review_eligibility_failures"]
    with pytest.raises(PaperExecutionError):
        PaperPositionReviewService(session).review_automatically(
            entry.id, research_snapshot_id=research.id
        )


@pytest.mark.parametrize("threshold", ["NaN", "Infinity", "-1", "0"])
def test_nonfunctional_authored_price_controls_cannot_satisfy_new_policy(threshold):
    rules = underwritten_falsifiers(Decimal("1"), monitoring_policy=INTRINSIC_DOWNSIDE_MONITORING)
    stop = underwritten_falsifiers(Decimal("1"))[0]
    stop["threshold"] = threshold
    assumptions = {
        "valuation_role": "underwritten_target",
        "underwriting_basis": "automatic_source_bounded",
        "falsifiers": [*rules, stop],
        "valuation_contract": {
            "scenario": {
                "source_assumption_snapshot": {"monitoring_policy": INTRINSIC_DOWNSIDE_MONITORING}
            }
        },
    }
    with pytest.raises(ValueError):
        automatic_monitoring_policy(assumptions)


async def test_detector_waiver_survives_complete_current_reunderwriting(
    session,
    persisted_completed_price_bar,
):
    intent, original_research, _ = await _automatic_intent(session)
    entry = _filled_entry(session, intent, Decimal("9"))
    assumptions = deepcopy(original_research.payload["assumptions"])
    # Re-underwrite unchanged financial inputs with an earlier evidence recheck.
    assumptions["evidence_deadline_at"] = (utc_now() + timedelta(days=3)).isoformat()
    current_research = _workflow(session).create_research_snapshot(
        original_research.candidate_id,
        assumptions,
    )
    assert current_research.id != original_research.id
    assert current_research.readiness_failures == ["experimental_detector_below_historical_gate"]
    result = PaperPositionReviewService(session).review_automatically(
        entry.id, research_snapshot_id=current_research.id
    )
    check = result["case_check"]
    assert check["latest_position_review"]["outcome"] in {"keep", "watch"}
    assert check["approved_review_waivers"] == [
        {
            "gate": "experimental_detector_below_historical_gate",
            "rationale": (
                "Detector immaturity is isolated to Alpaca Paper with the experimental "
                "position and scenario-loss caps."
            ),
            "approval_id": str(intent.approval_id),
        }
    ]
    assert not check["review_eligibility_failures"]
    assert authenticated_exit_policy(intent)["monitoring_policy"] == INTRINSIC_DOWNSIDE_MONITORING


@pytest.mark.parametrize("malformed", [None, "scenario", 1, []])
def test_malformed_monitoring_scenario_fails_closed(malformed):
    with pytest.raises(ValueError, match="scenario must be an object"):
        automatic_monitoring_policy({"valuation_contract": {"scenario": malformed}})


@pytest.mark.parametrize("change", ["case_rejected", "deadline"])
async def test_source_policy_preserves_case_rejection_and_evidence_deadline(
    session,
    persisted_completed_price_bar,
    change,
):
    from datetime import datetime

    from quant_research.clock import SimulationClock, use_clock
    from quant_research.db.models import ResearchCase
    from quant_research.domain.enums import CaseStatus

    intent, research, _ = await _automatic_intent(session)
    entry = _filled_entry(session, intent, Decimal("9"))
    client = FakeExecutionClient()
    client.price = Decimal("9")
    if change == "case_rejected":
        case = session.scalar(
            select(ResearchCase).where(ResearchCase.candidate_id == research.candidate_id)
        )
        case.status = CaseStatus.REJECTED
        session.commit()
        check = PaperExecutionReadModel(session).execution_payload(entry)["case_check"]
        assert check["recommended_monitoring_decision"] == "break"
        assert "case_rejected" in check["reasons"]
        assert (
            await PositionExitPolicy(session, _settings(), client).exit_reason(entry)
        ).startswith("case_monitoring_break:")
    else:
        deadline = datetime.fromisoformat(authenticated_exit_policy(intent)["evidence_deadline_at"])
        with use_clock(SimulationClock(deadline + timedelta(seconds=1))):
            policy = PositionExitPolicy(session, _settings(), client)
            policy._record_overdue_evidence_observation(entry)
            check = PaperExecutionReadModel(session).execution_payload(entry)["case_check"]
            assert check["evidence_overdue"] is True
            assert check["review_required"] is True
            assert check["recommended_monitoring_decision"] == "review"
            assert check["monitoring_observation"]["trigger"] == "evidence_window_overdue"


async def test_http_routes_serialize_nonempty_policy_queue_and_held_review(
    session,
    persisted_completed_price_bar,
):
    from fastapi.testclient import TestClient

    from quant_research.api.main import app
    from quant_research.db.session import get_session

    intent, _, _ = await _automatic_intent(session)
    client = FakeExecutionClient()
    await PaperEntryQueueService(session, _settings(), client).publish()
    entry = _filled_entry(session, intent, client.price)
    app.dependency_overrides[get_session] = lambda: session
    try:
        with TestClient(app) as api:
            response = api.get("/paper-execution/entry-queue")
            assert response.status_code == 200, response.text
            item = response.json()["items"][0]
            assert item["exit_policy"]["monitoring_policy"] == INTRINSIC_DOWNSIDE_MONITORING
            assert item["price_basis_factor"] == "1"
            response = api.get(f"/paper-executions/{entry.id}")
            assert response.status_code == 200, response.text
            check = response.json()["case_check"]
            assert check["approved_review_waivers"][0]["approval_id"] == str(intent.approval_id)
            assert not check["review_eligibility_failures"]
    finally:
        app.dependency_overrides.clear()


async def test_exit_decision_uses_the_current_market_price_not_a_stale_trade(session):
    intent = _approved_intent(
        session, PortfolioSnapshotInput(as_of=utc_now(), nav="100000", cash="100000"), policy=True
    )
    client = FakeExecutionClient()
    client.price = Decimal("7")
    entry = _filled_entry(session, intent, client.price)
    policy = PositionExitPolicy(session, _settings(), client)
    # A stale trade below the downside, with no fresh quote, is not a current price.
    client.quote_time = utc_now() - timedelta(hours=1)
    assert await policy._exit_reason(entry) is None
    # A fresh, tight quote stands in, at the bid an exit would sell into.
    client.book_time = utc_now()
    assert await policy._exit_reason(entry) == "downside_threshold_reached"
    assert client.book_read_count == 2
