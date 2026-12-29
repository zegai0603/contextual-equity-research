from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    EarningsCalendarSnapshot,
    ImmutableRecordError,
    PaperEntryQueuePublication,
    PaperExecutionEvent,
    PaperExecutionRecord,
    PaperPathKillEvent,
    PortfolioSnapshot,
    ResearchApproval,
    ResearchCase,
    ResearchSnapshot,
    RiskProposal,
    Security,
    TradeIntentInvalidation,
    WorkflowRun,
)
from quant_research.domain.enums import (
    CandidateStatus,
    DecisionType,
    DetectorMaturity,
)
from quant_research.domain.research_schemas import (
    PortfolioPositionInput,
    PortfolioSnapshotInput,
    ResearchDecisionRequest,
)
from quant_research.services.autonomous_assumptions import (
    deterministic_research_assumptions,
    lineage_aware_research_assumptions,
)
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.earnings_calendar import record_earnings_calendar
from quant_research.services.entry_priority import PaperEntryQueueService
from quant_research.services.filing_coverage import approval_source_observations
from quant_research.services.market_calendar import NEW_YORK, nth_us_equity_session_after
from quant_research.services.paper_execution import (
    PaperExecutionError,
    PaperExecutionService,
)
from quant_research.services.paper_execution_read_model import PaperExecutionReadModel
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_intents import trade_strategy
from quant_research.services.research_recovery import latest_research_session_due
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _add_test_security,
    _approved_intent,
    _daily_queue_candidate,
    _settings,
)
from tests.trade_ready_support import _fixture_store, _valuation_assumptions, _workflow


@pytest.mark.asyncio
async def test_empty_entry_queue_is_one_daily_checkpoint(session: Session) -> None:
    service = PaperEntryQueueService(session, _settings(autonomous=True), FakeExecutionClient())

    first = await service.publish()
    second = await service.publish()

    assert second["publication_id"] == first["publication_id"]
    assert second["items"] == []
    assert session.scalar(select(func.count()).select_from(PaperEntryQueuePublication)) == 1


def test_entry_queue_defensively_keeps_newest_same_security_authority(
    session: Session,
) -> None:
    first = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
        policy=True,
    )
    first_approval = session.get(ResearchApproval, first.approval_id)
    assert first_approval is not None
    second_approval = ResearchApproval(
        candidate_id=first_approval.candidate_id,
        research_snapshot_id=first_approval.research_snapshot_id,
        risk_proposal_id=first_approval.risk_proposal_id,
        decision=first_approval.decision,
        rationale="Later reconstructed queue authority.",
        reviewer=first_approval.reviewer,
        approval_mode=first_approval.approval_mode,
        typed_ticker=first_approval.typed_ticker,
        waived_gates=first_approval.waived_gates,
        input_hash="a" * 64,
    )
    session.add(second_approval)
    session.flush()
    second = ApprovedTradeIntentRecord(
        approval_id=second_approval.id,
        security_id=first.security_id,
        side=first.side,
        maximum_notional=first.maximum_notional,
        entry_ceiling=first.entry_ceiling,
        expires_at=first.expires_at,
        price_timestamp=first.price_timestamp,
        risk_constraints=first.risk_constraints,
        executable=False,
        created_at=first.created_at + timedelta(microseconds=1),
    )
    session.add(second)
    session.commit()

    rows = PaperEntryQueueService(
        session, _settings(autonomous=True), FakeExecutionClient()
    )._pending_rows()

    assert [row[0].id for row in rows] == [second.id]


@pytest.mark.asyncio
async def test_locked_cycle_prepares_daily_queue_without_transmitting(session: Session) -> None:
    candidate = _daily_queue_candidate(session)
    portfolio_source = FakePortfolioSource()
    client = FakeExecutionClient()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    )

    first = await service.run_cycle()
    second = await service.run_cycle()

    assert first["status"] == "emergency_stopped"
    assert len(first["preparation"]["prepared"]) == 1
    assert second["status"] == "emergency_stopped"
    assert client.submit_count == 0
    assert candidate.status == CandidateStatus.READY_FOR_REVIEW
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(RiskProposal)) == 1
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 0


@pytest.mark.asyncio
async def test_overdue_candidate_is_excluded_from_preparation_and_approval(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    candidate.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    session.commit()
    client = FakeExecutionClient()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )

    preparation = await service.research.prepare_candidates()
    candidate.status = CandidateStatus.READY_FOR_REVIEW
    session.commit()
    approved, blocked = service.research.approve_ready_candidates()

    assert preparation["prepared"] == []
    assert preparation["blocked"] == []
    assert approved == []
    assert blocked == []
    assert client.submit_count == 0
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 0
    assert session.scalar(select(func.count()).select_from(RiskProposal)) == 0
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 0


def _trip_path(session: Session, path: str) -> None:
    session.add(
        PaperPathKillEvent(
            path=path,
            reason="cumulative_net_excess_below_floor",
            tripped_at=datetime.now(UTC),
            evidence={"path": path},
        )
    )
    session.commit()


