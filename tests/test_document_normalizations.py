from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
import respx
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from httpx import Response
from sqlalchemy.exc import IntegrityError

from quant_research.adapters.sec import SecCurrentFilingsSource
from quant_research.db.models import Claim, Document, ModelRun, Security
from quant_research.domain.enums import SourceType
from quant_research.orchestration.source_assets import _known_sec_provider_ids
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.processing.normalize import normalize_document
from quant_research.services import pipeline_documents
from quant_research.services.pipeline import ResearchPipeline
from quant_research.services.pipeline_documents import DocumentIngestor
from quant_research.services.sec_filing_evidence import (
    manifest_entry_authentication_failure,
    persist_issuer_filing_manifest,
)
from quant_research.storage import MemoryObjectStore
from tests.raw_document_support import storage_raw_document
from tests.test_sec_filing_evidence import _fetch_manifest


def _legacy_normalizer(raw):
    # An earlier extractor omitted visible DIV footnotes while retaining the paragraph.
    normalized = normalize_document(raw)
    return normalized.model_copy(update={"text": normalized.text.split("\n")[0]})


def _mixed_raw():
    raw = storage_raw_document("normalization-upgrade")
    return raw.model_copy(
        update={
            "content_type": "text/html",
            "raw_bytes": b"<html><p>"
            + raw.raw_bytes
            + b"</p><div>Additional footnote disclosure.</div></html>",
        }
    )


def test_pdf_only_upgrade_keeps_exact_non_pdf_proofs_and_rejects_changed_contracts(
    session, monkeypatch
):
    raw = _mixed_raw()
    document = DocumentIngestor(session, MemoryObjectStore()).ingest(raw).record
    current = pipeline_documents.NORMALIZATION_CONTRACT_SHA256
    previous = pipeline_documents._NON_PDF_COMPATIBLE_CONTRACTS[current][0]
    document.provider_metadata = document.provider_metadata | {
        pipeline_documents.NORMALIZATION_PROOF_METADATA_KEY: pipeline_documents.normalization_proof(
            document, document.sha256
        )
        | {"contract_sha256": previous}
    }
    original = dict(document.provider_metadata)
    check = pipeline_documents.has_current_normalization_proof
    assert check(document, document.sha256, raw.content_type)
    assert document.provider_metadata == original
    assert not check(document, "different-body", raw.content_type)
    assert not check(document, document.sha256, "application/pdf")
    document.content_type = "application/pdf"
    assert not check(document, document.sha256, "application/pdf")
    document.content_type = raw.content_type
    monkeypatch.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "future-contract")
    assert not check(document, document.sha256, raw.content_type)
    document.provider_metadata[pipeline_documents.NORMALIZATION_PROOF_METADATA_KEY].pop(
        "contract_sha256"
    )
    assert not check(document, document.sha256, raw.content_type)


@pytest.mark.usefixtures("persisted_completed_price_bar")
async def test_new_representation_preserves_original_claim_spans_and_reuses_identical_text(
    session, monkeypatch
):
    raw = _mixed_raw()
    store = MemoryObjectStore()
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy")
        legacy.setattr(pipeline_documents, "normalize_document", _legacy_normalizer)
        candidate = await ResearchPipeline(
            session, store, DeterministicModelProvider()
        ).process_document(raw)
    assert candidate is not None
    original = session.scalar(sa.select(Document))
    assert original is not None
    original_identity = (
        original.id,
        original.normalized_text,
        original.sha256,
        original.object_key,
        original.published_at,
        original.first_seen_at,
        original.retrieved_at,
        original.effective_at,
    )
    claims = list(session.scalars(sa.select(Claim).where(Claim.document_id == original.id)))
    assert claims
    original_model_inputs = [run.input_hash for run in session.scalars(sa.select(ModelRun))]

    revised = DocumentIngestor(session, store).ingest(raw)
    assert revised is not None
    session.commit()
    assert revised.record.id != original.id
    assert revised.record.sha256 == original.sha256
    assert revised.record.object_key == original.object_key
    assert "Additional footnote disclosure." in revised.record.normalized_text
    assert (
        revised.record.normalized_text_sha256
        == sha256(revised.record.normalized_text.encode()).hexdigest()
    )
    assert len(store.objects) == 1
    assert (
        original.id,
        original.normalized_text,
        original.sha256,
        original.object_key,
        original.published_at,
        original.first_seen_at,
        original.retrieved_at,
        original.effective_at,
    ) == original_identity
    for claim in claims:
        assert (
            original.normalized_text[claim.evidence_start : claim.evidence_end]
            == claim.evidence_text
        )
    assert [run.input_hash for run in session.scalars(sa.select(ModelRun))] == original_model_inputs
    assert DocumentIngestor(session, store).ingest(raw) is None
    with monkeypatch.context() as later:
        later.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "later-same-output")
        assert DocumentIngestor(session, store).ingest(raw) is None
        assert (
            revised.record.provider_metadata[pipeline_documents.NORMALIZATION_PROOF_METADATA_KEY][
                "contract_sha256"
            ]
            == "later-same-output"
        )
    assert session.scalar(sa.select(sa.func.count()).select_from(Document)) == 2


