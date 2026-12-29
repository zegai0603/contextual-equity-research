from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import respx
from httpx import RemoteProtocolError, Response

from quant_research.adapters.alpaca import (
    AlpacaMarketDataSource,
    AlpacaPaperExecutionClient,
    AlpacaPaperPortfolioSource,
    AlpacaPortfolioError,
)
from quant_research.adapters.http import ProviderSafetyError
from quant_research.adapters.market_data_validation import MarketDataValidationError


@pytest.mark.parametrize(
    ("feed", "delay_seconds"),
    (("iex", 0), ("sip", 900)),
)
def test_market_data_request_end_respects_declared_feed_delay(
    feed: str,
    delay_seconds: int,
) -> None:
    observed_at = datetime(2026, 8, 22, 3, 44, tzinfo=UTC)
    source = AlpacaMarketDataSource("key", "secret", feed=feed)

    assert source.delay_seconds == delay_seconds
    assert source.entitled_request_end(
        observed_at,
        observed_at=observed_at,
    ) == observed_at - timedelta(seconds=delay_seconds)
    assert source.entitled_request_end(observed_at, observed_at=observed_at) <= observed_at


@respx.mock
async def test_alpaca_bars_follow_page_tokens() -> None:
    route = respx.get("https://data.alpaca.markets/v2/stocks/bars").mock(
        side_effect=[
            Response(
                200,
                json={
                    "bars": {
                        "TEST": [
                            {"t": "2026-08-03T04:00:00Z", "o": 8, "h": 9, "l": 7, "c": 8.5, "v": 10}
                        ]
                    },
                    "next_page_token": "page-2",
                },
            ),
            Response(
                200,
                json={
                    "bars": {
                        "TEST": [
                            {
                                "t": "2026-08-04T04:00:00Z",
                                "o": 9,
                                "h": 10,
                                "l": 8,
                                "c": 9.5,
                                "v": 11,
                            }
                        ]
                    },
                    "next_page_token": None,
                },
            ),
        ]
    )
    source = AlpacaMarketDataSource("key", "secret", feed="sip")
    try:
        bars = await source.get_bars(
            ["TEST"],
            datetime(2026, 8, 1, tzinfo=UTC),
            datetime(2026, 8, 5, tzinfo=UTC),
        )
    finally:
        await source.client.close()
    assert len(bars) == 2
    assert bars[-1].close == 9.5
    assert bars[-1].delay_seconds == 900
    assert route.call_count == 2
    assert route.calls[-1].request.url.params["page_token"] == "page-2"
    assert route.calls[-1].request.url.params["feed"] == "sip"
    assert route.calls[-1].request.url.params["end"] == "2026-08-05T00:00:00+00:00"


@respx.mock
async def test_alpaca_bars_can_request_raw_historical_identity() -> None:
    route = respx.get("https://data.alpaca.markets/v2/stocks/bars").mock(
        return_value=Response(
            200,
            json={
                "bars": {
                    "OLD": [
                        {
                            "t": "2024-01-02T05:00:00Z",
                            "o": 10,
                            "h": 11,
                            "l": 9,
                            "c": 10.5,
                            "v": 100,
                        }
                    ]
                }
            },
        )
    )
    source = AlpacaMarketDataSource("key", "secret", feed="sip")
    try:
        await source.get_bars(
            ["OLD"],
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 2, 1, tzinfo=UTC),
            adjustment="raw",
            asof=datetime(2023, 12, 29, tzinfo=UTC).date(),
        )
    finally:
        await source.client.close()

    assert route.calls[0].request.url.params["adjustment"] == "raw"
    assert route.calls[0].request.url.params["asof"] == "2023-12-29"


@respx.mock
async def test_alpaca_rejects_repeated_page_token_before_yielding_any_chunk() -> None:
    route = respx.get("https://data.alpaca.markets/v2/stocks/bars").mock(
        return_value=Response(
            200,
            json={
                "bars": {
                    "TEST": [
                        {"t": "2026-08-03T04:00:00Z", "o": 8, "h": 9, "l": 7, "c": 8.5, "v": 10}
                    ]
                },
                "next_page_token": "same-token",
            },
        )
    )
    source = AlpacaMarketDataSource("key", "secret")
    try:
        with pytest.raises(MarketDataValidationError, match="repeated page token"):
            await source.get_bars(
                ["TEST"],
                datetime(2026, 8, 1, tzinfo=UTC),
                datetime(2026, 8, 5, tzinfo=UTC),
            )
    finally:
        await source.client.close()
    assert route.call_count == 2