@pytest.mark.asyncio
async def test_tripped_paper_profit_kill_rule_blocks_new_policy_approvals(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    preparation = await service.research.prepare_candidates()
    assert len(preparation["prepared"]) == 1
    _trip_path(session, "reverse_expectations")

    approved, blocked = service.research.approve_ready_candidates()

    assert approved == []
    assert blocked == [
        {
            "candidate_id": str(candidate.id),
            "ticker": "TEST",
            "reason": "paper_profit_kill_rule_tripped:reverse_expectations",
        }
    ]
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


@pytest.mark.asyncio
async def test_kill_trip_voids_unfilled_intents_already_approved_on_that_path(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _daily_queue_candidate(session)
    client = FakeExecutionClient()
    client.price = Decimal("8.50")
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    service.execution.set_control(
        action="enable",
        reason="Verify the kill rule stops pre-approved entries",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    await service.research.prepare_candidates()
    approved, _ = service.research.approve_ready_candidates()
    assert len(approved) == 1
    accounting = service.scorecard._lot_accounting()
    accounting.exposure["reverse_expectations"] = []
    monkeypatch.setattr(service.scorecard, "_lot_accounting", lambda: accounting)
    monkeypatch.setattr(
        service.scorecard,
        "_path_scorecards",
        lambda accounting, paths: [
            {
                "path": path,
                "kill_rule": {
                    "status": "tripped",
                    "reason": "cumulative_net_excess_below_floor",
                    "tripped_at": datetime.now(UTC),
                },
            }
            for path in sorted(paths)
        ],
    )

    assert service.scorecard.record_path_kill_trips() == ["reverse_expectations"]
    queue = await service.entry_queue.publish()
    entries = await service.trading.process_entries(queue)

    invalidation = session.scalar(select(TradeIntentInvalidation))
    assert invalidation is not None
    assert str(invalidation.trade_intent_id) == approved[0]["intent_id"]
    assert invalidation.reason == "paper_path_kill_rule"
    assert queue["items"] == []
    assert entries == []
    assert client.submit_count == 0


@pytest.mark.asyncio
async def test_entry_queue_blocks_entries_near_a_report_or_without_a_calendar(
    session: Session,
) -> None:
    _daily_queue_candidate(session)
    client = FakeExecutionClient()
    client.price = Decimal("8.50")
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    await service.research.prepare_candidates()
    approved, _ = service.research.approve_ready_candidates()
    assert len(approved) == 1

    session.execute(delete(EarningsCalendarSnapshot))
    session.commit()
    [unavailable] = (await service.entry_queue.publish())["items"]
    now = datetime.now(UTC)
    report_date = nth_us_equity_session_after(now.astimezone(NEW_YORK).date(), 2)
    record_earnings_calendar(
        session,
        f"symbol,name,reportDate\r\nTEST,Test Corp,{report_date.isoformat()}\r\n".encode(),
        captured_at=now,
    )
    [near_report] = (await service.entry_queue.publish())["items"]

    assert unavailable["blocker"] == "earnings_calendar_unavailable"
    assert near_report["state"] == "blocked"
    assert near_report["blocker"] == (
        f"earnings_report_within_3_sessions:{report_date.isoformat()}"
    )


@pytest.mark.asyncio
async def test_same_security_policy_authority_is_stable_across_five_minute_cycles(
    session: Session,
    monkeypatch,
) -> None:
    research_salient = _daily_queue_candidate(session)
    execution_preferred = _daily_queue_candidate(session)
    research_salient.final_score = 99
    research_salient.score_components = {"expectations_gap": 20}
    execution_preferred.final_score = 98
    session.commit()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    preparation = await service.research.prepare_candidates()
    assert len(preparation["prepared"]) == 2

    cycle_start = datetime.now(UTC)

    class CycleClock(datetime):
        current = cycle_start

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr("quant_research.services.autonomous_research.datetime", CycleClock)
    approved_ids: list[str] = []
    for minutes in (0, 5, 10):
        CycleClock.current = cycle_start + timedelta(minutes=minutes)
        approved, blocked = service.research.approve_ready_candidates()
        approved_ids.extend(item["intent_id"] for item in approved)
        assert blocked == []

    authority = session.scalar(
        select(ApprovedTradeIntentRecord).join(
            ResearchApproval,
            ResearchApproval.id == ApprovedTradeIntentRecord.approval_id,
        )
    )
    assert authority is not None
    approval = session.get(ResearchApproval, authority.approval_id)
    assert approval is not None and approval.candidate_id == execution_preferred.id
    assert approved_ids == [str(authority.id)]
    assert research_salient.status == CandidateStatus.READY_FOR_REVIEW
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 1
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 1
    assert session.scalar(select(func.count()).select_from(TradeIntentInvalidation)) == 0


def test_autonomous_policy_cannot_approve_an_expired_candidate(session: Session) -> None:
    candidate = _daily_queue_candidate(session)
    candidate.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    session.commit()

    with pytest.raises(ResearchReadinessError, match="cannot approve an expired candidate"):
        _workflow(session).decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="An expired candidate must remain non-executable.",
                reviewer="contextual-autonomous-policy",
                typed_ticker="TEST",
            ),
            policy=True,
        )

    assert candidate.status == CandidateStatus.DAILY_QUEUE
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 0


def _source_bound_reverse_queue_candidate(session: Session) -> Candidate:
    candidate = _daily_queue_candidate(session)
    priority = deepcopy(candidate.research_priority)
    # The shared fixture authenticates this receipt from its actual synthetic originals.
    # Preserve it when these tests discard the supplied target and use the reverse source.
    generated = priority["underwritten_target_assumptions"]["valuation_contract"]["scenario"]
    priority["preliminary_valuation"]["valuation_contract"]["source_assumption_snapshot"][
        "treasury_income_assessment"
    ] = generated["source_assumption_snapshot"]["treasury_income_assessment"]
    candidate.research_priority = priority
    return candidate


def test_policy_scenario_lineage_is_input_aware_and_preserves_freshness(
    session: Session,
) -> None:
    candidate = _source_bound_reverse_queue_candidate(session)
    security = session.get(Security, candidate.security_id)
    assert security is not None and security.market_data_as_of is not None
    candidate.detector_status = DetectorMaturity.MATURE.value
    candidate.research_priority = dict(candidate.research_priority) | {"missing_core_evidence": []}
    candidate.research_priority.pop("underwritten_target_assumptions", None)
    session.commit()
    workflow = _workflow(session)

    first_inputs = lineage_aware_research_assumptions(session, candidate, security)
    assert first_inputs["valuation_role"] == "underwritten_target"
    assert first_inputs["underwriting_basis"] == "automatic_source_bounded"
    first_version = first_inputs["valuation_contract"]["scenario"]["version"]
    first_snapshot = workflow.create_research_snapshot(candidate.id, first_inputs)
    exact_retry = lineage_aware_research_assumptions(session, candidate, security)
    assert exact_retry["valuation_contract"]["scenario"]["version"] == first_version
    assert workflow.create_research_snapshot(candidate.id, exact_retry).id == first_snapshot.id

    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    old_risk = workflow.create_risk_proposal(candidate.id)
    security.market_data_as_of += timedelta(minutes=1)
    session.commit()

    changed_inputs = lineage_aware_research_assumptions(session, candidate, security)
    assert changed_inputs["valuation_contract"]["scenario"]["version"] == first_version + 1
    changed_snapshot = workflow.create_research_snapshot(candidate.id, changed_inputs)
    assert changed_snapshot.id != first_snapshot.id
    assert changed_snapshot.valuation_run_id != first_snapshot.valuation_run_id
    assert old_risk.research_snapshot_id == first_snapshot.id
    with pytest.raises(ResearchReadinessError, match="risk_not_based_on_latest_research_snapshot"):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="The version-locked packet supports bounded paper risk.",
                typed_ticker="TEST",
            ),
        )