@pytest.mark.parametrize(
    "fresh_content_type", ["text/html", "text/html; charset=UTF-8", " TEXT/HTML ; Charset=utf-8"]
)
@respx.mock
async def test_current_manifest_selects_revised_text_and_old_manifest_remains_reproducible(
    session, monkeypatch, fresh_content_type
):
    security = session.scalar(sa.select(Security))
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(
            200,
            text="<html><p>Original disclosure.</p><div>Newly extracted footnote.</div></html>",
            headers={"content-type": "text/html"},
        )
    )
    manifest, fetched = await _fetch_manifest(security, datetime.now(UTC))
    store = MemoryObjectStore()
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy")
        legacy.setattr(pipeline_documents, "normalize_document", _legacy_normalizer)
        old_payload = persist_issuer_filing_manifest(session, store, security, manifest, fetched)
        session.commit()
    original = session.scalar(sa.select(Document))
    assert old_payload["complete"] is True
    fetched = {
        key: raw.model_copy(update={"content_type": fresh_content_type})
        for key, raw in fetched.items()
    }
    current = persist_issuer_filing_manifest(session, store, security, manifest, fetched)
    session.commit()
    assert current["complete"] is True
    assert current["documents"][0]["document_id"] != old_payload["documents"][0]["document_id"]
    assert current["documents"][0]["sha256"] == old_payload["documents"][0]["sha256"]
    assert current["documents"][0]["object_key"] == old_payload["documents"][0]["object_key"]
    assert persist_issuer_filing_manifest(session, store, security, manifest, fetched) == current
    assert session.scalar(sa.select(sa.func.count()).select_from(Document)) == 2
    for entry, filing in zip(old_payload["documents"], manifest.filings, strict=True):
        assert (
            manifest_entry_authentication_failure(
                entry,
                original,
                accession=filing.accession,
                form=filing.form,
                primary_document=filing.primary_document,
                issuer_cik=security.cik,
                accepted_at=filing.accepted_at,
                public_available_at=filing.available_at,
            )
            is None
        )


def test_normalizer_upgrade_does_not_authorize_changed_raw_provider_content(session, monkeypatch):
    raw = _mixed_raw()
    store = MemoryObjectStore()
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy")
        original = DocumentIngestor(session, store).ingest(raw)
    assert original is not None
    changed = raw.model_copy(update={"raw_bytes": b"<p>Conflicting replacement source bytes.</p>"})
    assert DocumentIngestor(session, store).ingest(changed) is None
    assert DocumentIngestor(session, store).ingest_validated(changed, lambda _: None).stored is None
    assert session.scalar(sa.select(sa.func.count()).select_from(Document)) == 1


def test_same_text_media_change_cannot_refresh_normalization_proof(session, monkeypatch):
    raw = storage_raw_document("unchanged-text-media-change")
    store = MemoryObjectStore()
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy")
        original = DocumentIngestor(session, store).ingest(raw)
    assert original is not None
    proof = dict(original.record.provider_metadata)
    changed = raw.model_copy(update={"content_type": "text/html"})
    assert normalize_document(changed).text == original.normalized.text
    assert DocumentIngestor(session, store).ingest_validated(changed, lambda _: None).stored is None
    assert original.record.provider_metadata == proof
    assert original.record.content_type == raw.content_type


