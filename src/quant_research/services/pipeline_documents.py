from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from time import perf_counter
from typing import Any, Protocol
from uuid import UUID

import orjson
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from quant_research.adapters.base import ModelProvider
from quant_research.db.models import Claim, Document, MarketEvent, ModelRun, Source
from quant_research.domain.source_schemas import (
    ExtractedEvent,
    NormalizedDocument,
    RawDocument,
    ValidationIssue,
)
from quant_research.processing.normalization_memo import normalize_once
from quant_research.processing.normalize import (
    NORMALIZATION_CONTRACT_SHA256,
    PDF_DECODING_METADATA_KEY,
    PdfFontDependency,
    normalize_document,
    reuse_pdf_normalization,
)
from quant_research.processing.reviewed_images import (
    IMAGE_INTERPRETATION_METADATA_KEY,
    ReviewedImageDependency,
    interpretation_contract_sha256,
    reviewed_image_profile,
)
from quant_research.processing.validate import validate_event
from quant_research.services.pipeline_universe import (
    SecurityUniverse,
    SecurityUniverseSnapshot,
    model_extraction_universe,
)

NORMALIZATION_PROOF_METADATA_KEY = "_contextual_normalization_proof"
DOCUMENT_PAYLOAD_TOMBSTONE = "[payload expired; claims and evidence spans retained]"
# Optional interpretation routes leave ordinary extraction unchanged between these contracts.
# A later normalizer or dependency change automatically disables this compatibility.
_PREVIOUS_NON_PDF_CONTRACT = "b95c1bd1a99fc102b9dbaee3fc12e27915355ab623e1b4955d79dee6f5040857"
_PREVIOUS_PDF_CONTRACT = "afff10cf9ee3083dc73cd1f034191b701bfa87a3e9b83659ada44ec7da0a8475"
_NON_PDF_COMPATIBLE_CONTRACTS: dict[str, tuple[str, ...]] = {
    "cd376f5c1109bb0c510e812f0a176bea3b48cb25f4e342d8a51a3227ebe30c93": (
        _PREVIOUS_NON_PDF_CONTRACT,
        _PREVIOUS_PDF_CONTRACT,
        "be522bfadef804ec53f3c58de4dba87e5eac226a90bd17e9c1bc267b590531fd",
        "291b860371735aa61e9b6a03bc82b3144cb9e3f09068fecf2c88d6b71034d07c",
        "a3e38a7176406d832fe7a9cefc4c38ecefa7b8f9b65991952d142e4d042c4fda",
    ),
}
# The optional dependency route changes no ordinary PDF output from this exact contract.
# Older rotated-text contracts still require original reproduction; decoded proofs never qualify.
_ORDINARY_PDF_COMPATIBLE_CONTRACTS: dict[str, tuple[str, ...]] = {
    "cd376f5c1109bb0c510e812f0a176bea3b48cb25f4e342d8a51a3227ebe30c93": (
        "291b860371735aa61e9b6a03bc82b3144cb9e3f09068fecf2c88d6b71034d07c",
        "a3e38a7176406d832fe7a9cefc4c38ecefa7b8f9b65991952d142e4d042c4fda",
    ),
}
# This exact change replaces only NUL characters; unchanged text keeps its old proof.
_NUL_COMPATIBLE_CONTRACTS = {
    "8e59029e94606eeed85816a4f8f0b6d42c42e257fe03fe887870fcbd3724666c": (
        "cd376f5c1109bb0c510e812f0a176bea3b48cb25f4e342d8a51a3227ebe30c93",
    ),
}
for _current, (_previous,) in _NUL_COMPATIBLE_CONTRACTS.items():
    _NON_PDF_COMPATIBLE_CONTRACTS[_current] = (
        _previous,
        *_NON_PDF_COMPATIBLE_CONTRACTS[_previous],
    )
    _ORDINARY_PDF_COMPATIBLE_CONTRACTS[_current] = (
        _previous,
        *_ORDINARY_PDF_COMPATIBLE_CONTRACTS[_previous],
    )

