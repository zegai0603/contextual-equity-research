from __future__ import annotations

import json
import re
from base64 import b64decode, b64encode
from collections.abc import Iterator, Mapping, MutableMapping
from datetime import datetime
from functools import partial
from hashlib import sha256
from time import monotonic
from typing import Any, BinaryIO, Protocol
from uuid import UUID

import httpx
from botocore.exceptions import ClientError
from pypdf.errors import LimitReachedError, PyPdfError
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, object_session

from quant_research.adapters.sec import (
    SEC_PUBLIC_OBSERVED_BASIS,
    SecHistoricalFiling,
    SecIssuerFiling,
    SecIssuerFilingManifest,
    reconciled_sec_acceptance_clock,
    sec_acceptance_header_source_failure,
    sec_primary_document_url_matches,
    sec_submission_header,
)
from quant_research.clock import utc_datetime
from quant_research.db.models import Document, FundamentalSnapshot, Security, Source
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import NormalizedDocument, RawDocument
from quant_research.processing.normalize import PDF_DECODING_METADATA_KEY, PdfFontDependency
from quant_research.processing.reviewed_images import (
    IMAGE_INTERPRETATION_METADATA_KEY,
    ReviewedImageDependency,
)
from quant_research.processing.sec_delivery import (
    _TERMINAL_DELIVERY_SCRIPT as _TERMINAL_DELIVERY_SCRIPT,
)
from quant_research.services.pipeline_documents import (
    DocumentIngestor,
    has_current_normalization_proof,
    normalization_media_type,
    normalization_receipt_matches,
    record_normalization_proof,
)


class ImmutableObjectStore(Protocol):
    def put_immutable(self, source_name: str, provider_id: str, content: bytes) -> str: ...

    def get_immutable(self, key: str) -> bytes: ...


def filing_source_document_ids(metrics: Mapping[str, object]) -> set[UUID]:
    """Load primary and supplementary originals without extending the manifest time window."""
    result: set[UUID] = set()
    for key in ("sec_filing_evidence_manifest", "supplementary_source_documents"):
        container = metrics.get(key)
        entries = container.get("documents") if isinstance(container, dict) else None
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and entry.get("document_id"):
                try:
                    result.add(UUID(str(entry["document_id"])))
                except ValueError:
                    continue  # The consuming source authenticator rejects absent authority.
    return result


def persist_supplementary_filing(
    session: Session, object_store: ImmutableObjectStore, raw: RawDocument
) -> RawDocument:
    """Bind a supplementary original to its immutable document and original clocks."""
    accession = raw.provider_id.removesuffix(":complete-submission")
    incoming = (
        raw.model_copy(update={"provider_id": accession + ":complete-submission"})
        if raw.source_type == SourceType.SEC and "sec_component" not in raw.provider_metadata
        else raw
    )
    stored = DocumentIngestor(session, object_store).ingest(incoming)
    digest = sha256(raw.raw_bytes).hexdigest()
    candidates = (
        [stored.record]
        if stored is not None
        else [
            document
            for document in session.scalars(select(Document).where(Document.sha256 == digest))
            if has_current_normalization_proof(document, digest, raw.content_type)
            and document.canonical_url == str(raw.canonical_url)
            and document.provider_id in {accession, incoming.provider_id}
            and document.source.name == raw.source_name
        ]
    )
    if len(candidates) != 1:
        raise ValueError("supplementary_filing_document_authority_unavailable")
    document = candidates[0]
    if "sec_component" in raw.provider_metadata and not document.normalized_text.strip():
        raise ValueError("SEC component has no usable text")
    if (
        document.sha256 != digest
        or document.provider_metadata.get("issuer_cik") != raw.provider_metadata.get("issuer_cik")
        or document.provider_metadata.get("form") != raw.provider_metadata.get("form")
        or sha256(document.normalized_text.encode()).hexdigest() != document.normalized_text_sha256
    ):
        raise ValueError("supplementary_filing_document_identity_mismatch")
    if (raw.source_type != SourceType.SEC or "sec_component" in raw.provider_metadata) and any(
        document.provider_metadata.get(key) != value
        for key, value in raw.provider_metadata.items()
        if key
        not in {"supplementary_document_id", "supplementary_object_key", "document_identity_sha256"}
    ):
        raise ValueError("supplementary_source_provenance_mismatch")
    if raw.source_type != SourceType.SEC or "sec_component" in raw.provider_metadata:
        read = getattr(object_store, "get_immutable_for_decision", None)
        try:
            content = (
                read(
                    document.object_key,
                    maximum_bytes=(
                        100_000_000 if "sec_component" in raw.provider_metadata else 5_000_000
                    ),
                    timeout_seconds=10,
                )
                if callable(read)
                else object_store.get_immutable(document.object_key)
            )
        except (FileNotFoundError, KeyError, ValueError):
            content = None
        except OSError as error:
            if str(error) not in {"logical_byte_limit", "stored_byte_limit"}:
                raise
            content = None
        except ClientError as error:
            if str(error.response.get("Error", {}).get("Code")) not in {"NoSuchKey", "404"}:
                raise
            content = None
        if content is None or sha256(content).hexdigest() != digest:
            restore = getattr(object_store, "restore_immutable", None)
            if not callable(restore):
                raise ValueError("supplementary_original_repair_unavailable")
            restore(document.object_key, raw.raw_bytes)
    if raw.source_type == SourceType.SEC:
        document.provider_metadata = document.provider_metadata | {
            "supplementary_object_key": document.object_key
        }
    return raw.model_copy(
        update={
            "published_at": utc_datetime(document.published_at),
            "first_seen_at": utc_datetime(document.first_seen_at),
            "retrieved_at": utc_datetime(document.retrieved_at),
            "effective_at": utc_datetime(document.effective_at),
            "provider_metadata": raw.provider_metadata
            | {
                "supplementary_object_key": document.object_key,
                "supplementary_document_id": str(document.id),
                "document_identity_sha256": document_identity_sha256(document),
            },
        }
    )


class FilingDocuments(MutableMapping[str, RawDocument | BaseException]):
    """Keep source bodies and metadata in a caller-owned temporary file."""

    def __init__(self, file: BinaryIO) -> None:
        self.file = file
        self.entries: dict[str, tuple[int, int, int] | BaseException] = {}

    def __getitem__(self, key: str) -> RawDocument | BaseException:
        entry = self.entries[key]
        if isinstance(entry, BaseException):
            return entry
        offset, size, metadata_size = entry
        self.file.seek(offset)
        body = self.file.read(size)
        metadata = self.file.read(metadata_size)
        if len(body) != size or len(metadata) != metadata_size:
            raise OSError("temporary filing document is incomplete")
        return RawDocument.model_validate(json.loads(metadata) | {"raw_bytes": body})

    def __setitem__(self, key: str, value: RawDocument | BaseException) -> None:
        if isinstance(value, BaseException):
            # Transport/parser traceback frames can own an entire rejected response.
            value.__traceback__ = value.__cause__ = value.__context__ = None
            if isinstance(value, httpx.HTTPStatusError):
                value.response = httpx.Response(
                    value.response.status_code,
                    headers=value.response.headers,
                    request=value.request,
                )
            self.entries[key] = value
            return
        self.file.seek(0, 2)
        offset = self.file.tell()
        self.file.write(value.raw_bytes)
        metadata = value.model_dump_json(exclude={"raw_bytes"}).encode()
        self.file.write(metadata)
        self.entries[key] = (offset, len(value.raw_bytes), len(metadata))

    def __delitem__(self, key: str) -> None:
        del self.entries[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.entries)

    def __len__(self) -> int:
        return len(self.entries)

    def __contains__(self, key: object) -> bool:
        return key in self.entries


_DELIVERY_VARIATION_CONTRACT = "sec-terminal-script-delivery-variation.v1"


