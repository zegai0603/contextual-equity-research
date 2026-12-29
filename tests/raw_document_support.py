from __future__ import annotations

from datetime import UTC, datetime

from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument


def storage_raw_document(provider_id: str = "storage-test") -> RawDocument:
    timestamp = datetime.now(UTC)
    text = (
        "Test Systems (NASDAQ: TEST) lowered revenue guidance by 12 percent and expects "
        "$120 million of free cash flow after $60 million of restructuring savings."
    )
    return RawDocument(
        provider_id=provider_id,
        source_name="issuer_ir",
        source_type=SourceType.ISSUER_IR,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=f"https://example.com/{provider_id}",
        title="Test Systems update",
        raw_bytes=text.encode(),
        content_type="text/plain",
        published_at=timestamp,
        first_seen_at=timestamp,
        retrieved_at=timestamp,
        effective_at=timestamp,
    )
