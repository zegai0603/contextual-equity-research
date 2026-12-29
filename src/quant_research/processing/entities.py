from __future__ import annotations

import re
from datetime import date
from typing import Any

from quant_research.domain.source_schemas import EntityMatch, SecurityInput

SEC_ARCHIVE_CIK = re.compile(r"/Archives/edgar/data/(?P<cik>\d+)(?:/|$)", re.IGNORECASE)


def sec_archive_cik(url: Any) -> str | None:
    """Return the authoritative issuer CIK embedded in an SEC archive URL."""

    match = SEC_ARCHIVE_CIK.search(str(url))
    return match.group("cik").zfill(10) if match else None


def _informative_name_pattern(name: str) -> re.Pattern[str] | None:
    words = re.findall(r"[A-Z0-9]+", name.upper())
    if len("".join(words)) < 4:
        return None
    body = r"[\W_]+".join(re.escape(word) for word in words)
    return re.compile(rf"(?<![A-Z0-9]){body}(?![A-Z0-9])", re.IGNORECASE)


def _ticker_pattern(ticker: str) -> re.Pattern[str]:
    escaped = re.escape(ticker.upper())
    # A ticker is an identity only when explicitly presented as a ticker. Bare
    # short symbols such as A, IT, ON, or RH occur naturally in filing text.
    return re.compile(
        rf"(?:\$(?P<dollar>{escaped})(?![A-Z0-9])|"
        rf"(?:(?:NASDAQ|NYSE(?:\s+AMERICAN)?|AMEX)\s*:\s*)(?P<exchange>{escaped})(?![A-Z0-9])|"
        rf"\(\s*(?P<paren>{escaped})\s*\))",
        re.IGNORECASE,
    )


class EntityResolver:
    def __init__(self, securities: list[SecurityInput]) -> None:
        self.securities = securities

    def resolve(
        self, text: str, as_of: date, *, authoritative_cik: str | None = None
    ) -> list[EntityMatch]:
        matches: list[EntityMatch] = []
        normalized_cik = authoritative_cik.zfill(10) if authoritative_cik else None
        for security in self.securities:
            if security.active_from > as_of or (
                security.active_to is not None and security.active_to < as_of
            ):
                continue
            if normalized_cik is not None:
                if security.cik and security.cik.zfill(10) == normalized_cik:
                    return [
                        EntityMatch(
                            ticker=security.ticker,
                            cik=security.cik,
                            confidence=1.0,
                            matched_text=security.name,
                        )
                    ]
                continue

            ticker_match = _ticker_pattern(security.ticker).search(text)
            name_pattern = _informative_name_pattern(security.name)
            name_match = name_pattern.search(text) if name_pattern else None
            confidence = 0.0
            matched_text = ""
            if ticker_match and name_match:
                confidence, matched_text = 0.99, ticker_match.group(0).strip()
            elif name_match:
                confidence, matched_text = 0.96, security.name
            elif ticker_match:
                confidence, matched_text = 0.91, ticker_match.group(0).strip()
            if confidence:
                matches.append(
                    EntityMatch(
                        ticker=security.ticker,
                        cik=security.cik,
                        confidence=confidence,
                        matched_text=matched_text,
                    )
                )
        return sorted(matches, key=lambda match: match.confidence, reverse=True)