def _retained_scope_entry(
    scope: object,
    document: Document,
    filing: SecIssuerFiling,
    issuer_cik: str,
    cutoff: datetime | None,
) -> dict[str, object] | None:
    """Revalidate retained issuer/clock evidence; never follow another variation receipt."""
    session = object_session(document)
    if not isinstance(scope, dict) or session is None or cutoff is None:
        return None
    try:
        snapshot_id = UUID(str(scope.get("snapshot_id")))
    except ValueError:
        return None
    row = session.execute(
        select(
            FundamentalSnapshot.security_id,
            FundamentalSnapshot.as_of,
            FundamentalSnapshot.metrics["sec_filing_evidence_manifest"],
            Security.cik,
        )
        .join(Security, Security.id == FundamentalSnapshot.security_id)
        .where(FundamentalSnapshot.id == snapshot_id)
    ).first()
    if row is None:
        return None
    security_id, observed_at, manifest, cik = row
    if (
        not isinstance(manifest, dict)
        or _normalized_cik(cik) != _normalized_cik(issuer_cik)
        or manifest.get("issuer_security_id") != str(security_id)
        or manifest.get("issuer_cik") != _normalized_cik(issuer_cik)
        or manifest.get("manifest_hash") != scope.get("manifest_hash")
        or issuer_filing_manifest_hash(manifest) != scope.get("manifest_hash")
        or utc_datetime(observed_at).isoformat() != scope.get("observed_at")
        or utc_datetime(observed_at) > utc_datetime(cutoff)
    ):
        return None
    entry, clock = scope.get("entry"), scope.get("clock_source")
    documents, clocks = manifest.get("documents"), manifest.get("clock_sources")
    if (
        not isinstance(entry, dict)
        or not isinstance(documents, list)
        or entry not in documents
        or "delivery_variation" in entry
        or entry.get("status") != "persisted"
        or entry.get("document_id") != str(document.id)
        or entry.get("sha256") != document.sha256
        or entry.get("object_key") != document.object_key
        or not isinstance(clock, dict)
        or not isinstance(clocks, dict)
        or clock != clocks.get(filing.accession)
        or clock.get("form") != filing.form
        or clock.get("accepted_at") != utc_datetime(filing.accepted_at).isoformat()
        or clock.get("public_available_at") != utc_datetime(filing.available_at).isoformat()
        or manifest_entry_authentication_failure(
            entry,
            document,
            accession=filing.accession,
            form=filing.form,
            primary_document=filing.primary_document,
            issuer_cik=issuer_cik,
            accepted_at=filing.accepted_at,
            public_available_at=filing.available_at,
        )
        is not None
    ):
        return None
    encoded_header = scope.get("clock_header_base64")
    if not isinstance(encoded_header, str) or len(encoded_header) > 1_400_000:
        return None
    try:
        header_bytes = b64decode(encoded_header, validate=True)
        api_accepted = datetime.fromisoformat(str(clock["api_accepted_at"]).replace("Z", "+00:00"))
        source_observed = (
            datetime.fromisoformat(clock["public_observation"]["verified_at"])
            if clock.get("public_availability_basis") == SEC_PUBLIC_OBSERVED_BASIS
            else observed_at
        )
        header = RawDocument(
            provider_id=filing.accession,
            source_name=document.source.name,
            source_type=document.source.source_type,
            evidence_tier=document.source.evidence_tier,
            canonical_url=str(clock["source_url"]),
            title="Retained SEC scope clock proof",
            raw_bytes=header_bytes,
            published_at=filing.available_at,
            first_seen_at=source_observed,
            retrieved_at=source_observed,
            effective_at=filing.accepted_at,
            provider_metadata={
                "authenticated_origin": "https://www.sec.gov",
                "accession": filing.accession,
                "form": filing.form,
                "issuer_cik": issuer_cik,
                "public_availability_basis": clock.get("public_availability_basis"),
                "public_observation": clock.get("public_observation"),
            },
        )
    except (KeyError, TypeError, ValueError):
        return None
    if (
        sha256(header_bytes).hexdigest() != clock.get("sha256")
        or sec_acceptance_header_source_failure(
            header, accession=filing.accession, form=filing.form
        )
        is not None
    ):
        return None
    release = clock.get("public_release_index")
    if isinstance(release, dict):
        release = release | {"raw_bytes_base64": scope.get("clock_release_index_base64")}
    accepted = reconciled_sec_acceptance_clock(
        api_accepted,
        sec_submission_header(header_bytes),
        accession=filing.accession,
        cik=issuer_cik,
        form=filing.form,
        public_release_index=release,
        public_observation=header,
    )
    if accepted is None or (
        accepted.public_available_at > utc_datetime(observed_at)
        or accepted.accepted_at != filing.accepted_at
        or accepted.public_available_at != filing.available_at
    ):
        return None
    return entry


def _find_retained_scope(
    session: Session,
    security: Security,
    document: Document,
    filing: SecIssuerFiling,
    object_store: ImmutableObjectStore,
    cutoff: datetime,
) -> dict[str, object] | None:
    manifest_column = FundamentalSnapshot.metrics["sec_filing_evidence_manifest"]
    rows = session.execute(
        select(FundamentalSnapshot.id, FundamentalSnapshot.as_of, manifest_column)
        .where(
            FundamentalSnapshot.security_id == security.id,
            FundamentalSnapshot.as_of <= cutoff,
            manifest_column.as_string().contains(filing.accession),
            manifest_column.as_string().contains(document.sha256),
        )
        .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
        .limit(8)
    )
    for snapshot_id, observed_at, manifest in rows:
        if not isinstance(manifest, dict) or not isinstance(manifest.get("documents"), list):
            continue
        for entry in manifest["documents"]:
            if not isinstance(entry, dict) or entry.get("accession") != filing.accession:
                continue
            variation, clocks = entry.get("delivery_variation"), manifest.get("clock_sources")
            scope = (
                variation.get("retained_scope")
                if isinstance(variation, dict)
                else {
                    "snapshot_id": str(snapshot_id),
                    "manifest_hash": manifest.get("manifest_hash"),
                    "observed_at": utc_datetime(observed_at).isoformat(),
                    "entry": entry,
                    "clock_source": clocks.get(filing.accession)
                    if isinstance(clocks, dict)
                    else None,
                }
            )
            if not isinstance(scope, dict) or not isinstance(scope.get("clock_source"), dict):
                continue
            try:
                header_bytes = object_store.get_immutable(scope["clock_source"]["object_key"])
                release = scope["clock_source"].get("public_release_index")
                if isinstance(release, dict):
                    scope = scope | {
                        "clock_release_index_base64": b64encode(
                            object_store.get_immutable(release["object_key"])
                        ).decode("ascii")
                    }
            except (KeyError, TypeError, ValueError):
                continue
            scope = scope | {"clock_header_base64": b64encode(header_bytes).decode()}
            if (
                _retained_scope_entry(scope, document, filing, security.cik or "", cutoff)
                is not None
            ):
                return scope
    return None


def _retained_delivery_variant(
    raw: RawDocument,
    document: Document | None,
    object_store: ImmutableObjectStore,
    *,
    session: Session,
    security: Security,
    cutoff: datetime,
    filing: SecIssuerFiling,
    issuer_cik: str,
) -> tuple[RawDocument, dict[str, object]] | None:
    """Recognize one observed delivery footer without normalizing financial source bytes."""
    if document is None:
        return None
    retained_scope = None
    if (
        filing_authentication_failure(
            document,
            accession=filing.accession,
            form=filing.form,
            primary_document=filing.primary_document,
            issuer_cik=issuer_cik,
            accepted_at=filing.accepted_at,
            public_available_at=filing.available_at,
        )
        is not None
    ):
        retained_scope = _find_retained_scope(
            session, security, document, filing, object_store, cutoff
        )
        if retained_scope is None:
            return None
        prior_entry = retained_scope["entry"]
        if not isinstance(prior_entry, dict) or prior_entry.get(
            "fetch_provenance"
        ) != _fetch_provenance(
            raw,
            issuer_cik=issuer_cik,
            raw_sha256=document.sha256,
            normalized_text_sha256=document.normalized_text_sha256,
        ):
            return None
    if (
        document.provider_metadata.get("form") != filing.form
        or (retained_scope is None and str(raw.canonical_url) != document.canonical_url)
        or normalization_media_type(raw.content_type) != "text/html"
        or not has_current_normalization_proof(document, document.sha256, raw.content_type)
        or utc_datetime(raw.first_seen_at) < utc_datetime(filing.available_at)
        or utc_datetime(raw.retrieved_at) < utc_datetime(raw.first_seen_at)
        or utc_datetime(raw.effective_at) != utc_datetime(filing.accepted_at)
    ):
        return None
    try:
        retained = object_store.get_immutable(document.object_key)
    except Exception:
        # Missing/unreadable retained bytes cannot authorize a delivery exception.
        return None
    if sha256(retained).hexdigest() != document.sha256:
        return None
    if _TERMINAL_DELIVERY_SCRIPT.sub(b"", retained, count=1) != (
        _TERMINAL_DELIVERY_SCRIPT.sub(b"", raw.raw_bytes, count=1)
    ):
        return None
    fresh_hash = sha256(raw.raw_bytes).hexdigest()
    fresh_key = object_store.put_immutable("sec_filing_delivery", filing.accession, raw.raw_bytes)
    if sha256(object_store.get_immutable(fresh_key)).hexdigest() != fresh_hash:
        raise ValueError("filing_delivery_receipt_integrity_failed")
    receipt: dict[str, object] = {
        "contract": _DELIVERY_VARIATION_CONTRACT,
        "retained_sha256": document.sha256,
        "retained_object_key": document.object_key,
        "retained_first_seen_at": utc_datetime(document.first_seen_at).isoformat(),
        "retained_retrieved_at": utc_datetime(document.retrieved_at).isoformat(),
        "retained_effective_at": utc_datetime(document.effective_at).isoformat(),
        "sha256": fresh_hash,
        "object_key": fresh_key,
        "fetch_provenance": _fetch_provenance(
            raw,
            issuer_cik=issuer_cik,
            raw_sha256=fresh_hash,
            normalized_text_sha256=document.normalized_text_sha256,
        ),
        "first_seen_at": utc_datetime(raw.first_seen_at).isoformat(),
        "retrieved_at": utc_datetime(raw.retrieved_at).isoformat(),
        "effective_at": utc_datetime(raw.effective_at).isoformat(),
    }
    if retained_scope is not None:
        receipt["retained_scope"] = retained_scope
    retained_raw = RawDocument(
        provider_id=filing.accession,
        source_name=document.source.name,
        source_type=document.source.source_type,
        evidence_tier=document.source.evidence_tier,
        canonical_url=document.canonical_url,
        title=document.title,
        raw_bytes=retained,
        content_type=document.content_type,
        published_at=utc_datetime(document.published_at),
        first_seen_at=utc_datetime(document.first_seen_at),
        retrieved_at=utc_datetime(document.retrieved_at),
        effective_at=utc_datetime(document.effective_at),
        provider_metadata=document.provider_metadata,
    )
    return retained_raw, receipt


