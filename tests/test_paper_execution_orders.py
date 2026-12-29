from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.orm import Session

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    FundamentalSnapshot,
    PaperExecutionEvent,
    PaperExecutionRecord,
    ResearchApproval,
    ResearchCase,
    ResearchSnapshot,
    Security,
    TradeIntentInvalidation,
)
from quant_research.domain.enums import DetectorMaturity
from quant_research.domain.execution_schemas import PaperExecutionResponse
from quant_research.domain.research_schemas import (
    PortfolioPositionInput,
    PortfolioSnapshotInput,
)
from quant_research.services.autonomous_paper import (
    AutonomousPaperService,
)
from quant_research.services.autonomous_trading import AutonomousPaperTrading
from quant_research.services.market_calendar import (
    is_us_equity_session,
    latest_completed_us_equity_session,
    us_equity_session_open,
)
from quant_research.services.paper_case_check_context import load_paper_case_check_context
from quant_research.services.paper_case_checks import (
    append_case_monitoring_observation,
    build_paper_case_check,
)
from quant_research.services.paper_execution import (
    PaperExecutionError,
    PaperExecutionService,
)
from quant_research.services.paper_position_reviews import PaperPositionReviewService
from quant_research.services.price_basis import (
    current_execution_quantity,
    current_open_position_quantity,
)
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _approved_intent,
    _settings,
)
from tests.share_basis_support import share_basis_metrics
from tests.trade_ready_support import _finding, _fixture_store, _valuation_assumptions, _workflow


def _seed_pre_coverage_authority(session: Session, intent: ApprovedTradeIntentRecord) -> None:
    """The historical fixture predates v22 and the approval coverage-proof column."""
    approval = session.get(ResearchApproval, intent.approval_id)
    research = session.get(ResearchSnapshot, approval.research_snapshot_id)
    payload = deepcopy(research.payload)
    fund = session.get(
        FundamentalSnapshot, UUID(payload["input_lineage"]["fundamental_snapshot_id"])
    )
    legacy = FundamentalSnapshot(
        security_id=fund.security_id,
        as_of=fund.as_of,
        period_end=fund.period_end,
        fiscal_period="legacy_fixture",
        metrics=deepcopy(fund.metrics),
        source_document_ids=fund.source_document_ids,
        calculation_version="sec-companyfacts.v21",
    )
    session.add(legacy)
    session.flush()
    payload["input_lineage"]["fundamental_snapshot_id"] = str(legacy.id)
    session.execute(
        update(ResearchSnapshot).where(ResearchSnapshot.id == research.id).values(payload=payload)
    )
    session.execute(
        update(ResearchApproval)
        .where(ResearchApproval.id == approval.id)
        .values(source_observation_proofs=None)
    )


def _open_reviewable_entry(
    session: Session, *, filled_at: datetime | None = None, source_metadata: dict | None = None
) -> PaperExecutionRecord:
    entry_filled_at = filled_at or datetime.now(UTC) - timedelta(days=1)
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
    )
    entry = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="position-review-entry",
        broker_order_id="position-review-order",
        environment="paper",
        symbol="TEST",
        side="buy",
        submission_mode="autonomous_policy",
        policy_reason="entry_policy_passed",
        attempt_number=1,
        baseline_quantity=Decimal("0"),
        quantity=Decimal("10"),
        limit_price=Decimal("8.50"),
        worst_case_notional=Decimal("85"),
        filled_quantity=Decimal("10"),
        filled_avg_price=Decimal("8.50"),
        request_hash="9" * 64,
        status="filled",
        submitted_at=entry_filled_at,
        first_filled_at=entry_filled_at,
        last_broker_event_at=datetime.now(UTC),
    )
    session.add(entry)
    session.commit()
    _workflow(session).ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC),
            nav=Decimal("100100"),
            cash=Decimal("100010"),
            positions=(
                PortfolioPositionInput(
                    ticker="TEST", quantity=Decimal("10"), market_value=Decimal("90")
                ),
            ),
            source_metadata=source_metadata
            or {
                "source": "alpaca_paper",
                "environment": "paper",
                "authoritative": True,
            },
        )
    )
    return entry


def test_authenticated_watch_is_idempotent_and_new_observation_reopens_review(
    session: Session,
) -> None:
    entry = _open_reviewable_entry(session)
    execution = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    )
    before = execution.execution_payload(entry)["case_check"]
    assert before is not None
    original_deadline = before["entry_expectations"]["evidence_deadline_at"]
    next_deadline = datetime.now(UTC) + timedelta(days=7)
    service = PaperPositionReviewService(session)

    reviewed = service.review(
        entry.id,
        outcome="watch",
        rationale="Continue diligence while preserving the existing exit boundaries.",
        typed_ticker="TEST",
        expected_review_input_hash=before["review_input_hash"],
        next_evidence_deadline_at=next_deadline,
        reviewer="authenticated-test-reviewer",
    )
    replayed = service.review(
        entry.id,
        outcome="watch",
        rationale="Continue diligence while preserving the existing exit boundaries.",
        typed_ticker="TEST",
        expected_review_input_hash=before["review_input_hash"],
        next_evidence_deadline_at=next_deadline,
        reviewer="authenticated-test-reviewer",
    )

    check = reviewed["case_check"]
    assert check["status"] == "watch"
    assert check["review_required"] is False
    assert check["evidence_deadline_source"] == "position_review"
    assert check["entry_expectations"]["evidence_deadline_at"] == original_deadline
    assert check["latest_position_review"]["reviewer"] == "authenticated-test-reviewer"
    assert (
        replayed["case_check"]["latest_position_review"]["event_id"]
        == check["latest_position_review"]["event_id"]
    )
    assert replayed["case_check"]["review_input_hash"] != before["review_input_hash"]
    with pytest.raises(PaperExecutionError, match="review inputs changed"):
        service.review(
            entry.id,
            outcome="watch",
            rationale="A second reviewer cannot overwrite the first from a stale page.",
            typed_ticker="TEST",
            expected_review_input_hash=before["review_input_hash"],
            next_evidence_deadline_at=next_deadline,
            reviewer="second-authenticated-reviewer",
        )
    assert (
        session.scalar(
            select(func.count())
            .select_from(PaperExecutionEvent)
            .where(PaperExecutionEvent.event_type == "position_review_decision")
        )
        == 1
    )

    _workflow(session).ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC),
            nav=Decimal("100100"),
            cash=Decimal("100028"),
            positions=(
                PortfolioPositionInput(
                    ticker="TEST", quantity=Decimal("8"), market_value=Decimal("72")
                ),
            ),
            source_metadata={
                "source": "alpaca_paper",
                "environment": "paper",
                "authoritative": True,
            },
        )
    )
    changed_position = execution.execution_payload(entry)["case_check"]
    assert changed_position["review_input_hash"] != replayed["case_check"]["review_input_hash"]
    with pytest.raises(PaperExecutionError, match="must be reconciled"):
        service.review(
            entry.id,
            outcome="watch",
            rationale="A changed broker position must be reconciled before review.",
            typed_ticker="TEST",
            expected_review_input_hash=changed_position["review_input_hash"],
            next_evidence_deadline_at=datetime.now(UTC) + timedelta(days=7),
            reviewer="authenticated-test-reviewer",
        )

    append_case_monitoring_observation(
        session,
        entry,
        trigger="fundamental_snapshot_changed",
        observed={"fundamental_snapshot_id": "new"},
        decision="review",
    )
    session.commit()
    reopened = execution.execution_payload(entry)["case_check"]
    assert reopened["review_required"] is True
    assert reopened["latest_position_review"]["superseded"] is True