# Reviewed old receipts remain immutable; each key binds the entire current selected profile/code.
_IMAGE_COMPATIBLE_INTERPRETATIONS = dict(
    [
        (
            "3763b94606c7ded67bd584ceec9c24a9dcc70b739a845b3edc395647dbb70acb",
            "3920cca465701b69fb364cf4f31e511b96db008649511218c76d2b53a258279d",
        ),
        (
            "78d26570954201399733a3ffb8ce516f160084f951515644036c4c87159d0f4f",
            "c008fb9b8a2e3c01de41d300b2b8c61391ad63f2aa74a02c8f804f459c7e9310",
        ),
        (
            "f5e1074d38f1a8215249370aab7abe0859cdfbfd726230f46fbdd08d18c3142e",
            "d35bc8d49167e7aa4f8803a84da383c77c642c8bb1cdff4f9e039eca0cb13d2d",
        ),
        (
            "3ef4013ffdb3afd4c0c388d6f1c321f2445cb12659e9deae74faf928e993c225",
            "7052b086d0a33f7e0b978fab694c9759802fa22f821ee3427a906863cc073e0d",
        ),
        (
            "cf9f37faf42af9527c123321be786cf38418a3dabc2e7f3ff6d6a275997d4cc0",
            "c3d5e1efde42e6801496d03570be5b8b395975faa9cd6cbc65c6ac85ae53438b",
        ),
        (
            "834310d4a2c050723218f678ba257d7e87a5a3bd70ef16dc604b617d249920d1",
            "94fa64dac7d5a4c1faa3475e2a16b7e96842fbbc2fbc7f9c41fe30930470b4f0",
        ),
        (
            "e3c12d75c2ba45a7abd963d765e9cea4951ec19de3279294f8642f130fe31019",
            "9e1d1ac6cdd80e5ec6d81992404be05e0125a5b08109908f41ddfbea193c8211",
        ),
        (
            "2ee4a140d8d55004a3457b61ebdd0dcb5c880cc54cea80903e9425915b166f1c",
            "bd2ae8ea3552f3427b1d08bdefab1b7f6a8140785edc627bba585f139774027c",
        ),
    ]
)
_PDF_COMPATIBLE_DECODERS = dict(
    [
        (
            "6cb19d67e24515eeac3e072f7f8b72a9374571b50a0de8f2561adc2c4205309d",
            "6d42bd2d9b94b4e3a6ca79f284b7e587ecdbb28aedec105dc75b7cf45042c26d",
        ),
    ]
)
_PDF_COMPATIBLE_SOURCE = {
    "original_sha256": "9851a03ccba784e2042678445c7b2c60b3fc50b49203a8d2f5f9ca2e8e60d028",
    "interpreted_at": "2026-10-13T21:53:51+00:00",
    "interpreted_paint": {
        "pages": 100,
        "images_sha256": "d2dc08df9f29938abe65eaad7526071e589ac1fd905886c5977f0b1412d6038f",
        "vectors_sha256": "bc2f60e3f11674faab04a6f027773ca6c34f1d665f1cfcdb6e1b19f2494f0347",
    },
}
_PDF_COMPATIBLE_OUTPUT = {
    "normalized_text_sha256": "ae58144afddcca335a5de82995d1a523f3bfabc66ab181388af1eeb94764f82e",
    "section_offsets_sha256": "b02e9b494df277c3399e4e788e7f6e54684d14d069af703fad69669c3449e23a",
}


