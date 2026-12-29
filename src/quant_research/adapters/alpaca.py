from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, cast

import httpx

from quant_research.adapters.http import RateLimitedHttpClient, retry_http_request
from quant_research.adapters.market_data_validation import (
    MarketDataValidationError,
    validate_market_bar_batch,
)
from quant_research.domain.research_schemas import (
    PortfolioPositionInput,
    PortfolioSnapshotInput,
)
from quant_research.domain.source_schemas import MarketBar


class AlpacaPortfolioError(RuntimeError):
    """Raised when a paper account cannot be represented by the long-only equity model."""


SUPPORTED_MARKET_DATA_FEEDS = frozenset({"iex", "sip"})
CONSOLIDATED_LIQUIDITY_FEEDS = frozenset({"sip"})
MARKET_DATA_FEED_DELAY_SECONDS = {"iex": 0, "sip": 900}
ALPACA_ORIGINS = frozenset({"https://data.alpaca.markets", "https://paper-api.alpaca.markets"})
MAX_ALPACA_RESPONSE_BYTES = 25_000_000
MAX_ALPACA_BAR_PAGES = 100
MAX_ALPACA_BAR_ROWS_PER_CHUNK = 250_000
MAX_ALPACA_ASSETS_PER_STATUS = 25_000
# Two years of whole-market history exceed 100,000 actions; retain finite matching budgets.
MAX_ALPACA_CORPORATE_ACTION_PAGES = 500
MAX_ALPACA_CORPORATE_ACTIONS = 500_000


@dataclass(frozen=True)
class AlpacaAssetReference:
    symbol: str
    name: str
    exchange: str
    asset_class: str
    asset_id: str = ""
    status: str = "unknown"
    tradable: bool = False


@dataclass(frozen=True)
class AlpacaCorporateAction:
    action_id: str
    action_type: str
    initiating_symbol: str
    target_symbol: str | None
    initiating_cusip: str | None
    target_cusip: str | None
    declaration_date: date | None
    process_date: date
    effective_date: date
    payable_date: date | None
    retrieved_at: datetime
    cash: Decimal
    rate: Decimal | None
    old_rate: Decimal | None
    new_rate: Decimal | None
    currency: str | None = None
    record_date: date | None = None


