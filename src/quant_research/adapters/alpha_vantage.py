from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx

from quant_research.adapters.http import (
    ProviderHostResolutionError,
    ProviderSafetyError,
    RateLimitedHttpClient,
)


class AlphaVantageError(RuntimeError):
    """A provider response that cannot be trusted: no calendar capture."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        request_count: int = 0,
        request_state: str = "not_sent",
    ) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.request_count = request_count
        # The request budget ledger must distinguish a deterministic local
        # rejection from a request that may already have consumed provider quota.
        self.request_state = request_state


def ticker_key(value: object) -> str:
    """Normalize the common dot/dash class-share spelling difference."""

    return str(value).strip().upper().replace("-", ".")


class _AlphaVantageClient:
    """One allowlisted, unretried Alpha Vantage connection shared by every endpoint."""

    _endpoint = "https://www.alphavantage.co/query"

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key
        self.client = RateLimitedHttpClient(
            0.08,
            headers={"User-Agent": "QuantResearch/0.1"},
            # Transparent HTTP retries would spend provider requests that the
            # persisted daily budget cannot observe. Alpha retries on the next
            # scheduled capture instead.
            retry_attempts=1,
            allowed_origins={"https://www.alphavantage.co"},
            max_response_bytes=10_000_000,
            total_deadline_seconds=60,
        )

    async def _request_with_raw(self, params: dict[str, str | int]) -> bytes:
        request_params: dict[str, str | int] = {
            **params,
            "apikey": self.api_key,
        }
        try:
            response = await self.client.get(self._endpoint, params=request_params)
        except httpx.HTTPStatusError as error:
            raise AlphaVantageError(
                "http_status",
                f"provider returned HTTP {error.response.status_code}",
                request_state="response_received",
            ) from None
        except TimeoutError:
            raise AlphaVantageError(
                "provider_deadline",
                "provider request exceeded its total deadline",
                request_state="outcome_unknown",
            ) from None
        except httpx.TimeoutException:
            raise AlphaVantageError(
                "provider_timeout", "provider request timed out", request_state="outcome_unknown"
            ) from None
        except httpx.ConnectError:
            raise AlphaVantageError(
                "provider_connectivity",
                "provider connection failed",
                request_state="outcome_unknown",
            ) from None
        except httpx.RemoteProtocolError:
            raise AlphaVantageError(
                "provider_protocol",
                "provider closed or corrupted the response",
                request_state="outcome_unknown",
            ) from None
        except ProviderHostResolutionError:
            raise AlphaVantageError(
                "provider_dns", "provider host could not be resolved after bounded retries"
            ) from None
        except ProviderSafetyError:
            raise AlphaVantageError(
                "provider_safety",
                "provider request failed a destination or size check",
                request_state="outcome_unknown",
            ) from None
        except httpx.HTTPError:
            raise AlphaVantageError(
                "provider_transport", "provider request failed", request_state="outcome_unknown"
            ) from None
        return response.content

    @staticmethod
    def _json_object(raw_response: bytes) -> dict[str, Any]:
        """Decode a JSON object and raise on the provider's error envelope."""

        try:
            payload = json.loads(raw_response)
        except ValueError as error:
            raise AlphaVantageError(
                "invalid_json", "provider response was not valid JSON"
            ) from error
        if not isinstance(payload, dict):
            raise AlphaVantageError("invalid_payload", "expected a JSON object")
        _AlphaVantageClient._raise_for_envelope(payload)
        return payload

    @staticmethod
    def _raise_for_envelope(payload: dict[str, Any]) -> None:
        for key, code in (
            ("Information", "provider_information"),
            ("Note", "provider_note"),
            ("Error Message", "provider_error"),
        ):
            if key in payload:
                envelope = str(payload[key]).casefold() if isinstance(payload[key], str) else ""
                detail = "provider returned an error envelope"
                if any(
                    phrase in envelope
                    for phrase in ("invalid api key", "invalid apikey", "api key is invalid")
                ):
                    detail = "provider rejected the API key"
                elif any(
                    phrase in envelope
                    for phrase in (
                        "rate limit",
                        "call frequency",
                        "requests per day",
                        "requests per minute",
                    )
                ):
                    detail = "provider rate limit reached"
                elif "premium" in envelope and any(
                    phrase in envelope for phrase in ("endpoint", "function")
                ):
                    detail = "provider requires premium endpoint access"
                raise AlphaVantageError(code, detail)


@dataclass(frozen=True)
class EarningsCalendarRow:
    ticker: str
    report_date: date


class AlphaVantageEarningsCalendarSource(_AlphaVantageClient):
    """Every scheduled US earnings report in the horizon, in one CSV request."""

    name = "alpha_vantage_earnings_calendar"

    async def fetch(self, horizon: str) -> bytes:
        raw = await self._request_with_raw({"function": "EARNINGS_CALENDAR", "horizon": horizon})
        # Errors arrive as a JSON envelope rather than CSV.
        if raw.lstrip().startswith(b"{"):
            self._json_object(raw)
            raise AlphaVantageError("invalid_payload", "expected an earnings calendar CSV")
        return raw


def parse_earnings_calendar(raw: bytes) -> list[EarningsCalendarRow]:
    """Parse the calendar CSV; an empty or garbled one must not pass for a quiet calendar."""

    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    if not {"symbol", "reportDate"} <= set(reader.fieldnames or ()):
        raise AlphaVantageError("invalid_payload", "earnings calendar CSV lacks its columns")
    rows: list[EarningsCalendarRow] = []
    unreadable = 0
    for record in reader:
        try:
            rows.append(
                EarningsCalendarRow(
                    ticker=ticker_key(record["symbol"]),
                    report_date=date.fromisoformat(record["reportDate"]),
                )
            )
        except (TypeError, ValueError):
            unreadable += 1
    # Tolerate under 1% unreadable rows; anything worse would open the entry block.
    if not rows or unreadable > len(rows) // 100:
        raise AlphaVantageError(
            "invalid_payload",
            f"earnings calendar has {unreadable} unreadable of {len(rows) + unreadable} rows",
        )
    return rows