def _cross_role_delivery_successor(
    raw: RawDocument,
    document: Document | None,
    header: RawDocument | BaseException | None,
    object_store: ImmutableObjectStore,
    ingestor: DocumentIngestor,
    *,
    filing: SecIssuerFiling,
    issuer_cik: str,
    cutoff: datetime,
    normalized_text_sha256: str,
) -> Document | None:
    """Retain a first authenticated cross-role delivery without rewriting its predecessor."""
    if document is None or not isinstance(header, RawDocument) or filing.api_accepted_at is None:
        return None
    original_cik = _normalized_cik(document.provider_metadata.get("issuer_cik"))
    current_cik = _normalized_cik(issuer_cik)
    if (
        original_cik is None
        or current_cik is None
        or original_cik == current_cik
        or filing.available_at > cutoff
        or filing_authentication_failure(
            document,
            accession=filing.accession,
            form=filing.form,
            primary_document=filing.primary_document,
            issuer_cik=original_cik,
            accepted_at=filing.accepted_at,
            public_available_at=filing.available_at,
        )
        is not None
        or _fresh_fetch_metadata_failure(
            raw,
            accession=filing.accession,
            form=filing.form,
            primary_document=filing.primary_document,
            issuer_cik=current_cik,
            accepted_at=filing.accepted_at,
            public_available_at=filing.available_at,
        )
        is not None
        or sec_acceptance_header_source_failure(
            header, accession=filing.accession, form=filing.form
        )
        is not None
        or _normalized_cik(header.provider_metadata.get("issuer_cik")) != current_cik
        or header.published_at != filing.available_at
        or document.provider_metadata.get("form") != filing.form
        or raw.provider_metadata.get("form") != filing.form
        or normalization_media_type(raw.content_type) != "text/html"
        or not has_current_normalization_proof(document, document.sha256, raw.content_type)
        or document.normalized_text_sha256 != normalized_text_sha256
    ):
        return None
    for source, cik in ((raw, current_cik), (document, original_cik)):
        if (
            str(source.canonical_url)
            != f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
            f"{filing.accession.replace('-', '')}/{filing.primary_document}"
            or utc_datetime(source.first_seen_at) < filing.available_at
            or utc_datetime(source.retrieved_at) < utc_datetime(source.first_seen_at)
            or utc_datetime(source.effective_at) != filing.accepted_at
        ):
            return None
    try:
        api_accepted = datetime.fromisoformat(filing.api_accepted_at.replace("Z", "+00:00"))
        retained = object_store.get_immutable(document.object_key)
    except (KeyError, TypeError, ValueError, ClientError):
        return None
    native_header = sec_submission_header(header.raw_bytes)
    for cik in (current_cik, original_cik):
        clock = reconciled_sec_acceptance_clock(
            api_accepted,
            native_header,
            accession=filing.accession,
            cik=cik,
            form=filing.form,
            public_release_index=header.provider_metadata.get("public_release_index"),
            public_observation=header,
        )
        if clock is None or (
            clock.accepted_at != filing.accepted_at
            or clock.public_available_at != filing.available_at
        ):
            return None
    if sha256(retained).hexdigest() != document.sha256 or (
        _TERMINAL_DELIVERY_SCRIPT.sub(b"", retained, count=1)
        != _TERMINAL_DELIVERY_SCRIPT.sub(b"", raw.raw_bytes, count=1)
    ):
        return None
    successor = raw.model_copy(
        update={
            "provider_id": f"{filing.accession}:delivery:{sha256(raw.raw_bytes).hexdigest()}",
            "provider_metadata": raw.provider_metadata | {"delivery_variant_of": str(document.id)},
        }
    )
    stored = ingestor.ingest(successor)
    return stored.record if stored is not None else None


def _normalized_cik(value: object) -> str | None:
    raw = str(value or "")
    if not raw.isdigit() or len(raw) > 10:
        return None
    return raw.zfill(10)


def filing_authentication_failure(
    document: Document | None,
    *,
    accession: str,
    form: str,
    primary_document: str,
    issuer_cik: str,
    accepted_at: datetime,
    public_available_at: datetime | None = None,
) -> str | None:
    if document is None:
        return "filing_authentication_failed:document_missing_after_ingest"
    source = document.source
    if source.name != "sec_edgar":
        return "filing_authentication_failed:source_name_mismatch"
    if source.source_type != SourceType.SEC:
        return "filing_authentication_failed:source_type_mismatch"
    if source.evidence_tier != EvidenceTier.PRIMARY:
        return "filing_authentication_failed:evidence_tier_mismatch"
    if document.provider_id != accession:
        return "filing_authentication_failed:provider_id_mismatch"
    if not document.normalized_text.strip():
        return "filing_authentication_failed:empty_normalized_text"
    canonical_url = str(document.canonical_url)
    accession_path = accession.replace("-", "")
    if not canonical_url.startswith("https://www.sec.gov/Archives/edgar/data/"):
        return "filing_authentication_failed:canonical_url_not_sec_archive"
    if f"/{accession_path}/" not in canonical_url:
        return "filing_authentication_failed:accession_path_mismatch"
    if not sec_primary_document_url_matches(
        canonical_url,
        document.provider_metadata,
        issuer_cik=issuer_cik,
        accession=accession,
        form=form,
        primary_document=primary_document,
    ):
        return "filing_authentication_failed:primary_document_path_mismatch"
    metadata = document.provider_metadata
    if metadata.get("authenticated_origin") != "https://www.sec.gov":
        return "filing_authentication_failed:authenticated_origin_mismatch"
    if metadata.get("primary_document_resolved") is not True:
        return "filing_authentication_failed:primary_document_not_resolved"
    if metadata.get("accession") != accession:
        return "filing_authentication_failed:metadata_accession_mismatch"
    if str(metadata.get("form") or "").removesuffix("/A") != form.removesuffix("/A"):
        return "filing_authentication_failed:metadata_form_mismatch"
    if metadata.get("primary_document") != primary_document:
        return "filing_authentication_failed:metadata_primary_document_mismatch"
    expected_cik = _normalized_cik(issuer_cik)
    if expected_cik is None or _normalized_cik(metadata.get("issuer_cik")) != expected_cik:
        return "filing_authentication_failed:issuer_cik_mismatch"
    if utc_datetime(document.published_at) != utc_datetime(public_available_at or accepted_at):
        return "filing_authentication_failed:accepted_at_mismatch"
    if (
        public_available_at is not None
        and public_available_at != accepted_at
        and metadata.get("header_accepted_at") != utc_datetime(accepted_at).isoformat()
    ):
        return "filing_authentication_failed:accepted_at_mismatch"
    return None


def _fresh_fetch_identity_failure(
    raw: RawDocument,
    *,
    accession: str,
    form: str,
    primary_document: str,
    issuer_cik: str,
    accepted_at: datetime,
    public_available_at: datetime | None = None,
) -> str | None:
    if raw.source_name != "sec_edgar":
        return "filing_authentication_failed:source_name_mismatch"
    if raw.source_type != SourceType.SEC:
        return "filing_authentication_failed:source_type_mismatch"
    if raw.evidence_tier != EvidenceTier.PRIMARY:
        return "filing_authentication_failed:evidence_tier_mismatch"
    if raw.provider_id != accession:
        return "filing_authentication_failed:provider_id_mismatch"
    return None