def normalization_receipt_matches(retained: object, reproduced: object) -> bool:
    """Compare an immutable receipt to a current replay without rewriting its authority."""
    if retained == reproduced:
        return True
    if not isinstance(retained, dict) or not isinstance(reproduced, dict):
        return False
    if (
        retained.get("contract")
        in {"reviewed-primary-image-regions.v1", "pdf-type3-original-font-decoding.v1"}
        and retained.get("normalization_contract_sha256")
        in _NUL_COMPATIBLE_CONTRACTS.get(NORMALIZATION_CONTRACT_SHA256, ())
        and reproduced.get("normalization_contract_sha256") == NORMALIZATION_CONTRACT_SHA256
    ):
        retained = retained | {"normalization_contract_sha256": NORMALIZATION_CONTRACT_SHA256}
        if retained == reproduced:
            return True
    if reproduced.get("contract") == "reviewed-primary-image-regions.v1":
        field, contracts = "interpretation_contract_sha256", _IMAGE_COMPATIBLE_INTERPRETATIONS
    elif reproduced.get("contract") == "pdf-type3-original-font-decoding.v1" and all(
        reproduced.get(key) == value for key, value in _PDF_COMPATIBLE_SOURCE.items()
    ):
        field, contracts = "decoder_sha256", _PDF_COMPATIBLE_DECODERS
    else:
        return False
    current = reproduced.get(field)
    previous = contracts.get(current) if isinstance(current, str) else None
    return (
        reproduced.get("normalization_contract_sha256") == NORMALIZATION_CONTRACT_SHA256
        and NORMALIZATION_CONTRACT_SHA256
        in (
            "cd376f5c1109bb0c510e812f0a176bea3b48cb25f4e342d8a51a3227ebe30c93",
            *_NUL_COMPATIBLE_CONTRACTS,
        )
        and previous is not None
        and retained.get(field) == previous
        and retained | {field: current} == reproduced
    )


def lock_document_sources(session: Session, source_names: Iterable[str]) -> None:
    """Serialize writers of the same document sources until the surrounding transaction ends."""
    names = sorted(set(source_names))
    if not names:
        return
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        for name in names:
            key = int.from_bytes(
                sha256(f"document-source:{name}".encode()).digest()[:8], "big", signed=True
            )
            session.execute(select(func.pg_advisory_xact_lock(key)))
    elif dialect == "sqlite":
        # SQLite has one writer; reserve it before reading survivors or refreshing proofs.
        session.execute(update(Source).where(Source.name.in_(names)).values(name=Source.name))


def normalization_media_type(content_type: str) -> str:
    """Compare source formats independently of HTTP charset/header spelling."""
    return content_type.partition(";")[0].strip().casefold()


def normalization_proof(document: Document, raw_sha256: str) -> dict[str, Any]:
    proof: dict[str, Any] = {
        "contract_sha256": NORMALIZATION_CONTRACT_SHA256,
        "raw_sha256": raw_sha256,
        "content_type": document.content_type.casefold(),
        "normalized_text_sha256": sha256(document.normalized_text.encode()).hexdigest(),
    }
    if PDF_DECODING_METADATA_KEY in document.provider_metadata:
        proof["pdf_decoding"] = document.provider_metadata[PDF_DECODING_METADATA_KEY]
    if IMAGE_INTERPRETATION_METADATA_KEY in document.provider_metadata:
        proof["image_interpretation"] = document.provider_metadata[
            IMAGE_INTERPRETATION_METADATA_KEY
        ]
    return proof