@respx.mock
async def test_canonical_manifest_rejects_same_text_under_changed_media_type(session, monkeypatch):
    security = session.scalar(sa.select(Security))
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(
            200, text="Authenticated filing text.", headers={"content-type": "text/plain"}
        )
    )
    manifest, fetched = await _fetch_manifest(security, datetime.now(UTC))
    store = MemoryObjectStore()
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy")
        assert persist_issuer_filing_manifest(session, store, security, manifest, fetched)[
            "complete"
        ]
        session.commit()
    original = session.scalar(sa.select(Document))
    original_proof = dict(original.provider_metadata)
    changed = {
        accession: raw.model_copy(update={"content_type": "text/html"})
        for accession, raw in fetched.items()
    }
    assert all(normalize_document(raw).text == original.normalized_text for raw in changed.values())
    result = persist_issuer_filing_manifest(session, store, security, manifest, changed)
    assert result["complete"] is False
    assert all(
        entry["failure"]["message"] == "filing_authentication_failed:content_type_mismatch"
        for entry in result["documents"]
    )
    assert original.provider_metadata == original_proof


def test_cross_provider_same_text_reuse_preserves_original_identity(session, monkeypatch):
    raw = storage_raw_document("original-provider").model_copy(
        update={"provider_metadata": {"original": True}}
    )
    store = MemoryObjectStore()
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy")
        original = DocumentIngestor(session, store).ingest(raw)
    assert original is not None
    copied = raw.model_copy(
        update={"provider_id": "copy-provider", "provider_metadata": {"injected": True}}
    )
    assert DocumentIngestor(session, store).ingest(copied) is None
    assert original.record.provider_id == "original-provider"
    assert original.record.provider_metadata == {
        "original": True,
        pipeline_documents.NORMALIZATION_PROOF_METADATA_KEY: pipeline_documents.normalization_proof(
            original.record, original.record.sha256
        ),
    }
    assert session.scalar(sa.select(sa.func.count()).select_from(Document)) == 1


@pytest.mark.parametrize("commit", [False, True])
async def test_same_output_proof_refresh_respects_pipeline_transaction(
    session, monkeypatch, commit
):
    raw = _mixed_raw()
    store = MemoryObjectStore()
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy")
        original = DocumentIngestor(session, store).ingest(raw)
        session.commit()
    assert original is not None
    identifier = original.record.id
    result = await ResearchPipeline(session, store, DeterministicModelProvider()).process_document(
        raw, commit=commit
    )
    assert result is None
    session.rollback()
    session.expire_all()
    proof = session.get(Document, identifier).provider_metadata[
        pipeline_documents.NORMALIZATION_PROOF_METADATA_KEY
    ]
    assert proof["contract_sha256"] == (
        pipeline_documents.NORMALIZATION_CONTRACT_SHA256 if commit else "legacy"
    )


async def test_hourly_sec_replay_skips_only_intact_current_normalizations(session, monkeypatch):
    raw = _mixed_raw().model_copy(
        update={"source_name": "sec_edgar", "source_type": SourceType.SEC}
    )
    store = MemoryObjectStore()
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy")
        legacy.setattr(pipeline_documents, "normalize_document", _legacy_normalizer)
        original = DocumentIngestor(session, store).ingest(raw)
    assert original is not None
    adapter = SecCurrentFilingsSource("Contextual test@example.com")
    try:

        def known():
            return _known_sec_provider_ids(
                session, adapter=adapter, source=original.record.source, cursor=datetime.now(UTC)
            )

        assert known() == frozenset()
        revised = DocumentIngestor(session, store).ingest(raw)
        assert revised is not None
        assert known() == frozenset({raw.provider_id})
        revised.record.normalized_text = "tampered"
        session.flush()
        assert known() == frozenset()
    finally:
        await adapter.client.close()