def _fresh_fetch_metadata_failure(
    raw: RawDocument,
    *,
    accession: str,
    form: str,
    primary_document: str,
    issuer_cik: str,
    accepted_at: datetime,
    public_available_at: datetime | None = None,
) -> str | None:
    canonical_url = str(raw.canonical_url)
    accession_path = accession.replace("-", "")
    if not canonical_url.startswith("https://www.sec.gov/Archives/edgar/data/"):
        return "filing_authentication_failed:canonical_url_not_sec_archive"
    if f"/{accession_path}/" not in canonical_url:
        return "filing_authentication_failed:accession_path_mismatch"
    if not sec_primary_document_url_matches(
        canonical_url,
        raw.provider_metadata,
        issuer_cik=issuer_cik,
        accession=accession,
        form=form,
        primary_document=primary_document,
    ):
        return "filing_authentication_failed:primary_document_path_mismatch"
    metadata = raw.provider_metadata
    if metadata.get("authenticated_origin") != "https://www.sec.gov":
        return "filing_authentication_failed:authenticated_origin_mismatch"
    if metadata.get("primary_document_resolved") is not True:
        return "filing_authentication_failed:primary_document_not_resolved"
    if metadata.get("accession") != accession:
        return "filing_authentication_failed:metadata_accession_mismatch"
    if str(metadata.get("form") or "").removesuffix("/A") != form.removesuffix("/A"):
        return "filing_authentication_failed:metadata_form_mismatch"
    if metadata.get("primary_document") != primary_document:
        return "filing_authentication_failed:metadata_primary_document_mismatch"
    expected_cik = _normalized_cik(issuer_cik)
    if expected_cik is None or _normalized_cik(metadata.get("issuer_cik")) != expected_cik:
        return "filing_authentication_failed:issuer_cik_mismatch"
    if utc_datetime(raw.published_at) != utc_datetime(public_available_at or accepted_at):
        return "filing_authentication_failed:accepted_at_mismatch"
    if (
        public_available_at is not None
        and public_available_at != accepted_at
        and metadata.get("header_accepted_at") != utc_datetime(accepted_at).isoformat()
    ):
        return "filing_authentication_failed:accepted_at_mismatch"
    if (
        any(t.tzinfo is None for t in (raw.first_seen_at, raw.retrieved_at, raw.effective_at))
        or raw.first_seen_at < utc_datetime(public_available_at or accepted_at)
        or raw.retrieved_at < raw.first_seen_at
        or raw.effective_at != utc_datetime(accepted_at)
    ):
        return "filing_authentication_failed:source_clock_mismatch"
    return None


def _fresh_fetch_authentication_failure(
    raw: RawDocument,
    normalized: NormalizedDocument,
    *,
    accession: str,
    form: str,
    primary_document: str,
    issuer_cik: str,
    accepted_at: datetime,
    public_available_at: datetime | None = None,
) -> str | None:
    failure = _fresh_fetch_identity_failure(
        raw,
        accession=accession,
        form=form,
        primary_document=primary_document,
        issuer_cik=issuer_cik,
        accepted_at=accepted_at,
        public_available_at=public_available_at,
    )
    if failure is not None:
        return failure
    failure = _fresh_fetch_metadata_failure(
        raw,
        accession=accession,
        form=form,
        primary_document=primary_document,
        issuer_cik=issuer_cik,
        accepted_at=accepted_at,
        public_available_at=public_available_at,
    )
    if failure is not None:
        return failure
    if not normalized.text.strip():
        return "filing_authentication_failed:empty_normalized_text"
    return None


def _linked_content_failure(
    document: Document | None,
    *,
    raw_sha256: str,
    normalized_text_sha256: str,
    object_key: str | None = None,
    content_type: str | None = None,
) -> str | None:
    if document is None:
        return "filing_authentication_failed:linked_content_missing"
    if document.source.name != "sec_edgar":
        return "filing_authentication_failed:linked_source_name_mismatch"
    if document.source.source_type != SourceType.SEC:
        return "filing_authentication_failed:linked_source_type_mismatch"
    if document.source.evidence_tier != EvidenceTier.PRIMARY:
        return "filing_authentication_failed:linked_evidence_tier_mismatch"
    if document.sha256 != raw_sha256:
        return "filing_authentication_failed:content_hash_mismatch"
    if not document.normalized_text.strip():
        return "filing_authentication_failed:linked_empty_normalized_text"
    if (
        document.normalized_text_sha256 != normalized_text_sha256
        or sha256(document.normalized_text.encode()).hexdigest() != normalized_text_sha256
    ):
        return "filing_authentication_failed:normalized_text_hash_mismatch"
    if content_type is not None and normalization_media_type(
        document.content_type
    ) != normalization_media_type(content_type):
        return "filing_authentication_failed:content_type_mismatch"
    if not document.object_key or (object_key is not None and document.object_key != object_key):
        return "filing_authentication_failed:object_reference_mismatch"
    return None


def _fetch_provenance(
    raw: RawDocument,
    *,
    issuer_cik: str,
    raw_sha256: str,
    normalized_text_sha256: str,
) -> dict[str, object]:
    return {
        "contract": "sec-targeted-filing-fetch.v1",
        "source_name": raw.source_name,
        "source_type": raw.source_type.value,
        "evidence_tier": raw.evidence_tier.value,
        "provider_id": raw.provider_id,
        "issuer_cik": _normalized_cik(issuer_cik),
        "published_at": utc_datetime(raw.published_at).isoformat(),
        "accepted_at": raw.provider_metadata.get("header_accepted_at"),
        "canonical_url": str(raw.canonical_url),
        "authenticated_origin": raw.provider_metadata.get("authenticated_origin"),
        "primary_document_resolved": raw.provider_metadata.get("primary_document_resolved"),
        "primary_document": raw.provider_metadata.get("primary_document"),
        "form": raw.provider_metadata.get("form"),
        "raw_sha256": raw_sha256,
        "normalized_text_sha256": normalized_text_sha256,
        **(
            {"xml_primary_index": raw.provider_metadata["xml_primary_index"]}
            if "xml_primary_index" in raw.provider_metadata
            else {}
        ),
    }