def has_current_normalization_proof(document: Document, raw_sha256: str, content_type: str) -> bool:
    if "\x00" in document.normalized_text:
        return False
    proof = document.provider_metadata.get(NORMALIZATION_PROOF_METADATA_KEY)
    decoding = document.provider_metadata.get(PDF_DECODING_METADATA_KEY)
    interpretation = document.provider_metadata.get(IMAGE_INTERPRETATION_METADATA_KEY)
    if interpretation is not None:
        from quant_research.services.issuer_financial_sources import retained_source_raw

        try:
            anchor = retained_source_raw(document, b"")
            selected_contract = interpretation_contract_sha256(anchor)
            profile = reviewed_image_profile(anchor)
        except (KeyError, TypeError, ValueError):
            return False
        if (
            decoding is not None
            or profile is None
            or not isinstance(interpretation, dict)
            or interpretation.get("contract") != "reviewed-primary-image-regions.v1"
            or not normalization_receipt_matches(
                interpretation,
                interpretation
                | {
                    "interpretation_contract_sha256": selected_contract,
                    "normalization_contract_sha256": NORMALIZATION_CONTRACT_SHA256,
                },
            )
            or interpretation.get("original_sha256") != raw_sha256
            or interpretation.get("normalized_text_sha256")
            != sha256(document.normalized_text.encode()).hexdigest()
            or interpretation.get("normalized_text_sha256") != profile["normalized_text_sha256"]
            or interpretation.get("review_record_sha256") != profile["review_record_sha256"]
        ):
            return False
    if decoding is not None:
        from pathlib import Path

        from quant_research.processing import pdf_type3

        current_decoder = sha256(Path(pdf_type3.__file__).read_bytes()).hexdigest()
        if (
            not isinstance(decoding, dict)
            or decoding.get("contract") != "pdf-type3-original-font-decoding.v1"
            or not normalization_receipt_matches(
                decoding,
                decoding
                | {
                    "decoder_sha256": current_decoder,
                    "normalization_contract_sha256": NORMALIZATION_CONTRACT_SHA256,
                },
            )
            or (
                decoding.get("decoder_sha256") != current_decoder
                and any(decoding.get(key) != value for key, value in _PDF_COMPATIBLE_OUTPUT.items())
            )
            or decoding.get("original_sha256") != raw_sha256
            or decoding.get("normalized_text_sha256")
            != sha256(document.normalized_text.encode()).hexdigest()
        ):
            return False
    if isinstance(proof, dict) and (
        proof.get("contract_sha256")
        in _NUL_COMPATIBLE_CONTRACTS.get(NORMALIZATION_CONTRACT_SHA256, ())
        or (
            "pdf" not in document.content_type.lower()
            and interpretation is None
            and proof.get("contract_sha256")
            in _NON_PDF_COMPATIBLE_CONTRACTS.get(NORMALIZATION_CONTRACT_SHA256, ())
        )
        or (
            "pdf" in document.content_type.lower()
            and decoding is None
            and bool(document.normalized_text.strip())
            and proof.get("contract_sha256")
            in _ORDINARY_PDF_COMPATIBLE_CONTRACTS.get(NORMALIZATION_CONTRACT_SHA256, ())
        )
    ):
        proof = proof | {"contract_sha256": NORMALIZATION_CONTRACT_SHA256}
    return (
        isinstance(proof, dict)
        and normalization_media_type(content_type)
        == normalization_media_type(document.content_type)
        and document.normalized_text_sha256 == sha256(document.normalized_text.encode()).hexdigest()
        and proof == normalization_proof(document, raw_sha256)
    )


def record_normalization_proof(document: Document, raw_sha256: str) -> None:
    document.provider_metadata = document.provider_metadata | {
        NORMALIZATION_PROOF_METADATA_KEY: normalization_proof(document, raw_sha256)
    }


def _is_retention_tombstone(document: Document) -> bool:
    retired_at = document.provider_metadata.get("raw_retention_expired_at")
    retained_hash = document.provider_metadata.get("retained_normalized_sha256")
    if not isinstance(retired_at, str):
        return False
    try:
        retired = datetime.fromisoformat(retired_at)
    except ValueError:
        return False
    return (
        retired.tzinfo is not None
        and document.object_key.startswith(("expired:", "expiring:"))
        and document.normalized_text == DOCUMENT_PAYLOAD_TOMBSTONE
        and isinstance(retained_hash, str)
        and re.fullmatch(r"[0-9a-f]{64}", retained_hash) is not None
        and retained_hash == document.normalized_text_sha256
    )


class ImmutableObjectStore(Protocol):
    def put_immutable(self, source_name: str, provider_id: str, content: bytes) -> str: ...

    def get_immutable(self, key: str) -> bytes: ...


@dataclass(frozen=True)
class StoredDocument:
    normalized: NormalizedDocument
    record: Document


@dataclass(frozen=True)
class ValidatedDocumentIngest:
    normalized: NormalizedDocument
    stored: StoredDocument | None
    validation_failure: str | None


@dataclass(frozen=True)
class ExtractedDocument:
    event: ExtractedEvent
    model_run: ModelRun
    issues: list[ValidationIssue]