def test_reverse_dcf_screen_remains_visible_and_unsourced_case_cannot_promote(
    session: Session,
) -> None:
    candidate = _source_bound_reverse_queue_candidate(session)
    security = session.get(Security, candidate.security_id)
    assert security is not None
    candidate.detector_status = DetectorMaturity.MATURE.value
    candidate.research_priority = dict(candidate.research_priority) | {
        "missing_core_evidence": ["unresolved_senior_claims"]
    }
    candidate.research_priority.pop("underwritten_target_assumptions", None)
    session.commit()
    workflow = _workflow(session)

    assumptions = lineage_aware_research_assumptions(session, candidate, security)
    assert assumptions["valuation_role"] == "screen_diagnostic"
    assert deterministic_research_assumptions(candidate, security)["valuation_role"] == (
        "screen_diagnostic"
    )
    research = workflow.create_research_snapshot(candidate.id, assumptions)
    assert research.valuation_run_id is not None
    assert research.payload["valuation"]["outputs"]["base_value_per_share"] is not None
    assert "screen_diagnostic_not_underwritten_target" in research.readiness_failures
    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    risk = workflow.create_risk_proposal(candidate.id)
    strategy = trade_strategy(research, risk)
    assert strategy["entry"]["valuation_role"] == "screen_diagnostic"
    assert strategy["exit"]["base_value_review_price"] is None
    assert strategy["exit"]["downside_review_price"] is None
    with pytest.raises(ResearchReadinessError, match="cannot waive hard gates"):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="A screen diagnostic must not become an executable target.",
                reviewer="autonomous-paper-policy.v1",
                typed_ticker="TEST",
                waived_gates={
                    failure: "Attempted policy waiver" for failure in risk.readiness_failures
                },
            ),
            policy=True,
        )


@pytest.mark.asyncio
async def test_locked_cycle_uses_only_a_fresh_authoritative_cached_portfolio(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    portfolio_source = FakePortfolioSource()
    workflow = _workflow(session)
    cached = workflow.ingest_portfolio(await portfolio_source.get_snapshot())
    portfolio_source.raise_error = True
    client = FakeExecutionClient()

    result = await AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    ).run_cycle()

    assert result["status"] == "emergency_stopped"
    assert result["preparation"]["portfolio_snapshot_id"] == str(cached.id)
    assert len(result["preparation"]["prepared"]) == 1
    assert result["preparation"]["blocked"] == []
    assert candidate.status == CandidateStatus.READY_FOR_REVIEW
    assert client.submit_count == 0


@pytest.mark.asyncio
async def test_stale_cached_portfolio_cannot_backstop_an_outage(session: Session) -> None:
    candidate = _daily_queue_candidate(session)
    portfolio_source = FakePortfolioSource()
    workflow = _workflow(session)
    snapshot_input = await portfolio_source.get_snapshot()
    workflow.ingest_portfolio(
        snapshot_input.model_copy(update={"as_of": datetime.now(UTC) - timedelta(minutes=6)})
    )
    portfolio_source.raise_error = True
    client = FakeExecutionClient()

    result = await AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    ).run_cycle()

    assert result["status"] == "emergency_stopped"
    assert result["preparation"]["prepared"] == []
    assert result["preparation"]["blocked"][0]["stage"] == "portfolio_snapshot"
    assert candidate.status == CandidateStatus.DAILY_QUEUE
    assert client.submit_count == 0
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 0
    assert session.scalar(select(func.count()).select_from(RiskProposal)) == 0