def test_position_review_reconciles_split_adjusted_open_quantity(session: Session) -> None:
    now = datetime.now(UTC)
    sessions = [latest_completed_us_equity_session(now)]
    while len(sessions) < 3:
        previous = sessions[-1] - timedelta(days=1)
        while not is_us_equity_session(previous):
            previous -= timedelta(days=1)
        sessions.append(previous)
    sell_day, split_day, entry_day = sessions
    entry_open = us_equity_session_open(entry_day)
    sell_open = us_equity_session_open(sell_day)
    assert entry_open is not None and sell_open is not None
    entry = _open_reviewable_entry(session, filled_at=entry_open + timedelta(hours=1))
    sell_time = sell_open + timedelta(hours=1)
    intent = session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
    assert intent is not None
    now = datetime.now(UTC)
    metrics = share_basis_metrics(now, price_as_of=now)
    metrics["share_actions_coverage"]["actions"] = [
        {
            "id": "review-split-2-for-1",
            "type": "forward_splits",
            "effective_date": split_day.isoformat(),
            "process_date": entry_day.isoformat(),
            "new_rate": "2",
            "old_rate": "1",
            "source_reference": "fixture:review-split#2-for-1",
            "retrieved_at": sell_time.isoformat(),
        }
    ]
    session.add(
        FundamentalSnapshot(
            security_id=intent.security_id,
            as_of=now,
            fiscal_period="review-split-current-basis",
            metrics=metrics,
            source_document_ids=["fixture:review-split#2-for-1"],
            calculation_version="fixture.review-split.v1",
        )
    )
    session.add(
        PaperExecutionRecord(
            trade_intent_id=intent.id,
            client_order_id="position-review-post-split-partial-exit",
            environment="paper",
            symbol="TEST",
            side="sell",
            submission_mode="autonomous_policy",
            policy_reason="downside_threshold_reached",
            attempt_number=2,
            baseline_quantity=Decimal("20"),
            quantity=Decimal("10"),
            limit_price=Decimal("9"),
            worst_case_notional=Decimal("90"),
            filled_quantity=Decimal("10"),
            filled_avg_price=Decimal("9"),
            request_hash="a" * 64,
            status="filled",
            submitted_at=sell_time,
            first_filled_at=sell_time,
            last_broker_event_at=sell_time,
        )
    )
    _workflow(session).ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=now,
            nav=Decimal("100100"),
            cash=Decimal("100010"),
            positions=(
                PortfolioPositionInput(
                    ticker="TEST", quantity=Decimal("10"), market_value=Decimal("90")
                ),
            ),
            source_metadata={
                "source": "alpaca_paper",
                "environment": "paper",
                "authoritative": True,
            },
        )
    )
    session.commit()
    execution = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    )
    check = execution.execution_payload(entry)["case_check"]
    assert check is not None
    sells = list(
        session.scalars(
            select(PaperExecutionRecord).where(
                PaperExecutionRecord.trade_intent_id == entry.trade_intent_id,
                PaperExecutionRecord.side == "sell",
            )
        )
    )
    assert current_execution_quantity(
        session, intent, entry, basis_cutoff=datetime.now(UTC)
    ) == Decimal("20")
    assert current_execution_quantity(
        session, intent, sells[0], basis_cutoff=datetime.now(UTC)
    ) == Decimal("10")
    assert current_open_position_quantity(
        session, intent, entry, sells, basis_cutoff=datetime.now(UTC)
    ) == Decimal("10")

    reviewed = PaperPositionReviewService(session).review(
        entry.id,
        outcome="watch",
        rationale="The remaining split-adjusted position has been reconciled.",
        typed_ticker="TEST",
        expected_review_input_hash=check["review_input_hash"],
        next_evidence_deadline_at=now + timedelta(days=7),
        reviewer="authenticated-test-reviewer",
    )
    event = session.scalar(
        select(PaperExecutionEvent)
        .where(PaperExecutionEvent.execution_id == entry.id)
        .order_by(PaperExecutionEvent.created_at.desc())
    )
    assert event is not None
    assert Decimal(event.payload["open_quantity"]) == Decimal("10")
    assert reviewed["case_check"]["status"] == "watch"


def test_keep_cannot_override_evidence_gaps_or_stale_review_inputs(session: Session) -> None:
    entry = _open_reviewable_entry(session)
    payload = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    ).execution_payload(entry)
    check = payload["case_check"]
    assert check is not None
    service = PaperPositionReviewService(session)

    with pytest.raises(PaperExecutionError, match="review inputs changed"):
        service.review(
            entry.id,
            outcome="watch",
            rationale="A valid but deliberately stale review submission.",
            typed_ticker="TEST",
            expected_review_input_hash="0" * 64,
            next_evidence_deadline_at=datetime.now(UTC) + timedelta(days=7),
            reviewer="authenticated-test-reviewer",
        )
    if check["review_eligibility_failures"]:
        with pytest.raises(PaperExecutionError, match="keep requires complete current evidence"):
            service.review(
                entry.id,
                outcome="keep",
                rationale="Attempt to keep despite unresolved evidence gaps.",
                typed_ticker="TEST",
                expected_review_input_hash=check["review_input_hash"],
                next_evidence_deadline_at=datetime.now(UTC) + timedelta(days=7),
                reviewer="authenticated-test-reviewer",
            )


