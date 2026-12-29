from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Any

import orjson
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import Security
from quant_research.domain.source_schemas import (
    EntityMatch,
    ExtractedEvent,
    NormalizedDocument,
    SecurityInput,
)
from quant_research.payload_hash import hash_payload
from quant_research.processing.entities import EntityResolver, sec_archive_cik


@dataclass(frozen=True)
class SecurityUniverseSnapshot:
    securities: list[Security]
    inputs: list[SecurityInput]
    serialized_inputs: list[dict[str, Any]]
    content_hash: str


def model_extraction_universe(
    document: NormalizedDocument, securities: list[SecurityInput]
) -> list[SecurityInput]:
    """Give extraction only the identity fields it needs, at the document's date.

    SEC archive paths authenticate the issuer CIK independently of model output.
    Other sources retain the entire active identity universe for ambiguity detection.
    Financial state belongs to downstream eligibility, not the extraction prompt.
    """

    cik = sec_archive_cik(document.raw.canonical_url)
    effective = document.raw.effective_at.date()
    fields = {
        "ticker",
        "name",
        "cik",
        "exchange",
        "sector",
        "security_type",
        "active_from",
        "active_to",
    }
    return [
        SecurityInput.model_validate(security.model_dump(include=fields))
        for security in sorted(securities, key=lambda item: (item.ticker, item.active_from))
        if security.active_from <= effective
        and (security.active_to is None or security.active_to >= effective)
        and (cik is None or (security.cik or "").zfill(10) == cik.zfill(10))
    ]


class SecurityUniverse:
    """Build and cache the point-in-time security universe used for extraction."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self._version_token: str | None = None
        self._snapshot: SecurityUniverseSnapshot | None = None

    def load(self) -> SecurityUniverseSnapshot:
        version_rows = list(
            self.session.execute(
                select(
                    Security.id,
                    Security.ticker,
                    Security.name,
                    Security.cik,
                    Security.exchange,
                    Security.sector,
                    Security.security_type,
                    Security.adr_ratio,
                    Security.adr_ratio_as_of,
                    Security.adr_ratio_source,
                    Security.active_from,
                    Security.active_to,
                    Security.market_cap,
                    Security.market_cap_as_of,
                    Security.market_cap_source,
                    Security.avg_daily_dollar_volume,
                    Security.liquidity_as_of,
                    Security.liquidity_feed,
                    Security.liquidity_observation_count,
                    Security.eligibility_price,
                    Security.eligibility_price_as_of,
                    Security.last_price,
                    Security.market_data_as_of,
                )
            )
        )
        version_token = hash_payload(
            sorted((tuple(row) for row in version_rows), key=lambda row: str(row[0]))
        )
        if self._snapshot is None or version_token != self._version_token:
            securities = list(self.session.scalars(select(Security)))
            inputs = [_security_input(security) for security in securities]
            serialized_inputs = [item.model_dump(mode="json") for item in inputs]
            self._snapshot = SecurityUniverseSnapshot(
                securities=securities,
                inputs=inputs,
                serialized_inputs=serialized_inputs,
                content_hash=sha256(
                    orjson.dumps(serialized_inputs, option=orjson.OPT_SORT_KEYS)
                ).hexdigest(),
            )
            self._version_token = version_token
        return self._snapshot

    @staticmethod
    def verified_entity(
        document: NormalizedDocument,
        extracted: ExtractedEvent,
        securities: list[SecurityInput],
    ) -> EntityMatch | None:
        """Replace model identity/confidence with independently resolved evidence."""

        def ticker_key(value: object) -> str:
            return str(value).strip().upper().replace("-", ".")

        resolved = EntityResolver(securities).resolve(
            f"{document.raw.title}\n{document.text}",
            document.raw.effective_at.date(),
            authoritative_cik=sec_archive_cik(document.raw.canonical_url),
        )
        verified_by_ticker = {
            ticker_key(entity.ticker): entity for entity in resolved if entity.ticker
        }
        verified_by_cik = {entity.cik.zfill(10): entity for entity in resolved if entity.cik}
        for proposed in extracted.entities:
            if proposed.ticker:
                verified = verified_by_ticker.get(ticker_key(proposed.ticker))
                if verified is not None:
                    return verified
            if proposed.cik:
                verified = verified_by_cik.get(proposed.cik.zfill(10))
                if verified is not None:
                    return verified
        return None


def _security_input(security: Security) -> SecurityInput:
    return SecurityInput(
        ticker=security.ticker,
        name=security.name,
        cik=security.cik,
        exchange=security.exchange,
        sector=security.sector,
        security_type=security.security_type,
        adr_ratio=security.adr_ratio,
        adr_ratio_as_of=security.adr_ratio_as_of,
        adr_ratio_source=security.adr_ratio_source,
        active_from=security.active_from,
        active_to=security.active_to,
        market_cap=security.market_cap,
        market_cap_as_of=security.market_cap_as_of,
        market_cap_source=security.market_cap_source,
        avg_daily_dollar_volume=security.avg_daily_dollar_volume,
        liquidity_as_of=security.liquidity_as_of,
        liquidity_feed=security.liquidity_feed,
        liquidity_observation_count=security.liquidity_observation_count,
        eligibility_price=security.eligibility_price,
        eligibility_price_as_of=security.eligibility_price_as_of,
        last_price=security.last_price,
        market_data_as_of=security.market_data_as_of,
    )