@pytest.mark.asyncio
async def test_daily_queue_runs_deterministically_to_idempotent_paper_order(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    portfolio_source = FakePortfolioSource()
    client = FakeExecutionClient()
    client.price = Decimal("8.50")
    settings = _settings(autonomous=True)
    service = AutonomousPaperService(
        session, settings, client, portfolio_source, object_store=_fixture_store(session)
    )
    service.execution.set_control(
        action="enable",
        reason="Enable fake-broker deterministic lifecycle test",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    first = await service.run_cycle()
    second = await service.run_cycle()

    assert first["status"] == "completed"
    assert len(first["preparation"]["prepared"]) == 1
    assert first["approval_blocks"] == []
    assert len(first["approved"]) == 1
    assert len(first["entries"]) == 1
    assert second["status"] == "completed"
    assert second["approved"] == []
    assert second["entries"] == []
    assert client.submit_count == 1
    assert candidate.status == CandidateStatus.APPROVED_TRADE_INTENT
    risk = session.scalar(select(RiskProposal))
    approval = session.scalar(select(ResearchApproval))
    intent = session.scalar(select(ApprovedTradeIntentRecord))
    execution = session.scalar(select(PaperExecutionRecord))
    assert risk is not None
    assert risk.constraints["policy_uncertainty_multiplier"] == "1"
    assert risk.proposed_max_notional == Decimal(
        risk.constraints["pre_uncertainty_maximum_notional"]
    )
    assert approval is not None
    assert {item["gate"] for item in approval.waived_gates} == {
        "experimental_detector_below_historical_gate"
    }
    assert intent is not None and intent.executable is False
    assert execution is not None and execution.submission_mode == "autonomous_policy"
    assert first["entry_queue_publication_id"]
    assert first["entry_queue"]["items"][0]["fallback_reason"] == ("insufficient_daily_returns")
    publication = session.scalar(select(PaperEntryQueuePublication))
    assert publication is not None
    assert PaperEntryQueueService.publication_payload(publication)["payload_sha256"] == (
        publication.payload_sha256
    )
    submission_event = session.scalar(
        select(PaperExecutionEvent).where(
            PaperExecutionEvent.execution_id == execution.id,
            PaperExecutionEvent.event_type == "policy_submission_pending",
        )
    )
    assert submission_event is not None
    assert submission_event.payload["entry_queue_publication_id"] == str(publication.id)
    assert submission_event.payload["entry_queue_fifo_rank"] == 1
    assert submission_event.payload["entry_queue_velocity_rank"] == 1
    publication.payload = {"tampered": True}
    with pytest.raises(ImmutableRecordError):
        session.commit()
    session.rollback()
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(RiskProposal)) == 1
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 1
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 1
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 1


@pytest.mark.asyncio
async def test_existing_position_blocks_fresh_candidate_for_same_security(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    duplicate_candidate = _daily_queue_candidate(session)
    portfolio_source = FakePortfolioSource()
    portfolio_source.positions["TEST"] = Decimal("25")
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        portfolio_source,
        object_store=_fixture_store(session),
    )
    service.execution.set_control(
        action="enable",
        reason="Verify same-security position deduplication",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    result = await service.run_cycle()

    assert result["entries"] == []
    assert result["approved"] == []
    assert result["approval_blocks"] == []
    assert result["preparation"]["prepared"] == []
    assert result["preparation"]["skipped"] == [
        {
            "security_id": str(candidate.security_id),
            "ticker": "TEST",
            "candidate_count": 2,
            "reason": "existing_position_in_security",
        }
    ]
    assert candidate.status == CandidateStatus.DAILY_QUEUE
    assert duplicate_candidate.status == CandidateStatus.DAILY_QUEUE
    assert result["preparation"]["review_prepared"] == []
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 0
    assert session.scalar(select(func.count()).select_from(RiskProposal)) == 0
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 0


@pytest.mark.asyncio
async def test_incomplete_daily_research_blocks_entries_without_locking_exits(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    target, due_at = latest_research_session_due()
    session.add(
        WorkflowRun(
            workflow_name="daily_reference_refresh",
            started_at=due_at,
            finished_at=due_at + timedelta(minutes=1),
            status="failed",
            metrics={"research_session": target.isoformat()},
        )
    )
    session.commit()
    client = FakeExecutionClient()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    service.execution.set_control(
        action="enable",
        reason="Verify incomplete daily research entry gate",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    result = await service.run_cycle()

    assert result["status"] == "completed"
    assert result["research_gate"]["status"] == "blocked"
    assert result["entries"] == []
    assert result["approved"] == []
    assert result["preparation"]["prepared"] == []
    assert candidate.status == CandidateStatus.DAILY_QUEUE
    assert client.submit_count == 0


@pytest.mark.asyncio
async def test_live_policy_preflight_blocks_position_added_after_approval(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC),
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper", "authoritative": True},
        ),
        policy=True,
    )
    service = PaperExecutionService(
        session,
        _settings(),
        FakeExecutionClient(),
        portfolio_source,
    )
    service.set_control(
        action="enable",
        reason="Verify live same-security position deduplication",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    portfolio_source.positions["TEST"] = Decimal("10")

    with pytest.raises(
        PaperExecutionError, match="paper portfolio changed|existing paper position"
    ):
        await service.submit_policy_entry(intent.id)

    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 0


@pytest.mark.asyncio
async def test_live_policy_preflight_blocks_sector_capacity_collapse_with_same_holdings(
    session: Session,
) -> None:
    _add_test_security(session, "OTHER")

    class RiskDriftPortfolioSource:
        market_value = Decimal("20000")

        async def get_snapshot(self) -> PortfolioSnapshotInput:
            return PortfolioSnapshotInput(
                as_of=datetime.now(UTC),
                nav=Decimal("100000"),
                cash=Decimal("70000"),
                positions=(
                    PortfolioPositionInput(
                        ticker="OTHER",
                        quantity=Decimal("100"),
                        market_value=self.market_value,
                    ),
                ),
                source_metadata={"source": "alpaca_paper", "authoritative": True},
            )

    portfolio_source = RiskDriftPortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Verify risk-state drift blocks entry",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    portfolio_source.market_value = Decimal("30000")

    with pytest.raises(PaperExecutionError, match="risk capacity"):
        await service.submit_policy_entry(intent.id)

    invalidation = session.scalar(
        select(TradeIntentInvalidation).where(
            TradeIntentInvalidation.trade_intent_id == intent.id,
            TradeIntentInvalidation.reason == "portfolio_snapshot_changed",
        )
    )
    assert invalidation is None
    assert client.submit_count == 0


@pytest.mark.asyncio
async def test_live_policy_preflight_allows_nonbinding_mark_drift_with_same_holdings(
    session: Session,
) -> None:
    _add_test_security(session, "OTHER")

    class MarkDriftPortfolioSource:
        market_value = Decimal("20000")

        async def get_snapshot(self) -> PortfolioSnapshotInput:
            return PortfolioSnapshotInput(
                as_of=datetime.now(UTC),
                nav=Decimal("100000"),
                cash=Decimal("70000"),
                positions=(
                    PortfolioPositionInput(
                        ticker="OTHER",
                        quantity=Decimal("100"),
                        market_value=self.market_value,
                    ),
                ),
                source_metadata={"source": "alpaca_paper", "authoritative": True},
            )

    portfolio_source = MarkDriftPortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Verify nonbinding marks do not churn entry authority",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    portfolio_source.market_value = Decimal("20000.01")

    result = await service.submit_policy_entry(intent.id)

    assert result["status"] == "accepted"
    assert client.submit_count == 1
    assert (
        session.scalar(
            select(TradeIntentInvalidation).where(
                TradeIntentInvalidation.trade_intent_id == intent.id,
                TradeIntentInvalidation.reason == "portfolio_snapshot_changed",
            )
        )
        is None
    )


@pytest.mark.asyncio
async def test_live_policy_preflight_blocks_outstanding_buy_for_same_security(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    snapshot = await portfolio_source.get_snapshot()
    first_intent = _approved_intent(session, snapshot, policy=True)
    service = PaperExecutionService(
        session,
        _settings(),
        FakeExecutionClient(),
        portfolio_source,
    )
    service.set_control(
        action="enable",
        reason="Verify outstanding same-security buy deduplication",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    first = await service.submit_policy_entry(first_intent.id)
    first_approval = session.get(ResearchApproval, first_intent.approval_id)
    assert first_approval is not None
    candidate = session.get(Candidate, first_approval.candidate_id)
    research = session.get(ResearchSnapshot, first_approval.research_snapshot_id)
    assert candidate is not None and research is not None
    proof = approval_source_observations(
        session,
        candidate=candidate,
        research=research,
        risk_id=first_approval.risk_proposal_id,
        input_hash="b" * 64,
        checked_at=datetime.now(UTC),
    )
    assert proof is not None
    second_approval = ResearchApproval(
        candidate_id=first_approval.candidate_id,
        research_snapshot_id=first_approval.research_snapshot_id,
        risk_proposal_id=first_approval.risk_proposal_id,
        decision=first_approval.decision,
        rationale="Synthetic concurrent authority for preflight defense.",
        reviewer=first_approval.reviewer,
        approval_mode=first_approval.approval_mode,
        typed_ticker=first_approval.typed_ticker,
        waived_gates=first_approval.waived_gates,
        input_hash="b" * 64,
        source_observation_proofs=proof,
    )
    session.add(second_approval)
    session.flush()
    constraints = deepcopy(first_intent.risk_constraints)
    constraints["approval_lineage"].update(
        approval_id=str(second_approval.id),
        approval_input_hash=second_approval.input_hash,
        source_observation_proof_hash=proof["receipt_hash"],
    )
    second_intent = ApprovedTradeIntentRecord(
        approval_id=second_approval.id,
        security_id=first_intent.security_id,
        side=first_intent.side,
        maximum_notional=first_intent.maximum_notional,
        entry_ceiling=first_intent.entry_ceiling,
        expires_at=first_intent.expires_at,
        price_timestamp=first_intent.price_timestamp,
        risk_constraints=constraints,
        executable=False,
    )
    session.add(second_intent)
    session.commit()
    with pytest.raises(PaperExecutionError, match="outstanding paper buy"):
        await service.submit_policy_entry(second_intent.id)

    assert first["status"] == "accepted"
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 1


@pytest.mark.asyncio
async def test_blocked_first_candidate_does_not_starve_later_entry(
    session: Session,
) -> None:
    first = _daily_queue_candidate(session)
    _add_test_security(session, "LATE")
    second = _daily_queue_candidate(session, "LATE")
    portfolio_source = FakePortfolioSource()
    client = FakeExecutionClient()
    client.prices = {"TEST": Decimal("100"), "LATE": Decimal("8.50")}
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    )
    service.execution.set_control(
        action="enable",
        reason="Verify blocked intents cannot consume the submission limit",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    result = await service.run_cycle()

    assert result["status"] == "completed"
    assert len(result["entries"]) == 2
    assert "entry ceiling" in result["entries"][0]["blocked"]
    assert result["entries"][1].get("execution_id")
    execution = session.scalar(select(PaperExecutionRecord))
    assert execution is not None and execution.symbol == "LATE"
    assert execution.trade_intent_id in {
        intent.id
        for intent in session.scalars(select(ApprovedTradeIntentRecord))
        if intent.security_id == second.security_id
    }
    assert not list(
        session.scalars(select(PaperExecutionRecord).where(PaperExecutionRecord.symbol == "TEST"))
    )
    assert first.status == second.status == CandidateStatus.APPROVED_TRADE_INTENT
    assert client.submit_count == 1


@pytest.mark.asyncio
async def test_ambiguous_first_submission_halts_later_entries(
    session: Session,
) -> None:
    _daily_queue_candidate(session)
    _add_test_security(session, "HALT")
    _daily_queue_candidate(session, "HALT")
    portfolio_source = FakePortfolioSource()
    client = FakeExecutionClient()
    client.price = Decimal("8.50")
    client.raise_timeout = True
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    )
    service.execution.set_control(
        action="enable",
        reason="Verify ambiguous submission halts the entry batch",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    result = await service.run_cycle()

    assert len(result["entries"]) == 1
    execution = session.scalar(select(PaperExecutionRecord))
    assert execution is not None and execution.status == "reconciliation_required"
    assert client.submit_count == 1
    assert service.execution.control_state()["kill_switch"] == "locked"


@pytest.mark.asyncio
async def test_stale_market_data_remains_a_hard_policy_block(session: Session) -> None:
    candidate = _source_bound_reverse_queue_candidate(session)
    security = session.get(Security, candidate.security_id)
    assert security is not None
    security.market_data_as_of = datetime.now(UTC) - timedelta(days=8)
    session.commit()
    portfolio_source = FakePortfolioSource()
    client = FakeExecutionClient()
    settings = _settings(autonomous=True)
    service = AutonomousPaperService(
        session, settings, client, portfolio_source, object_store=_fixture_store(session)
    )
    service.execution.set_control(
        action="enable",
        reason="Verify stale market data cannot transmit",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    result = await service.run_cycle()

    assert result["status"] == "completed"
    assert result["approved"] == []
    assert result["approval_blocks"], result
    assert "stale_current_review_price" in result["approval_blocks"][0]["reason"]
    assert client.submit_count == 0
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 0


@pytest.mark.parametrize(
    "frozen_fraction,current_fraction,expected",
    [
        ("0.20", "0.25", "2000.00"),
        ("0.30", "0.25", "1666.67"),
    ],
)
def test_current_entry_capacity_preserves_loss_budget_after_cash_dividend(
    session: Session,
    frozen_fraction: str,
    current_fraction: str,
    expected: str,
) -> None:
    from types import SimpleNamespace
    from typing import cast

    from quant_research.db.models import Candidate

    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC),
            nav=Decimal("100000"),
            cash=Decimal("100000"),
        ),
        policy=True,
    )
    approval = session.get(ResearchApproval, intent.approval_id)
    assert approval is not None
    original = session.get(RiskProposal, approval.risk_proposal_id)
    assert original is not None
    candidate = session.get(Candidate, original.candidate_id)
    security = session.get(Security, intent.security_id)
    portfolio = session.get(PortfolioSnapshot, original.portfolio_snapshot_id)
    assert candidate is not None and security is not None and portfolio is not None
    candidate.detector_status = DetectorMaturity.EXPERIMENTAL
    security.avg_daily_dollar_volume = Decimal("100000000")
    session.flush()
    risk = cast(
        RiskProposal,
        SimpleNamespace(
            candidate_id=candidate.id,
            constraints={
                "sizing_downside_fraction": frozen_fraction,
                "policy_uncertainty_multiplier": "1",
            },
        ),
    )
    service = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    )
    capacity = service.preflight.current_risk_capacity(
        risk,
        portfolio,
        security,
        current_downside_fraction=Decimal(current_fraction),
    )
    assert capacity == Decimal(expected)


@pytest.mark.asyncio
async def test_unresolved_merger_claim_blocks_policy_entry_and_risk_waiver(
    session: Session,
) -> None:
    class ClaimPortfolioSource(FakePortfolioSource):
        unresolved = False

        async def get_snapshot(self) -> PortfolioSnapshotInput:
            snapshot = await super().get_snapshot()
            if not self.unresolved:
                return snapshot
            return snapshot.model_copy(
                update={
                    "source_metadata": snapshot.source_metadata
                    | {
                        "monetary_nav_complete": False,
                        "unresolved_stock_merger_claims": [
                            {"action_id": "merger", "quantity": "1/2"}
                        ],
                    }
                }
            )

    source = ClaimPortfolioSource()
    intent = _approved_intent(session, await source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, source)
    service.set_control(
        action="enable",
        reason="Verify incomplete monetary coverage blocks entry",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    source.unresolved = True
    with pytest.raises(PaperExecutionError, match="NAV is incomplete"):
        await service.submit_policy_entry(intent.id)
    assert client.submit_count == 0
    approval = session.get(ResearchApproval, intent.approval_id)
    assert approval is not None
    workflow = _workflow(session)
    workflow.ingest_portfolio(await source.get_snapshot())
    risk = workflow.create_risk_proposal(approval.candidate_id)
    assert "incomplete_portfolio_nav" in risk.readiness_failures
    with pytest.raises(ResearchReadinessError, match="cannot waive hard gates"):
        workflow.decide(
            approval.candidate_id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="Attempt incomplete NAV policy waiver",
                reviewer="autonomous-paper-policy.v1",
                typed_ticker="TEST",
                waived_gates={
                    failure: "Attempted policy waiver" for failure in risk.readiness_failures
                },
            ),
            policy=True,
        )


async def _held_review_fixture(session: Session, *, portfolio_invalid: str | None = None):
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    approval = session.get(ResearchApproval, intent.approval_id)
    candidate = session.get(Candidate, approval.candidate_id)
    security = session.get(Security, intent.security_id)
    candidate.research_priority = dict(candidate.research_priority) | {
        "underwritten_target_assumptions": _valuation_assumptions(security)
    }
    candidate.status = CandidateStatus.EXPIRED
    candidate.expires_at = datetime.now(UTC) - timedelta(days=1)
    entry = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="held-review-entry",
        environment="paper",
        symbol="TEST",
        side="buy",
        submission_mode="autonomous_policy",
        attempt_number=1,
        baseline_quantity=Decimal("0"),
        quantity=Decimal("10"),
        limit_price=Decimal("8.50"),
        worst_case_notional=Decimal("85"),
        filled_quantity=Decimal("10"),
        filled_avg_price=Decimal("8.50"),
        request_hash="d" * 64,
        status="filled",
        first_filled_at=datetime.now(UTC),
    )
    session.add(entry)
    session.commit()
    portfolio_source.positions["TEST"] = Decimal("10")
    snapshot_input = await portfolio_source.get_snapshot()
    if portfolio_invalid == "stale":
        snapshot_input = snapshot_input.model_copy(
            update={"as_of": datetime.now(UTC) - timedelta(minutes=6)}
        )
    elif portfolio_invalid == "future":
        snapshot_input = snapshot_input.model_copy(
            update={"as_of": datetime.now(UTC) + timedelta(minutes=2)}
        )
    elif portfolio_invalid in {"non_authoritative", "wrong_environment"}:
        snapshot_input = snapshot_input.model_copy(
            update={
                "source_metadata": {
                    **snapshot_input.source_metadata,
                    **(
                        {"authoritative": False}
                        if portfolio_invalid == "non_authoritative"
                        else {"environment": "live"}
                    ),
                }
            }
        )
    elif portfolio_invalid == "quantity_mismatch":
        snapshot_input = snapshot_input.model_copy(
            update={
                "positions": (
                    PortfolioPositionInput(
                        ticker="TEST", quantity=Decimal("9"), market_value=Decimal("80")
                    ),
                )
            }
        )
    _workflow(session).ingest_portfolio(snapshot_input)
    return candidate, intent, entry, portfolio_source


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [CandidateStatus.EXPIRED, CandidateStatus.DAILY_QUEUE])
async def test_expired_held_research_refresh_preserves_entry_authority_and_case(
    session: Session, status: CandidateStatus
):
    candidate, intent, entry, portfolio_source = await _held_review_fixture(session)
    candidate.status = status
    session.commit()
    case = session.scalar(select(ResearchCase).where(ResearchCase.candidate_id == candidate.id))
    original_case = {
        column.name: deepcopy(getattr(case, column.name))
        for column in ResearchCase.__table__.columns
    }
    original_terms = deepcopy(intent.risk_constraints)
    original_expiry = candidate.expires_at
    counts = {
        model: session.scalar(select(func.count()).select_from(model))
        for model in (
            RiskProposal,
            ResearchApproval,
            ApprovedTradeIntentRecord,
            PaperExecutionRecord,
            TradeIntentInvalidation,
        )
    }
    client = FakeExecutionClient()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    )
    assert service.research._preparation_candidates() == []
    before = PaperExecutionReadModel(session).execution_payload(entry)["case_check"]
    session.add(
        PaperExecutionEvent(
            execution_id=entry.id,
            event_hash="f" * 64,
            event_type="position_review_decision",
            event_at=datetime.now(UTC),
            payload={
                "outcome": "watch",
                "reviewer": "prior-reviewer",
                "review_evidence_hash": before["review_evidence_hash"],
                "next_evidence_deadline_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
            },
        )
    )
    session.commit()

    first = await service.research.prepare_candidates()
    second = await service.research.prepare_candidates()

    assert first["prepared"] == second["prepared"] == []
    assert first["review_blocked"] == second["review_blocked"] == []
    snapshot_id = first["review_prepared"][0]["research_snapshot_id"]
    assert second["review_prepared"][0]["research_snapshot_id"] == snapshot_id
    assert "risk_proposal_id" not in first["review_prepared"][0]
    assert candidate.status == status
    assert candidate.expires_at.replace(tzinfo=UTC) == original_expiry
    assert intent.risk_constraints == original_terms
    assert {
        column.name: getattr(case, column.name) for column in ResearchCase.__table__.columns
    } == original_case
    for model, count in counts.items():
        assert session.scalar(select(func.count()).select_from(model)) == count
    assert client.submit_count == client.cancel_count == 0
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 2
    after = PaperExecutionReadModel(session).execution_payload(entry)["case_check"]
    assert after["same_security_research"]["research_snapshot_id"] == snapshot_id
    assert after["same_security_research"]["newer_than_approved"] is True
    assert after["review_input_hash"] != before["review_input_hash"]
    assert after["review_evidence_hash"] != before["review_evidence_hash"]
    assert after["latest_position_review"]["current"] is False
    assert after["latest_position_review"]["superseded"] is True
    assert "new_same_security_research" in after["reasons"]
    assert after["monitoring_observation"]["trigger"] == "new_same_security_research"
    assert after["monitoring_controls"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        "stale",
        "future",
        "non_authoritative",
        "wrong_environment",
        "closed",
        "unfilled",
        "wrong_security",
        "quantity_mismatch",
    ],
)
async def test_held_research_requires_fresh_matching_open_paper_position(
    session: Session, invalid: str
):
    candidate, _, entry, _ = await _held_review_fixture(session, portfolio_invalid=invalid)
    if invalid == "closed":
        session.add(
            PaperExecutionRecord(
                trade_intent_id=entry.trade_intent_id,
                client_order_id="held-review-closed",
                environment="paper",
                symbol="TEST",
                side="sell",
                submission_mode="autonomous_policy",
                attempt_number=1,
                baseline_quantity=Decimal("10"),
                quantity=Decimal("10"),
                limit_price=Decimal("8.50"),
                worst_case_notional=Decimal("85"),
                filled_quantity=Decimal("10"),
                request_hash="e" * 64,
                status="filled",
                first_filled_at=datetime.now(UTC),
            )
        )
    elif invalid == "unfilled":
        entry.filled_quantity = Decimal("0")
    elif invalid == "wrong_security":
        candidate = _daily_queue_candidate(session, _add_test_security(session, "OTHER").ticker)
    session.commit()
    count = session.scalar(select(func.count()).select_from(ResearchSnapshot))
    with pytest.raises(ResearchReadinessError, match="held review requires"):
        _workflow(session).create_research_snapshot(candidate.id, {}, held_review_entry_id=entry.id)
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == count


