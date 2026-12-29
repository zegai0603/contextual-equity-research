"""Reuse original issuer report receipts until their SEC report anchor changes."""

import re
from datetime import UTC, datetime
from hashlib import sha256
from time import monotonic
from typing import Any
from uuid import UUID

from botocore.exceptions import ClientError
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from quant_research.adapters.issuer_financials import (
    issuer_font_dependency,
    issuer_font_profile,
    issuer_release_attachment,
    issuer_report_identity,
)
from quant_research.clock import utc_datetime
from quant_research.db.models import Document, FundamentalSnapshot
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.normalize import (
    PDF_DECODING_METADATA_KEY,
    PdfFontDependency,
    _source_identity,
)
from quant_research.services.pipeline_documents import (
    has_current_normalization_proof,
    normalization_proof,
)


def retained_source_raw(document: Document, content: bytes) -> RawDocument:
    from quant_research.services.sec_filing_evidence import document_identity_sha256

    return RawDocument(
        provider_id=document.provider_id,
        source_name=document.source.name,
        source_type=document.source.source_type,
        evidence_tier=document.source.evidence_tier,
        canonical_url=document.canonical_url,
        title=document.title,
        raw_bytes=content,
        content_type=document.content_type,
        **{
            key: value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
            for key in ("published_at", "effective_at", "first_seen_at", "retrieved_at")
            for value in (getattr(document, key),)
        },
        provider_metadata=document.provider_metadata
        | {
            "supplementary_document_id": str(document.id),
            "document_identity_sha256": document_identity_sha256(document),
        },
    )


def authenticated_font_documents(
    original: Document,
    documents: dict[str, Document],
    cutoff: datetime,
    *,
    current_normalization: bool = True,
) -> dict[str, Document]:
    """Validate frozen font dependencies even when the original contains no claims."""
    from quant_research.services.sec_filing_evidence import document_identity_sha256

    def normalization_matches(document: Document) -> bool:
        if current_normalization:
            return has_current_normalization_proof(document, document.sha256, document.content_type)
        stored = document.provider_metadata.get("_contextual_normalization_proof")
        # Raw retention survives an upgrade; only the writer can certify the new extraction.
        return (
            isinstance(stored, dict)
            and re.fullmatch(r"[0-9a-f]{64}", str(stored.get("contract_sha256", ""))) is not None
            and stored
            == normalization_proof(document, document.sha256)
            | {"contract_sha256": stored["contract_sha256"]}
            and sha256(document.normalized_text.encode()).hexdigest()
            == document.normalized_text_sha256
        )

    proof = original.provider_metadata.get(PDF_DECODING_METADATA_KEY)
    if not isinstance(proof, dict) or not normalization_matches(original):
        raise ValueError("original-font normalization proof differs")
    entries = proof.get("source_documents")
    if not isinstance(entries, dict) or set(entries) != {"font_index", "font_source"}:
        raise ValueError("original-font dependency inventory missing")
    anchor = retained_source_raw(original, b"")
    profile = issuer_font_profile(anchor)
    if profile is None:
        raise ValueError("original-font source relationship unavailable")
    selected = {}
    interpreted_at = datetime.fromisoformat(profile["interpreted_at"])
    if (
        interpreted_at.utcoffset() is None
        or proof.get("interpreted_at") != interpreted_at.isoformat()
    ):
        raise ValueError("original-font interpretation clock differs")
    clocks = [
        anchor.published_at,
        anchor.effective_at,
        anchor.first_seen_at,
        anchor.retrieved_at,
        interpreted_at,
    ]
    for role, entry in entries.items():
        document = documents.get(str(entry.get("document_id"))) if isinstance(entry, dict) else None
        if (
            document is None
            or entry.get("document_identity_sha256") != document_identity_sha256(document)
            or not normalization_matches(document)
        ):
            raise ValueError("original-font frozen source identity differs")
        raw = retained_source_raw(document, b"")
        if _source_identity(raw) | {"raw_sha256": document.sha256} != proof.get(role):
            raise ValueError("original-font source receipt differs")
        metadata = raw.provider_metadata
        if (
            raw.source_name != "issuer_ir"
            or metadata.get("financial_source_role") != "pdf_" + role
            or metadata.get("issuer_cik")
            != str(anchor.provider_metadata.get("issuer_cik")).zfill(10)
            or metadata.get("sec_anchor_accession") != original.provider_id
            or metadata.get("sec_anchor_sha256") != original.sha256
            or not raw.effective_at == raw.published_at <= raw.first_seen_at <= raw.retrieved_at
        ):
            raise ValueError("original-font source attribution or clocks differ")
        selected[role] = document
        clocks.extend((raw.published_at, raw.effective_at, raw.first_seen_at, raw.retrieved_at))
    if (
        len({row.id for row in selected.values()}) != 2
        or proof.get("known_by") != max(clocks).isoformat()
        or cutoff.utcoffset() is None
        or max(clocks) > cutoff
        or proof.get("interpreted_paint") != profile["interpreted_paint"]
        or selected["font_index"].canonical_url != profile["index_url"]
        or selected["font_source"].provider_metadata.get("linked_font_index")
        != {
            "url": selected["font_index"].canonical_url,
            "raw_sha256": selected["font_index"].sha256,
            "provider_id": selected["font_index"].provider_id,
        }
    ):
        raise ValueError("original-font relationship or known-by cutoff differs")
    return selected


