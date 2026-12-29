from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from sqlalchemy import select

from quant_research.db.models import PaperExecutionEvent, PortfolioSnapshot
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.paper_position_reviews import PaperPositionReviewService
from tests.paper_execution_support import FakeExecutionClient, FakePortfolioSource, _settings
from tests.test_automatic_position_reviews import _fixture
from tests.test_paper_execution_policy import _held_review_fixture
from tests.trade_ready_support import _fixture_store


async def test_blocked_research_still_observes_terminal_held_account(session, monkeypatch):
    _, _, entry, portfolio = await _held_review_fixture(session)
    assert entry.status == "filled"
    client = FakeExecutionClient()
    service = AutonomousPaperService(
        session, _settings(autonomous=True), client, portfolio, object_store=_fixture_store(session)
    )
    read = AsyncMock(wraps=portfolio.get_snapshot)
    monkeypatch.setattr(portfolio, "get_snapshot", read)
    monkeypatch.setattr(
        service.research,
        "daily_research_gate",
        lambda: {"status": "blocked", "reason": "upstream research running"},
    )
    prepare = AsyncMock(side_effect=AssertionError("blocked research must not prepare"))
    approve = Mock(side_effect=AssertionError("blocked research must not approve"))
    monkeypatch.setattr(service.research, "prepare_candidates", prepare)
    monkeypatch.setattr(service.research, "approve_ready_candidates", approve)
    service.execution.set_control(
        action="enable",
        reason="fixture",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    monkeypatch.setattr(service.trading, "process_exits", AsyncMock(return_value=[]))
    before = datetime.now(UTC)

    result = await service.run_cycle()

    read.assert_awaited_once()
    latest = session.scalar(select(PortfolioSnapshot).order_by(PortfolioSnapshot.as_of.desc()))
    assert latest.as_of.replace(tzinfo=UTC) >= before
    assert result["research_gate"]["status"] == "blocked"
    assert result["entries"] == result["approved"] == result["position_reviews"] == []
    assert result["entry_queue"] is None
    assert client.submit_count == client.cancel_count == 0
    prepare.assert_not_called()
    approve.assert_not_called()


async def test_held_preparation_passes_exact_entry_and_research_to_policy(session):
    candidate, _, entry, portfolio = await _held_review_fixture(session)
    candidate.expires_at = datetime.now(UTC) + timedelta(days=3)
    session.commit()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        portfolio,
        object_store=_fixture_store(session),
    )
    prepared = await service.research.prepare_candidates()
    item = prepared["review_prepared"][0]
    assert item["entry_execution_id"] == str(entry.id)
    reviewed, blocked = service.research.review_prepared_positions([item])
    assert blocked == []
    assert reviewed[0]["review"]["outcome"] == "keep"
    event = session.scalar(
        select(PaperExecutionEvent).where(
            PaperExecutionEvent.event_type == "position_review_decision"
        )
    )
    assert event.payload["policy_research_snapshot_id"] == item["research_snapshot_id"]


async def test_cycle_reviews_after_reconciliation_before_exits_without_manual_reviewer(
    session, monkeypatch
):
    entry, research = _fixture(session)
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    item = {"entry_execution_id": str(entry.id), "research_snapshot_id": str(research.id)}
    order = []

    async def reconcile(*args):
        assert (
            session.scalar(
                select(PaperExecutionEvent.id).where(
                    PaperExecutionEvent.event_type == "position_review_decision"
                )
            )
            is None
        )
        order.append("reconcile")
        return {}, None

    async def exits():
        event = session.scalar(
            select(PaperExecutionEvent).where(
                PaperExecutionEvent.event_type == "position_review_decision"
            )
        )
        assert event.payload["reviewer_mode"] == "autonomous_policy"
        order.append("exits")
        return []

    monkeypatch.setattr(service.research, "daily_research_gate", lambda: {"status": "complete"})
    monkeypatch.setattr(
        service.research, "prepare_candidates", AsyncMock(return_value={"review_prepared": [item]})
    )
    monkeypatch.setattr(service, "_reconcile_cycle", reconcile)
    monkeypatch.setattr(service.research, "approve_ready_candidates", Mock(return_value=([], [])))
    monkeypatch.setattr(service.trading, "process_exits", exits)
    monkeypatch.setattr(service.entry_queue, "publish", AsyncMock(return_value=None))
    result = await service.run_cycle()
    assert order == ["reconcile", "exits"]
    assert result["position_reviews"][0]["review"]["current"] is True
    assert result["position_review_blocks"] == []