@pytest.mark.usefixtures("persisted_completed_price_bar")
async def test_retained_old_claims_do_not_block_a_later_normalization(session, monkeypatch):
    from uuid import uuid4

    from quant_research.db.models import EventCluster, MarketEvent
    from quant_research.domain.enums import ClaimKind, EventArchetype

    now = datetime.now(UTC)
    raw = _mixed_raw()
    raw = raw.model_copy(
        update={
            "raw_bytes": raw.raw_bytes.replace(
                b"</html>", b"<div>Further source disclosure.</div></html>"
            ),
            "retrieved_at": now - timedelta(days=3000),
        }
    )
    store = MemoryObjectStore()
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy")
        legacy.setattr(pipeline_documents, "normalize_document", _legacy_normalizer)
        # Historical claims retain span metadata; current research is a separate raw-source root.
        stored = DocumentIngestor(session, store).ingest(raw)
        assert stored is not None
        cluster = EventCluster(
            id=uuid4(),
            canonical_document_id=stored.record.id,
            cluster_key="historical-normalization-claim",
            headline="Historical claim",
        )
        session.add(cluster)
        session.flush()
        event = MarketEvent(
            id=uuid4(),
            event_cluster_id=cluster.id,
            security_id=session.scalar(sa.select(Security.id)),
            archetype=next(iter(EventArchetype)),
            subtype="historical",
            headline="Historical claim",
            summary="Historical source span only",
            confidence=1,
            entity_confidence=1,
            financial_drivers=[],
            published_at=raw.published_at,
        )
        session.add(event)
        session.flush()
        session.add(
            Claim(
                market_event_id=event.id,
                document_id=stored.record.id,
                actor="Historical issuer",
                action="Reported source disclosure",
                kind=next(iter(ClaimKind)),
                evidence_start=0,
                evidence_end=len(stored.normalized.text),
                evidence_text=stored.normalized.text,
                confidence=1,
            )
        )
        session.flush()
    original = session.scalar(sa.select(Document))
    original.created_at = now - timedelta(days=3000)
    original_hash = original.normalized_text_sha256
    original_identity = (original.id, original.sha256, original_hash)
    claims = list(session.scalars(sa.select(Claim).where(Claim.document_id == original.id)))
    assert claims
    claim_spans = [
        (claim.id, claim.document_id, claim.evidence_start, claim.evidence_end, claim.evidence_text)
        for claim in claims
    ]

    def intermediate_normalizer(document):
        normalized = normalize_document(document)
        return normalized.model_copy(update={"text": normalized.text.rsplit("\n", 1)[0]})

    current_raw = raw.model_copy(update={"retrieved_at": now})
    with monkeypatch.context() as intermediate:
        intermediate.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "intermediate")
        intermediate.setattr(pipeline_documents, "normalize_document", intermediate_normalizer)
        current = DocumentIngestor(session, store).ingest(current_raw)
    assert current is not None
    session.commit()
    key = current.record.object_key
    # Reproduce a payload tombstoned by the retired audit retention; such rows remain live.
    assert original.object_key == key
    original.provider_metadata = dict(original.provider_metadata) | {
        "raw_retention_expired_at": now.isoformat(),
        "retained_normalized_sha256": sha256(original.normalized_text.encode()).hexdigest(),
    }
    original.normalized_text = pipeline_documents.DOCUMENT_PAYLOAD_TOMBSTONE
    original.object_key = f"expired:{key}"
    session.commit()
    assert original.normalized_text == pipeline_documents.DOCUMENT_PAYLOAD_TOMBSTONE
    assert original.object_key == f"expired:{key}"
    assert original.provider_metadata["retained_normalized_sha256"] == original_hash
    retired_proof = dict(original.provider_metadata)
    assert store.get_immutable(key) == raw.raw_bytes

    # An occupied retired text identity cannot be resurrected or granted a fresh proof.
    with monkeypatch.context() as old_output:
        old_output.setattr(
            pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "revisited-old-output"
        )
        old_output.setattr(pipeline_documents, "normalize_document", _legacy_normalizer)
        assert (
            DocumentIngestor(session, store).ingest_validated(current_raw, lambda _: None).stored
            is None
        )
    assert original.provider_metadata == retired_proof
    assert not pipeline_documents.has_current_normalization_proof(
        original, original.sha256, raw.content_type
    )

    upgraded = DocumentIngestor(session, store).ingest(current_raw)
    assert upgraded is not None
    session.commit()
    assert upgraded.record.id not in {original.id, current.record.id}
    assert upgraded.record.object_key == key
    assert upgraded.record.normalized_text.endswith("Further source disclosure.")
    assert (original.id, original.sha256, original.normalized_text_sha256) == original_identity
    assert original.normalized_text == pipeline_documents.DOCUMENT_PAYLOAD_TOMBSTONE
    assert original.provider_metadata == retired_proof
    assert [
        (claim.id, claim.document_id, claim.evidence_start, claim.evidence_end, claim.evidence_text)
        for claim in claims
    ] == claim_spans
    assert session.scalar(sa.select(sa.func.count()).select_from(Document)) == 3