@pytest.mark.asyncio
async def test_held_refresh_retains_research_failures_and_nonheld_expiry(session: Session):
    candidate, _, entry, portfolio_source = await _held_review_fixture(session)
    other = _daily_queue_candidate(session, _add_test_security(session, "OTHER").ticker)
    other.status = CandidateStatus.EXPIRED
    other.expires_at = datetime.now(UTC) - timedelta(days=1)
    candidate.research_priority = dict(candidate.research_priority) | {
        "preliminary_valuation": {"status": "blocked_unreconciled_common_equity_ownership"},
        "missing_core_evidence": ["Parent ownership valuation of consolidated cash flow"],
    }
    session.commit()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        portfolio_source,
        object_store=_fixture_store(session),
    )
    result = await service.research.prepare_candidates()
    assert result["prepared"] == []
    assert [r["candidate_id"] for r in result["review_prepared"]] == [str(candidate.id)]
    current = PaperExecutionReadModel(session).execution_payload(entry)["case_check"]
    assert (
        "unresolved_core_evidence:Parent ownership valuation of consolidated cash flow"
        in current["review_eligibility_failures"]
    )
    assert current["review_required"] is True
    assert (
        session.scalar(select(ResearchSnapshot).where(ResearchSnapshot.candidate_id == other.id))
        is None
    )
    assert other.status == CandidateStatus.EXPIRED