def test_position_review_ignores_newer_non_broker_portfolio_snapshot(session: Session) -> None:
    entry = _open_reviewable_entry(session)
    execution = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    )
    alpaca_check = execution.execution_payload(entry)["case_check"]
    alpaca_snapshot_id = alpaca_check["paper_portfolio_snapshot_id"]
    _workflow(session).ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC) + timedelta(seconds=1),
            nav=Decimal("999999"),
            cash=Decimal("999909"),
            positions=(
                PortfolioPositionInput(
                    ticker="TEST", quantity=Decimal("10"), market_value=Decimal("9990")
                ),
            ),
            source_metadata={
                "source": "csv_upload",
                "environment": "paper",
                "authoritative": True,
            },
        )
    )

    selected = execution.execution_payload(entry)["case_check"]
    assert selected["paper_portfolio_snapshot_id"] == alpaca_snapshot_id
    assert selected["paper_mark_source"] == "alpaca_paper"
    assert selected["paper_mark_price"] == "9"


@pytest.mark.asyncio
async def test_authenticated_break_defers_broker_action_to_existing_exit_cycle(
    session: Session,
) -> None:
    entry = _open_reviewable_entry(session)
    client = FakeExecutionClient()
    execution = PaperExecutionService(session, _settings(), client, FakePortfolioSource())
    check = execution.execution_payload(entry)["case_check"]
    assert check is not None

    reviewed = PaperPositionReviewService(session).review(
        entry.id,
        outcome="break",
        rationale="Current evidence invalidates the thesis and requires an orderly paper exit.",
        typed_ticker="TEST",
        expected_review_input_hash=check["review_input_hash"],
        next_evidence_deadline_at=None,
        reviewer="authenticated-test-reviewer",
    )

    assert client.submit_count == 0
    assert reviewed["case_check"]["status"] == "break"
    reason = await AutonomousPaperTrading(
        session, _settings(autonomous=True), client, execution
    )._exit_reason(entry)
    assert reason == "case_monitoring_break:case_check"
    assert client.submit_count == 0


def test_review_uses_latest_research_readiness_and_requires_current_market_data(
    session: Session,
) -> None:
    entry = _open_reviewable_entry(session)
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    latest = workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))
    session.execute(
        update(ResearchSnapshot)
        .where(ResearchSnapshot.id == latest.id)
        .values(readiness_failures=["missing_current_common_equity_bridge"])
    )
    session.commit()
    execution = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    )
    check = execution.execution_payload(entry)["case_check"]
    assert "missing_current_common_equity_bridge" in check["review_eligibility_failures"]
    with pytest.raises(PaperExecutionError, match="keep requires complete current evidence"):
        PaperPositionReviewService(session).review(
            entry.id,
            outcome="keep",
            rationale="This must use the latest research packet rather than entry evidence.",
            typed_ticker="TEST",
            expected_review_input_hash=check["review_input_hash"],
            next_evidence_deadline_at=datetime.now(UTC) + timedelta(days=7),
            reviewer="authenticated-test-reviewer",
        )

    security.market_data_as_of = datetime(2020, 1, 1, tzinfo=UTC)
    session.commit()
    stale = execution.execution_payload(entry)["case_check"]
    assert stale["review_input_hash"] != check["review_input_hash"]
    with pytest.raises(PaperExecutionError, match="current market data"):
        PaperPositionReviewService(session).review(
            entry.id,
            outcome="watch",
            rationale="Stale market data cannot support even an acknowledged watch baseline.",
            typed_ticker="TEST",
            expected_review_input_hash=stale["review_input_hash"],
            next_evidence_deadline_at=datetime.now(UTC) + timedelta(days=7),
            reviewer="authenticated-test-reviewer",
        )


def test_persistent_break_remains_visible_after_later_observation(session: Session) -> None:
    entry = _open_reviewable_entry(session)
    append_case_monitoring_observation(
        session,
        entry,
        trigger="research_case_rejected",
        observed={"status": "rejected"},
        decision="break",
    )
    session.commit()
    append_case_monitoring_observation(
        session,
        entry,
        trigger="fundamental_snapshot_changed",
        observed={"status": "changed"},
        decision="review",
    )
    session.commit()

    check = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    ).execution_payload(entry)["case_check"]
    assert check["status"] == "break"
    assert check["monitoring_decision"] == "break"


def test_execution_list_query_count_is_constant_and_preserves_payload_shape(
    session: Session,
) -> None:
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC),
            nav=Decimal("100000"),
            cash=Decimal("100000"),
        ),
    )
    for attempt in range(1, 4):
        execution = PaperExecutionRecord(
            trade_intent_id=intent.id,
            client_order_id=f"query-bound-{attempt}",
            environment="paper",
            symbol="TEST",
            side="sell",
            submission_mode="autonomous_policy",
            policy_reason="query_bound_test",
            attempt_number=attempt,
            baseline_quantity=Decimal("3"),
            quantity=Decimal("1"),
            limit_price=Decimal("10"),
            worst_case_notional=Decimal("10"),
            request_hash=str(attempt) * 64,
            status="filled",
            filled_quantity=Decimal("1"),
            filled_avg_price=Decimal("10"),
            first_filled_at=datetime.now(UTC),
        )
        session.add(execution)
        session.flush()
        session.add(
            PaperExecutionEvent(
                execution_id=execution.id,
                event_hash=str(attempt) * 64,
                event_type="filled",
                broker_status="filled",
                event_at=datetime.now(UTC),
                payload={"attempt": attempt},
            )
        )
    session.commit()
    session.expunge_all()
    service = PaperExecutionService(
        session,
        _settings(),
        FakeExecutionClient(),
        FakePortfolioSource(),
    )

    def read_with_count(limit: int) -> tuple[list[dict[str, object]], int]:
        select_count = 0

        def count_selects(*statement: object) -> None:
            nonlocal select_count
            if str(statement[2]).lstrip().upper().startswith("SELECT"):
                select_count += 1

        bind = session.get_bind()
        event.listen(bind, "before_cursor_execute", count_selects)
        try:
            payloads = service.list_executions(limit=limit)
        finally:
            event.remove(bind, "before_cursor_execute", count_selects)
        return payloads, select_count

    one, one_selects = read_with_count(1)
    three, three_selects = read_with_count(3)

    assert one_selects == three_selects == 13
    assert len(one) == 1
    assert len(three) == 3
    assert all(item["candidate_id"] is not None for item in three)
    assert all(item["event_count"] == 1 for item in three)
    assert all(item["events"] == [] for item in three)