def read_font_dependency(
    original: RawDocument,
    document: Document,
    documents: dict[str, Document],
    cutoff: datetime,
    store: Any,
    *,
    deadline: float,
    current_normalization: bool = True,
) -> PdfFontDependency:
    """Reproduce the exact index→font relationship inside the caller's aggregate deadline."""
    selected = authenticated_font_documents(
        document, documents, cutoff, current_normalization=current_normalization
    )
    profile = issuer_font_profile(original)
    if profile is None:
        raise ValueError("original-font source unavailable")
    raws = {}
    for role, source in selected.items():
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("original-font read deadline")
        content = store.get_immutable_for_decision(
            source.object_key,
            maximum_bytes=(
                1_000_000 if role == "font_index" else profile.get("maximum_font_bytes", 5_000_000)
            ),
            timeout_seconds=min(10, remaining),
        )
        if not isinstance(content, bytes) or sha256(content).hexdigest() != source.sha256:
            raise ValueError("original-font immutable source hash differs")
        raws[role] = retained_source_raw(source, content)
    return issuer_font_dependency(original, raws["font_index"], raws["font_source"])


def retained_font_dependency(
    session: Session, store: Any, snapshot: FundamentalSnapshot | None, anchor: RawDocument
) -> PdfFontDependency | None:
    if snapshot is None:
        return None
    manifest = snapshot.metrics.get("sec_filing_evidence_manifest")
    entries = manifest.get("documents") if isinstance(manifest, dict) else None
    if not isinstance(entries, list):
        return None
    matches = [
        row
        for row in entries
        if isinstance(row, dict) and row.get("accession") == anchor.provider_id
    ]
    if len(matches) != 1 or not isinstance(matches[0].get("pdf_decoding"), dict):
        return None
    sources = matches[0]["pdf_decoding"].get("source_documents")
    if not isinstance(sources, dict) or set(sources) != {"font_index", "font_source"}:
        return None
    try:
        ids = {
            UUID(str(matches[0]["document_id"])),
            *(UUID(str(row["document_id"])) for row in sources.values()),
        }
    except (KeyError, TypeError, ValueError):
        return None
    documents = {
        str(row.id): row
        for row in session.scalars(
            select(Document).options(selectinload(Document.source)).where(Document.id.in_(ids))
        )
    }
    originals = [
        row
        for row in documents.values()
        if row.source.name == anchor.source_name
        and row.provider_id == anchor.provider_id
        and row.sha256 == sha256(anchor.raw_bytes).hexdigest()
        and PDF_DECODING_METADATA_KEY in row.provider_metadata
    ]
    if (
        len(originals) != 1
        or originals[0].provider_metadata[PDF_DECODING_METADATA_KEY] != matches[0]["pdf_decoding"]
    ):
        return None
    try:
        dependency = read_font_dependency(
            anchor,
            originals[0],
            documents,
            datetime.now(UTC),
            store,
            deadline=monotonic() + 15,
            current_normalization=False,
        )
    except (FileNotFoundError, KeyError, ValueError):
        return None
    if any(
        not has_current_normalization_proof(row, row.sha256, row.content_type)
        for row in documents.values()
    ):
        # Preserve frozen dependency identity; a future interpretation needs explicit migration.
        raise ValueError("retained decoded-proof migration is unsupported")
    return dependency


