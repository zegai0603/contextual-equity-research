from __future__ import annotations

from datetime import date
from typing import Any

import httpx
import pytest
import respx

from quant_research.adapters import alpaca
from quant_research.adapters.market_data_validation import MarketDataValidationError
from quant_research.orchestration.fundamental_assets import fetch_share_action_coverage
from quant_research.storage import MemoryObjectStore

URL = "https://data.alpaca.markets/v1/corporate-actions"
START = date(2024, 9, 8)
END = date(2026, 9, 8)


def _cash_dividend(action_id: str) -> dict[str, str]:
    return {
        "id": action_id,
        "symbol": "TEST",
        "process_date": "2025-06-30",
        "ex_date": "2025-07-01",
        "rate": "0.25",
        "currency": "USD",
    }


@respx.mock
async def test_two_year_coverage_can_exceed_old_hundred_page_and_row_limits() -> None:
    def page(request: httpx.Request) -> httpx.Response:
        assert request.url.params["start"] == START.isoformat()
        assert request.url.params["end"] == END.isoformat()
        assert request.url.params["limit"] == "1000"
        assert request.url.params["data_quality"] == "complete"
        index = int(request.url.params.get("page_token", "0"))
        return httpx.Response(
            200,
            json={
                "corporate_actions": {
                    "cash_dividends": [_cash_dividend(f"{index}:{row}") for row in range(1000)]
                },
                "next_page_token": str(index + 1) if index < 100 else None,
            },
        )

    route = respx.get(URL).mock(side_effect=page)
    source = alpaca.AlpacaMarketDataSource("test", "test")
    source.client._interval = 0
    try:
        coverage, actions = await fetch_share_action_coverage(
            source, MemoryObjectStore(), start=START, end=END
        )
    finally:
        await source.client.close()
    assert route.call_count == 101
    assert coverage["complete"] is True
    assert len(actions["TEST"]) == 101_000
    assert actions["TEST"][0]["id"] == "0:0"
    assert actions["TEST"][-1]["id"] == "100:999"


@respx.mock
async def test_corporate_action_download_still_stops_at_five_hundred_pages() -> None:
    def unending_page(request: httpx.Request) -> httpx.Response:
        index = int(request.url.params.get("page_token", "0"))
        return httpx.Response(
            200, json={"corporate_actions": {}, "next_page_token": str(index + 1)}
        )

    route = respx.get(URL).mock(side_effect=unending_page)
    source = alpaca.AlpacaMarketDataSource("test", "test")
    source.client._interval = 0
    try:
        with pytest.raises(MarketDataValidationError, match="exceeded the page budget"):
            await source.get_corporate_actions(START, END)
    finally:
        await source.client.close()
    assert route.call_count == 500
    assert alpaca.MAX_ALPACA_CORPORATE_ACTIONS == 500_000


@respx.mock
async def test_corporate_action_row_budget_still_rejects_partial_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(alpaca, "MAX_ALPACA_CORPORATE_ACTIONS", 2)
    route = respx.get(URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "corporate_actions": {
                    "cash_dividends": [_cash_dividend(str(index)) for index in range(3)]
                }
            },
        )
    )
    source = alpaca.AlpacaMarketDataSource("test", "test")
    store = MemoryObjectStore()
    try:
        with pytest.raises(MarketDataValidationError, match="exceeded the row budget"):
            await fetch_share_action_coverage(source, store, start=START, end=END)
    finally:
        await source.client.close()
    assert route.call_count == 1
    assert store.objects == {}


@respx.mock
@pytest.mark.parametrize(
    ("payload", "message", "requests"),
    [
        ({"corporate_actions": []}, "malformed corporate-actions envelope", 1),
        ({"corporate_actions": {"cash_dividends": [{}]}}, "malformed corporate-action row", 1),
        ({"corporate_actions": {}, "next_page_token": 1}, "invalid or repeated", 1),
        ({"corporate_actions": {}, "next_page_token": "repeated"}, "invalid or repeated", 2),
    ],
)
async def test_larger_capacity_preserves_malformed_and_pagination_guards(
    payload: dict[str, Any], message: str, requests: int
) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, json=payload))
    source = alpaca.AlpacaMarketDataSource("test", "test")
    source.client._interval = 0
    try:
        with pytest.raises(MarketDataValidationError, match=message):
            await source.get_corporate_actions(START, END)
    finally:
        await source.client.close()
    assert route.call_count == requests