def test_execution_list_case_check_is_bulk_safe_point_in_time_and_flags_new_research(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
    )
    entered_at = datetime.now(UTC) - timedelta(days=1)
    entry = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="case-check-entry",
        broker_order_id="paper-case-check-entry",
        environment="paper",
        symbol="TEST",
        side="buy",
        submission_mode="autonomous_policy",
        policy_reason="entry_policy_passed",
        attempt_number=1,
        baseline_quantity=Decimal("0"),
        quantity=Decimal("10"),
        limit_price=Decimal("8.50"),
        worst_case_notional=Decimal("85"),
        filled_quantity=Decimal("10"),
        filled_avg_price=Decimal("8.50"),
        request_hash="c" * 64,
        status="filled",
        submitted_at=entered_at,
        first_filled_at=entered_at,
        last_broker_event_at=entered_at,
    )
    session.add(entry)
    session.commit()

    mark_as_of = datetime.now(UTC)
    _workflow(session).ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=mark_as_of,
            nav=Decimal("100100"),
            cash=Decimal("99910"),
            positions=(
                PortfolioPositionInput(
                    ticker="TEST", quantity=Decimal("10"), market_value=Decimal("90")
                ),
            ),
            source_metadata={
                "source": "alpaca_paper",
                "environment": "paper",
                "authoritative": True,
                "position_diagnostics": [
                    {
                        "symbol": "TEST",
                        "current_price": "9",
                        "unrealized_pl": "5",
                    }
                ],
            },
        )
    )
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    workflow = _workflow(session)
    newer_candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    newer_research = workflow.create_research_snapshot(
        newer_candidate.id, _valuation_assumptions(security)
    )

    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    payload = next(
        item for item in service.list_executions() if item["client_order_id"] == "case-check-entry"
    )
    case_check = payload["case_check"]
    validated = PaperExecutionResponse.model_validate(payload)
    assert case_check is not None
    assert validated.case_check is not None
    assert validated.case_check.schema_version == "paper-case-check.v1"
    assert payload["environment"] == "paper"
    assert client.submit_count == 0
    assert case_check["paper_mark_price"] == "9"
    assert case_check["paper_mark_as_of"] == mark_as_of.isoformat()
    assert case_check["current_review_price"] == str(security.last_price)
    assert (
        case_check["current_review_as_of"]
        == security.market_data_as_of.replace(tzinfo=UTC).isoformat()
    )
    assert case_check["base_value_per_share"] == "14"
    assert case_check["downside_value_per_share"] == "7"
    assert case_check["price_basis"]["current_review"]["status"] == "ok"
    assert case_check["lineage"]["status"] == "frozen"
    assert case_check["same_security_research"]["research_snapshot_id"] == str(newer_research.id)
    assert case_check["same_security_research"]["newer_than_approved"] is True
    assert "new_same_security_research" in case_check["reasons"]
    assert case_check["monitoring_decision"] == "review"
    assert case_check["monitoring_observation"]["trigger"] == ("new_same_security_research")
    assert {item["status"] for item in case_check["falsifiers"]} == {
        "not_triggered",
        "triggered",
    }
    assert case_check["data_quality"]["executable_falsifiers"] == 2

    context = load_paper_case_check_context(session, [entry])
    approval = context.approvals[intent.approval_id]
    candidate = context.candidates[approval.candidate_id]
    research = context.research[approval.research_snapshot_id]
    deadline = datetime.fromisoformat(case_check["evidence_deadline_at"])
    overdue = build_paper_case_check(
        entry,
        intent=intent,
        approval=approval,
        candidate=candidate,
        research=research,
        risk=context.risks[approval.risk_proposal_id],
        research_case=context.cases.get(candidate.id),
        security=security,
        latest_same_security=context.latest_same_security.get(security.id),
        portfolio=context.portfolio,
        position=context.positions.get(security.id),
        position_diagnostics=context.diagnostics.get("TEST"),
        monitoring_observation=context.observations.get(entry.id),
        now=deadline + timedelta(microseconds=1),
    )
    assert overdue is not None
    assert overdue["evidence_overdue"] is True
    assert "evidence_window_overdue" not in overdue["reasons"]


def test_obsolete_position_without_frozen_contract_is_explicitly_unassessable(
    session: Session,
) -> None:
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
    )
    obsolete_constraints = dict(intent.risk_constraints)
    obsolete_constraints.pop("approval_lineage")
    obsolete_strategy = dict(obsolete_constraints["strategy"])
    obsolete_exit = dict(obsolete_strategy["exit"])
    obsolete_exit.pop("evidence_deadline_at", None)
    obsolete_strategy["exit"] = obsolete_exit
    obsolete_constraints["strategy"] = obsolete_strategy
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(risk_constraints=obsolete_constraints)
    )
    entry = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="obsolete-case-check-entry",
        broker_order_id="obsolete-case-check-order",
        environment="paper",
        symbol="TEST",
        side="buy",
        submission_mode="autonomous_policy",
        policy_reason="entry_policy_passed",
        attempt_number=1,
        baseline_quantity=Decimal("0"),
        quantity=Decimal("10"),
        limit_price=Decimal("8.50"),
        worst_case_notional=Decimal("85"),
        filled_quantity=Decimal("10"),
        filled_avg_price=Decimal("8.50"),
        request_hash="e" * 64,
        status="filled",
        submitted_at=datetime.now(UTC),
        first_filled_at=datetime.now(UTC),
        last_broker_event_at=datetime.now(UTC),
    )
    session.add(entry)
    session.commit()
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    workflow = _workflow(session)
    new_candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    new_snapshot = workflow.create_research_snapshot(
        new_candidate.id, _valuation_assumptions(security)
    )

    observation = session.scalar(
        select(PaperExecutionEvent).where(
            PaperExecutionEvent.execution_id == entry.id,
            PaperExecutionEvent.event_type == "case_check_observation",
            PaperExecutionEvent.payload["trigger"].as_string() == "new_same_security_research",
        )
    )
    assert observation is not None
    assert observation.payload["trigger"] == "new_same_security_research"
    assert observation.payload["decision"] == "review"
    assert observation.payload["lineage_status"] == "missing"
    assert observation.payload["lineage_frozen_at_approval"] is False
    assert observation.payload["held_candidate_id"] is None
    assert observation.payload["held_case_id"] is None
    assert observation.payload["held_research_snapshot_id"] is None
    assert observation.payload["observed"]["research_snapshot_id"] == str(new_snapshot.id)

    client = FakeExecutionClient()
    service = PaperExecutionService(
        session, _settings(autonomous=True), client, FakePortfolioSource()
    )
    unassessable = AutonomousPaperTrading(
        session, _settings(autonomous=True), client, service
    )._record_overdue_evidence_observation(entry, now=datetime.now(UTC))
    assert unassessable is not None
    assert unassessable.payload["trigger"] == "approval_contract_unassessable"
    assert unassessable.payload["lineage_status"] == "missing"
    assert unassessable.payload["held_case_id"] is None
    payload = next(
        item
        for item in service.list_executions()
        if item["client_order_id"] == "obsolete-case-check-entry"
    )
    assert payload["case_check"]["status"] == "unassessable"
    assert payload["case_check"]["unavailable_reason"] == "approval_lineage_not_frozen"
    assert "resolution_required" not in payload["case_check"]
    assert "causal_validation" not in payload["case_check"]
    assert client.submit_count == 0


