"""Paper-market price selection: the latest IEX trade, else a fresh and tight IEX quote.

IEX prints only a few percent of consolidated volume, so a liquid small or mid cap can go
minutes without an IEX trade. When the last trade is outside the freshness window, the
latest IEX quote may stand in, priced on the conservative side (ask for buys, bid for
sells). Every price check downstream then runs against that price unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Protocol

from quant_research.clock import aware_datetime, utc_now
from quant_research.config import Settings

STALE_OR_FUTURE_QUOTE = "latest paper-market quote is stale or future-dated"
# Tolerated clock skew before a provider timestamp counts as future-dated.
FUTURE_TOLERANCE_SECONDS = 5
PARSE_ERRORS = (AttributeError, KeyError, TypeError, ValueError, InvalidOperation)

Side = Literal["buy", "sell"]


class MarketPriceClient(Protocol):
    async def get_latest_trade(self, symbol: str) -> dict[str, Any]: ...
    async def get_latest_quote(self, symbol: str) -> dict[str, Any]: ...


class StaleMarketPrice(ValueError):
    """Neither the latest trade nor the latest quote is a usable current price."""


@dataclass(frozen=True)
class MarketPrice:
    price: Decimal
    as_of: datetime
    age_seconds: float
    source: Literal["trade", "quote"]
    side: Side
    trade_price: Decimal
    trade_as_of: datetime
    bid: Decimal | None = None
    ask: Decimal | None = None

    def metadata(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "feed": "iex",
            "side": self.side,
            "price": str(self.price),
            "as_of": self.as_of.isoformat(),
            "age_seconds": round(self.age_seconds, 3),
            "bid": str(self.bid) if self.bid is not None else None,
            "ask": str(self.ask) if self.ask is not None else None,
            "trade_price": str(self.trade_price),
            "trade_as_of": self.trade_as_of.isoformat(),
        }


def _timestamp(value: Any) -> datetime:
    return aware_datetime(datetime.fromisoformat(str(value).replace("Z", "+00:00")))


def _age(observed_at: datetime, now: datetime) -> float:
    return (aware_datetime(now) - observed_at).total_seconds()


def latest_trade(payload: dict[str, Any]) -> tuple[Decimal, datetime]:
    """Parse an Alpaca latest-trade payload; malformed payloads raise as before."""

    trade = payload.get("trade") or payload
    return Decimal(str(trade["p"])), _timestamp(trade["t"])


def trade_market_price(
    price: Decimal, traded_at: datetime, *, side: Side, now: datetime, maximum_age_seconds: int
) -> MarketPrice | None:
    """The trade as the market price, or None when it is older than the window.

    A future-dated trade never falls back to a quote: it signals a provider or clock fault.
    """

    age = _age(traded_at, now)
    if age < -FUTURE_TOLERANCE_SECONDS:
        raise StaleMarketPrice("future_dated_trade")
    if age > maximum_age_seconds:
        return None
    return MarketPrice(price, traded_at, age, "trade", side, price, traded_at)


def trade_needs_quote_fallback(
    payload: dict[str, Any] | BaseException, *, now: datetime, maximum_age_seconds: int
) -> bool:
    """True only for a well-formed trade older than the freshness window."""

    if isinstance(payload, BaseException):
        return False
    try:
        _, traded_at = latest_trade(payload)
    except PARSE_ERRORS:
        return False
    return _age(traded_at, now) > maximum_age_seconds


def quote_market_price(
    payload: dict[str, Any] | BaseException,
    *,
    side: Side,
    now: datetime,
    maximum_age_seconds: int,
    maximum_spread_fraction: float,
    trade_price: Decimal,
    trade_as_of: datetime,
) -> MarketPrice:
    """Accept a quote only when fresh, uncrossed, and inside the spread bound."""

    if isinstance(payload, BaseException):
        if not isinstance(payload, Exception):
            raise payload
        raise StaleMarketPrice(f"quote_unavailable:{type(payload).__name__}")
    try:
        quote = payload.get("quote") or payload
        bid = Decimal(str(quote["bp"]))
        ask = Decimal(str(quote["ap"]))
        quoted_at = _timestamp(quote["t"])
    except PARSE_ERRORS as error:
        raise StaleMarketPrice(f"quote_unavailable:{type(error).__name__}") from error
    age = _age(quoted_at, now)
    if age < -FUTURE_TOLERANCE_SECONDS:
        raise StaleMarketPrice("future_dated_quote")
    if age > maximum_age_seconds:
        raise StaleMarketPrice("stale_quote")
    if not bid.is_finite() or not ask.is_finite() or bid <= 0 or ask <= bid:
        raise StaleMarketPrice("crossed_or_zero_quote")
    midpoint = (bid + ask) / 2
    if (ask - bid) / midpoint > Decimal(str(maximum_spread_fraction)):
        raise StaleMarketPrice("wide_quote_spread")
    price = ask if side == "buy" else bid
    return MarketPrice(price, quoted_at, age, "quote", side, trade_price, trade_as_of, bid, ask)


async def current_market_price(
    client: MarketPriceClient,
    symbol: str,
    *,
    side: Side,
    settings: Settings,
) -> MarketPrice:
    """Fresh trade first; otherwise a qualifying quote; otherwise StaleMarketPrice."""

    trade_price, trade_as_of = latest_trade(await client.get_latest_trade(symbol))
    maximum_age = settings.paper_quote_max_age_seconds
    trade = trade_market_price(
        trade_price, trade_as_of, side=side, now=utc_now(), maximum_age_seconds=maximum_age
    )
    if trade is not None:
        return trade
    # Transport failures propagate exactly like those of the trade request.
    return quote_market_price(
        await client.get_latest_quote(symbol),
        side=side,
        now=utc_now(),
        maximum_age_seconds=maximum_age,
        maximum_spread_fraction=settings.paper_quote_max_spread_fraction,
        trade_price=trade_price,
        trade_as_of=trade_as_of,
    )


def stale_message(fallback_rejection: object) -> str:
    """The existing stale-quote error, naming why the quote fallback was refused."""

    return f"{STALE_OR_FUTURE_QUOTE} (quote fallback: {fallback_rejection})"