class DocumentIngestor:
    """Persist one immutable, normalized source document with idempotency guards."""

    def __init__(self, session: Session, object_store: ImmutableObjectStore) -> None:
        self.session = session
        self.object_store = object_store

    def ingest(self, raw: RawDocument) -> StoredDocument | None:
        source = self._new_provider_source(raw)
        if source is None:
            return None
        return self._persist_normalized(normalize_document(raw), source)

    def ingest_validated(
        self,
        raw: RawDocument,
        validator: Callable[[NormalizedDocument], str | None],
        *,
        pdf_font_dependency: PdfFontDependency | None = None,
        image_dependency: ReviewedImageDependency | None = None,
        normalized: NormalizedDocument | None = None,
    ) -> ValidatedDocumentIngest:
        if normalized is not None:
            if pdf_font_dependency is None or image_dependency is not None:
                raise ValueError("only exact executed PDF normalizations may be reused")
            normalized = reuse_pdf_normalization(raw, pdf_font_dependency, normalized)
        elif pdf_font_dependency is None and image_dependency is None:
            normalized = normalize_once(raw, normalizer=normalize_document)
        else:
            normalized = normalize_once(
                raw,
                normalizer=normalize_document,
                pdf_font_dependency=pdf_font_dependency,
                image_dependency=image_dependency,
            )
        validation_failure = validator(normalized)
        if validation_failure is not None:
            return ValidatedDocumentIngest(normalized, None, validation_failure)
        source = self._new_provider_source(
            raw,
            expected_text_hash=sha256(normalized.text.encode()).hexdigest()
            if pdf_font_dependency is not None or image_dependency is not None
            else None,
        )
        stored = self._persist_normalized(normalized, source) if source is not None else None
        return ValidatedDocumentIngest(normalized, stored, None)

    def _new_provider_source(
        self, raw: RawDocument, *, expected_text_hash: str | None = None
    ) -> Source | None:
        source = self._source(raw)
        existing_provider_documents = list(
            self.session.scalars(
                select(Document).where(
                    Document.source_id == source.id,
                    Document.provider_id == raw.provider_id,
                )
            )
        )
        raw_hash = sha256(raw.raw_bytes).hexdigest()
        if any(document.sha256 != raw_hash for document in existing_provider_documents):
            return None  # Normalization upgrades do not authorize replacement source bytes.
        if any(
            has_current_normalization_proof(document, raw_hash, raw.content_type)
            and (
                expected_text_hash is None or document.normalized_text_sha256 == expected_text_hash
            )
            for document in existing_provider_documents
        ):
            return None
        return source

    def _persist_normalized(
        self, normalized: NormalizedDocument, source: Source
    ) -> StoredDocument | None:
        raw = normalized.raw
        text_hash = sha256(normalized.text.encode()).hexdigest()
        existing_content = list(
            self.session.scalars(select(Document).where(Document.sha256 == normalized.sha256))
        )
        retired_ids = {
            document.id for document in existing_content if _is_retention_tombstone(document)
        }
        if any(
            (
                document.id not in retired_ids
                and document.normalized_text_sha256
                != sha256(document.normalized_text.encode()).hexdigest()
            )
            or normalization_media_type(document.content_type)
            != normalization_media_type(raw.content_type)
            for document in existing_content
        ):
            # Neither corrupted text nor a changed source media type is a normalizer upgrade.
            return None
        for document in existing_content:
            if document.normalized_text_sha256 == text_hash:
                if any(
                    raw.provider_metadata.get(key) != document.provider_metadata.get(key)
                    for key in (PDF_DECODING_METADATA_KEY, IMAGE_INTERPRETATION_METADATA_KEY)
                ):
                    # A new dependency/clock cannot rewrite already reviewed same-text authority.
                    return None
                # Retired identities stay occupied; never certify or rehydrate their placeholder.
                if document.id not in retired_ids:
                    record_normalization_proof(document, normalized.sha256)
                return None

        object_key = self.object_store.put_immutable(
            raw.source_name, raw.provider_id, raw.raw_bytes
        )
        document = Document(
            source_id=source.id,
            provider_id=raw.provider_id,
            canonical_url=str(raw.canonical_url),
            title=raw.title,
            content_type=raw.content_type,
            object_key=object_key,
            normalized_text=normalized.text,
            normalized_text_sha256=text_hash,
            sha256=normalized.sha256,
            simhash=normalized.simhash,
            market_session=normalized.market_session,
            published_at=raw.published_at,
            first_seen_at=raw.first_seen_at,
            retrieved_at=raw.retrieved_at,
            effective_at=raw.effective_at,
            provider_metadata={
                key: value
                for key, value in raw.provider_metadata.items()
                if key != NORMALIZATION_PROOF_METADATA_KEY
            },
        )
        record_normalization_proof(document, normalized.sha256)
        try:
            # The constraint is the final authority for overlapping workers.
            # A savepoint preserves other documents processed in the same batch.
            with self.session.begin_nested():
                self.session.add(document)
                self.session.flush()
        except IntegrityError:
            return None
        return StoredDocument(normalized=normalized, record=document)

    def _source(self, raw: RawDocument) -> Source:
        lock_document_sources(self.session, [raw.source_name])
        source = self.session.scalar(select(Source).where(Source.name == raw.source_name))
        if source:
            return source
        source = Source(
            name=raw.source_name,
            source_type=raw.source_type,
            evidence_tier=raw.evidence_tier,
            retrieval_policy={},
        )
        self.session.add(source)
        self.session.flush()
        return source


