from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    PaperExecutionEvent,
    PaperExecutionRecord,
    ResearchApproval,
    ResearchSnapshot,
    TradeIntentInvalidation,
)
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.services.autonomous_trading import AutonomousPaperTrading
from quant_research.services.paper_execution import PaperExecutionError, PaperExecutionService
from quant_research.services.paper_execution_ledger import alpaca_limit_price
from quant_research.services.price_basis import frozen_price_basis
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _approved_intent,
    _settings,
)


def _filled_entry(intent: ApprovedTradeIntentRecord, suffix: str) -> PaperExecutionRecord:
    now = datetime.now(UTC)
    return PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id=f"{suffix}-entry",
        broker_order_id=f"{suffix}-order",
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
        request_hash=(suffix[0] * 64),
        status="filled",
        submitted_at=now,
        first_filled_at=now,
        last_broker_event_at=now,
    )


def test_split_day_market_close_and_fill_do_not_inherit_filing_ambiguity(session: Session) -> None:
    """Exact post-close price/fill timestamps are already in the split basis."""

    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
        policy=True,
    )
    split_close = datetime(2026, 9, 4, 20, tzinfo=UTC)
    source_cutoff = datetime(2026, 9, 8, 13, 30, tzinfo=UTC)
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(price_timestamp=split_close)
    )
    session.commit()
    session.refresh(intent)
    coverage = {
        "contract": "share-actions.v1",
        "complete": True,
        "start": "2026-09-01",
        "end": "2026-09-08",
        "source": "alpaca_corporate_actions",
        "source_reference": "fixture:split-ledger",
        "observed_at": source_cutoff.isoformat(),
        "availability_basis": "observed",
        "actions": [
            {
                "id": "split-2-for-1",
                "type": "forward_splits",
                "effective_date": "2026-09-04",
                "process_date": "2026-09-03",
                "new_rate": "2",
                "old_rate": "1",
                "source_reference": "fixture:split-ledger#2-for-1",
                "retrieved_at": "2026-09-03T20:00:00+00:00",
            }
        ],
    }

    quote_basis = frozen_price_basis(
        intent, coverage, price_as_of=source_cutoff, source_cutoff=source_cutoff
    )
    fill_basis = frozen_price_basis(
        intent,
        coverage,
        price_as_of=source_cutoff,
        source_cutoff=source_cutoff,
        frozen_price_timestamp=datetime(2026, 9, 4, 13, 30, tzinfo=UTC),
    )
    assert quote_basis.available and quote_basis.factor == Decimal("1")
    assert fill_basis.available and fill_basis.factor == Decimal("1")

    pre_session_basis = frozen_price_basis(
        intent,
        coverage,
        price_as_of=source_cutoff,
        source_cutoff=source_cutoff,
        frozen_price_timestamp=datetime(2026, 9, 4, 13, tzinfo=UTC),
    )
    assert pre_session_basis.available is False
    assert pre_session_basis.reason == "share_basis:same_day_action_basis_ambiguous"


@pytest.mark.asyncio
async def test_frozen_structured_falsifier_triggers_policy_exit(session: Session) -> None:
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
        policy=True,
        falsifiers=(
            {
                "id": "downside_break",
                "statement": "Break below the falsifier price.",
                "source": "portfolio_snapshot",
                "metric": "paper_mark_price",
                "operator": "lte",
                "threshold": "7.5",
                "action": "break",
            },
            {
                "id": "fundamental_review",
                "statement": "Review a newer fundamental snapshot.",
                "source": "research_lineage",
                "metric": "fundamental_snapshot_changed",
                "operator": "eq",
                "threshold": True,
                "action": "review",
            },
        ),
    )
    frozen = intent.risk_constraints["strategy"]["exit"]["falsifiers"]
    assert isinstance(frozen[0], dict)
    entry = _filled_entry(intent, "structured-falsifier")
    session.add(entry)
    session.commit()
    client = FakeExecutionClient()
    client.price = Decimal("7.40")
    service = PaperExecutionService(
        session, _settings(autonomous=True), client, FakePortfolioSource()
    )
    service.submit_policy_exit = AsyncMock(return_value={"id": "falsifier-exit"})
    trading = AutonomousPaperTrading(session, _settings(autonomous=True), client, service)

    result = await trading._process_exit(entry, [], None)

    reason = "structured_falsifier_triggered:downside_break"
    assert result is not None and result["reason"] == reason
    service.submit_policy_exit.assert_awaited_once_with(entry.id, reason=reason)


