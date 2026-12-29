from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    PaperExecutionRecord,
    PriceBar,
    Security,
)
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.market_calendar import (
    is_us_equity_session,
    latest_completed_us_equity_session,
)
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _add_test_security,
    _daily_queue_candidate,
    _settings,
)
from tests.trade_ready_support import _fixture_store


def _add_priority_history(session: Session, security: Security) -> None:
    day = latest_completed_us_equity_session()
    sessions: list[datetime] = []
    while len(sessions) < 21:
        if is_us_equity_session(day):
            sessions.append(datetime(day.year, day.month, day.day, 20, tzinfo=UTC))
        day -= timedelta(days=1)
    sessions.reverse()
    close = Decimal("10")
    for index, timestamp in enumerate(sessions):
        close *= Decimal("1.01") if index % 2 else Decimal("0.99")
        session.add(
            PriceBar(
                security_id=security.id,
                timestamp=timestamp,
                open=close,
                high=close,
                low=close,
                close=close,
                volume=1_000_000,
                feed="iex",
                delay_seconds=0,
            )
        )
    session.commit()


@pytest.mark.asyncio
async def test_quote_change_during_final_preflight_skips_to_next_candidate(
    session: Session,
) -> None:
    _daily_queue_candidate(session)
    _add_test_security(session, "NEXTQ")
    _daily_queue_candidate(session, "NEXTQ")
    portfolio_source = FakePortfolioSource()

    class SequencedQuoteClient(FakeExecutionClient):
        def __init__(self) -> None:
            super().__init__()
            self.quote_calls: dict[str, int] = {}

        async def get_latest_trade(self, symbol: str) -> dict[str, Any]:
            call = self.quote_calls.get(symbol, 0)
            self.quote_calls[symbol] = call + 1
            price = Decimal("100") if symbol == "TEST" and call > 0 else Decimal("8.50")
            return {"trade": {"p": str(price), "t": self.quote_time.isoformat()}}

    client = SequencedQuoteClient()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    )
    service.execution.set_control(
        action="enable",
        reason="Verify final quote revalidation",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    result = await service.run_cycle()

    assert len(result["entries"]) == 2
    assert "entry ceiling" in result["entries"][0]["blocked"]
    assert result["entries"][1].get("execution_id")
    execution = session.scalar(select(PaperExecutionRecord))
    assert execution is not None and execution.symbol == "NEXTQ"


@pytest.mark.asyncio
async def test_downside_breached_entry_is_cycle_blocked(session: Session) -> None:
    _daily_queue_candidate(session)
    client = FakeExecutionClient()
    client.price = Decimal("0.01")
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    service.execution.set_control(
        action="enable",
        reason="Verify downside entry rejection",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    result = await service.run_cycle()

    assert result["entry_queue"]["items"][0]["blocker"] == ("downside_threshold_breached")
    assert "downside threshold" in result["entries"][0]["blocked"]
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 0


@pytest.mark.asyncio
async def test_realization_velocity_can_beat_fifo(session: Session) -> None:
    _daily_queue_candidate(session)
    fast_security = _add_test_security(session, "FAST")
    _daily_queue_candidate(session, "FAST")
    client = FakeExecutionClient()
    portfolio_source = FakePortfolioSource()
    approval_service = AutonomousPaperService(
        session,
        _settings(autonomous=True).model_copy(update={"autonomous_paper_max_entries_per_cycle": 0}),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    )
    approval_service.execution.set_control(
        action="enable",
        reason="Create approved queue before histories arrive",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    first_cycle = await approval_service.run_cycle()
    assert len(first_cycle["approved"]) == 2

    intents = list(
        session.scalars(
            select(ApprovedTradeIntentRecord).order_by(ApprovedTradeIntentRecord.created_at)
        )
    )
    assert len(intents) == 2
    first_intent, fast_intent = intents
    first_security = session.get(Security, first_intent.security_id)
    assert first_security is not None and fast_intent.security_id == fast_security.id
    _add_priority_history(session, first_security)
    _add_priority_history(session, fast_security)
    first_exit = first_intent.risk_constraints["strategy"]["exit"]
    first_downside = Decimal(first_exit["downside_review_price"])
    first_quote = first_downside + (first_intent.entry_ceiling - first_downside) / 4
    fast_quote = fast_intent.entry_ceiling
    client.prices = {first_security.ticker: first_quote, fast_security.ticker: fast_quote}

    cycle = await AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        portfolio_source,
        object_store=_fixture_store(session),
    ).run_cycle()

    ranked = cycle["entry_queue"]["items"]
    assert ranked[0]["ticker"] == "FAST"
    assert ranked[0]["fifo_rank"] == 2
    assert ranked[0]["state"] == "accelerated"
    execution = session.scalar(select(PaperExecutionRecord))
    assert execution is not None and execution.symbol == "FAST"


@pytest.mark.asyncio
async def test_multiple_entry_limit_applies_after_ranking(session: Session) -> None:
    _daily_queue_candidate(session)
    for ticker in ("TWO", "THREE"):
        _add_test_security(session, ticker)
        _daily_queue_candidate(session, ticker)
    settings = _settings(autonomous=True).model_copy(
        update={"autonomous_paper_max_entries_per_cycle": 2}
    )
    client = FakeExecutionClient()
    service = AutonomousPaperService(
        session, settings, client, FakePortfolioSource(), object_store=_fixture_store(session)
    )
    service.execution.set_control(
        action="enable",
        reason="Verify ranked entry cap",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    result = await service.run_cycle()

    assert len([item for item in result["entries"] if item.get("execution_id")]) == 2
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 2
    assert client.submit_count == 2