@respx.mock
async def test_alpaca_drops_non_positive_bar_and_keeps_the_batch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    respx.get("https://data.alpaca.markets/v2/stocks/bars").mock(
        return_value=Response(
            200,
            json={
                "bars": {
                    "TEST": [
                        {"t": "2026-08-03T04:00:00Z", "o": 8, "h": 9, "l": 7, "c": 8.5, "v": 1}
                    ],
                    "ZERO": [
                        {"t": "2026-08-03T04:00:00Z", "o": 8, "h": 9, "l": 0, "c": 8.5, "v": 1}
                    ],
                }
            },
        )
    )
    source = AlpacaMarketDataSource("key", "secret", retry_attempts=1)
    try:
        bars = await source.get_bars(
            ["TEST", "ZERO"],
            datetime(2026, 8, 1, tzinfo=UTC),
            datetime(2026, 8, 5, tzinfo=UTC),
        )
    finally:
        await source.client.close()
    assert [bar.ticker for bar in bars] == ["TEST"]
    assert "ZERO" in caplog.text


@pytest.mark.parametrize(
    "ticker, bars, message",
    [
        (
            "WRONG",
            [{"t": "2026-08-03T04:00:00Z", "o": 8, "h": 9, "l": 7, "c": 8.5, "v": 10}],
            "unexpected symbol",
        ),
        (
            "TEST",
            [
                {"t": "2026-08-03T04:00:00Z", "o": 8, "h": 9, "l": 7, "c": 8.5, "v": 10},
                {"t": "2026-08-03T20:00:00Z", "o": 8, "h": 9, "l": 7, "c": 8.6, "v": 11},
            ],
            "duplicate session",
        ),
        (
            "TEST",
            [{"t": "2026-08-03T04:00:00Z", "o": 8, "h": 9, "l": 7, "c": 8.5, "v": -1}],
            "negative volume",
        ),
    ],
)
@respx.mock
async def test_alpaca_rejects_malformed_bar_batch(
    ticker: str, bars: list[dict[str, object]], message: str
) -> None:
    respx.get("https://data.alpaca.markets/v2/stocks/bars").mock(
        return_value=Response(200, json={"bars": {ticker: bars}})
    )
    source = AlpacaMarketDataSource("key", "secret", retry_attempts=1)
    try:
        with pytest.raises(MarketDataValidationError, match=message):
            await source.get_bars(
                ["TEST"],
                datetime(2026, 8, 1, tzinfo=UTC),
                datetime(2026, 8, 5, tzinfo=UTC),
            )
    finally:
        await source.client.close()


@respx.mock
async def test_alpaca_credentialed_redirect_fails_without_following() -> None:
    redirect = respx.get("https://data.alpaca.markets/v2/stocks/bars").mock(
        return_value=Response(302, headers={"location": "https://evil.example/steal"})
    )
    destination = respx.get("https://evil.example/steal").mock(
        return_value=Response(200, json={"bars": {}})
    )
    source = AlpacaMarketDataSource("key", "secret", retry_attempts=1)
    try:
        with pytest.raises(ProviderSafetyError, match="redirects are disabled"):
            await source.get_bars(
                ["TEST"],
                datetime(2026, 8, 1, tzinfo=UTC),
                datetime(2026, 8, 5, tzinfo=UTC),
            )
    finally:
        await source.client.close()
    assert redirect.called
    assert not destination.called


def test_alpaca_market_data_rejects_unknown_feed() -> None:
    with pytest.raises(ValueError, match="unsupported Alpaca market-data feed"):
        AlpacaMarketDataSource("key", "secret", feed="unknown")


@respx.mock
async def test_alpaca_asset_reference_preserves_instrument_name_for_adr_detection() -> None:
    respx.get("https://paper-api.alpaca.markets/v2/assets").mock(
        return_value=Response(
            200,
            json=[
                {
                    "id": "asset-1",
                    "symbol": "HTHT",
                    "name": "H World Group Limited American Depositary Shares",
                    "exchange": "NASDAQ",
                    "class": "us_equity",
                    "status": "active",
                    "tradable": True,
                }
            ],
        )
    )
    source = AlpacaMarketDataSource("key", "secret", feed="sip")
    try:
        assets = await source.get_tradable_asset_references()
    finally:
        await source.client.close()
    assert assets["HTHT"].name.endswith("American Depositary Shares")
    assert assets["HTHT"].asset_class == "us_equity"