@pytest.mark.asyncio
async def test_rejected_case_revision_invalidation_breaks_position(session: Session) -> None:
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
        policy=True,
    )
    entry = _filled_entry(intent, "rejected-revision")
    session.add(entry)
    session.flush()
    session.add(
        TradeIntentInvalidation(
            trade_intent_id=intent.id,
            reason="research_case_revision_changed",
            observed_hash="e" * 64,
            details={"status": "rejected"},
            created_at=entry.created_at + timedelta(microseconds=1),
        )
    )
    session.commit()
    client = FakeExecutionClient()
    service = PaperExecutionService(
        session, _settings(autonomous=True), client, FakePortfolioSource()
    )
    service.submit_policy_exit = AsyncMock(return_value={"id": "case-break-exit"})
    trading = AutonomousPaperTrading(session, _settings(autonomous=True), client, service)

    result = await trading._process_exit(entry, [], None)

    reason = "case_monitoring_break:research_case_revision"
    assert result is not None and result["reason"] == reason
    service.submit_policy_exit.assert_awaited_once_with(entry.id, reason=reason)


@pytest.mark.asyncio
async def test_holding_deadline_exit_triggers_on_calendar_days(
    session: Session,
) -> None:
    entered_at = datetime(2026, 8, 14, 15, tzinfo=UTC)  # Friday
    deadline = datetime(2026, 8, 16, 15, tzinfo=UTC)  # Sunday, two calendar days later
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
    research = session.get(ResearchSnapshot, approval.research_snapshot_id)
    assert research is not None

    research_payload = dict(research.payload)
    assumptions = dict(research_payload.get("assumptions", {}))
    assumptions["maximum_holding_days"] = 2
    research_payload["assumptions"] = assumptions
    risk_constraints = dict(intent.risk_constraints)
    strategy = dict(risk_constraints.get("strategy", {}))
    exit_policy = dict(strategy.get("exit", {}))
    exit_policy["maximum_holding_days"] = 2
    strategy["exit"] = exit_policy
    risk_constraints["strategy"] = strategy
    session.execute(
        update(ResearchSnapshot)
        .where(ResearchSnapshot.id == research.id)
        .values(payload=research_payload)
    )
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(risk_constraints=risk_constraints)
    )
    execution = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="holding-deadline-entry",
        broker_order_id="paper-entry-order",
        environment="paper",
        symbol="TEST",
        side="buy",
        submission_mode="autonomous_policy",
        policy_reason="entry_policy_passed",
        attempt_number=1,
        baseline_quantity=Decimal("0"),
        quantity=Decimal("10"),
        limit_price=Decimal("8.75"),
        worst_case_notional=Decimal("87.50"),
        filled_quantity=Decimal("10"),
        filled_avg_price=Decimal("8.75"),
        request_hash="a" * 64,
        status="filled",
        submitted_at=entered_at,
        first_filled_at=entered_at,
        last_broker_event_at=entered_at,
    )
    session.add(execution)
    session.flush()
    execution_id = execution.id
    session.add(
        PaperExecutionEvent(
            execution_id=execution.id,
            event_hash="b" * 64,
            event_type="filled",
            broker_status="filled",
            event_at=entered_at,
            payload={"environment": "paper"},
        )
    )
    session.commit()
    session.expunge_all()

    execution = session.get(PaperExecutionRecord, execution_id)
    assert execution is not None

    client = FakeExecutionClient()
    service = PaperExecutionService(
        session,
        _settings(autonomous=True),
        client,
        FakePortfolioSource(),
    )
    trading = AutonomousPaperTrading(session, _settings(autonomous=True), client, service)
    assert await trading._exit_reason(execution, now=deadline - timedelta(microseconds=1)) is None
    assert await trading._exit_reason(execution, now=deadline) == ("maximum_holding_period_reached")