def retained_issuer_report(
    session: Session, store: Any, snapshot: FundamentalSnapshot | None, anchor: RawDocument
) -> list[RawDocument] | None:
    identity = issuer_report_identity(anchor)
    if snapshot is None or identity is None:
        return None
    entries = snapshot.metrics.get("supplementary_source_documents", {}).get("documents", [])
    ids = [
        UUID(entry["document_id"]) for entry in entries if entry.get("source_name") == "issuer_ir"
    ]
    if len(ids) != 2:
        return None
    rows = session.scalars(
        select(Document).options(selectinload(Document.source)).where(Document.id.in_(ids))
    )
    raws = []
    for document in rows:
        metadata = document.provider_metadata
        proof = metadata.get("_contextual_normalization_proof")
        if not isinstance(proof, dict) or not re.fullmatch(
            r"[0-9a-f]{64}", str(proof.get("contract_sha256", ""))
        ):
            return None
        # Raw acquisition survives a normalizer upgrade; the writer must re-normalize it.
        if (
            metadata.get("sec_anchor_accession") != anchor.provider_id
            or metadata.get("sec_anchor_sha256") != sha256(anchor.raw_bytes).hexdigest()
            or proof
            != normalization_proof(document, document.sha256)
            | {"contract_sha256": proof["contract_sha256"]}
            or sha256(document.normalized_text.encode()).hexdigest()
            != document.normalized_text_sha256
        ):
            return None
        read = getattr(store, "get_immutable_for_decision", None)
        try:
            content = (
                read(document.object_key, maximum_bytes=5_000_000, timeout_seconds=10)
                if callable(read)
                else store.get_immutable(document.object_key)
            )
        except (FileNotFoundError, KeyError, ValueError):
            return None
        except OSError as error:
            if str(error) not in {"logical_byte_limit", "stored_byte_limit"}:
                raise
            return None
        except ClientError as error:
            if str(error.response.get("Error", {}).get("Code")) not in {"NoSuchKey", "404"}:
                raise
            return None
        if sha256(content).hexdigest() != document.sha256:
            return None

        clocks = [
            utc_datetime(getattr(document, key))
            for key in ("published_at", "effective_at", "first_seen_at", "retrieved_at")
        ]
        if (
            max(clocks) > utc_datetime(snapshot.as_of)
            or utc_datetime(snapshot.as_of) > datetime.now(UTC)
            or clocks[0] > clocks[2]
            or clocks[2] > clocks[3]
        ):
            return None
        raw = RawDocument(
            provider_id=document.provider_id,
            source_name=document.source.name,
            source_type=document.source.source_type,
            evidence_tier=document.source.evidence_tier,
            canonical_url=document.canonical_url,
            title=document.title,
            raw_bytes=content,
            content_type=document.content_type,
            published_at=utc_datetime(document.published_at),
            effective_at=utc_datetime(document.effective_at),
            first_seen_at=utc_datetime(document.first_seen_at),
            retrieved_at=utc_datetime(document.retrieved_at),
            provider_metadata={
                k: v for k, v in metadata.items() if k != "_contextual_normalization_proof"
            },
        )
        raws.append(raw)
    roles = {raw.provider_metadata.get("financial_source_role"): raw for raw in raws}
    if set(roles) != {"issuer_release", "issuer_report"}:
        return None
    release, pdf = roles["issuer_release"], roles["issuer_report"]
    if str(pdf.canonical_url) != issuer_release_attachment(release, *identity):
        return None
    if pdf.provider_metadata.get("linked_release") != {
        "url": str(release.canonical_url),
        "raw_sha256": sha256(release.raw_bytes).hexdigest(),
        "provider_id": release.provider_id,
        "published_at": release.published_at.isoformat(),
    }:
        return None
    return [release, pdf]