def test_pre_lineage_position_is_reconstructed_without_backfilling_intent(
    session: Session,
) -> None:
    deadline = datetime.now(UTC) - timedelta(days=1)
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
        evidence_deadline_at=deadline,
    )
    legacy_constraints = dict(intent.risk_constraints)
    _seed_pre_coverage_authority(session, intent)
    legacy_constraints.pop("approval_lineage")
    legacy_strategy = dict(legacy_constraints["strategy"])
    legacy_entry = dict(legacy_strategy["entry"])
    legacy_entry.pop("valuation_role")
    legacy_exit = dict(legacy_strategy["exit"])
    legacy_exit.pop("valuation_role")
    legacy_exit.pop("evidence_deadline_at")
    legacy_strategy["entry"] = legacy_entry
    legacy_strategy["exit"] = legacy_exit
    legacy_constraints["strategy"] = legacy_strategy
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(risk_constraints=legacy_constraints)
    )
    entry = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="legacy-case-check-entry",
        broker_order_id="legacy-case-check-order",
        environment="paper",
        symbol="TEST",
        side="buy",
        submission_mode="autonomous_policy",
        policy_reason="entry_policy_passed",
        attempt_number=1,
        baseline_quantity=Decimal("0"),
        quantity=Decimal("10"),
        limit_price=Decimal("8.50"),
        worst_case_notional=Decimal("85"),
        filled_quantity=Decimal("10"),
        filled_avg_price=Decimal("8.50"),
        request_hash="f" * 64,
        status="filled",
        submitted_at=datetime.now(UTC),
        first_filled_at=datetime.now(UTC),
        last_broker_event_at=datetime.now(UTC),
    )
    session.add(entry)
    session.flush()
    session.add(
        PaperExecutionEvent(
            execution_id=entry.id,
            event_hash="a" * 64,
            event_type="case_check_observation",
            broker_status="filled",
            event_at=datetime.now(UTC),
            payload={
                "decision": "review",
                "trigger": "fundamental_snapshot_changed",
                "observed": {"historical": True},
            },
        )
    )
    session.commit()
    session.expire_all()

    service = PaperExecutionService(
        session, _settings(autonomous=True), FakeExecutionClient(), FakePortfolioSource()
    )
    payload = next(
        item
        for item in service.list_executions()
        if item["client_order_id"] == "legacy-case-check-entry"
    )
    case_check = payload["case_check"]

    assert case_check["status"] == "unassessable"
    assert case_check["review_required"] is True
    assert case_check["recommended_monitoring_decision"] == "review"
    assert case_check["monitoring_decision"] == "review"
    assert case_check["monitoring_observation"]["trigger"] == "fundamental_snapshot_changed"
    assert "resolution_required" not in case_check
    assert "causal_validation" not in case_check
    assert case_check["unavailable_reason"] == "legacy_approval_lineage_unassessable"
    assert case_check["lineage"]["status"] == "legacy_reconstructed"
    assert case_check["lineage"]["frozen_at_approval"] is False
    assert case_check["lineage"]["case_hash"] is None
    assert case_check["case_id"] is not None
    assert case_check["entry_price"] == "8.50000000"
    assert case_check["base_value_per_share"] == "14"
    assert case_check["downside_value_per_share"] == "7"
    assert case_check["price_basis"]["current_review"]["status"] == "ok"
    assert case_check["maximum_holding_days"] == 252
    assert case_check["evidence_deadline_source"] == "unknown"
    assert case_check["evidence_deadline_at"] is None
    assert case_check["evidence_overdue"] is None
    assert set(case_check["reasons"]) == {
        "current_monitoring_controls_incomplete",
        "fundamental_snapshot_changed",
        "price_basis_unavailable",
    }
    assert set(case_check["data_quality"]["missing_fields"]) >= {
        "evidence_deadline_at",
        "case_hash",
        "frozen_approval_lineage",
    }
    stored_intent = session.get(ApprovedTradeIntentRecord, intent.id)
    assert stored_intent is not None
    assert "approval_lineage" not in stored_intent.risk_constraints


@pytest.mark.parametrize("missing_control", [None, "deadline", "falsifiers", "price_basis", "case"])
def test_legacy_history_alone_does_not_require_operational_review(
    session: Session, missing_control: str | None
) -> None:
    entry = _open_reviewable_entry(session)
    intent = session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
    assert intent is not None
    legacy = dict(intent.risk_constraints)
    _seed_pre_coverage_authority(session, intent)
    legacy.pop("approval_lineage")
    strategy = dict(legacy["strategy"])
    strategy["entry"] = dict(strategy["entry"])
    strategy["entry"].pop("valuation_role")
    strategy["exit"] = dict(strategy["exit"])
    strategy["exit"].pop("valuation_role")
    strategy["exit"]["evidence_deadline_at"] = (datetime.now(UTC) + timedelta(days=7)).isoformat()
    strategy["exit"]["falsifiers"] = [
        {
            "id": "downside_break",
            "statement": "Break below the approved downside value.",
            "source": "portfolio_snapshot",
            "metric": "paper_mark_price",
            "operator": "lte",
            "threshold": "7",
            "action": "break",
        }
    ]
    if missing_control == "deadline":
        strategy["exit"].pop("evidence_deadline_at")
    elif missing_control == "falsifiers":
        strategy["exit"]["falsifiers"] = []
    elif missing_control == "price_basis":
        security = session.get(Security, intent.security_id)
        assert security is not None and security.market_data_as_of is not None
        # An older quote cannot value the position in its approved market-price basis.
        security.market_data_as_of -= timedelta(days=30)
    elif missing_control == "case":
        approval = session.get(ResearchApproval, intent.approval_id)
        assert approval is not None
        session.execute(
            delete(ResearchCase).where(ResearchCase.candidate_id == approval.candidate_id)
        )
    legacy["strategy"] = strategy
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(risk_constraints=legacy)
    )
    session.commit()
    session.expire_all()
    before_events = session.scalar(select(func.count()).select_from(PaperExecutionEvent))
    service = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    )
    check = service.execution_payload(entry)["case_check"]
    assert check is not None
    assert check["status"] == "unassessable"
    assert check["unavailable_reason"] == "legacy_approval_lineage_unassessable"
    assert check["lineage"]["frozen_at_approval"] is False
    assert check["lineage"]["case_hash"] is None
    assert check["same_security_research"]["newer_than_approved"] is False
    assert check["review_required"] is (missing_control is not None)
    assert check["recommended_monitoring_decision"] == (
        "keep" if missing_control is None else "review"
    )
    if missing_control is None:
        assert check["reasons"] == []
        assert check["evidence_overdue"] is False
        assert check["price_basis"]["current_review"]["status"] == "ok"
    elif missing_control in {"deadline", "falsifiers"}:
        assert "current_monitoring_controls_incomplete" in check["reasons"]
    elif missing_control == "price_basis":
        assert "price_basis_unavailable" in check["reasons"]
    else:
        assert check["case_resolution_decision"] == "review"
    assert "legacy_approval_lineage_unassessable" not in check["reasons"]
    assert session.scalar(select(func.count()).select_from(PaperExecutionEvent)) == before_events
    assert intent.risk_constraints == legacy
    assert entry.status == "filled"
    assert entry.filled_quantity == Decimal("10")