@pytest.mark.asyncio
async def test_overdue_evidence_is_diagnostic_and_target_maintenance_continues(
    session: Session,
) -> None:
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
        policy=True,
    )
    entry = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="overdue-case-check-entry",
        broker_order_id="overdue-case-check-order",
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
        request_hash="d" * 64,
        status="filled",
        submitted_at=datetime.now(UTC),
        first_filled_at=datetime.now(UTC),
        last_broker_event_at=datetime.now(UTC),
    )
    session.add(entry)
    session.commit()
    deadline = datetime.fromisoformat(
        intent.risk_constraints["strategy"]["exit"]["evidence_deadline_at"]
    )
    client = FakeExecutionClient()
    service = PaperExecutionService(
        session, _settings(autonomous=True), client, FakePortfolioSource()
    )
    service.ensure_policy_target_exit = AsyncMock(return_value={"id": "target-exit"})
    trading = AutonomousPaperTrading(session, _settings(autonomous=True), client, service)

    observation = trading._record_overdue_evidence_observation(
        entry, now=deadline + timedelta(microseconds=1)
    )
    result = await trading._process_exit(entry, [], None)

    assert observation is not None
    assert observation.event_type == "case_check_observation"
    assert observation.payload["decision"] == "keep"
    assert observation.payload["trigger"] == "evidence_window_overdue"
    assert observation.payload["trade_intent_id"] == str(intent.id)
    assert (
        observation.payload["held_case_id"]
        == intent.risk_constraints["approval_lineage"]["case_id"]
    )
    assert result is not None and result["reason"] == "base_value_target_resting_limit"
    service.ensure_policy_target_exit.assert_awaited_once_with(entry.id)


@pytest.mark.asyncio
async def test_pending_case_review_does_not_suppress_downside_exit(session: Session) -> None:
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
        policy=True,
    )
    entry = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="review-with-downside-entry",
        broker_order_id="review-with-downside-order",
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
    session.commit()
    deadline = datetime.fromisoformat(
        intent.risk_constraints["strategy"]["exit"]["evidence_deadline_at"]
    )
    client = FakeExecutionClient()
    client.price = Decimal("6")
    service = PaperExecutionService(
        session, _settings(autonomous=True), client, FakePortfolioSource()
    )
    service.submit_policy_exit = AsyncMock(return_value={"id": "downside-exit"})
    trading = AutonomousPaperTrading(session, _settings(autonomous=True), client, service)
    trading._record_overdue_evidence_observation(entry, now=deadline + timedelta(microseconds=1))

    result = await trading._process_exit(entry, [], None)

    assert result is not None
    assert result["reason"] == "downside_threshold_reached"
    service.submit_policy_exit.assert_awaited_once_with(
        entry.id, reason="downside_threshold_reached"
    )


@pytest.mark.parametrize(
    ("holding_age_days", "observed_price", "expected_reason"),
    [
        (1, Decimal("6"), "downside_threshold_reached"),
        (253, Decimal("9"), "maximum_holding_period_reached"),
    ],
)
@pytest.mark.asyncio
async def test_legacy_lineage_gap_does_not_suppress_safety_exit(
    session: Session,
    holding_age_days: int,
    observed_price: Decimal,
    expected_reason: str,
) -> None:
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
        policy=True,
    )
    legacy_constraints = dict(intent.risk_constraints)
    legacy_constraints.pop("approval_lineage")
    legacy_strategy = dict(legacy_constraints["strategy"])
    legacy_entry = dict(legacy_strategy["entry"])
    legacy_entry.pop("valuation_role")
    legacy_exit = dict(legacy_strategy["exit"])
    legacy_exit.pop("valuation_role")
    legacy_strategy["entry"] = legacy_entry
    legacy_strategy["exit"] = legacy_exit
    legacy_constraints["strategy"] = legacy_strategy
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(risk_constraints=legacy_constraints)
    )
    entered_at = datetime.now(UTC) - timedelta(days=holding_age_days)
    entry = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id=f"legacy-safety-entry-{holding_age_days}",
        broker_order_id=f"legacy-safety-order-{holding_age_days}",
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
        request_hash=str(holding_age_days).zfill(64),
        status="filled",
        submitted_at=entered_at,
        first_filled_at=entered_at,
        last_broker_event_at=entered_at,
    )
    session.add(entry)
    session.commit()
    session.expire_all()
    entry = session.get(PaperExecutionRecord, entry.id)
    assert entry is not None
    client = FakeExecutionClient()
    client.price = observed_price
    service = PaperExecutionService(
        session, _settings(autonomous=True), client, FakePortfolioSource()
    )
    service.submit_policy_exit = AsyncMock(return_value={"id": "legacy-safety-exit"})
    trading = AutonomousPaperTrading(session, _settings(autonomous=True), client, service)

    observation = trading._record_overdue_evidence_observation(entry)
    result = await trading._process_exit(entry, [], None)

    assert observation is not None
    assert observation.payload["decision"] == "review"
    assert observation.payload["trigger"] == "approval_contract_unassessable"
    assert observation.payload["observed"]["missing_fields"] == ["frozen_approval_lineage"]
    assert result is not None and result["reason"] == expected_reason
    service.submit_policy_exit.assert_awaited_once_with(entry.id, reason=expected_reason)