@pytest.mark.parametrize(
    "retired_state", ["prefix_only", "bad_retained_hash", "missing_timestamp", "changed_media"]
)
def test_retention_exception_cannot_bypass_live_integrity_or_media_guards(
    session, monkeypatch, retired_state
):
    raw = _mixed_raw()
    store = MemoryObjectStore()
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy")
        legacy.setattr(pipeline_documents, "normalize_document", _legacy_normalizer)
        original = DocumentIngestor(session, store).ingest(raw)
    assert original is not None
    document = original.record
    document.object_key = f"expired:{document.object_key}"
    document.normalized_text = pipeline_documents.DOCUMENT_PAYLOAD_TOMBSTONE
    document.provider_metadata |= {
        "raw_retention_expired_at": datetime.now(UTC).isoformat(),
        "retained_normalized_sha256": document.normalized_text_sha256,
    }
    changed = raw
    if retired_state == "prefix_only":
        document.normalized_text = "corrupted live text"
    elif retired_state == "bad_retained_hash":
        document.provider_metadata |= {"retained_normalized_sha256": "0" * 64}
    elif retired_state == "missing_timestamp":
        document.provider_metadata = {
            key: value
            for key, value in document.provider_metadata.items()
            if key != "raw_retention_expired_at"
        }
    else:
        changed = raw.model_copy(update={"content_type": "text/plain"})
    session.commit()
    previous = dict(document.provider_metadata)
    assert DocumentIngestor(session, store).ingest_validated(changed, lambda _: None).stored is None
    assert document.provider_metadata == previous
    assert session.scalar(sa.select(sa.func.count()).select_from(Document)) == 1