@respx.mock
async def test_alpaca_complete_actions_are_bounded() -> None:
    actions_route = respx.get("https://data.alpaca.markets/v1/corporate-actions").mock(
        side_effect=[
            Response(
                200,
                json={
                    "corporate_actions": {
                        "forward_splits": [
                            {
                                "id": "action-1",
                                "symbol": "OLD",
                                "process_date": "2024-01-02",
                                "ex_date": "2024-01-10",
                                "old_rate": "1",
                                "new_rate": "2",
                            }
                        ]
                    },
                    "next_page_token": "page-2",
                },
            ),
            Response(
                200,
                json={
                    "corporate_actions": {
                        "cash_dividends": [
                            {
                                "id": "action-2",
                                "symbol": "OLD",
                                "process_date": "2024-01-03",
                                "ex_date": "2024-01-11",
                                "rate": "0.25",
                                "currency": "USD",
                            }
                        ],
                        "stock_mergers": [
                            {
                                "id": "action-3",
                                "acquiree_symbol": "OLD",
                                "acquiree_cusip": "123456789",
                                "acquirer_symbol": "NEW",
                                "acquirer_cusip": "987654321",
                                "process_date": "2024-01-04",
                                "effective_date": "2024-01-12",
                                "acquiree_rate": "1",
                                "acquirer_rate": "0.5",
                            }
                        ],
                        "name_changes": [
                            {
                                "id": "action-4",
                                "old_symbol": "OLD",
                                "new_symbol": "RENAMED",
                                "process_date": "2024-01-05",
                            }
                        ],
                    },
                    "next_page_token": None,
                },
            ),
        ]
    )
    source = AlpacaMarketDataSource("key", "secret", feed="sip")
    try:
        actions = await source.get_corporate_actions(
            datetime(2024, 1, 1, tzinfo=UTC).date(),
            datetime(2024, 1, 31, tzinfo=UTC).date(),
        )
    finally:
        await source.client.close()

    assert actions[0].old_rate == Decimal("1")
    assert actions[0].new_rate == Decimal("2")
    assert actions[1].cash == Decimal("0.25")
    assert actions[1].rate == Decimal("0.25")
    assert actions[1].currency == "USD"
    assert actions[2].initiating_symbol == "OLD"
    assert actions[2].target_symbol == "NEW"
    assert actions[2].initiating_cusip == "123456789"
    assert actions[2].target_cusip == "987654321"
    assert actions[2].old_rate == Decimal("1")
    assert actions[2].new_rate == Decimal("0.5")
    assert actions[3].target_symbol == "RENAMED"
    assert actions_route.calls[0].request.url.params["data_quality"] == "complete"
    assert actions_route.calls[0].request.url.params["limit"] == "1000"
    assert actions_route.calls[1].request.url.params["page_token"] == "page-2"


@respx.mock
async def test_alpaca_historical_assets_reject_missing_stable_id() -> None:
    respx.get("https://paper-api.alpaca.markets/v2/assets").mock(
        return_value=Response(
            200,
            json=[{"symbol": "BAD", "status": "active", "tradable": True}],
        )
    )
    source = AlpacaMarketDataSource("key", "secret", feed="sip")
    try:
        with pytest.raises(AlpacaPortfolioError, match="incomplete asset identity"):
            await source.get_tradable_asset_references()
    finally:
        await source.client.close()


@respx.mock
@pytest.mark.parametrize("effective_date", [None, "2024-01-10"])
async def test_alpaca_splits_require_sourced_date_and_preserve_invalid_zero(effective_date):
    row = {
        "id": "split-1",
        "symbol": "XYZ",
        "process_date": "2024-01-02",
        "old_rate": 0,
        "new_rate": 0,
        "rate": 0,
        "acquiree_rate": 1,
        "acquirer_rate": 2,
    }
    if effective_date:
        row["effective_date"] = effective_date
    respx.get("https://data.alpaca.markets/v1/corporate-actions").mock(
        return_value=Response(200, json={"corporate_actions": {"forward_splits": [row]}})
    )
    source = AlpacaMarketDataSource("key", "secret", feed="sip")
    try:
        if effective_date is None:
            with pytest.raises(MarketDataValidationError, match="malformed corporate-action"):
                await source.get_corporate_actions(date(2024, 1, 1), date(2024, 1, 31))
        else:
            actions = await source.get_corporate_actions(date(2024, 1, 1), date(2024, 1, 31))
            assert actions[0].effective_date == date(2024, 1, 10)
            assert actions[0].old_rate == actions[0].new_rate == actions[0].rate == Decimal(0)
    finally:
        await source.client.close()