@pytest.mark.asyncio
async def test_missing_first_fill_clock_blocks_autonomous_exit(session: Session) -> None:
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
        policy=True,
    )
    entry = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id="missing-first-fill-entry",
        broker_order_id="missing-first-fill-order",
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
        request_hash="1" * 64,
        status="filled",
        submitted_at=datetime.now(UTC),
        last_broker_event_at=datetime.now(UTC),
    )
    session.add(entry)
    session.commit()
    client = FakeExecutionClient()
    service = PaperExecutionService(
        session, _settings(autonomous=True), client, FakePortfolioSource()
    )
    trading = AutonomousPaperTrading(session, _settings(autonomous=True), client, service)

    result = await trading._process_exit(entry, [], None)

    assert result is not None
    assert result["blocked"] == "paper position first fill time is unavailable"
    assert client.submit_count == 0


@pytest.mark.asyncio
async def test_sourced_split_rebases_frozen_price_terms_without_false_exit(
    session: Session,
) -> None:
    from sqlalchemy import update

    from quant_research.db.models import ApprovedTradeIntentRecord, FundamentalSnapshot, Security
    from quant_research.domain.research_schemas import PortfolioPositionInput
    from quant_research.services.paper_case_check_context import (
        build_execution_case_check,
        load_paper_case_check_context,
    )
    from quant_research.services.research_workflow import ResearchWorkflow
    from tests.share_basis_support import share_basis_metrics

    now = datetime.now(UTC)
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(as_of=now, nav=Decimal("100000"), cash=Decimal("100000")),
        policy=True,
        falsifiers=(
            {
                "id": "split_adjusted_downside",
                "statement": "Break below the underwritten downside.",
                "source": "portfolio_snapshot",
                "metric": "paper_mark_price",
                "operator": "lte",
                "threshold": "7.5",
                "action": "break",
            },
            {
                "id": "source_review",
                "statement": "Review a current source update.",
                "source": "research_lineage",
                "metric": "fundamental_snapshot_changed",
                "operator": "eq",
                "threshold": True,
                "action": "review",
            },
        ),
    )
    now = datetime.now(UTC)
    security = session.get(Security, intent.security_id)
    assert security is not None
    frozen_at = now - timedelta(days=2)
    frozen_ceiling = intent.entry_ceiling
    frozen_downside = intent.risk_constraints["strategy"]["exit"]["downside_review_price"]
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(price_timestamp=frozen_at)
    )
    approval = session.get(ResearchApproval, intent.approval_id)
    assert approval is not None
    research = session.get(ResearchSnapshot, approval.research_snapshot_id)
    assert research is not None
    research_payload = dict(research.payload)
    lineage = dict(research_payload["input_lineage"])
    lineage["market_data_as_of"] = frozen_at.isoformat()
    research_payload["input_lineage"] = lineage
    session.execute(
        update(ResearchSnapshot)
        .where(ResearchSnapshot.id == research.id)
        .values(payload=research_payload)
    )
    session.commit()
    session.refresh(intent)
    security.last_price = Decimal("4.50")
    security.market_data_as_of = now
    metrics = share_basis_metrics(now, price_as_of=now)
    coverage = metrics["share_actions_coverage"]
    coverage["observed_at"] = (now - timedelta(seconds=2)).isoformat()
    coverage["actions"] = [
        {
            "id": "split-2-for-1",
            "type": "forward_splits",
            "effective_date": (now - timedelta(days=1)).date().isoformat(),
            "process_date": (now - timedelta(days=1)).date().isoformat(),
            "new_rate": "2",
            "old_rate": "1",
            "source_reference": "fixture:corporate-actions#split-2-for-1",
            "retrieved_at": (now - timedelta(seconds=3)).isoformat(),
        }
    ]
    split_basis = FundamentalSnapshot(
        security_id=security.id,
        as_of=now,
        fiscal_period="split-current-basis",
        metrics=metrics,
        source_document_ids=["fixture:corporate-actions#split-2-for-1"],
        calculation_version="fixture.split-basis.v1",
    )
    session.add(split_basis)
    entry = _filled_entry(intent, "split-adjusted-exit")
    entry.first_filled_at = frozen_at
    entry.submitted_at = frozen_at
    session.add(entry)
    session.commit()
    ResearchWorkflow(session).ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=now,
            nav=Decimal("100000"),
            cash=Decimal("99910"),
            positions=(
                PortfolioPositionInput(
                    ticker="TEST", quantity=Decimal("20"), market_value=Decimal("90")
                ),
            ),
            source_metadata={
                "source": "alpaca_paper",
                "environment": "paper",
                "authoritative": True,
            },
        )
    )

    class Quote:
        async def get_latest_trade(self, symbol: str) -> dict[str, object]:
            return {"trade": {"p": "4.50", "t": now.isoformat()}}

    check = build_execution_case_check(entry, load_paper_case_check_context(session, [entry]))
    assert check is not None
    assert check["recommended_monitoring_decision"] != "break"
    assert check["price_basis"]["current_review"]["factor"] == "2"
    assert check["price_basis"]["paper_mark"]["factor"] == "2"
    assert check["downside_value_per_share"] == "3.5"
    assert check["entry_expectations"]["entry_price"] == "4.25"
    assert check["entry_expectations"]["filled_quantity"] == "20"
    falsifier = check["falsifiers"][0]
    assert falsifier["threshold"] == "3.75"
    assert falsifier["status"] == "not_triggered", falsifier
    assert (
        await AutonomousPaperTrading(
            session,
            _settings(autonomous=True),
            Quote(),
            PaperExecutionService(
                session, _settings(autonomous=True), Quote(), FakePortfolioSource()
            ),
        ).exit_reason(entry, now=now)
        is None
    )
    target_client = FakeExecutionClient()
    target_portfolio = FakePortfolioSource()
    target_portfolio.positions["TEST"] = Decimal("20")
    target_execution = PaperExecutionService(
        session, _settings(autonomous=True), target_client, target_portfolio
    )
    target_execution.set_control(
        action="enable",
        reason="Verify sourced split target conversion",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    target = await target_execution.ensure_policy_target_exit(entry.id)
    assert target["quantity"] == "20"
    assert target["limit_price"] == "7.00"
    assert intent.entry_ceiling == frozen_ceiling
    assert intent.risk_constraints["strategy"]["exit"]["downside_review_price"] == frozen_downside
    target_client.price = Decimal("4.50")
    target_client.quote_time = now
    protective = await target_execution.submit_policy_exit(
        entry.id, reason="downside_threshold_reached"
    )
    assert protective["quantity"] == "20"
    assert protective["side"] == "sell"

    # An unusable (incomplete) action ledger must withhold only price-based exits; it cannot
    # reinterpret the frozen $7 downside as a current-basis threshold. Only the
    # current ledger becomes unusable: the approval's financial authority stays intact.
    session.execute(
        update(FundamentalSnapshot)
        .where(FundamentalSnapshot.id == split_basis.id)
        .values(metrics={"share_actions_coverage": coverage | {"complete": False}})
    )
    session.commit()
    unknown_basis_check = build_execution_case_check(
        entry, load_paper_case_check_context(session, [entry])
    )
    assert unknown_basis_check is not None
    assert unknown_basis_check["recommended_monitoring_decision"] == "review"
    assert "price_basis_unavailable" in unknown_basis_check["reasons"]
    assert unknown_basis_check["falsifiers"][0]["status"] == "unknown"
    assert (
        await AutonomousPaperTrading(
            session,
            _settings(autonomous=True),
            Quote(),
            PaperExecutionService(
                session, _settings(autonomous=True), Quote(), FakePortfolioSource()
            ),
        ).exit_reason(entry, now=now)
        is None
    )
    session.refresh(intent)
    assert intent.entry_ceiling == frozen_ceiling
    assert intent.risk_constraints["strategy"]["exit"]["downside_review_price"] == frozen_downside


@pytest.mark.asyncio
async def test_sourced_cash_dividend_rebases_live_price_terms_without_false_exit(
    session: Session,
) -> None:
    """A known ordinary dividend changes valuation levels, never fill-cost units."""

    from quant_research.db.models import FundamentalSnapshot, Security
    from quant_research.domain.research_schemas import PortfolioPositionInput
    from quant_research.services.paper_case_check_context import (
        build_execution_case_check,
        load_paper_case_check_context,
    )
    from quant_research.services.research_workflow import ResearchWorkflow
    from tests.share_basis_support import share_basis_metrics

    now = datetime.now(UTC)
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(as_of=now, nav=Decimal("100000"), cash=Decimal("100000")),
        policy=True,
        falsifiers=(
            {
                "id": "cash_dividend_adjusted_downside",
                "statement": "Break below the underwritten downside.",
                "source": "portfolio_snapshot",
                "metric": "paper_mark_price",
                "operator": "lte",
                "threshold": "7",
                "action": "break",
            },
            {
                "id": "cash_dividend_source_review",
                "statement": "Review a current source update.",
                "source": "research_lineage",
                "metric": "fundamental_snapshot_changed",
                "operator": "eq",
                "threshold": True,
                "action": "review",
            },
        ),
    )
    frozen_at = now - timedelta(days=2)
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(price_timestamp=frozen_at)
    )
    approval = session.get(ResearchApproval, intent.approval_id)
    assert approval is not None
    research = session.get(ResearchSnapshot, approval.research_snapshot_id)
    assert research is not None
    research_payload = dict(research.payload)
    lineage = dict(research_payload["input_lineage"])
    lineage["market_data_as_of"] = frozen_at.isoformat()
    research_payload["input_lineage"] = lineage
    session.execute(
        update(ResearchSnapshot)
        .where(ResearchSnapshot.id == research.id)
        .values(payload=research_payload)
    )
    session.commit()
    session.refresh(intent)
    frozen_entry_ceiling = intent.entry_ceiling
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(maximum_notional=Decimal("500"))
    )
    session.commit()
    session.refresh(intent)

    current_at = datetime.now(UTC)
    security = session.get(Security, intent.security_id)
    assert security is not None
    security.last_price = Decimal("6.50")
    security.market_data_as_of = current_at
    metrics = share_basis_metrics(current_at, price_as_of=current_at)
    coverage = metrics["share_actions_coverage"]
    coverage["observed_at"] = (current_at - timedelta(seconds=2)).isoformat()
    coverage["actions"] = [
        {
            "id": "ordinary-usd-dividend",
            "type": "cash_dividends",
            "effective_date": (current_at - timedelta(days=1)).date().isoformat(),
            "process_date": (current_at - timedelta(days=1)).date().isoformat(),
            "retrieved_at": (current_at - timedelta(seconds=3)).isoformat(),
            "cash": "0.75",
            "currency": "USD",
            "source_reference": "fixture:corporate-actions#ordinary-usd-dividend",
        }
    ]
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=current_at,
            fiscal_period="cash-dividend-current-basis",
            metrics=metrics,
            source_document_ids=["fixture:corporate-actions#ordinary-usd-dividend"],
            calculation_version="fixture.cash-dividend-basis.v1",
        )
    )
    session.commit()

    entry_client = FakeExecutionClient()
    adjusted_entry_ceiling = frozen_entry_ceiling - Decimal("0.75")
    entry_client.price = adjusted_entry_ceiling
    entry_client.quote_time = current_at
    entry_source = FakePortfolioSource()
    entry_service = PaperExecutionService(
        session, _settings(autonomous=True), entry_client, entry_source
    )
    entry_service.set_control(
        action="enable",
        reason="Verify sourced cash-dividend entry conversion",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    submitted = await entry_service.submit_policy_entry(intent.id)
    assert Decimal(submitted["limit_price"]) == alpaca_limit_price(adjusted_entry_ceiling)
    broker_order = entry_client.orders[submitted["client_order_id"]]
    assert Decimal(broker_order["limit_price"]) == alpaca_limit_price(adjusted_entry_ceiling)

    entry = session.scalar(
        select(PaperExecutionRecord).where(
            PaperExecutionRecord.client_order_id == submitted["client_order_id"]
        )
    )
    assert entry is not None
    entry.quantity = Decimal("10")
    entry.limit_price = Decimal("8.50")
    entry.worst_case_notional = Decimal("85")
    entry.filled_quantity = Decimal("10")
    entry.filled_avg_price = Decimal("8.50")
    entry.broker_order_id = "cash-dividend-filled-entry"
    entry.first_filled_at = frozen_at
    entry.submitted_at = frozen_at
    entry.last_broker_event_at = frozen_at
    session.commit()

    holding_at = datetime.now(UTC)
    security.market_data_as_of = holding_at
    ResearchWorkflow(session).ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=holding_at,
            nav=Decimal("100000"),
            cash=Decimal("99935"),
            positions=(
                PortfolioPositionInput(
                    ticker="TEST", quantity=Decimal("10"), market_value=Decimal("65")
                ),
            ),
            source_metadata={
                "source": "alpaca_paper",
                "environment": "paper",
                "authoritative": True,
            },
        )
    )

    class Quote:
        async def get_latest_trade(self, symbol: str) -> dict[str, object]:
            return {"trade": {"p": "6.50", "t": holding_at.isoformat()}}

    check = build_execution_case_check(entry, load_paper_case_check_context(session, [entry]))
    assert check is not None
    assert check["recommended_monitoring_decision"] != "break", check
    assert check["price_basis"]["current_review"]["cash_offset"] == "0.75"
    assert check["downside_value_per_share"] == "6.25"
    falsifier = check["falsifiers"][0]
    assert falsifier["threshold"] == "6.25"
    assert falsifier["status"] == "not_triggered"
    trading = AutonomousPaperTrading(
        session,
        _settings(autonomous=True),
        Quote(),
        PaperExecutionService(session, _settings(autonomous=True), Quote(), FakePortfolioSource()),
    )
    assert await trading.exit_reason(entry, now=holding_at) is None

    target_client = FakeExecutionClient()
    target_source = FakePortfolioSource()
    target_source.positions["TEST"] = Decimal("10")
    target_service = PaperExecutionService(
        session, _settings(autonomous=True), target_client, target_source
    )
    target_service.set_control(
        action="enable",
        reason="Verify sourced cash-dividend target conversion",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    target = await target_service.ensure_policy_target_exit(entry.id)
    assert Decimal(target["limit_price"]) == Decimal("13.25")
    assert intent.entry_ceiling == frozen_entry_ceiling
    assert intent.risk_constraints["strategy"]["exit"]["downside_review_price"] == "7"

    stale_target = session.scalar(
        select(PaperExecutionRecord).where(
            PaperExecutionRecord.client_order_id == target["client_order_id"]
        )
    )
    assert stale_target is not None
    stale_target.limit_price = Decimal("14")
    session.commit()
    replacement = await target_service.ensure_policy_target_exit(entry.id)
    assert replacement["id"] != target["id"]
    assert Decimal(replacement["limit_price"]) == Decimal("13.25")
    assert target_client.cancel_count == 1

    invalid_at = datetime.now(UTC)
    invalid_metrics = share_basis_metrics(invalid_at, price_as_of=invalid_at)
    invalid_coverage = invalid_metrics["share_actions_coverage"]
    invalid_coverage["observed_at"] = (invalid_at - timedelta(seconds=2)).isoformat()
    invalid_coverage["actions"] = [
        coverage["actions"][0]
        | {
            "currency": "EUR",
            "retrieved_at": (invalid_at - timedelta(seconds=3)).isoformat(),
        }
    ]
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=invalid_at,
            fiscal_period="cash-dividend-invalid-currency",
            metrics=invalid_metrics,
            source_document_ids=["fixture:corporate-actions#ordinary-usd-dividend"],
            calculation_version="fixture.cash-dividend-invalid-currency.v1",
        )
    )
    session.commit()
    with pytest.raises(PaperExecutionError, match="cash_action:unproven_or_invalid"):
        await target_service.ensure_policy_target_exit(entry.id)
    session.refresh(stale_target)
    replacement_record = session.get(PaperExecutionRecord, replacement["id"])
    assert replacement_record is not None
    session.refresh(replacement_record)
    assert replacement_record.status == "canceled"
    assert target_client.cancel_count == 2