def test_document_normalization_migration_preserves_source_identity_and_allows_versions():
    migration = importlib.import_module("migrations.versions.20260909_0019_document_normalizations")
    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    metadata = sa.MetaData()
    documents = sa.Table(
        "documents",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("source_id", sa.String, nullable=False),
        sa.Column("provider_id", sa.String, nullable=False),
        sa.Column("sha256", sa.String, nullable=False),
        sa.Column("normalized_text", sa.Text, nullable=False),
        sa.Column("object_key", sa.String, nullable=False),
        sa.Column("published_at", sa.DateTime, nullable=False),
        sa.Column("provider_metadata", sa.JSON, nullable=False),
        sa.UniqueConstraint("source_id", "provider_id", name="uq_document_source_provider"),
        sa.UniqueConstraint("sha256", name="uq_document_sha256"),
    )
    metadata.create_all(engine)
    original = {
        "id": "original",
        "source_id": "sec",
        "provider_id": "accession",
        "sha256": "raw-hash",
        "normalized_text": "Original π disclosure.",
        "object_key": "immutable:raw",
        "published_at": datetime(2026, 1, 1),
        "provider_metadata": {},
    }
    retired_hash = sha256(b"Original text retained only as claims.").hexdigest()
    retired = original | {
        "id": "retired",
        "provider_id": "retired-accession",
        "sha256": "retired-raw-hash",
        "normalized_text": pipeline_documents.DOCUMENT_PAYLOAD_TOMBSTONE,
        "object_key": "expired:immutable:retired-raw",
        "provider_metadata": {
            "raw_retention_expired_at": "2026-09-09T00:00:00+00:00",
            "retained_normalized_sha256": retired_hash,
        },
    }
    with engine.begin() as connection:
        connection.execute(documents.insert(), [original, retired])
        previous = migration.op
        migration.op = Operations(MigrationContext.configure(connection))
        try:
            migration.upgrade()
            migration.upgrade()
        finally:
            migration.op = previous
        upgraded = sa.Table("documents", sa.MetaData(), autoload_with=connection)
        row = (
            connection.execute(sa.select(upgraded).where(upgraded.c.id == "original"))
            .mappings()
            .one()
        )
        assert dict(row) == original | {
            "normalized_text_sha256": sha256(original["normalized_text"].encode()).hexdigest()
        }
        retired_row = (
            connection.execute(sa.select(upgraded).where(upgraded.c.id == "retired"))
            .mappings()
            .one()
        )
        assert dict(retired_row) == retired | {"normalized_text_sha256": retired_hash}
        revised = original | {
            "id": "revised",
            "normalized_text": "Original π disclosure. Extra footnote.",
            "normalized_text_sha256": sha256(b"new normalized representation").hexdigest(),
        }
        connection.execute(upgraded.insert(), revised)
        with pytest.raises(IntegrityError):
            connection.execute(upgraded.insert(), revised | {"id": "duplicate"})
    engine.dispose()


def test_html_xml_format_change_remains_incompatible_with_same_source_bytes(session, monkeypatch):
    raw = _mixed_raw()
    store = MemoryObjectStore()
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy")
        legacy.setattr(pipeline_documents, "normalize_document", _legacy_normalizer)
        original = DocumentIngestor(session, store).ingest(raw)
    assert original is not None
    old_text = original.record.normalized_text
    assert (
        DocumentIngestor(session, store).ingest(
            raw.model_copy(update={"content_type": "application/xml; charset=UTF-8"})
        )
        is None
    )
    assert original.record.normalized_text == old_text
    assert session.scalar(sa.select(sa.func.count()).select_from(Document)) == 1


def test_rotated_text_upgrade_reauthenticates_prior_pdf_without_changing_identical_source(
    session, monkeypatch
):
    from pathlib import Path

    raw = storage_raw_document("prior-supported-pdf").model_copy(
        update={
            "raw_bytes": (
                Path(__file__).parent / "fixtures/sec/adp-2026-zero-space-width.pdf"
            ).read_bytes(),
            "content_type": "application/pdf",
        }
    )
    store = MemoryObjectStore()
    ingestor = DocumentIngestor(session, store)
    document = ingestor.ingest(raw).record
    prior = pipeline_documents._PREVIOUS_PDF_CONTRACT
    document.provider_metadata = document.provider_metadata | {
        pipeline_documents.NORMALIZATION_PROOF_METADATA_KEY: pipeline_documents.normalization_proof(
            document, document.sha256
        )
        | {"contract_sha256": prior}
    }
    saved = dict(document.provider_metadata)
    assert not pipeline_documents.has_current_normalization_proof(
        document, document.sha256, raw.content_type
    )
    old_text, old_id = document.normalized_text, document.id
    assert ingestor.ingest(raw) is None
    assert document.id == old_id and document.normalized_text == old_text
    assert pipeline_documents.has_current_normalization_proof(
        document, document.sha256, raw.content_type
    )
    document.provider_metadata = saved | {
        pipeline_documents.NORMALIZATION_PROOF_METADATA_KEY: saved[
            pipeline_documents.NORMALIZATION_PROOF_METADATA_KEY
        ]
        | {"contract_sha256": pipeline_documents._PREVIOUS_NON_PDF_CONTRACT}
    }
    assert not pipeline_documents.has_current_normalization_proof(
        document, document.sha256, raw.content_type
    )
    document.provider_metadata = saved
    monkeypatch.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "unknown-later-parser")
    assert not pipeline_documents.has_current_normalization_proof(
        document, document.sha256, raw.content_type
    )