def manifest_entry_authentication_failure(
    entry: dict[str, object],
    document: Document | None,
    *,
    accession: str,
    form: str,
    primary_document: str,
    issuer_cik: str,
    accepted_at: datetime,
    public_available_at: datetime | None = None,
    manifest_cutoff: datetime | None = None,
    source_documents: dict[str, Document] | None = None,
    decision_cutoff: datetime | None = None,
) -> str | None:
    interpretation = (
        document.provider_metadata.get(IMAGE_INTERPRETATION_METADATA_KEY) if document else None
    )
    if interpretation is not None or entry.get("image_interpretation") is not None:
        from quant_research.services.reviewed_image_sources import authenticated_image_source

        if (
            document is None
            or not isinstance(interpretation, dict)
            or entry.get("image_interpretation") != interpretation
            or source_documents is None
            or decision_cutoff is None
        ):
            return "filing_authentication_failed:image_dependency_missing"
        try:
            authenticated_image_source(document, source_documents, decision_cutoff)
        except (ValueError, KeyError, TypeError):
            return "filing_authentication_failed:image_dependency_mismatch"
    decoding = document.provider_metadata.get(PDF_DECODING_METADATA_KEY) if document else None
    if decoding is not None or entry.get("pdf_decoding") is not None:
        from quant_research.services.issuer_financial_sources import authenticated_font_documents

        if (
            document is None
            or not isinstance(decoding, dict)
            or entry.get("pdf_decoding") != decoding
            or source_documents is None
            or decision_cutoff is None
        ):
            return "filing_authentication_failed:font_dependency_missing"
        try:
            authenticated_font_documents(document, source_documents, decision_cutoff)
        except (ValueError, KeyError, TypeError):
            return "filing_authentication_failed:font_dependency_mismatch"
    provenance = entry.get("fetch_provenance")
    variation = entry.get("delivery_variation")
    if variation is not None:
        retained_failure = filing_authentication_failure(
            document,
            accession=accession,
            form=form,
            primary_document=primary_document,
            issuer_cik=issuer_cik,
            accepted_at=accepted_at,
            public_available_at=public_available_at,
        )
        scope = variation.get("retained_scope") if isinstance(variation, dict) else None
        if scope is not None and document is not None:
            prior_entry = _retained_scope_entry(
                scope,
                document,
                SecIssuerFiling(
                    accession,
                    form,
                    accepted_at,
                    primary_document,
                    public_available_at=public_available_at,
                ),
                issuer_cik,
                manifest_cutoff,
            )
            if prior_entry is None or prior_entry.get("fetch_provenance") != provenance:
                return "filing_authentication_failed:retained_scope_mismatch"
            retained_failure = None
        if retained_failure is not None:
            return retained_failure
        assert document is not None
        if not isinstance(variation, dict) or not isinstance(provenance, dict):
            return "filing_authentication_failed:delivery_receipt_mismatch"
        observed = variation.get("fetch_provenance")
        observed_hash = variation.get("sha256")
        observed_key = variation.get("object_key")
        if (
            variation.get("contract") != _DELIVERY_VARIATION_CONTRACT
            or variation.get("retained_sha256") != document.sha256
            or variation.get("retained_object_key") != document.object_key
            or document.provider_metadata.get("form") != form
            or (scope is None and document.canonical_url != provenance.get("canonical_url"))
            or not isinstance(observed_hash, str)
            or re.fullmatch(r"[0-9a-f]{64}", observed_hash) is None
            or observed_hash == document.sha256
            or not isinstance(observed_key, str)
            or not observed_key.startswith("sec_filing_delivery/")
            or not observed_key.endswith(f"/{observed_hash}-{accession}")
            or observed != provenance | {"raw_sha256": observed_hash}
        ):
            return "filing_authentication_failed:delivery_receipt_mismatch"
        acquisition_times: dict[str, datetime] = {}
        for field in ("first_seen_at", "retrieved_at", "effective_at"):
            if (
                variation.get(f"retained_{field}")
                != utc_datetime(getattr(document, field)).isoformat()
            ):
                return "filing_authentication_failed:delivery_receipt_mismatch"
            try:
                observed_at = datetime.fromisoformat(str(variation.get(field)))
            except ValueError:
                return "filing_authentication_failed:delivery_receipt_mismatch"
            if observed_at.tzinfo is None:
                return "filing_authentication_failed:delivery_receipt_mismatch"
            acquisition_times[field] = observed_at
        if (
            acquisition_times["first_seen_at"] < utc_datetime(public_available_at or accepted_at)
            or acquisition_times["retrieved_at"] < acquisition_times["first_seen_at"]
            or acquisition_times["effective_at"] != utc_datetime(accepted_at)
        ):
            return "filing_authentication_failed:delivery_receipt_mismatch"
    if not isinstance(provenance, dict):
        return filing_authentication_failure(
            document,
            accession=accession,
            form=form,
            primary_document=primary_document,
            issuer_cik=issuer_cik,
            accepted_at=accepted_at,
            public_available_at=public_available_at,
        )
    if (
        public_available_at is not None
        and public_available_at != accepted_at
        and provenance.get("accepted_at") != utc_datetime(accepted_at).isoformat()
    ):
        return "filing_authentication_failed:accepted_at_mismatch"
    expected_cik = _normalized_cik(issuer_cik)
    canonical_url = str(provenance.get("canonical_url") or "")
    accession_path = accession.replace("-", "")
    expected_values = (
        ("contract", "sec-targeted-filing-fetch.v1", "fetch_contract_mismatch"),
        ("source_name", "sec_edgar", "source_name_mismatch"),
        ("source_type", SourceType.SEC.value, "source_type_mismatch"),
        ("evidence_tier", EvidenceTier.PRIMARY.value, "evidence_tier_mismatch"),
        ("provider_id", accession, "provider_id_mismatch"),
        ("issuer_cik", expected_cik, "issuer_cik_mismatch"),
        (
            "published_at",
            utc_datetime(public_available_at or accepted_at).isoformat(),
            "public_available_at_mismatch",
        ),
        ("authenticated_origin", "https://www.sec.gov", "authenticated_origin_mismatch"),
        ("primary_document_resolved", True, "primary_document_not_resolved"),
        ("primary_document", primary_document, "metadata_primary_document_mismatch"),
        ("form", form, "metadata_form_mismatch"),
        ("raw_sha256", entry.get("sha256"), "content_hash_mismatch"),
    )
    for key, expected, reason in expected_values:
        if expected is None or provenance.get(key) != expected:
            return f"filing_authentication_failed:{reason}"
    if not canonical_url.startswith("https://www.sec.gov/Archives/edgar/data/"):
        return "filing_authentication_failed:canonical_url_not_sec_archive"
    if f"/{accession_path}/" not in canonical_url:
        return "filing_authentication_failed:accession_path_mismatch"
    if not sec_primary_document_url_matches(
        canonical_url,
        provenance,
        issuer_cik=issuer_cik,
        accession=accession,
        form=form,
        primary_document=primary_document,
    ):
        return "filing_authentication_failed:primary_document_path_mismatch"
    text_hash = provenance.get("normalized_text_sha256")
    if not isinstance(text_hash, str) or len(text_hash) != 64:
        return "filing_authentication_failed:normalized_text_hash_mismatch"
    raw_hash = provenance.get("raw_sha256")
    if not isinstance(raw_hash, str):
        return "filing_authentication_failed:content_hash_mismatch"
    object_key = entry.get("object_key")
    if not isinstance(object_key, str):
        return "filing_authentication_failed:object_reference_mismatch"
    return _linked_content_failure(
        document,
        raw_sha256=raw_hash,
        normalized_text_sha256=text_hash,
        object_key=object_key,
    )