@pytest.mark.asyncio
async def test_held_refresh_does_not_reconstruct_missing_approval_case(session: Session):
    candidate, _, entry, portfolio_source = await _held_review_fixture(session)
    case = session.scalar(select(ResearchCase).where(ResearchCase.candidate_id == candidate.id))
    session.delete(case)
    session.commit()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        portfolio_source,
        object_store=_fixture_store(session),
    )
    result = await service.research.prepare_candidates()
    assert result["review_prepared"]
    assert (
        session.scalar(select(ResearchCase).where(ResearchCase.candidate_id == candidate.id))
        is None
    )
    current = PaperExecutionReadModel(session).execution_payload(entry)["case_check"]
    assert (
        current["same_security_research"]["research_snapshot_id"]
        == result["review_prepared"][0]["research_snapshot_id"]
    )
    assert "current_research_case_unavailable" in current["reasons"]
    assert current["review_required"] is True


@pytest.mark.asyncio
async def test_settled_newer_attempt_does_not_hide_open_held_entry(session: Session):
    candidate, intent, entry, portfolio_source = await _held_review_fixture(session)
    settled = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="settled-newer-attempt",
        environment="paper",
        symbol="TEST",
        side="buy",
        submission_mode="autonomous_policy",
        attempt_number=2,
        baseline_quantity=Decimal("10"),
        quantity=Decimal("1"),
        limit_price=Decimal("8.50"),
        worst_case_notional=Decimal("8.50"),
        filled_quantity=Decimal("1"),
        request_hash="1" * 64,
        status="filled",
        first_filled_at=datetime.now(UTC),
        created_at=datetime.now(UTC),
    )
    session.add(settled)
    session.flush()
    session.add(
        PaperExecutionEvent(
            execution_id=settled.id,
            event_hash="2" * 64,
            event_type="isolated_historical_terminal_settlement",
            event_at=datetime.now(UTC),
            payload={"source_state": "closed_settled"},
        )
    )
    session.commit()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        portfolio_source,
        object_store=_fixture_store(session),
    )
    result = await service.research.prepare_candidates()
    assert result["review_blocked"] == []
    assert result["review_prepared"][0]["candidate_id"] == str(candidate.id)
    assert (
        PaperExecutionReadModel(session).execution_payload(entry)["case_check"][
            "same_security_research"
        ]["research_snapshot_id"]
        == result["review_prepared"][0]["research_snapshot_id"]
    )


@pytest.mark.asyncio
async def test_closed_history_does_not_fetch_portfolio_for_empty_preparation(session: Session):
    _, _, entry, portfolio_source = await _held_review_fixture(session)
    session.add(
        PaperExecutionRecord(
            trade_intent_id=entry.trade_intent_id,
            client_order_id="fully-exited-entry",
            environment="paper",
            symbol="TEST",
            side="sell",
            submission_mode="autonomous_policy",
            attempt_number=1,
            baseline_quantity=Decimal("10"),
            quantity=Decimal("10"),
            limit_price=Decimal("8.50"),
            worst_case_notional=Decimal("85"),
            filled_quantity=Decimal("10"),
            request_hash="3" * 64,
            status="filled",
            first_filled_at=datetime.now(UTC),
        )
    )
    session.commit()
    portfolio_source.raise_error = True
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        portfolio_source,
        object_store=_fixture_store(session),
    )
    result = await service.research.prepare_candidates()
    assert result["portfolio_snapshot_id"] is None
    assert result["blocked"] == result["review_prepared"] == []