class AlpacaMarketDataSource:
    name = "alpaca_basic"

    def __init__(
        self, api_key: str, api_secret: str, feed: str = "iex", retry_attempts: int = 4
    ) -> None:
        normalized_feed = feed.strip().lower()
        if normalized_feed not in SUPPORTED_MARKET_DATA_FEEDS:
            raise ValueError(f"unsupported Alpaca market-data feed: {normalized_feed}")
        self.feed = normalized_feed
        self.delay_seconds = MARKET_DATA_FEED_DELAY_SECONDS[normalized_feed]
        self.client = RateLimitedHttpClient(
            3.0,
            headers={"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret},
            retry_attempts=retry_attempts,
            allowed_origins=ALPACA_ORIGINS,
            max_response_bytes=MAX_ALPACA_RESPONSE_BYTES,
            total_deadline_seconds=180,
        )

    def entitled_request_end(
        self,
        requested_end: datetime,
        *,
        observed_at: datetime | None = None,
    ) -> datetime:
        """Cap a query at the feed's declared availability boundary."""

        boundary = (observed_at or datetime.now(UTC)) - timedelta(seconds=self.delay_seconds)
        return min(requested_end, boundary)

    async def get_bars(
        self,
        symbols: list[str],
        start: datetime,
        end: datetime,
        timeframe: str = "1Day",
        *,
        adjustment: Literal["raw", "split", "dividend", "all"] = "all",
        asof: date | None = None,
    ) -> list[MarketBar]:
        output: list[MarketBar] = []
        async for batch in self.iter_bar_batches(
            symbols, start, end, timeframe, adjustment=adjustment, asof=asof
        ):
            output.extend(batch)
        return output

    async def iter_bar_batches(
        self,
        symbols: list[str],
        start: datetime,
        end: datetime,
        timeframe: str = "1Day",
        *,
        adjustment: Literal["raw", "split", "dividend", "all"] = "all",
        asof: date | None = None,
    ) -> AsyncIterator[list[MarketBar]]:
        """Yield validated symbol chunks; no malformed page can partially escape a chunk."""

        effective_end = self.entitled_request_end(end)
        normalized_symbols = sorted(
            {symbol.strip().upper() for symbol in symbols if symbol.strip()}
        )
        # Alpaca accepts multiple symbols, but bounded batches avoid URL limits.
        for offset in range(0, len(normalized_symbols), 200):
            batch = normalized_symbols[offset : offset + 200]
            page_token: str | None = None
            seen_tokens: set[str] = set()
            chunk_bars: list[MarketBar] = []
            pages = 0
            while True:
                pages += 1
                if pages > MAX_ALPACA_BAR_PAGES:
                    raise MarketDataValidationError("Alpaca response exceeded the page budget")
                params: dict[str, Any] = {
                    "symbols": ",".join(batch),
                    "start": start.isoformat(),
                    "end": effective_end.isoformat(),
                    "timeframe": timeframe,
                    "feed": self.feed,
                    "adjustment": adjustment,
                    "limit": 10000,
                }
                if page_token:
                    params["page_token"] = page_token
                if asof is not None:
                    params["asof"] = asof.isoformat()
                response = await self.client.get(
                    "https://data.alpaca.markets/v2/stocks/bars", params=params
                )
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("bars"), dict):
                    raise MarketDataValidationError("Alpaca returned a malformed bars envelope")
                try:
                    for ticker, raw_bars in payload["bars"].items():
                        if not isinstance(ticker, str) or not isinstance(raw_bars, list):
                            raise MarketDataValidationError(
                                "Alpaca returned a malformed symbol bar list"
                            )
                        for bar in raw_bars:
                            if not isinstance(bar, dict):
                                raise MarketDataValidationError(
                                    "Alpaca returned a malformed bar row"
                                )
                            chunk_bars.append(
                                MarketBar(
                                    ticker=ticker.upper(),
                                    timestamp=datetime.fromisoformat(
                                        str(bar["t"]).replace("Z", "+00:00")
                                    ),
                                    open=Decimal(str(bar["o"])),
                                    high=Decimal(str(bar["h"])),
                                    low=Decimal(str(bar["l"])),
                                    close=Decimal(str(bar["c"])),
                                    volume=int(bar["v"]),
                                    feed=self.feed,
                                    delay_seconds=self.delay_seconds,
                                )
                            )
                            if len(chunk_bars) > MAX_ALPACA_BAR_ROWS_PER_CHUNK:
                                raise MarketDataValidationError(
                                    "Alpaca response exceeded the row budget"
                                )
                except (KeyError, TypeError, ValueError) as error:
                    raise MarketDataValidationError(
                        "Alpaca returned a malformed bar row"
                    ) from error
                page_token = payload.get("next_page_token")
                if not page_token:
                    break
                if not isinstance(page_token, str) or page_token in seen_tokens:
                    raise MarketDataValidationError(
                        "Alpaca returned an invalid or repeated page token"
                    )
                seen_tokens.add(page_token)
            yield validate_market_bar_batch(
                chunk_bars,
                requested_symbols=batch,
                start=start,
                end=effective_end,
                max_rows=MAX_ALPACA_BAR_ROWS_PER_CHUNK,
            )

    async def get_latest_trades(self, symbols: list[str]) -> dict[str, tuple[float, datetime]]:
        """Each symbol's latest trade price and time; a symbol without a trade is left out."""

        response = await self.client.get(
            "https://data.alpaca.markets/v2/stocks/trades/latest",
            # Always IEX: this plan refuses the latest SIP trade (403), and IEX is real time.
            params={"symbols": ",".join(symbols), "feed": "iex"},
        )
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("trades"), dict):
            raise MarketDataValidationError("Alpaca returned a malformed latest-trades envelope")
        try:
            return {
                symbol.upper(): (
                    float(trade["p"]),
                    # Alpaca stamps nanoseconds; datetime holds microseconds.
                    datetime.fromisoformat(
                        re.sub(r"(\.\d{6})\d+", r"\1", trade["t"]).replace("Z", "+00:00")
                    ),
                )
                for symbol, trade in payload["trades"].items()
            }
        except (KeyError, TypeError, ValueError) as error:
            raise MarketDataValidationError("Alpaca returned a malformed latest trade") from error

    async def get_tradable_asset_references(self) -> dict[str, AlpacaAssetReference]:
        return {
            item.symbol: item
            for item in await self._get_asset_references_for_status("active")
            if item.tradable and item.status == "active"
        }

    async def _get_asset_references_for_status(
        self, status: Literal["active", "inactive"]
    ) -> list[AlpacaAssetReference]:
        """Load one bounded asset-status partition."""

        response = await self.client.get(
            "https://paper-api.alpaca.markets/v2/assets",
            params={"status": status, "asset_class": "us_equity"},
        )
        payload = response.json()
        if not isinstance(payload, list) or len(payload) > MAX_ALPACA_ASSETS_PER_STATUS:
            raise AlpacaPortfolioError("Alpaca asset response exceeded its entry budget")
        references: list[AlpacaAssetReference] = []
        for item in payload:
            if not isinstance(item, dict):
                raise AlpacaPortfolioError("Alpaca returned a malformed asset row")
            asset_id = str(item.get("id") or "").strip()
            symbol = str(item.get("symbol") or "").strip().upper()
            returned_status = str(item.get("status") or "").strip().lower()
            if not asset_id or not symbol or returned_status != status:
                raise AlpacaPortfolioError("Alpaca returned an incomplete asset identity")
            references.append(
                AlpacaAssetReference(
                    asset_id=asset_id,
                    symbol=symbol,
                    name=str(item.get("name") or symbol),
                    exchange=str(item.get("exchange") or "UNKNOWN").upper(),
                    asset_class=str(item.get("class") or item.get("asset_class") or "us_equity"),
                    status=returned_status,
                    tradable=bool(item.get("tradable")),
                )
            )
        if len({item.asset_id for item in references}) != len(references):
            raise AlpacaPortfolioError("Alpaca asset response contains duplicate stable IDs")
        return references

    async def get_corporate_actions(self, start: date, end: date) -> list[AlpacaCorporateAction]:
        """Load a complete, bounded Alpaca action ledger by provider process date."""

        if start > end:
            raise ValueError("corporate-action start date must not follow end date")

        output: list[AlpacaCorporateAction] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        for _page in range(MAX_ALPACA_CORPORATE_ACTION_PAGES):
            params: dict[str, Any] = {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "limit": 1000,
                "data_quality": "complete",
            }
            if page_token:
                params["page_token"] = page_token
            response = await self.client.get(
                "https://data.alpaca.markets/v1/corporate-actions", params=params
            )
            payload = response.json()
            actions = payload.get("corporate_actions") if isinstance(payload, dict) else None
            if not isinstance(actions, dict):
                raise MarketDataValidationError(
                    "Alpaca returned a malformed corporate-actions envelope"
                )
            try:
                for category, rows in actions.items():
                    if not isinstance(rows, list):
                        raise ValueError("malformed action category")
                    for row in rows:
                        if not isinstance(row, dict):
                            raise ValueError("malformed action row")
                        process_date = date.fromisoformat(str(row["process_date"])[:10])
                        declaration_date = (
                            date.fromisoformat(str(row["declaration_date"])[:10])
                            if row.get("declaration_date")
                            else None
                        )
                        if "split" in str(category).casefold() and not (
                            row.get("ex_date") or row.get("effective_date")
                        ):
                            raise ValueError("split is missing a sourced effective date")
                        effective_raw = (
                            row.get("ex_date")
                            or row.get("effective_date")
                            or row.get("payable_date")
                            or row.get("process_date")
                        )
                        initiating_symbol = (
                            row.get("initiating_symbol")
                            or row.get("symbol")
                            or row.get("old_symbol")
                            or row.get("source_symbol")
                            or row.get("acquiree_symbol")
                        )
                        if not initiating_symbol:
                            raise ValueError("missing initiating symbol")
                        target_symbol = (
                            row.get("target_symbol")
                            or row.get("new_symbol")
                            or row.get("alternate_symbol")
                            or row.get("acquirer_symbol")
                        )
                        cash_value = (
                            row.get("cash_rate")
                            if row.get("cash_rate") is not None
                            else row.get("rate", 0)
                            if category in {"cash_dividends", "cash_mergers"}
                            else 0
                        )
                        rate_raw = row.get("rate", row.get("alternate_rate"))
                        old_rate_raw = row.get("old_rate", row.get("acquiree_rate"))
                        new_rate_raw = row.get("new_rate", row.get("acquirer_rate"))
                        output.append(
                            AlpacaCorporateAction(
                                action_id=str(row["id"]),
                                action_type=str(category),
                                initiating_symbol=str(initiating_symbol).upper(),
                                target_symbol=(
                                    str(target_symbol).upper() if target_symbol else None
                                ),
                                initiating_cusip=(
                                    str(
                                        row.get("initiating_original_cusip")
                                        or row.get("source_cusip")
                                        or row.get("acquiree_cusip")
                                    )
                                    if row.get("initiating_original_cusip")
                                    or row.get("source_cusip")
                                    or row.get("acquiree_cusip")
                                    else None
                                ),
                                target_cusip=(
                                    str(
                                        row.get("target_original_cusip")
                                        or row.get("new_cusip")
                                        or row.get("acquirer_cusip")
                                    )
                                    if row.get("target_original_cusip")
                                    or row.get("new_cusip")
                                    or row.get("acquirer_cusip")
                                    else None
                                ),
                                declaration_date=declaration_date,
                                process_date=process_date,
                                effective_date=date.fromisoformat(str(effective_raw)[:10]),
                                payable_date=(
                                    date.fromisoformat(str(row["payable_date"])[:10])
                                    if row.get("payable_date")
                                    else None
                                ),
                                retrieved_at=datetime.now(UTC),
                                cash=Decimal(str(cash_value or 0)),
                                rate=(Decimal(str(rate_raw)) if rate_raw is not None else None),
                                old_rate=(
                                    Decimal(str(old_rate_raw)) if old_rate_raw is not None else None
                                ),
                                new_rate=(
                                    Decimal(str(new_rate_raw)) if new_rate_raw is not None else None
                                ),
                                currency=(
                                    str(row["currency"]).upper() if row.get("currency") else None
                                ),
                                record_date=(
                                    date.fromisoformat(str(row["record_date"])[:10])
                                    if row.get("record_date")
                                    else None
                                ),
                            )
                        )
                        if len(output) > MAX_ALPACA_CORPORATE_ACTIONS:
                            raise MarketDataValidationError(
                                "Alpaca corporate actions exceeded the row budget"
                            )
            except (KeyError, TypeError, ValueError) as error:
                raise MarketDataValidationError(
                    "Alpaca returned a malformed corporate-action row"
                ) from error
            page_token = payload.get("next_page_token")
            if not page_token:
                return output
            if not isinstance(page_token, str) or page_token in seen_tokens:
                raise MarketDataValidationError(
                    "Alpaca returned an invalid or repeated corporate-action page token"
                )
            seen_tokens.add(page_token)
        raise MarketDataValidationError("Alpaca corporate actions exceeded the page budget")