def document_identity_sha256(document: Document) -> str:
    """Freeze every mutable source identity field used by inventory renewal."""
    return sha256(
        json.dumps(
            {
                "id": str(document.id),
                "source_id": str(document.source_id),
                "source_name": document.source.name,
                "source_type": document.source.source_type.value,
                "evidence_tier": document.source.evidence_tier.value,
                **{
                    field: getattr(document, field)
                    for field in (
                        "provider_id",
                        "canonical_url",
                        "title",
                        "content_type",
                        "object_key",
                        "sha256",
                        "normalized_text_sha256",
                        "provider_metadata",
                    )
                },
                "actual_normalized_text_sha256": sha256(
                    document.normalized_text.encode()
                ).hexdigest(),
                **{
                    field: utc_datetime(getattr(document, field)).isoformat()
                    for field in (
                        "published_at",
                        "effective_at",
                        "first_seen_at",
                        "retrieved_at",
                    )
                },
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def issuer_filing_manifest_hash(payload: dict[str, object]) -> str:
    return sha256(
        json.dumps(
            {
                "schema_version": payload.get("schema_version"),
                "issuer_cik": payload.get("issuer_cik"),
                "cutoff": payload.get("cutoff"),
                "window_start": payload.get("window_start"),
                "listed_accessions": payload.get("listed_accessions"),
                "documents": payload.get("documents"),
                "clock_sources": payload.get("clock_sources"),
                **(
                    {"component_accessions": payload["component_accessions"]}
                    if "component_accessions" in payload
                    else {}
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def retained_issuer_filing_evidence(
    session: Session,
    object_store: ImmutableObjectStore,
    security: Security,
    manifest: SecIssuerFilingManifest,
    *,
    headers: MutableMapping[str, RawDocument | BaseException] | None = None,
    bodies: MutableMapping[str, RawDocument | BaseException] | None = None,
    deadline: float | None = None,
) -> tuple[
    MutableMapping[str, RawDocument | BaseException],
    MutableMapping[str, RawDocument | BaseException],
]:
    """Resume missing current evidence from independently authenticated immutable receipts."""
    bodies = {} if bodies is None else bodies
    headers = {} if headers is None else headers
    required_bodies = {filing.accession for filing in manifest.filings}
    filings = {
        filing.accession: filing for filing in (*manifest.clock_candidates, *manifest.filings)
    }
    needed = {
        accession
        for accession in filings
        if not isinstance(headers.get(accession), RawDocument)
        or (accession in required_bodies and not isinstance(bodies.get(accession), RawDocument))
    }
    if not needed or (deadline is not None and monotonic() >= deadline):
        return headers, bodies
    receipt = FundamentalSnapshot.metrics["sec_filing_evidence_manifest"]
    history = session.execute(
        select(FundamentalSnapshot.as_of, receipt)
        .where(
            FundamentalSnapshot.security_id == security.id,
            FundamentalSnapshot.as_of <= manifest.cutoff,
            receipt["schema_version"].as_string() == "sec-issuer-filing-manifest.v2",
            receipt["clock_sources"].as_string() != "{}",
        )
        .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
        .execution_options(yield_per=1)
    )
    try:
        while needed and (deadline is None or monotonic() < deadline):
            row = history.fetchone()
            if row is None:
                break
            observed_at, payload = row
            if (
                not isinstance(payload, dict)
                or payload.get("issuer_security_id") != str(security.id)
                or payload.get("issuer_cik") != manifest.cik
                or payload.get("manifest_hash") != issuer_filing_manifest_hash(payload)
                or not isinstance(payload.get("documents"), list)
                or not isinstance(payload.get("clock_sources"), dict)
            ):
                continue
            entries = {
                entry.get("accession"): entry
                for entry in payload["documents"]
                if isinstance(entry, dict)
                and isinstance(entry.get("accession"), str)
                and entry["accession"]
            }
            if len(entries) != len(payload["documents"]):
                continue
            for accession, filing in filings.items():
                if deadline is not None and monotonic() >= deadline:
                    return headers, bodies
                if accession not in needed:
                    continue
                saved = payload["clock_sources"].get(accession)
                if (
                    not isinstance(saved, dict)
                    or not isinstance(saved.get("object_key"), str)
                    or not saved["object_key"]
                    or saved.get("api_accepted_at") != filing.api_accepted_at
                ):
                    continue

                try:
                    raw_header = object_store.get_immutable(saved["object_key"])
                    if sha256(raw_header).hexdigest() != saved["sha256"]:
                        continue
                    release = saved.get("public_release_index")
                    if isinstance(release, dict):
                        if (
                            not isinstance(release.get("object_key"), str)
                            or not release["object_key"]
                        ):
                            continue
                        if deadline is not None and monotonic() >= deadline:
                            return headers, bodies
                        release = release | {
                            "raw_bytes_base64": b64encode(
                                object_store.get_immutable(release["object_key"])
                            ).decode("ascii")
                        }
                    api_accepted = datetime.fromisoformat(
                        str(filing.api_accepted_at).replace("Z", "+00:00")
                    )
                    source_observed = (
                        datetime.fromisoformat(saved["public_observation"]["verified_at"])
                        if saved.get("public_availability_basis") == SEC_PUBLIC_OBSERVED_BASIS
                        else utc_datetime(observed_at)
                    )
                    header = RawDocument(
                        provider_id=filing.accession,
                        source_name="sec_edgar",
                        source_type=SourceType.SEC,
                        evidence_tier=EvidenceTier.PRIMARY,
                        canonical_url=saved["source_url"],
                        title=f"SEC index header {filing.accession}",
                        raw_bytes=raw_header,
                        content_type="text/html",
                        published_at=datetime.fromisoformat(saved["public_available_at"]),
                        effective_at=datetime.fromisoformat(saved["accepted_at"]),
                        first_seen_at=source_observed,
                        retrieved_at=source_observed,
                        provider_metadata={
                            "authenticated_origin": "https://www.sec.gov",
                            "accession": filing.accession,
                            "form": filing.form,
                            "issuer_cik": manifest.cik,
                            "public_availability_basis": saved.get("public_availability_basis"),
                            "public_observation": saved.get("public_observation"),
                            **({"public_release_index": release} if release is not None else {}),
                        },
                    )
                    clock = reconciled_sec_acceptance_clock(
                        api_accepted,
                        sec_submission_header(raw_header),
                        accession=filing.accession,
                        cik=manifest.cik,
                        form=filing.form,
                        public_release_index=release,
                        public_observation=header,
                    )
                    if clock is None or not (
                        clock.public_available_at
                        <= utc_datetime(observed_at)
                        <= utc_datetime(manifest.cutoff)
                    ):
                        continue
                    if (
                        sec_acceptance_header_source_failure(
                            header, accession=filing.accession, form=filing.form
                        )
                        is not None
                    ):
                        continue
                    selected_header = headers.get(filing.accession)
                    if isinstance(selected_header, RawDocument):
                        if (
                            sec_acceptance_header_source_failure(
                                selected_header, accession=filing.accession, form=filing.form
                            )
                            is not None
                            or selected_header.effective_at != clock.accepted_at
                            or selected_header.published_at != clock.public_available_at
                        ):
                            continue
                    else:
                        headers[filing.accession] = header
                    if filing.accession not in required_bodies or isinstance(
                        bodies.get(filing.accession), RawDocument
                    ):
                        needed.remove(filing.accession)
                        continue
                    entry = entries.get(filing.accession)
                    if not isinstance(entry, dict) or entry.get("status") != "persisted":
                        continue
                    document = session.get(Document, UUID(str(entry.get("document_id"))))
                    decoding_sources: dict[str, Document] | None = None
                    decoding = entry.get("pdf_decoding") or entry.get("image_interpretation")
                    if isinstance(decoding, dict):
                        refs = decoding.get("source_documents")
                        expected_roles = (
                            {"font_index", "font_source"}
                            if entry.get("pdf_decoding") is not None
                            else {"complete_submission"}
                        )
                        if not isinstance(refs, dict) or set(refs) != expected_roles:
                            continue
                        try:
                            source_ids = [UUID(str(row["document_id"])) for row in refs.values()]
                        except (KeyError, TypeError, ValueError):
                            continue
                        decoding_sources = {
                            str(row.id): row
                            for row in session.scalars(
                                select(Document).where(Document.id.in_(source_ids))
                            )
                        }
                    if (
                        manifest_entry_authentication_failure(
                            entry,
                            document,
                            accession=filing.accession,
                            form=filing.form,
                            primary_document=filing.primary_document,
                            issuer_cik=manifest.cik,
                            accepted_at=clock.accepted_at,
                            public_available_at=clock.public_available_at,
                            manifest_cutoff=manifest.cutoff,
                            source_documents=decoding_sources,
                            decision_cutoff=manifest.cutoff,
                        )
                        is not None
                    ):
                        continue
                    assert document is not None
                    if (
                        document.effective_at is None
                        or utc_datetime(document.effective_at) != clock.accepted_at
                        or not (
                            clock.public_available_at
                            <= utc_datetime(document.first_seen_at)
                            <= utc_datetime(document.retrieved_at)
                            <= utc_datetime(manifest.cutoff)
                        )
                    ):
                        continue
                    if deadline is not None and monotonic() >= deadline:
                        return headers, bodies
                    provenance = entry["fetch_provenance"]
                    if (
                        decoding is not None
                        and document.canonical_url != provenance["canonical_url"]
                    ):
                        # Shared bytes do not make acquisition identities equal.
                        continue
                    body = object_store.get_immutable(str(entry["object_key"]))
                    if sha256(body).hexdigest() != entry["sha256"]:
                        continue
                    bodies[filing.accession] = RawDocument(
                        provider_id=filing.accession,
                        source_name="sec_edgar",
                        source_type=SourceType.SEC,
                        evidence_tier=EvidenceTier.PRIMARY,
                        canonical_url=provenance["canonical_url"],
                        title=document.title,
                        raw_bytes=body,
                        content_type=document.content_type,
                        published_at=clock.public_available_at,
                        effective_at=clock.accepted_at,
                        first_seen_at=utc_datetime(document.first_seen_at),
                        retrieved_at=utc_datetime(document.retrieved_at),
                        provider_metadata=dict(document.provider_metadata)
                        if any(
                            key in document.provider_metadata
                            for key in (
                                PDF_DECODING_METADATA_KEY,
                                IMAGE_INTERPRETATION_METADATA_KEY,
                            )
                        )
                        else {
                            "authenticated_origin": provenance["authenticated_origin"],
                            "primary_document_resolved": provenance["primary_document_resolved"],
                            "primary_document": filing.primary_document,
                            "accession": filing.accession,
                            "form": filing.form,
                            "issuer_cik": manifest.cik,
                            "header_accepted_at": clock.accepted_at.isoformat(),
                            **(
                                {"xml_primary_index": provenance["xml_primary_index"]}
                                if "xml_primary_index" in provenance
                                else {}
                            ),
                        },
                    )
                    needed.remove(filing.accession)
                except (KeyError, TypeError, ValueError):
                    # Invalid retained evidence must be reacquired, never counted as coverage.
                    continue
                except ClientError as error:
                    if error.response.get("Error", {}).get("Code") not in {"NoSuchKey", "404"}:
                        raise
    finally:
        history.close()
    return headers, bodies


def retained_indexed_filing(
    session: Session, object_store: ImmutableObjectStore, filing: SecHistoricalFiling
) -> RawDocument | None:
    """Reuse a complete public submission only after checking its native source proof."""
    url = f"https://www.sec.gov/Archives/{filing.archive_path}"
    document = session.scalar(
        select(Document)
        .join(Source)
        .where(
            Source.name == "sec_edgar",
            Source.source_type == SourceType.SEC,
            Source.evidence_tier == EvidenceTier.PRIMARY,
            Document.provider_id.in_([filing.accession, f"{filing.accession}:complete-submission"]),
            Document.canonical_url == url,
            ~Document.object_key.startswith("expired:"),
            ~Document.object_key.startswith("expiring:"),
        )
        .order_by(Document.retrieved_at.desc(), Document.id.desc())
        .limit(1)
    )
    if document is None:
        return None
    metadata = document.provider_metadata
    if (
        metadata.get("authenticated_origin") != "https://www.sec.gov"
        or metadata.get("complete_submission") is not True
        or metadata.get("issuer_cik") != filing.cik
        or metadata.get("accession") != filing.accession
        or metadata.get("archive_path") != filing.archive_path
        or metadata.get("form") != filing.form
        or document.effective_at is None
    ):
        return None
    try:
        body = object_store.get_immutable(document.object_key)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
            return None
        raise
    header = sec_submission_header(body)
    if (
        sha256(body).hexdigest() != document.sha256
        or header is None
        or header.private_to_public
        or header.accession != filing.accession
        or filing.cik not in header.filer_ciks
        or header.form != filing.form
        or header.accepted_at != utc_datetime(document.effective_at)
        or header.accepted_at != utc_datetime(document.published_at)
        or metadata.get("header_accepted_at") != header.accepted_at.isoformat()
        or metadata.get("public_available_at") != header.accepted_at.isoformat()
    ):
        return None
    return RawDocument(
        provider_id=filing.accession,
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=url,
        title=document.title,
        raw_bytes=body,
        content_type=document.content_type,
        published_at=utc_datetime(document.published_at),
        first_seen_at=utc_datetime(document.first_seen_at),
        retrieved_at=utc_datetime(document.retrieved_at),
        effective_at=utc_datetime(document.effective_at),
        provider_metadata=metadata,
    )


def _rejected_filing_receipt(
    object_store: ImmutableObjectStore, raw: RawDocument, reason: str
) -> dict[str, object]:
    digest = sha256(raw.raw_bytes).hexdigest()
    key = object_store.put_immutable("sec_rejected_filing", raw.provider_id, raw.raw_bytes)
    if not key or sha256(object_store.get_immutable(key)).hexdigest() != digest:
        raise ValueError("rejected_filing_receipt_integrity_failed")
    return {
        "object_key": key,
        "sha256": digest,
        "source": raw.model_dump(mode="json", exclude={"raw_bytes"}),
        "reason": reason,
    }


def persist_issuer_filing_manifest(
    session: Session,
    object_store: ImmutableObjectStore,
    security: Security,
    manifest: SecIssuerFilingManifest,
    fetched: Mapping[str, RawDocument | BaseException],
    *,
    clock_headers: Mapping[str, RawDocument | BaseException] | None = None,
    canonical_filings: MutableMapping[str, RawDocument | BaseException] | None = None,
    pdf_normalizations: Mapping[str, tuple[PdfFontDependency, NormalizedDocument]] | None = None,
    image_dependencies: Mapping[str, ReviewedImageDependency] | None = None,
) -> dict[str, object]:
    """Persist exact bodies, optionally returning authenticated bodies for financial parsing.

    The output map preserves retained bytes/timestamps for recognized delivery variants;
    the input fetch map remains unchanged and the manifest retains both observations.
    """

    ingestor = DocumentIngestor(session, object_store)
    documents: list[dict[str, object]] = []
    unresolved: list[str] = []
    observed_after_cutoff: list[str] = []
    clock_sources: dict[str, dict[str, object]] = {}
    if clock_headers is not None:
        for filing in manifest.clock_candidates or manifest.filings:
            header = clock_headers.get(filing.accession)
            if not isinstance(header, RawDocument) or filing.api_accepted_at is None:
                unresolved.append(filing.accession)
                continue
            try:
                api_accepted_at = datetime.fromisoformat(
                    filing.api_accepted_at.replace("Z", "+00:00")
                )
            except ValueError:
                unresolved.append(filing.accession)
                continue
            if (
                sec_acceptance_header_source_failure(
                    header, accession=filing.accession, form=filing.form
                )
                is not None
            ):
                unresolved.append(filing.accession)
                continue
            clock = reconciled_sec_acceptance_clock(
                api_accepted_at,
                sec_submission_header(header.raw_bytes),
                accession=filing.accession,
                cik=security.cik or manifest.cik,
                form=filing.form,
                public_release_index=header.provider_metadata.get("public_release_index"),
                public_observation=header,
            )
            if (
                clock is None
                or clock.accepted_at != filing.accepted_at
                or clock.public_available_at != filing.available_at
                or header.published_at != clock.public_available_at
            ):
                unresolved.append(filing.accession)
                continue
            clock_sources[filing.accession] = {
                "form": filing.form,
                "primary_document": filing.primary_document,
                "api_accepted_at": filing.api_accepted_at,
                "accepted_at": utc_datetime(clock.accepted_at).isoformat(),
                "public_available_at": utc_datetime(clock.public_available_at).isoformat(),
                "public_availability_basis": clock.public_availability_basis,
                "object_key": object_store.put_immutable(
                    "sec_index_header", filing.accession, header.raw_bytes
                ),
                "sha256": sha256(header.raw_bytes).hexdigest(),
                "source_url": str(header.canonical_url),
            }
            if clock.public_availability_basis == SEC_PUBLIC_OBSERVED_BASIS:
                clock_sources[filing.accession]["public_observation"] = header.provider_metadata[
                    "public_observation"
                ]
                if clock.public_available_at > manifest.cutoff:
                    observed_after_cutoff.append(filing.accession)
            release = header.provider_metadata.get("public_release_index")
            if isinstance(release, dict):
                clock_sources[filing.accession]["public_release_index"] = {
                    "authenticated_origin": release["authenticated_origin"],
                    "source_url": release["source_url"],
                    "sha256": release["sha256"],
                    "object_key": object_store.put_immutable(
                        "sec_public_release_index",
                        str(release["sha256"]),
                        b64decode(release["raw_bytes_base64"], validate=True),
                    ),
                }
    for filing in manifest.filings:
        result = fetched.get(filing.accession)
        accepted_at = utc_datetime(filing.accepted_at).isoformat()
        if not isinstance(result, RawDocument):
            unresolved.append(filing.accession)
            failure = (
                {
                    "type": type(result).__name__,
                    "message": str(result)[:300],
                }
                if isinstance(result, BaseException)
                else {"type": "missing_fetch_result", "message": "filing fetch returned no result"}
            )
            documents.append(
                {
                    "accession": filing.accession,
                    "form": filing.form,
                    "accepted_at": accepted_at,
                    "public_available_at": utc_datetime(filing.available_at).isoformat(),
                    "primary_document": filing.primary_document,
                    "status": "unresolved",
                    "document_id": None,
                    "sha256": None,
                    "failure": failure,
                }
            )
            continue
        raw_sha256 = sha256(result.raw_bytes).hexdigest()
        decoded = (pdf_normalizations or {}).get(filing.accession)
        expected_decoding = decoded[0].receipt(result) if decoded is not None else None
        image_dependency = (image_dependencies or {}).get(filing.accession)
        expected_image = image_dependency.receipt(result) if image_dependency is not None else None
        document = next(
            (
                stored
                for stored in session.scalars(select(Document).where(Document.sha256 == raw_sha256))
                if has_current_normalization_proof(stored, raw_sha256, result.content_type)
                and (
                    normalization_receipt_matches(
                        {
                            key: value
                            for key, value in stored.provider_metadata.get(
                                IMAGE_INTERPRETATION_METADATA_KEY, {}
                            ).items()
                            if key not in {"normalized_text_sha256", "section_offsets_sha256"}
                        },
                        expected_image,
                    )
                    if expected_image is not None
                    else IMAGE_INTERPRETATION_METADATA_KEY not in stored.provider_metadata
                )
                and (
                    normalization_receipt_matches(
                        {
                            key: value
                            for key, value in stored.provider_metadata.get(
                                PDF_DECODING_METADATA_KEY, {}
                            ).items()
                            if key not in {"normalized_text_sha256", "section_offsets_sha256"}
                        },
                        expected_decoding,
                    )
                    if expected_decoding is not None
                    else PDF_DECODING_METADATA_KEY not in stored.provider_metadata
                )
            ),
            None,
        )
        normalized_text_sha256: str | None = None
        authentication_failure: str | None = None
        if document is not None:
            authentication_failure = _fresh_fetch_identity_failure(
                result,
                accession=filing.accession,
                form=filing.form,
                primary_document=filing.primary_document,
                issuer_cik=security.cik or manifest.cik,
                accepted_at=filing.accepted_at,
                public_available_at=filing.available_at,
            ) or _fresh_fetch_metadata_failure(
                result,
                accession=filing.accession,
                form=filing.form,
                primary_document=filing.primary_document,
                issuer_cik=security.cik or manifest.cik,
                accepted_at=filing.accepted_at,
                public_available_at=filing.available_at,
            )
            normalized_text_sha256 = sha256(document.normalized_text.encode()).hexdigest()
            if authentication_failure is None:
                authentication_failure = _linked_content_failure(
                    document,
                    raw_sha256=raw_sha256,
                    normalized_text_sha256=normalized_text_sha256,
                    content_type=result.content_type,
                )
        else:
            document = None
            try:
                ingest = ingestor.ingest_validated(
                    result,
                    partial(
                        _fresh_fetch_authentication_failure,
                        result,
                        accession=filing.accession,
                        form=filing.form,
                        primary_document=filing.primary_document,
                        issuer_cik=security.cik or manifest.cik,
                        accepted_at=filing.accepted_at,
                        public_available_at=filing.available_at,
                    ),
                    pdf_font_dependency=decoded[0] if decoded else None,
                    image_dependency=image_dependency,
                    normalized=decoded[1] if decoded else None,
                )
            except PyPdfError as exc:
                rejected = None
                # Only an authenticated original's resource refusal is deferrable.
                identity: dict[str, Any] = {
                    "accession": filing.accession,
                    "form": filing.form,
                    "primary_document": filing.primary_document,
                    "issuer_cik": security.cik or manifest.cik,
                    "accepted_at": filing.accepted_at,
                    "public_available_at": filing.available_at,
                }
                identity_failure = _fresh_fetch_identity_failure(
                    result, **identity
                ) or _fresh_fetch_metadata_failure(result, **identity)
                if isinstance(exc, LimitReachedError) and identity_failure is None:
                    rejected = _rejected_filing_receipt(object_store, result, str(exc)[:300])
                unresolved.append(filing.accession)
                documents.append(
                    {
                        "accession": filing.accession,
                        "form": filing.form,
                        "accepted_at": accepted_at,
                        "public_available_at": utc_datetime(filing.available_at).isoformat(),
                        "primary_document": filing.primary_document,
                        "status": "unresolved",
                        "document_id": None,
                        "sha256": None,
                        **({"rejected_receipt": rejected} if rejected is not None else {}),
                        "failure": {
                            "type": "filing_authentication_failed"
                            if identity_failure
                            else type(exc).__name__,
                            "message": identity_failure or str(exc)[:300],
                        },
                    }
                )
                continue
            normalized = ingest.normalized
            raw_sha256 = normalized.sha256
            normalized_text_sha256 = sha256(normalized.text.encode()).hexdigest()
            authentication_failure = ingest.validation_failure
            if ingest.stored is not None:
                document = ingest.stored.record
            else:
                document = session.scalar(
                    select(Document).where(
                        Document.sha256 == raw_sha256,
                        Document.normalized_text_sha256 == normalized_text_sha256,
                    )
                )
                if document is None:
                    document = session.scalar(select(Document).where(Document.sha256 == raw_sha256))
                if document is None:
                    source = session.scalar(select(Source).where(Source.name == "sec_edgar"))
                    document = (
                        session.scalar(
                            select(Document)
                            .where(
                                Document.source_id == source.id if source is not None else False,
                                or_(
                                    Document.provider_id == filing.accession,
                                    Document.provider_id
                                    == f"{filing.accession}:delivery:" + Document.sha256,
                                ),
                                Document.normalized_text_sha256 == normalized_text_sha256,
                            )
                            .order_by(
                                (
                                    Document.provider_metadata["issuer_cik"].as_string()
                                    == _normalized_cik(security.cik or manifest.cik)
                                ).desc(),
                                (Document.provider_id == filing.accession).desc(),
                                Document.id,
                            )
                        )
                        if source is not None
                        else None
                    )
            if authentication_failure is None:
                authentication_failure = _linked_content_failure(
                    document,
                    raw_sha256=raw_sha256,
                    normalized_text_sha256=normalized_text_sha256,
                    content_type=result.content_type,
                )
        delivery_variation = None
        if authentication_failure == "filing_authentication_failed:content_hash_mismatch":
            variant = _retained_delivery_variant(
                result,
                document,
                object_store,
                session=session,
                security=security,
                cutoff=manifest.cutoff,
                filing=filing,
                issuer_cik=security.cik or manifest.cik,
            )
            if variant is not None:
                result, delivery_variation = variant
                raw_sha256 = sha256(result.raw_bytes).hexdigest()
                authentication_failure = _linked_content_failure(
                    document,
                    raw_sha256=raw_sha256,
                    normalized_text_sha256=normalized_text_sha256 or "",
                    content_type=result.content_type,
                )
            else:
                successor = _cross_role_delivery_successor(
                    result,
                    document,
                    clock_headers.get(filing.accession) if clock_headers is not None else None,
                    object_store,
                    ingestor,
                    filing=filing,
                    issuer_cik=security.cik or manifest.cik,
                    cutoff=manifest.cutoff,
                    normalized_text_sha256=normalized_text_sha256 or "",
                )
                if successor is not None:
                    document = successor
                    authentication_failure = _linked_content_failure(
                        document,
                        raw_sha256=raw_sha256,
                        normalized_text_sha256=normalized_text_sha256 or "",
                        content_type=result.content_type,
                    )
        rejected_receipt = None
        if authentication_failure == "filing_authentication_failed:empty_normalized_text":
            rejected_receipt = _rejected_filing_receipt(
                object_store, result, authentication_failure
            )
        authenticated = authentication_failure is None
        if not authenticated:
            unresolved.append(filing.accession)
        elif document is not None and not has_current_normalization_proof(
            document, raw_sha256, result.content_type
        ):
            record_normalization_proof(document, raw_sha256)
        if authenticated:
            assert document is not None and normalized_text_sha256 is not None
            if canonical_filings is not None:
                canonical_filings[filing.accession] = result
        canonical_provenance = (
            _fetch_provenance(
                result,
                issuer_cik=security.cik or manifest.cik,
                raw_sha256=raw_sha256,
                normalized_text_sha256=normalized_text_sha256,
            )
            if authenticated and normalized_text_sha256 is not None
            else None
        )
        if delivery_variation is not None:
            scope = delivery_variation.get("retained_scope")
            if isinstance(scope, dict) and isinstance(scope.get("entry"), dict):
                canonical_provenance = scope["entry"]["fetch_provenance"]
        documents.append(
            {
                "accession": filing.accession,
                "form": filing.form,
                "accepted_at": accepted_at,
                "public_available_at": utc_datetime(filing.available_at).isoformat(),
                "primary_document": filing.primary_document,
                "status": "persisted" if authenticated else "unresolved",
                "document_id": str(document.id) if authenticated and document is not None else None,
                "sha256": raw_sha256 if authenticated else None,
                **({"rejected_receipt": rejected_receipt} if rejected_receipt is not None else {}),
                **(
                    {"delivery_variation": delivery_variation}
                    if delivery_variation is not None and authenticated
                    else {}
                ),
                **(
                    {
                        "object_key": document.object_key,
                        "document_identity_sha256": document_identity_sha256(document),
                        "fetch_provenance": canonical_provenance,
                        **(
                            {"pdf_decoding": document.provider_metadata[PDF_DECODING_METADATA_KEY]}
                            if PDF_DECODING_METADATA_KEY in document.provider_metadata
                            else {}
                        ),
                        **(
                            {
                                "image_interpretation": document.provider_metadata[
                                    IMAGE_INTERPRETATION_METADATA_KEY
                                ]
                            }
                            if IMAGE_INTERPRETATION_METADATA_KEY in document.provider_metadata
                            else {}
                        ),
                    }
                    if authenticated and document is not None
                    else {}
                ),
                **(
                    {
                        "failure": {
                            "type": "filing_authentication_failed",
                            "message": authentication_failure[:300],
                        }
                    }
                    if authentication_failure is not None
                    else {}
                ),
            }
        )
    complete = bool(
        manifest.metadata_complete
        and manifest.filings
        and not unresolved
        and not observed_after_cutoff
        and len(documents) == len(manifest.filings)
        and (
            clock_headers is None
            or len(clock_sources) == len(manifest.clock_candidates or manifest.filings)
        )
    )
    payload: dict[str, object] = {
        "schema_version": (
            "sec-issuer-filing-manifest.v2"
            if clock_headers is not None
            else "sec-issuer-filing-manifest.v1"
        ),
        "issuer_security_id": str(security.id),
        "issuer_cik": manifest.cik,
        "cutoff": manifest.cutoff.isoformat(),
        "window_start": manifest.window_start.isoformat() if manifest.window_start else None,
        "latest_periodic_accession": manifest.latest_periodic_accession,
        "listed_accessions": [filing.accession for filing in manifest.filings],
        "documents": documents,
        **({"clock_sources": clock_sources} if clock_headers is not None else {}),
        "complete": complete,
        "incomplete_reason": (
            manifest.incomplete_reason
            if not manifest.metadata_complete
            else f"filing_public_observation_after_cutoff:{','.join(observed_after_cutoff)}"
            if observed_after_cutoff
            else f"unresolved_filings:{','.join(unresolved)}"
            if unresolved
            else None
        ),
    }
    payload["manifest_hash"] = issuer_filing_manifest_hash(payload)
    return payload
