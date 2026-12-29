"""Authenticate the retained complete original behind reviewed image-only primary text."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from time import monotonic
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from quant_research.db.models import Document, FundamentalSnapshot
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.normalize import _source_identity
from quant_research.processing.reviewed_images import (
    IMAGE_INTERPRETATION_METADATA_KEY,
    ReviewedImageDependency,
    reviewed_image_profile,
)
from quant_research.services.issuer_financial_sources import retained_source_raw
from quant_research.services.pipeline_documents import has_current_normalization_proof


def authenticated_image_source(
    original: Document, documents: dict[str, Document], cutoff: datetime
) -> Document:
    from quant_research.services.sec_filing_evidence import document_identity_sha256

    proof = original.provider_metadata.get(IMAGE_INTERPRETATION_METADATA_KEY)
    anchor = retained_source_raw(original, b"")
    profile = reviewed_image_profile(anchor)
    if (
        not isinstance(proof, dict)
        or profile is None
        or not has_current_normalization_proof(original, original.sha256, original.content_type)
    ):
        raise ValueError("reviewed image normalization proof differs")
    entries = proof.get("source_documents")
    if not isinstance(entries, dict) or set(entries) != {"complete_submission"}:
        raise ValueError("reviewed image original inventory differs")
    entry = entries["complete_submission"]
    source = documents.get(str(entry.get("document_id"))) if isinstance(entry, dict) else None
    if (
        source is None
        or source.id == original.id
        or entry.get("document_identity_sha256") != document_identity_sha256(source)
        or not has_current_normalization_proof(source, source.sha256, source.content_type)
        or source.sha256 != profile["complete_sha256"]
    ):
        raise ValueError("reviewed image complete identity differs")
    raw = retained_source_raw(source, b"")
    ReviewedImageDependency(raw).validate_identity(anchor)
    if _source_identity(raw) | {"raw_sha256": source.sha256} != proof.get("complete_submission"):
        raise ValueError("reviewed image complete receipt differs")
    request = {
        "original": _source_identity(anchor) | {"raw_sha256": original.sha256},
        "complete_submission": _source_identity(raw) | {"raw_sha256": source.sha256},
    }
    if (
        proof.get("request_sha256")
        != sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    ):
        raise ValueError("reviewed image request identity differs")
    review = datetime.fromisoformat(profile["reviewed_at"])
    if review.utcoffset() is None:
        raise ValueError("reviewed image review clock differs")
    clocks = [review]
    accepted = datetime.fromisoformat(profile["accepted_at"])
    for item in (anchor, raw):
        stamps = (item.effective_at, item.published_at, item.first_seen_at, item.retrieved_at)
        if (
            any(stamp.utcoffset() is None for stamp in stamps)
            or not accepted == stamps[0] == stamps[1] <= stamps[2] <= stamps[3]
        ):
            raise ValueError("reviewed image original clocks differ")
        clocks.extend(stamps)
    if (
        cutoff.utcoffset() is None
        or max(clocks) > cutoff
        or proof.get("known_by") != max(clocks).isoformat()
        or proof.get("reviewed_at") != review.isoformat()
    ):
        raise ValueError("reviewed image known-by cutoff differs")
    return source


def read_image_dependency(
    original: RawDocument,
    document: Document,
    documents: dict[str, Document],
    cutoff: datetime,
    store: Any,
    *,
    deadline: float,
) -> ReviewedImageDependency:
    source = authenticated_image_source(document, documents, cutoff)
    profile = reviewed_image_profile(original)
    if profile is None:
        raise ValueError("reviewed image source unavailable")
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("reviewed image original read deadline")
    content = store.get_immutable_for_decision(
        source.object_key,
        maximum_bytes=min(50_000_000, max(6_000_000, profile["complete_bytes"])),
        timeout_seconds=min(10, remaining),
    )
    if not isinstance(content, bytes) or sha256(content).hexdigest() != source.sha256:
        raise ValueError("reviewed image complete immutable bytes differ")
    dependency = ReviewedImageDependency(retained_source_raw(source, content))
    dependency.text_and_sections(original)
    if monotonic() > deadline:
        raise TimeoutError("reviewed image interpretation deadline")
    return dependency


def retained_image_dependency(
    session: Session, store: Any, snapshot: FundamentalSnapshot | None, anchor: RawDocument
) -> ReviewedImageDependency | None:
    if snapshot is None:
        return None
    manifest = snapshot.metrics.get("sec_filing_evidence_manifest")
    entries = manifest.get("documents") if isinstance(manifest, dict) else None
    if not isinstance(entries, list):
        return None
    selected = [
        row
        for row in entries
        if isinstance(row, dict) and row.get("accession") == anchor.provider_id
    ]
    if len(selected) != 1 or not isinstance(selected[0].get("image_interpretation"), dict):
        return None
    try:
        proof = selected[0]["image_interpretation"]
        original_id = UUID(str(selected[0]["document_id"]))
        source_id = UUID(str(proof["source_documents"]["complete_submission"]["document_id"]))
    except (KeyError, TypeError, ValueError):
        return None
    documents = {
        str(row.id): row
        for row in session.scalars(
            select(Document)
            .options(selectinload(Document.source))
            .where(Document.id.in_({original_id, source_id}))
        )
    }
    original = documents.get(str(original_id))
    if (
        original is None
        or original.sha256 != sha256(anchor.raw_bytes).hexdigest()
        or original.provider_metadata.get(IMAGE_INTERPRETATION_METADATA_KEY) != proof
    ):
        return None
    if any(
        not has_current_normalization_proof(row, row.sha256, row.content_type)
        for row in documents.values()
    ):
        raise ValueError("retained image-proof migration is unsupported")
    try:
        return read_image_dependency(
            anchor, original, documents, datetime.now(UTC), store, deadline=monotonic() + 15
        )
    except (FileNotFoundError, KeyError, ValueError):
        return None
