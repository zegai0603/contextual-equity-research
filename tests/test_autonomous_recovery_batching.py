from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, update
from sqlalchemy.orm import Session

from quant_research.db.models import ApprovedTradeIntentRecord
from quant_research.domain.enums import CandidateStatus
from quant_research.services.autonomous_paper import AutonomousPaperService
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _add_test_security,
    _daily_queue_candidate,
    _settings,
)
from tests.trade_ready_support import _fixture_store


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_count", [1, 3])
async def test_policy_recovery_select_count_is_constant(
    session: Session, candidate_count: int
) -> None:
    tickers = ["TEST", *(f"BATCH{index}" for index in range(1, candidate_count))]
    for ticker in tickers[1:]:
        _add_test_security(session, ticker)
    candidates = [_daily_queue_candidate(session, ticker) for ticker in tickers]
    ordering_anchor = datetime(2026, 8, 16, tzinfo=UTC)
    for index, candidate in enumerate(candidates):
        candidate.created_at = ordering_anchor + timedelta(microseconds=index)
    session.commit()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        workflow_run_id="bounded-recovery-run",
        object_store=_fixture_store(session),
    )
    preparation = await service.research.prepare_candidates()
    approved, blocked = service.research.approve_ready_candidates()
    assert len(preparation["prepared"]) == candidate_count
    assert len(approved) == candidate_count
    assert blocked == []

    now = datetime.now(UTC)
    session.execute(update(ApprovedTradeIntentRecord).values(expires_at=now - timedelta(minutes=1)))
    session.commit()

    select_count = 0

    def count_selects(*statement: object) -> None:
        nonlocal select_count
        if str(statement[2]).lstrip().upper().startswith("SELECT"):
            select_count += 1

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", count_selects)
    try:
        recovered = service.recovery.recover_policy_candidates(now)
    finally:
        event.remove(bind, "before_cursor_execute", count_selects)

    assert select_count == 7
    assert [item["candidate_id"] for item in recovered] == [
        str(candidate.id) for candidate in candidates
    ]
    assert {item["status"] for item in recovered} == {CandidateStatus.VALUATION_READY.value}
    assert {item["reason"] for item in recovered} == {"policy_intent_no_longer_executable"}