@pytest.mark.asyncio
async def test_autonomous_policy_posts_broker_resident_target_limit(session: Session) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    settings = _settings(autonomous=True)
    service = PaperExecutionService(session, settings, client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Enable autonomous paper lifecycle test",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    entry = await service.submit_policy_entry(intent.id)
    assert entry["submission_mode"] == "autonomous_policy"
    assert entry["side"] == "buy"
    order = client.orders[entry["client_order_id"]]
    order.update(
        status="filled",
        filled_qty=entry["quantity"],
        filled_avg_price="8.75",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio_source.positions["TEST"] = Decimal(entry["quantity"])
    await service.reconcile()

    cycle = await AutonomousPaperService(
        session, settings, client, portfolio_source, object_store=_fixture_store(session)
    ).run_cycle()
    assert cycle["status"] == "completed"
    assert cycle["exits"][0]["reason"] == "base_value_target_resting_limit"
    sell = session.scalar(select(PaperExecutionRecord).where(PaperExecutionRecord.side == "sell"))
    assert sell is not None
    assert sell.submission_mode == "autonomous_policy"
    assert sell.policy_reason == "base_value_target_resting_limit"
    assert sell.limit_price == Decimal("14")
    assert sell.challenge_id is None
    broker_order = client.orders[sell.client_order_id]
    assert broker_order["time_in_force"] == "gtc"
    assert Decimal(broker_order["limit_price"]) == Decimal("14")
    repeat = await AutonomousPaperService(
        session, settings, client, portfolio_source, object_store=_fixture_store(session)
    ).run_cycle()
    assert repeat["exits"] == []
    assert client.submit_count == 2


@pytest.mark.asyncio
async def test_downside_trigger_cancels_target_before_marketable_exit(session: Session) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    settings = _settings(autonomous=True)
    execution = PaperExecutionService(session, settings, client, portfolio_source)
    execution.set_control(
        action="enable",
        reason="Verify higher-priority deterministic exit replacement",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    entry = await execution.submit_policy_entry(intent.id)
    client.orders[entry["client_order_id"]].update(
        status="filled",
        filled_qty=entry["quantity"],
        filled_avg_price="8.75",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio_source.positions["TEST"] = Decimal(entry["quantity"])
    await execution.reconcile()
    autonomous = AutonomousPaperService(
        session, settings, client, portfolio_source, object_store=_fixture_store(session)
    )
    target_cycle = await autonomous.run_cycle()
    assert target_cycle["exits"][0]["reason"] == "base_value_target_resting_limit"

    client.price = Decimal("6.90")
    client.quote_time = datetime.now(UTC)
    downside_cycle = await autonomous.run_cycle()

    sells = list(
        session.scalars(
            select(PaperExecutionRecord)
            .where(PaperExecutionRecord.side == "sell")
            .order_by(PaperExecutionRecord.attempt_number)
        )
    )
    assert downside_cycle["exits"][0]["reason"] == "downside_threshold_reached"
    assert client.cancel_count == 1
    assert [sell.status for sell in sells] == ["canceled", "accepted"]
    assert [sell.policy_reason for sell in sells] == [
        "base_value_target_resting_limit",
        "downside_threshold_reached",
    ]
    assert client.orders[sells[1].client_order_id]["time_in_force"] == "day"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry_ceiling", "expected_limit", "observed_price"),
    [
        (Decimal("21.73009560"), Decimal("21.73"), Decimal("8.75")),
        (Decimal("0.987654"), Decimal("0.9876"), Decimal("0.50")),
    ],
)
async def test_policy_entry_normalizes_limit_to_alpaca_price_increment(
    session: Session,
    entry_ceiling: Decimal,
    expected_limit: Decimal,
    observed_price: Decimal,
) -> None:
    from quant_research.domain.falsifiers import underwritten_falsifiers

    portfolio_source = FakePortfolioSource()
    # Keep an explicit stop below the quote in this isolated tick-size fixture.
    intent = _approved_intent(
        session,
        await portfolio_source.get_snapshot(),
        policy=True,
        falsifiers=tuple(underwritten_falsifiers(observed_price / 2)),
    )
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(entry_ceiling=entry_ceiling, maximum_notional=Decimal("100"))
    )
    session.commit()
    session.expire(intent, ["entry_ceiling", "maximum_notional"])
    client = FakeExecutionClient()
    client.price = observed_price
    client.reject_subpenny = True
    service = PaperExecutionService(session, _settings(autonomous=True), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Verify Alpaca equity limit-price normalization",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    execution = await service.submit_policy_entry(intent.id)

    assert execution["status"] == "accepted"
    assert Decimal(execution["limit_price"]) == expected_limit
    assert Decimal(client.orders[execution["client_order_id"]]["limit_price"]) == expected_limit
    assert service.control_state()["transmission_ready"] is True


@pytest.mark.asyncio
async def test_definitive_broker_rejection_is_terminal_not_ambiguous(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    client.force_http_status = 422
    service = PaperExecutionService(session, _settings(autonomous=True), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Verify definitive broker rejection handling",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    execution = await service.submit_policy_entry(intent.id)

    assert execution["status"] == "rejected"
    assert execution["reconciliation_error"] is None
    assert service.control_state()["transmission_ready"] is True
    events = list(session.scalars(select(PaperExecutionEvent)))
    assert events[-1].event_type == "submission_rejected"
    assert events[-1].payload["status_code"] == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [408, 409])
async def test_ambiguous_http_status_without_visible_order_locks(
    session: Session, status_code: int
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    client.force_http_status = status_code
    service = PaperExecutionService(session, _settings(autonomous=True), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Verify ambiguous HTTP status remains locked",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    execution = await service.submit_policy_entry(intent.id)

    assert execution["status"] == "reconciliation_required"
    assert execution["reconciliation_error"] == f"HTTPStatusError:{status_code}"
    assert service.control_state()["transmission_ready"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [408, 409])
async def test_http_status_resolves_existing_order_by_client_id(
    session: Session, status_code: int
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    client.force_http_status = status_code
    client.accept_before_http_error = True
    service = PaperExecutionService(session, _settings(autonomous=True), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Verify HTTP status resolves by deterministic client ID",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    execution = await service.submit_policy_entry(intent.id)

    assert execution["status"] == "accepted"
    assert execution["broker_order_id"] == "paper-order-1"
    assert execution["reconciliation_error"] is None
    assert service.control_state()["transmission_ready"] is True


@pytest.mark.asyncio
async def test_terminal_zero_fill_exit_retries_with_numbered_attempt(
    session: Session,
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    settings = _settings(autonomous=True)
    execution = PaperExecutionService(session, settings, client, portfolio_source)
    execution.set_control(
        action="enable",
        reason="Verify terminal policy-exit retry",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    entry_payload = await execution.submit_policy_entry(intent.id)
    entry_order = client.orders[entry_payload["client_order_id"]]
    entry_order.update(
        status="filled",
        filled_qty=entry_payload["quantity"],
        filled_avg_price="8.75",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio_source.positions["TEST"] = Decimal(entry_payload["quantity"])
    await execution.reconcile()
    client.price = Decimal("14.10")
    client.quote_time = datetime.now(UTC)
    autonomous = AutonomousPaperService(
        session, settings, client, portfolio_source, object_store=_fixture_store(session)
    )
    first_exit_cycle = await autonomous.run_cycle()
    first_sell = session.scalar(
        select(PaperExecutionRecord).where(PaperExecutionRecord.side == "sell")
    )
    assert first_sell is not None and first_sell.attempt_number == 1
    client.orders[first_sell.client_order_id].update(
        status="canceled",
        updated_at=datetime.now(UTC).isoformat(),
    )

    retry_cycle = await autonomous.run_cycle()
    repeat_cycle = await autonomous.run_cycle()

    sells = list(
        session.scalars(
            select(PaperExecutionRecord)
            .where(PaperExecutionRecord.side == "sell")
            .order_by(PaperExecutionRecord.attempt_number)
        )
    )
    assert len(first_exit_cycle["exits"]) == 1
    assert len(retry_cycle["exits"]) == 1
    assert repeat_cycle["exits"] == []
    assert [item.attempt_number for item in sells] == [1, 2]
    assert sells[0].status == "canceled"
    assert sells[1].status == "accepted"
    assert sells[0].client_order_id != sells[1].client_order_id


@pytest.mark.parametrize(
    "original_missing,deadline_state,observation_decision",
    [
        (True, "past", "review"),
        (False, "past", "review"),
        (False, "future", "review"),
        (False, "past", "break"),
        (False, "past", "keep"),
        (False, "missing", "review"),
        (False, "malformed", "review"),
    ],
)
def test_superseded_review_preserves_promised_deadline_without_acknowledging_evidence(
    session: Session, original_missing: bool, deadline_state: str, observation_decision: str
) -> None:
    entry = _open_reviewable_entry(session)
    intent = session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
    constraints = dict(intent.risk_constraints)
    strategy = dict(constraints["strategy"])
    strategy["exit"] = dict(strategy["exit"])
    original_deadline = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    strategy["exit"]["evidence_deadline_at"] = original_deadline
    if original_missing:
        _seed_pre_coverage_authority(session, intent)
        constraints.pop("approval_lineage")
        strategy["entry"] = dict(strategy["entry"])
        strategy["entry"].pop("valuation_role")
        strategy["exit"].pop("valuation_role")
        strategy["exit"].pop("evidence_deadline_at")
        original_deadline = None
    constraints["strategy"] = strategy
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(risk_constraints=constraints)
    )
    session.commit()
    session.expire(intent)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, FakePortfolioSource())
    before = service.execution_payload(entry)["case_check"]
    promised = (
        (datetime.now(UTC) + timedelta(days=1 if deadline_state == "future" else -1)).isoformat()
        if deadline_state in {"past", "future"}
        else "not-a-date"
        if deadline_state == "malformed"
        else None
    )
    session.add(
        PaperExecutionEvent(
            execution_id=entry.id,
            event_hash="deadline-review",
            event_type="position_review_decision",
            event_at=datetime.now(UTC),
            payload={
                "schema_version": "position-review.v1",
                "outcome": "watch",
                "reviewer": "authenticated-reviewer",
                "next_evidence_deadline_at": promised,
                "review_evidence_hash": before["review_evidence_hash"],
            },
        )
    )
    session.commit()
    append_case_monitoring_observation(
        session,
        entry,
        trigger="fundamental_snapshot_changed",
        observed={"fundamental_snapshot_id": "new-source"},
        decision=observation_decision,
    )
    session.commit()
    check = service.execution_payload(entry)["case_check"]
    assert check["latest_position_review"]["current"] is False
    assert check["latest_position_review"]["superseded"] is True
    assert check["entry_expectations"]["evidence_deadline_at"] == original_deadline
    if observation_decision != "keep":
        assert "fundamental_snapshot_changed" in check["reasons"]
    assert check["recommended_monitoring_decision"] == (
        "review" if observation_decision == "keep" else observation_decision
    )
    if deadline_state in {"past", "future"}:
        assert check["evidence_deadline_at"] == promised
        assert check["evidence_deadline_source"] == "position_review"
        assert check["evidence_overdue"] is (deadline_state == "past")
        assert "evidence_deadline_at" not in check["review_eligibility_failures"]
        observed = AutonomousPaperTrading(
            session, _settings(), client, service
        )._record_overdue_evidence_observation(entry)
        if deadline_state == "past":
            assert observed.payload["observed"]["evidence_deadline_at"] == promised
        else:
            assert observed is None
    else:
        assert check["evidence_deadline_at"] is None
        assert check["evidence_overdue"] is None
        assert "evidence_deadline_at" in check["review_eligibility_failures"]
        assert "current_monitoring_controls_incomplete" in check["reasons"]
    if observation_decision != "break":
        assert check["review_required"] is True
        assert ("position_review_evidence_deadline_overdue" in check["reasons"]) is (
            deadline_state == "past"
        )
    assert client.submit_count == client.cancel_count == 0


def test_active_monitor_survives_history_overflow_and_preserves_history_pages(
    session: Session,
) -> None:
    entry = _open_reviewable_entry(session)
    entry.created_at = datetime.now(UTC) - timedelta(days=30)
    for attempt in range(1, 66):
        session.add(
            PaperExecutionRecord(
                trade_intent_id=entry.trade_intent_id,
                client_order_id=f"history-{attempt}",
                symbol="TEST",
                side="sell",
                attempt_number=attempt,
                quantity=Decimal("10"),
                limit_price=Decimal("12"),
                worst_case_notional=Decimal("120"),
                request_hash=str(attempt),
                status="canceled",
                filled_quantity=Decimal("0"),
            )
        )
    states = ["pending_cancel", "done_for_day", "replaced", "submission_unknown"]
    active = []
    for attempt, status in enumerate(states, 66):
        row = PaperExecutionRecord(
            trade_intent_id=entry.trade_intent_id,
            client_order_id=f"active-{attempt}",
            symbol="TEST",
            side="sell",
            attempt_number=attempt,
            quantity=Decimal("10"),
            limit_price=Decimal("12"),
            worst_case_notional=Decimal("120"),
            request_hash=str(attempt),
            status=status,
            created_at=datetime.now(UTC) - timedelta(days=20),
        )
        session.add(row)
        active.append(row)
    session.commit()
    service = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    )
    history = service.list_executions(limit=2, offset=3)
    assert len(history) == 2 and entry.id not in {r["id"] for r in history}
    monitor = service.list_executions(limit=2, offset=3, include_active=True)
    assert {r["id"] for r in monitor} == {
        entry.id,
        *(r.id for r in active),
        *(r["id"] for r in history),
    }
    assert len(monitor) == 7
    assert next(r for r in monitor if r["id"] == entry.id)["case_check"] is not None
    assert service.list_executions(limit=2, offset=3) == history


@pytest.mark.parametrize("filled_quantity", [Decimal("0"), Decimal("5")])
def test_monitor_pairs_filled_exit_with_original_entry_without_changing_history_page(
    session: Session, monkeypatch: pytest.MonkeyPatch, filled_quantity: Decimal
) -> None:
    entry = _open_reviewable_entry(session)
    entry.created_at = datetime.now(UTC) - timedelta(days=30)
    entry.status = "canceled"
    entry.filled_quantity = Decimal("5")
    session.add(
        PaperExecutionRecord(
            trade_intent_id=entry.trade_intent_id,
            client_order_id="zero-fill-entry-retry",
            symbol="TEST",
            side="buy",
            attempt_number=2,
            quantity=Decimal("10"),
            filled_quantity=Decimal("0"),
            limit_price=Decimal("8.50"),
            worst_case_notional=Decimal("85"),
            request_hash="retry",
            status="canceled",
            created_at=datetime.now(UTC) - timedelta(days=20),
        )
    )
    for attempt in range(1, 4):
        session.add(
            PaperExecutionRecord(
                trade_intent_id=entry.trade_intent_id,
                client_order_id=f"bounded-exit-{attempt}",
                symbol="TEST",
                side="sell",
                attempt_number=attempt,
                quantity=Decimal("5"),
                filled_quantity=filled_quantity,
                limit_price=Decimal("12"),
                worst_case_notional=Decimal("60"),
                request_hash=str(attempt),
                status="canceled",
            )
        )
    session.commit()
    service = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    )
    monkeypatch.setattr(service.read_model, "_active_executions", lambda: [])
    history = service.list_executions(limit=2, offset=1)
    monitor = service.list_executions(limit=2, offset=1, include_active=True)
    expected_ids = {row["id"] for row in history}
    if filled_quantity:
        expected_ids.add(entry.id)
    assert len(history) == 2
    assert {row["id"] for row in monitor} == expected_ids
    assert len(monitor) <= 4
    assert [row["id"] for row in monitor[:2]] == [row["id"] for row in history]
    assert service.list_executions(limit=2, offset=1) == history
    first_page = service.list_executions(limit=1, include_active=True)
    assert (
        entry.id in {row["id"] for row in first_page} if filled_quantity else len(first_page) == 1
    )


@pytest.mark.parametrize("remaining", [None, Decimal("0"), Decimal("10")])
def test_active_monitor_keeps_unknown_basis_but_excludes_closed_quantity(
    session: Session, monkeypatch: pytest.MonkeyPatch, remaining: Decimal | None
) -> None:
    from quant_research.services import paper_execution_read_model

    entry = _open_reviewable_entry(session)
    monkeypatch.setattr(
        paper_execution_read_model, "current_open_position_quantity", lambda *a, **k: remaining
    )
    service = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    )
    result = service.list_executions(limit=1, offset=100, include_active=True)
    assert [r["id"] for r in result] == ([] if remaining == 0 else [entry.id])


@pytest.mark.parametrize("state", ["active", "expired", "invalidated"])
def test_active_intents_survive_history_page_but_exclude_expired_or_invalidated(
    session: Session, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    from quant_research.api import approved_intent_views as review_views

    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
    )
    if state == "expired":

        class FutureClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return intent.expires_at.replace(tzinfo=UTC) + timedelta(seconds=1)

        monkeypatch.setattr(review_views, "datetime", FutureClock)
    if state == "invalidated":
        session.add(
            TradeIntentInvalidation(
                trade_intent_id=intent.id, reason="source_changed", observed_hash="0" * 64
            )
        )
        session.flush()
    assert review_views.load_approved_intent_views(session, limit=1, offset=100) == []
    result = review_views.load_approved_intent_views(
        session, limit=1, offset=100, include_active=True
    )
    assert [r["id"] for r in result] == ([intent.id] if state == "active" else [])


@pytest.mark.parametrize("reason", ["settled", "not_authoritative", "wrong_environment"])
def test_active_monitor_excludes_settled_or_unverified_holdings(
    session: Session, reason: str
) -> None:
    metadata = {"source": "alpaca_paper", "environment": "paper", "authoritative": True}
    if reason == "not_authoritative":
        metadata["authoritative"] = False
    elif reason == "wrong_environment":
        metadata["environment"] = "live"
    entry = _open_reviewable_entry(session, source_metadata=metadata)
    if reason == "settled":
        session.add(
            PaperExecutionEvent(
                execution_id=entry.id,
                event_hash="f" * 64,
                event_type="isolated_historical_terminal_settlement",
                event_at=datetime.now(UTC),
                payload={"source_state": "closed_settled"},
            )
        )
    session.flush()
    service = PaperExecutionService(
        session, _settings(), FakeExecutionClient(), FakePortfolioSource()
    )
    assert service.list_executions(limit=1, offset=100, include_active=True) == []
