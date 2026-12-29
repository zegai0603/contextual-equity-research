"""Optional, positive-only fund classification from the free exchange directory."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
from zoneinfo import ZoneInfo

from quant_research.adapters.http import RateLimitedHttpClient

DIRECTORY_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt"
_FIELDS = [
    "Nasdaq Traded",
    "Symbol",
    "Security Name",
    "Listing Exchange",
    "Market Category",
    "ETF",
    "Round Lot Size",
    "Test Issue",
    "Financial Status",
    "CQS Symbol",
    "NASDAQ Symbol",
    "NextShares",
]
_EXCHANGES = {
    "NASDAQ": "Q",
    "NYSE": "N",
    "ARCA": "P",
    "AMEX": "A",
    "NYSE AMERICAN": "A",
    "BATS": "Z",
    "IEX": "V",
}


@dataclass(frozen=True)
class NasdaqDirectory:
    etfs: dict[str, dict[str, str]]
    receipt: dict[str, str | int]

    def etf_row(self, symbol: str, exchange: str) -> dict[str, str] | None:
        row = self.etfs.get(symbol)
        return row if row and row["Listing Exchange"] == _EXCHANGES.get(exchange) else None


def parse_nasdaq_directory(
    raw: bytes, *, observed_at: datetime, last_modified: str, http_date: str
) -> NasdaqDirectory:
    """Require a complete current directory; missing flags never establish common equity."""
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("exchange directory observation requires an aware clock")
    observed_at = observed_at.astimezone(UTC)
    if observed_at > datetime.now(UTC):
        raise ValueError("exchange directory observation is in the future")
    if not raw or len(raw) > 5_000_000:
        raise ValueError("exchange directory byte budget")
    lines = raw.decode("utf-8-sig").splitlines()
    if len(lines) < 1002 or len(lines) > 25_002 or lines[0].split("|") != _FIELDS:
        raise ValueError("exchange directory schema or coverage")
    footer = re.fullmatch(r"File Creation Time: (\d{8})(\d{2}:\d{2})\|+", lines[-1])
    if footer is None:
        raise ValueError("exchange directory creation footer is missing")
    local = datetime.strptime("".join(footer.groups()), "%m%d%Y%H:%M")
    modified = parsedate_to_datetime(last_modified)
    served = parsedate_to_datetime(http_date)
    if any(clock.tzinfo is None or clock.utcoffset() is None for clock in (modified, served)):
        raise ValueError("exchange directory HTTP clocks require offsets")
    modified, served = modified.astimezone(UTC), served.astimezone(UTC)
    file_at = modified.replace(second=0, microsecond=0)
    # The explicit HTTP offset disambiguates repeated DST minutes in the local footer.
    if (
        file_at.astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None) != local
        or not file_at <= modified <= served <= observed_at
        or observed_at - file_at > timedelta(hours=72)
    ):
        raise ValueError("exchange directory stale, future or inconsistent clocks")
    seen: set[str] = set()
    etfs: dict[str, dict[str, str]] = {}
    for values in csv.reader(io.StringIO("\n".join(lines[1:-1])), delimiter="|"):
        if len(values) != len(_FIELDS):
            raise ValueError("exchange directory malformed row")
        row = dict(zip(_FIELDS, values, strict=True))
        symbol = row["Symbol"]
        if (
            not symbol
            or symbol != symbol.strip()
            or symbol in seen
            or not row["Security Name"].strip()
            or row["Listing Exchange"] not in {"A", "F", "M", "N", "P", "Q", "V", "Z"}
            or any(row[key] not in {"Y", "N"} for key in ("ETF", "Test Issue", "Nasdaq Traded"))
        ):
            raise ValueError("exchange directory ambiguous instrument identity")
        seen.add(symbol)
        if row["ETF"] == "Y" and row["Test Issue"] == "N" and row["Nasdaq Traded"] == "Y":
            etfs[symbol] = row
    if not 1_000 <= len(seen) <= 25_000:
        raise ValueError("exchange directory logical row coverage")
    return NasdaqDirectory(
        etfs,
        {
            "url": DIRECTORY_URL,
            "raw_sha256": sha256(raw).hexdigest(),
            "bytes": len(raw),
            "rows": len(seen),
            "file_at": file_at.isoformat(),
            "last_modified": modified.isoformat(),
            "http_date": served.isoformat(),
            "observed_at": observed_at.isoformat(),
        },
    )


class NasdaqDirectorySource:
    def __init__(self) -> None:
        self.client = RateLimitedHttpClient(
            1,
            retry_attempts=2,
            timeout=10,
            allowed_origins={"https://www.nasdaqtrader.com"},
            max_response_bytes=5_000_000,
            total_deadline_seconds=20,
        )

    async def get_directory(self) -> NasdaqDirectory:
        response = await self.client.get(DIRECTORY_URL)
        return parse_nasdaq_directory(
            response.content,
            observed_at=datetime.now(UTC),
            last_modified=response.headers.get("last-modified", ""),
            http_date=response.headers.get("date", ""),
        )