class DocumentEventExtractor:
    """Run extraction and replace proposed identity with deterministic resolution."""

    def __init__(self, session: Session, model_provider: ModelProvider) -> None:
        self.session = session
        self.model_provider = model_provider

    async def extract(
        self,
        document: StoredDocument,
        universe: SecurityUniverseSnapshot,
    ) -> ExtractedDocument:
        extraction_started = perf_counter()
        inputs = model_extraction_universe(document.normalized, universe.inputs)
        extracted = await self.model_provider.extract(document.normalized, inputs)
        model_run = ModelRun(
            provider=extracted.model_provider,
            model_name=extracted.model_name,
            prompt_version="atomic-claims.v1",
            schema_version=extracted.schema_version,
            input_hash=sha256(document.normalized.text.encode()).hexdigest(),
            request_payload={
                "document_id": str(document.record.id),
                "document_sha256": document.normalized.sha256,
                "document_text_sha256": sha256(document.normalized.text.encode()).hexdigest(),
                "universe_count": len(inputs),
                "universe_hash": sha256(
                    orjson.dumps(
                        [item.model_dump(mode="json") for item in inputs],
                        option=orjson.OPT_SORT_KEYS,
                    )
                ).hexdigest(),
            },
            response_payload=extracted.model_dump(mode="json"),
            latency_ms=round((perf_counter() - extraction_started) * 1000),
            success=True,
        )
        self.session.add(model_run)
        self.session.flush()
        verified_entity = SecurityUniverse.verified_entity(
            document.normalized,
            extracted,
            universe.inputs,
        )
        extracted = extracted.model_copy(
            update={"entities": (verified_entity,) if verified_entity is not None else ()}
        )
        return ExtractedDocument(
            event=extracted,
            model_run=model_run,
            issues=validate_event(document.normalized, extracted),
        )


class ClaimHistory:
    """Annotate extracted claims against earlier issuer claims."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def annotate(
        self,
        event: ExtractedEvent,
        security_id: UUID,
        published_at: datetime,
    ) -> ExtractedEvent:
        prior_claims = list(
            self.session.scalars(
                select(Claim)
                .join(MarketEvent, Claim.market_event_id == MarketEvent.id)
                .where(
                    MarketEvent.security_id == security_id,
                    MarketEvent.published_at < published_at,
                )
                .order_by(MarketEvent.published_at.desc())
            )
        )
        latest_by_metric: dict[str, Claim] = {}
        for prior in prior_claims:
            if prior.metric is not None:
                latest_by_metric.setdefault(prior.metric, prior)
        updated = []
        for claim in event.claims:
            comparable = latest_by_metric.get(claim.metric) if claim.metric is not None else None
            novelty = "new"
            if comparable is not None:
                if claim.value is not None and comparable.value is not None:
                    if claim.value == comparable.value:
                        novelty = "repeated"
                    elif claim.value * comparable.value < 0:
                        novelty = "contradicted"
                    else:
                        novelty = "numerically_changed"
                elif claim.action.casefold() == comparable.action.casefold():
                    novelty = "repeated"
            updated.append(claim.model_copy(update={"novelty": novelty}))
        return event.model_copy(update={"claims": tuple(updated)})