@pytest.mark.parametrize(
    "block",
    [
        "research",
        "emergency_stopped",
        "locked_after_reconciliation_failure",
        "deferred_connectivity",
    ],
)
async def test_cycle_never_reviews_when_research_or_reconciliation_blocks(
    session, monkeypatch, block
):
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    review = Mock(side_effect=AssertionError("review must not run"))
    monkeypatch.setattr(service.research, "review_prepared_positions", review)
    monkeypatch.setattr(
        service.research,
        "daily_research_gate",
        lambda: {"status": "blocked" if block == "research" else "complete", "reason": "not ready"},
    )
    monkeypatch.setattr(
        service.research,
        "prepare_candidates",
        AsyncMock(return_value={"review_prepared": [{"entry_execution_id": "not-called"}]}),
    )
    monkeypatch.setattr(
        service,
        "_reconcile_cycle",
        AsyncMock(return_value=({}, None if block == "research" else {"status": block})),
    )
    monkeypatch.setattr(service.trading, "process_exits", AsyncMock(return_value=[]))
    await service.run_cycle()
    review.assert_not_called()


def test_policy_issuer_restriction_does_not_call_writer(session, monkeypatch):
    entry, research = _fixture(session)
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    write = Mock(side_effect=AssertionError("ineligible issuer must not reach writer"))
    monkeypatch.setattr(PaperPositionReviewService, "review_automatically", write)
    reviewed, blocked = service.research.review_prepared_positions(
        [{"entry_execution_id": str(entry.id), "research_snapshot_id": str(research.id)}],
        allowed_security_ids=set(),
    )
    assert reviewed == []
    assert blocked[0]["reason"] == "issuer research is not currently eligible"
    write.assert_not_called()


def test_policy_one_failed_position_does_not_suppress_next_review(session):
    entry, research = _fixture(session)
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    good = {"entry_execution_id": str(entry.id), "research_snapshot_id": str(research.id)}
    reviewed, blocked = service.research.review_prepared_positions(
        [{**good, "research_snapshot_id": str(UUID(int=0))}, good]
    )
    assert len(blocked) == 1
    assert "latest prepared research" in blocked[0]["reason"]
    assert reviewed[0]["review"]["current"] is True


async def test_partial_gate_passes_same_issuer_scope_into_review(session, monkeypatch):
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    identity = UUID(int=7)
    prepared = [
        {"entry_execution_id": "prepared-entry", "research_snapshot_id": "prepared-research"}
    ]
    review = Mock(return_value=([], []))
    monkeypatch.setattr(
        service.research,
        "daily_research_gate",
        lambda: {"status": "partial", "eligible_security_ids": [str(identity)]},
    )
    monkeypatch.setattr(
        service.research,
        "prepare_candidates",
        AsyncMock(return_value={"review_prepared": prepared}),
    )
    monkeypatch.setattr(service, "_reconcile_cycle", AsyncMock(return_value=({}, None)))
    monkeypatch.setattr(service.research, "review_prepared_positions", review)
    monkeypatch.setattr(service.research, "approve_ready_candidates", Mock(return_value=([], [])))
    monkeypatch.setattr(service.trading, "process_exits", AsyncMock(return_value=[]))
    monkeypatch.setattr(service.entry_queue, "publish", AsyncMock(return_value=None))
    await service.run_cycle()
    review.assert_called_once_with(prepared, allowed_security_ids={identity})


async def test_full_fake_broker_cycle_reviews_and_replays_without_duplicate_orders(session):
    candidate, _, entry, portfolio = await _held_review_fixture(session)
    candidate.expires_at = datetime.now(UTC) + timedelta(days=3)
    session.commit()
    client = FakeExecutionClient()
    service = AutonomousPaperService(
        session, _settings(autonomous=True), client, portfolio, object_store=_fixture_store(session)
    )
    service.execution.set_control(
        action="enable",
        reason="Enable isolated fake-broker automatic review integration test",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    first = await service.run_cycle()
    second = await service.run_cycle()
    assert first["status"] == second["status"] == "completed"
    assert first["position_review_blocks"] == second["position_review_blocks"] == []
    review = first["position_reviews"][0]["review"]
    assert review["current"] is True
    assert second["position_reviews"][0]["review"]["event_id"] == review["event_id"]
    events = list(
        session.scalars(
            select(PaperExecutionEvent).where(
                PaperExecutionEvent.execution_id == entry.id,
                PaperExecutionEvent.event_type == "position_review_decision",
            )
        )
    )
    assert len(events) == 1
    # The unchanged exit policy establishes one resting target for the held position.
    assert first["exits"][0]["reason"] == "base_value_target_resting_limit"
    assert second["exits"] == []
    assert client.submit_count == 1
    assert client.cancel_count == 0
    assert first["entries"] == second["entries"] == []
