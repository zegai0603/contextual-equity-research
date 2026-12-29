import asyncio
from contextvars import copy_context
from datetime import UTC, datetime

import pytest

from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.normalization_memo import normalization_memo, normalize_once
from quant_research.processing.normalize import normalize_document

AT = datetime(2026, 10, 15, 14, tzinfo=UTC)


def _raw(body: bytes = b"<html><body><p>Quarterly report</p></body></html>") -> RawDocument:
    return RawDocument(
        provider_id="0000000001-26-000001",
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url="https://www.sec.gov/Archives/edgar/data/1/000000000126000001/a.htm",
        title="10-Q",
        raw_bytes=body,
        content_type="text/html",
        published_at=AT,
        effective_at=AT,
        first_seen_at=AT,
        retrieved_at=AT,
    )


def test_scope_normalizes_an_equal_document_once_and_matches_the_contract():
    calls = []

    def counted(raw, **kwargs):
        calls.append(raw.provider_id)
        return normalize_document(raw, **kwargs)

    with normalization_memo():
        first = normalize_once(_raw(), normalizer=counted)
        # Disk-backed filing maps hand back a new but equal RawDocument on every read.
        again = _raw()
        second = normalize_once(again, normalizer=counted)
        other = _raw(b"<html><body><p>Other</p></body></html>")
        changed = normalize_once(other, normalizer=counted)
    assert calls == ["0000000001-26-000001", "0000000001-26-000001"]
    assert second.raw is again and second.text == first.text == normalize_document(_raw()).text
    assert changed.text == "Other"
    normalize_once(_raw(), normalizer=counted)
    assert len(calls) == 3, "outside a scope every call normalizes afresh"


def test_scope_reuse_keeps_receipts_the_normalizer_added_to_the_raw():
    """Dependency receipts live on the normalizer's copy of the raw; a reuse must keep them."""

    def receipted(raw, **kwargs):
        normalized = normalize_document(raw, **kwargs)
        metadata = normalized.raw.provider_metadata | {"_receipt": {"raw_sha256": "r1"}}
        return normalized.model_copy(
            update={"raw": normalized.raw.model_copy(update={"provider_metadata": metadata})}
        )

    with normalization_memo():
        first = normalize_once(_raw(), normalizer=receipted)
        again = _raw()
        second = normalize_once(again, normalizer=receipted)
    assert first.raw.provider_metadata["_receipt"] == {"raw_sha256": "r1"}
    assert second.raw == receipted(again).raw
    assert "_receipt" not in again.provider_metadata


def test_scope_never_caches_a_failure():
    attempts = []

    def failing(raw, **kwargs):
        attempts.append(1)
        raise ValueError("bounded_pdf_parser_busy")

    with normalization_memo():
        for _ in range(2):
            with pytest.raises(ValueError):
                normalize_once(_raw(), normalizer=failing)
    assert len(attempts) == 2


def test_scope_reaches_a_runner_created_before_it():
    """The refresh's asyncio.Runner exists before each issuer's scope; pass the scope in."""
    calls = []

    def counted(raw, **kwargs):
        calls.append(raw.provider_id)
        return normalize_document(raw, **kwargs)

    async def fetch():
        normalize_once(_raw(), normalizer=counted)

    with asyncio.Runner() as runner:
        runner.run(asyncio.sleep(0))  # the runner copies its default context here
        with normalization_memo():
            runner.run(fetch(), context=copy_context())
            normalize_once(_raw(), normalizer=counted)  # persist side, outside the runner
            runner.run(fetch())  # the runner's stale default context has no scope
    assert len(calls) == 2