class AlpacaPaperPortfolioSource:
    """Read-only adapter for an Alpaca paper account portfolio."""

    base_url = "https://paper-api.alpaca.markets"

    def __init__(self, api_key: str, api_secret: str, retry_attempts: int = 4) -> None:
        self.client = RateLimitedHttpClient(
            3.0,
            headers={"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret},
            retry_attempts=retry_attempts,
            allowed_origins=ALPACA_ORIGINS,
            max_response_bytes=MAX_ALPACA_RESPONSE_BYTES,
            total_deadline_seconds=60,
        )

    async def get_snapshot(self) -> PortfolioSnapshotInput:
        account_response = await self.client.get(f"{self.base_url}/v2/account")
        positions_response = await self.client.get(f"{self.base_url}/v2/positions")
        account = account_response.json()
        positions = positions_response.json()

        if account.get("status") != "ACTIVE":
            raise AlpacaPortfolioError(f"paper account is not active: {account.get('status')}")
        if account.get("account_blocked") or account.get("trading_blocked"):
            raise AlpacaPortfolioError("paper account is blocked for trading")
        if account.get("currency") != "USD":
            raise AlpacaPortfolioError("only USD paper portfolios are supported")

        unsupported = sorted(
            str(item.get("symbol") or "unknown")
            for item in positions
            if item.get("asset_class") != "us_equity"
        )
        if unsupported:
            raise AlpacaPortfolioError(
                "paper portfolio contains unsupported non-US-equity positions: "
                + ", ".join(unsupported)
            )

        position_inputs: list[PortfolioPositionInput] = []
        position_diagnostics: list[dict[str, str]] = []
        for item in positions:
            quantity = Decimal(str(item["qty"]))
            market_value = Decimal(str(item["market_value"]))
            if quantity <= 0 or market_value < 0:
                raise AlpacaPortfolioError(
                    f"paper portfolio contains a short or invalid position: {item['symbol']}"
                )
            position_inputs.append(
                PortfolioPositionInput(
                    ticker=str(item["symbol"]).upper(),
                    quantity=quantity,
                    market_value=market_value,
                )
            )
            position_diagnostics.append(
                {
                    key: str(item.get(key) or "0")
                    for key in (
                        "symbol",
                        "qty",
                        "avg_entry_price",
                        "current_price",
                        "cost_basis",
                        "unrealized_pl",
                        "unrealized_plpc",
                    )
                }
            )

        cash = Decimal(str(account["cash"]))
        if cash < 0:
            raise AlpacaPortfolioError(
                "negative paper cash is not supported by the cash-only mandate"
            )
        retrieved_at = datetime.now(UTC)
        return PortfolioSnapshotInput(
            as_of=retrieved_at,
            nav=Decimal(str(account["portfolio_value"])),
            cash=cash,
            positions=tuple(position_inputs),
            source_metadata={
                "source": "alpaca_paper",
                "environment": "paper",
                "authoritative": True,
                "account_status": account["status"],
                "currency": account["currency"],
                "buying_power": str(account.get("buying_power") or "0"),
                "retrieved_at": retrieved_at.isoformat(),
                "position_diagnostics": position_diagnostics,
            },
        )


class AlpacaPaperExecutionClient:
    """Paper-only trading client; the host is intentionally not configurable."""

    base_url = "https://paper-api.alpaca.markets"
    data_url = "https://data.alpaca.markets"

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        timeout: float = 15.0,
        retry_attempts: int = 4,
    ) -> None:
        if self.base_url != "https://paper-api.alpaca.markets":
            raise ValueError("paper execution host is not allowlisted")
        self.client = httpx.AsyncClient(
            headers={"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret},
            timeout=timeout,
            follow_redirects=False,
        )
        self._retry_attempts = retry_attempts

    async def get_account(self) -> dict[str, Any]:
        return cast(dict[str, Any], await self._get_json(f"{self.base_url}/v2/account"))

    async def get_positions(self) -> list[dict[str, Any]]:
        return [dict(item) for item in await self._get_json(f"{self.base_url}/v2/positions")]

    async def get_asset(self, symbol: str) -> dict[str, Any]:
        return cast(dict[str, Any], await self._get_json(f"{self.base_url}/v2/assets/{symbol}"))

    async def get_portfolio_history(self, *, period: str, timeframe: str) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            await self._get_json(
                f"{self.base_url}/v2/account/portfolio/history",
                params={"period": period, "timeframe": timeframe},
            ),
        )

    async def get_account_activities(self, after: datetime | None = None) -> list[dict[str, Any]]:
        """Every account activity (fills, dividends and the rest) after a moment, oldest first."""

        activities: list[dict[str, Any]] = []
        params: dict[str, Any] = {"direction": "asc", "page_size": 100}
        if after is not None:
            params["after"] = after.isoformat()
        while True:
            page = await self._get_json(f"{self.base_url}/v2/account/activities", params=params)
            activities += [dict(item) for item in page]
            if len(page) < 100:
                return activities
            params["page_token"] = page[-1]["id"]

    async def get_minute_bars(
        self, symbol: str, start: datetime, end: datetime, *, newest_first: bool = False
    ) -> list[dict[str, Any]]:
        """The symbol's first raw one-minute bar (IEX) in a window, or its last; none if empty."""

        payload = await self._get_json(
            f"{self.data_url}/v2/stocks/{symbol}/bars",
            params={
                "timeframe": "1Min",
                "start": start.isoformat(),
                "end": end.isoformat(),
                "limit": 1,
                "sort": "desc" if newest_first else "asc",
                "feed": "iex",
            },
        )
        return [dict(bar) for bar in payload.get("bars") or []]

    async def get_clock(self) -> dict[str, Any]:
        return cast(dict[str, Any], await self._get_json(f"{self.base_url}/v2/clock"))

    async def get_latest_trade(self, symbol: str) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            await self._get_json(
                f"{self.data_url}/v2/stocks/{symbol}/trades/latest", params={"feed": "iex"}
            ),
        )

    async def get_latest_quote(self, symbol: str) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            await self._get_json(
                f"{self.data_url}/v2/stocks/{symbol}/quotes/latest", params={"feed": "iex"}
            ),
        )

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        response = await self._get_response(
            f"{self.base_url}/v2/orders:by_client_order_id",
            params={"client_order_id": client_order_id},
            allow_not_found=True,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return dict(response.json())

    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = await self.client.post(f"{self.base_url}/v2/orders", json=payload)
        response.raise_for_status()
        return dict(response.json())

    async def cancel_order(self, broker_order_id: str) -> bool:
        response = await self.client.delete(f"{self.base_url}/v2/orders/{broker_order_id}")
        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True

    async def list_contextual_orders(self, after: datetime) -> list[dict[str, Any]]:
        payload = await self._get_json(
            f"{self.base_url}/v2/orders",
            params={
                "status": "all",
                "after": after.isoformat(),
                "limit": 500,
                "direction": "asc",
            },
        )
        return [
            dict(item)
            for item in payload
            if str(item.get("client_order_id") or "").startswith("contextual-")
        ]

    async def _get_json(self, url: str, **kwargs: Any) -> Any:
        response = await self._get_response(url, **kwargs)
        return response.json()

    async def _get_response(
        self, url: str, *, allow_not_found: bool = False, **kwargs: Any
    ) -> httpx.Response:
        async def request() -> httpx.Response:
            response = await self.client.get(url, **kwargs)
            if not (allow_not_found and response.status_code == 404):
                response.raise_for_status()
            return response

        return await retry_http_request(request, attempts=self._retry_attempts)

    async def close(self) -> None:
        await self.client.aclose()
