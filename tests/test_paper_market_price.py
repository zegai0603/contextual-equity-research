from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import respx
from httpx import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.alpaca import AlpacaPaperExecutionClient
from quant_research.db.models import PaperExecutionEvent, PaperExecutionRecord
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.entry_priority import quote_observation
from quant_research.services.paper_execution import PaperExecutionError, PaperExecutionService
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _approved_intent,
    _daily_queue_candidate,
    _settings,
)
from tests.trade_ready_support import _fixture_store


async def _enabled_service(
    session: Session,
) -> tuple[PaperExecutionService, FakeExecutionClient, FakePortfolioSource, Any]:
    portfolio = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(autonomous=True), client, portfolio)
    service.set_control(
        action="enable",
        reason="Verify paper-market price selection",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    return service, client, portfolio, intent


def _stale_trade(client: FakeExecutionClient) -> None:
    client.quote_time = datetime.now(UTC) - timedelta(minutes=10)
    client.book_time = datetime.now(UTC)


def _pending_audit(session: Session, client_order_id: str) -> dict[str, Any]:
    event = session.scalar(
        select(PaperExecutionEvent)
        .join(PaperExecutionRecord, PaperExecutionRecord.id == PaperExecutionEvent.execution_id)
        .where(
            PaperExecutionEvent.event_type == "policy_submission_pending",
            PaperExecutionRecord.client_order_id == client_order_id,
        )
    )
    assert event is not None
    return event.payload


async def test_fresh_trade_prices_entry_without_reading_the_quote(session: Session) -> None:
    service, client, _, intent = await _enabled_service(session)

    execution = await service.submit_policy_entry(intent.id)

    assert execution["status"] == "accepted"
    assert client.book_read_count == 0
    market = _pending_audit(session, execution["client_order_id"])["market_price"]
    assert market["source"] == "trade"
    assert market["price"] == "8.75"
    assert market["bid"] is None and market["ask"] is None


async def test_stale_trade_buys_from_the_ask_of_a_fresh_tight_quote(session: Session) -> None:
    service, client, _, intent = await _enabled_service(session)
    _stale_trade(client)
    client.book_bid = Decimal("8.70")
    client.book_ask = Decimal("8.74")

    execution = await service.submit_policy_entry(intent.id)

    assert execution["status"] == "accepted"
    assert client.book_read_count == 1
    market = _pending_audit(session, execution["client_order_id"])["market_price"]
    assert market["source"] == "quote"
    assert market["side"] == "buy"
    assert market["price"] == "8.74"
    assert (market["bid"], market["ask"]) == ("8.70", "8.74")
    assert market["as_of"] == client.book_time.isoformat()
    assert market["trade_as_of"] == client.quote_time.isoformat()


@pytest.mark.parametrize(
    "bid,ask,book_age,reason",
    [
        ("8.50", "8.90", timedelta(0), "wide_quote_spread"),
        ("8.70", "8.74", timedelta(minutes=5), "stale_quote"),
        ("8.74", "8.70", timedelta(0), "crossed_or_zero_quote"),
        ("8.72", "8.72", timedelta(0), "crossed_or_zero_quote"),
        ("0", "8.74", timedelta(0), "crossed_or_zero_quote"),
        ("8.70", "8.74", -timedelta(minutes=1), "future_dated_quote"),
    ],
)
async def test_stale_trade_without_a_qualifying_quote_fails_closed(
    session: Session, bid: str, ask: str, book_age: timedelta, reason: str
) -> None:
    service, client, _, intent = await _enabled_service(session)
    _stale_trade(client)
    client.book_time = datetime.now(UTC) - book_age
    client.book_bid = Decimal(bid)
    client.book_ask = Decimal(ask)

    with pytest.raises(PaperExecutionError, match="stale or future-dated") as error:
        await service.submit_policy_entry(intent.id)

    assert reason in str(error.value)
    assert client.submit_count == 0


async def test_future_dated_trade_never_falls_back_to_the_quote(session: Session) -> None:
    service, client, _, intent = await _enabled_service(session)
    client.quote_time = datetime.now(UTC) + timedelta(minutes=1)
    client.book_time = datetime.now(UTC)

    with pytest.raises(PaperExecutionError, match="stale or future-dated.*future_dated_trade"):
        await service.submit_policy_entry(intent.id)

    assert client.book_read_count == 0
    assert client.submit_count == 0


async def test_quote_ask_above_the_ceiling_is_blocked_by_the_ceiling(session: Session) -> None:
    service, client, _, intent = await _enabled_service(session)
    _stale_trade(client)
    ceiling = intent.entry_ceiling
    # The stale trade would pass; the conservative ask is above the approved ceiling.
    client.price = ceiling - Decimal("0.05")
    client.book_bid = ceiling - Decimal("0.02")
    client.book_ask = ceiling + Decimal("0.02")

    with pytest.raises(PaperExecutionError, match="above the approved entry ceiling"):
        await service.submit_policy_entry(intent.id)

    assert client.submit_count == 0


async def test_policy_exit_prices_its_collar_from_the_bid(session: Session) -> None:
    service, client, portfolio, intent = await _enabled_service(session)
    entry = await service.submit_policy_entry(intent.id)
    client.orders[entry["client_order_id"]].update(
        status="filled",
        filled_qty=entry["quantity"],
        filled_avg_price="8.75",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio.positions["TEST"] = Decimal(entry["quantity"])
    await service.reconcile()
    _stale_trade(client)
    client.book_bid = Decimal("8.70")
    client.book_ask = Decimal("8.74")

    exit_payload = await service.submit_policy_exit(
        entry["id"], reason="downside_threshold_reached"
    )

    # 8.70 bid less the 2% exit collar.
    assert Decimal(exit_payload["limit_price"]) == Decimal("8.53")
    audit = _pending_audit(session, exit_payload["client_order_id"])
    assert audit["observed_price"] == "8.70"
    assert audit["market_price"]["source"] == "quote"
    assert audit["market_price"]["side"] == "sell"
    assert audit["market_price"]["price"] == "8.70"


async def test_policy_exit_fails_closed_without_a_qualifying_quote(session: Session) -> None:
    service, client, portfolio, intent = await _enabled_service(session)
    entry = await service.submit_policy_entry(intent.id)
    client.orders[entry["client_order_id"]].update(
        status="filled",
        filled_qty=entry["quantity"],
        filled_avg_price="8.75",
        updated_at=datetime.now(UTC).isoformat(),
    )
    portfolio.positions["TEST"] = Decimal(entry["quantity"])
    await service.reconcile()
    client.quote_time = datetime.now(UTC) - timedelta(minutes=10)

    with pytest.raises(PaperExecutionError, match="stale or future-dated.*stale_quote"):
        await service.submit_policy_exit(entry["id"], reason="downside_threshold_reached")


def _queue_observation(book: dict[str, Any] | BaseException | None, *, trade_age: int = 600):
    now = datetime.now(UTC)
    return quote_observation(
        {"trade": {"p": "8.75", "t": (now - timedelta(seconds=trade_age)).isoformat()}},
        generated_at=now,
        entry_ceiling=Decimal("9.00"),
        downside_value=None,
        maximum_age_seconds=120,
        raw_book=book,
        maximum_spread_fraction=0.02,
    )


def _book(bid: str, ask: str, age: int = 0) -> dict[str, Any]:
    at = datetime.now(UTC) - timedelta(seconds=age)
    return {"quote": {"bp": bid, "ap": ask, "t": at.isoformat().replace("+00:00", "Z")}}


def test_entry_queue_uses_the_quote_ask_and_records_the_source() -> None:
    observation = _queue_observation(_book("8.80", "8.82"))

    assert observation.blocker is None
    assert observation.price == Decimal("8.82")
    assert observation.market_price is not None
    assert observation.market_price["source"] == "quote"
    assert observation.market_price["trade_price"] == "8.75"


def test_entry_queue_ask_above_ceiling_is_blocked() -> None:
    assert _queue_observation(_book("8.99", "9.01")).blocker == "above_entry_ceiling"


@pytest.mark.parametrize(
    "book,reason,trade_age",
    [
        (lambda: None, None, 600),
        (lambda: _book("8.00", "8.82"), "wide_quote_spread", 600),
        (lambda: _book("8.80", "8.82", age=300), "stale_quote", 600),
        (lambda: _book("0", "8.82"), "crossed_or_zero_quote", 600),
        (lambda: _book("8.80", "8.82", age=-60), "future_dated_quote", 600),
        (lambda: {"quote": {}}, "quote_unavailable:KeyError", 600),
        (lambda: [], "quote_unavailable:AttributeError", 600),
        (lambda: TimeoutError("quote timed out"), "quote_unavailable:TimeoutError", 600),
        (lambda: _book("8.80", "8.82"), "future_dated_trade", -60),
    ],
)
def test_entry_queue_keeps_the_stale_code_without_a_qualifying_quote(
    book: Any, reason: str | None, trade_age: int
) -> None:
    observation = _queue_observation(book(), trade_age=trade_age)

    assert observation.blocker == "stale_or_future_quote"
    assert observation.quote_fallback_rejection == reason
    assert observation.market_price is None


def test_entry_queue_fresh_trade_ignores_the_quote() -> None:
    observation = _queue_observation(_book("8.00", "8.82"), trade_age=10)

    assert observation.blocker is None
    assert observation.price == Decimal("8.75")
    assert observation.market_price is not None
    assert observation.market_price["source"] == "trade"


@pytest.mark.parametrize("tight", [True, False])
async def test_recurring_cycle_enters_on_a_tight_quote_and_blocks_on_a_wide_one(
    session: Session, tight: bool
) -> None:
    _daily_queue_candidate(session)
    client = FakeExecutionClient()
    _stale_trade(client)
    client.book_bid = Decimal("8.70") if tight else Decimal("8.00")
    client.book_ask = Decimal("8.74")
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    service.execution.set_control(
        action="enable",
        reason="Verify quote fallback in the recurring cycle",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    result = await service.run_cycle()

    item = result["entry_queue"]["items"][0]
    if tight:
        assert item["blocker"] is None
        assert item["observed_quote"] == "8.74"
        assert item["market_price"]["source"] == "quote"
        assert result["entries"][0].get("execution_id")
    else:
        assert item["blocker"] == "stale_or_future_quote"
        assert item["quote_fallback_rejection"] == "wide_quote_spread"
        assert "stale or future-dated" in result["entries"][0]["blocked"]
        assert "wide_quote_spread" in result["entries"][0]["blocked"]
        assert client.submit_count == 0


@respx.mock
async def test_alpaca_latest_quote_reads_the_iex_feed() -> None:
    route = respx.get("https://data.alpaca.markets/v2/stocks/WGO/quotes/latest").mock(
        return_value=Response(200, json={"symbol": "WGO", "quote": {"bp": 24.6, "ap": 24.62}})
    )
    client = AlpacaPaperExecutionClient("key", "secret", retry_attempts=1)
    try:
        payload = await client.get_latest_quote("WGO")
    finally:
        await client.close()

    assert payload["quote"]["ap"] == 24.62
    assert route.calls.last.request.url.params["feed"] == "iex"
