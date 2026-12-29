from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from quant_research.db.models import PaperExecutionRecord
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.paper_execution import RESTING_TARGET_REASON
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _approved_intent,
    _settings,
)
from tests.trade_ready_support import _fixture_store


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_count", [1, 3])
async def test_exit_history_select_count_is_constant(
    session: Session,
    entry_count: int,
) -> None:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(
        session,
        await portfolio_source.get_snapshot(),
        policy=True,
    )
    intent_id = intent.id
    for attempt_number in range(1, entry_count + 1):
        session.add(
            PaperExecutionRecord(
                trade_intent_id=intent_id,
                client_order_id=f"batched-buy-{attempt_number}",
                symbol="TEST",
                side="buy",
                submission_mode="autonomous_policy",
                attempt_number=attempt_number,
                baseline_quantity=Decimal("1"),
                quantity=Decimal("1"),
                limit_price=Decimal("8.50"),
                worst_case_notional=Decimal("8.50"),
                filled_quantity=Decimal("1"),
                filled_avg_price=Decimal("8.50"),
                request_hash=f"buy-{attempt_number}",
                status="filled",
            )
        )
    session.add(
        PaperExecutionRecord(
            trade_intent_id=intent_id,
            client_order_id="batched-sell",
            symbol="TEST",
            side="sell",
            submission_mode="autonomous_policy",
            policy_reason=RESTING_TARGET_REASON,
            attempt_number=1,
            baseline_quantity=Decimal(entry_count),
            quantity=Decimal(entry_count),
            limit_price=Decimal("10"),
            worst_case_notional=Decimal(entry_count) * Decimal("10"),
            filled_quantity=Decimal(entry_count),
            filled_avg_price=Decimal("10"),
            request_hash="sell",
            status="filled",
        )
    )
    session.commit()

    select_count = 0

    def count_selects(*statement: object) -> None:
        nonlocal select_count
        if str(statement[2]).lstrip().upper().startswith("SELECT"):
            select_count += 1

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", count_selects)
    try:
        actions = await AutonomousPaperService(
            session,
            _settings(autonomous=True),
            FakeExecutionClient(),
            portfolio_source,
            object_store=_fixture_store(session),
        ).trading.process_exits()
    finally:
        event.remove(bind, "before_cursor_execute", count_selects)

    assert actions == []
    assert select_count == 2