async def test_alpaca_corporate_actions_reject_reversed_range() -> None:
    source = AlpacaMarketDataSource("key", "secret", feed="sip")
    try:
        with pytest.raises(ValueError, match="start date"):
            await source.get_corporate_actions(date(2024, 2, 1), date(2024, 1, 1))
    finally:
        await source.client.close()


@respx.mock
async def test_alpaca_latest_trades_ask_iex_whatever_the_source_feed() -> None:
    route = respx.get("https://data.alpaca.markets/v2/stocks/trades/latest").mock(
        return_value=Response(
            200, json={"trades": {"ENR": {"p": 23.45, "t": "2026-11-18T15:45:00.123456789Z"}}}
        )
    )
    source = AlpacaMarketDataSource("key", "secret", feed="sip")
    try:
        trades = await source.get_latest_trades(["ENR"])
    finally:
        await source.client.close()
    assert route.calls.last.request.url.params["feed"] == "iex"
    assert trades == {"ENR": (23.45, datetime(2026, 11, 18, 15, 45, 0, 123456, tzinfo=UTC))}


@respx.mock
async def test_alpaca_paper_portfolio_builds_authoritative_snapshot() -> None:
    respx.get("https://paper-api.alpaca.markets/v2/account").mock(
        return_value=Response(
            200,
            json={
                "status": "ACTIVE",
                "currency": "USD",
                "portfolio_value": "93345.40",
                "cash": "90000.00",
                "buying_power": "360000.00",
                "account_blocked": False,
                "trading_blocked": False,
            },
        )
    )
    respx.get("https://paper-api.alpaca.markets/v2/positions").mock(
        return_value=Response(
            200,
            json=[
                {
                    "symbol": "TEST",
                    "asset_class": "us_equity",
                    "qty": "100",
                    "market_value": "3345.40",
                }
            ],
        )
    )
    source = AlpacaPaperPortfolioSource("key", "secret")
    try:
        snapshot = await source.get_snapshot()
    finally:
        await source.client.close()
    assert snapshot.nav == Decimal("93345.40")
    assert snapshot.positions[0].ticker == "TEST"
    assert snapshot.source_metadata["source"] == "alpaca_paper"
    assert snapshot.source_metadata["environment"] == "paper"


@respx.mock
async def test_alpaca_paper_portfolio_rejects_non_equity_exposure() -> None:
    respx.get("https://paper-api.alpaca.markets/v2/account").mock(
        return_value=Response(
            200,
            json={
                "status": "ACTIVE",
                "currency": "USD",
                "portfolio_value": "93345.40",
                "cash": "90000.00",
                "buying_power": "360000.00",
                "account_blocked": False,
                "trading_blocked": False,
            },
        )
    )
    respx.get("https://paper-api.alpaca.markets/v2/positions").mock(
        return_value=Response(
            200,
            json=[
                {
                    "symbol": "SOLUSD",
                    "asset_class": "crypto",
                    "qty": "1",
                    "market_value": "100",
                }
            ],
        )
    )
    source = AlpacaPaperPortfolioSource("key", "secret")
    try:
        with pytest.raises(AlpacaPortfolioError, match="SOLUSD"):
            await source.get_snapshot()
    finally:
        await source.client.close()


@respx.mock
async def test_alpaca_execution_retries_idempotent_broker_reads() -> None:
    route = respx.get("https://paper-api.alpaca.markets/v2/clock").mock(
        side_effect=[
            RemoteProtocolError("device connection dropped"),
            Response(200, json={"is_open": True}),
        ]
    )
    client = AlpacaPaperExecutionClient("key", "secret", retry_attempts=2)
    try:
        clock = await client.get_clock()
    finally:
        await client.close()

    assert clock["is_open"] is True
    assert route.call_count == 2
