"""Supplement source delivery preserves immutable originals and acquisition clocks."""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import Document
from quant_research.services.sec_filing_evidence import (
    filing_source_document_ids,
    persist_supplementary_filing,
)
from quant_research.storage import MemoryObjectStore
from tests.test_referenced_earnings_exhibit import source


def test_supplement_retains_exact_document_and_original_clocks(session: Session):
    _, raw, _, _, _ = source("JACK")
    store = MemoryObjectStore()
    first = persist_supplementary_filing(session, store, raw)
    later = raw.model_copy(
        update={
            "first_seen_at": raw.first_seen_at + timedelta(hours=1),
            "retrieved_at": raw.retrieved_at + timedelta(hours=1),
        }
    )
    second = persist_supplementary_filing(session, store, later)
    assert first == second
    document = session.get(Document, UUID(first.provider_metadata["supplementary_document_id"]))
    assert document is not None
    assert store.get_immutable(document.object_key) == raw.raw_bytes
    assert list(session.scalars(select(Document))) == [document]
    assert first.provider_id == raw.provider_id
    assert document.provider_id == raw.provider_id + ":complete-submission"


@pytest.mark.parametrize("mutation", ["raw", "issuer", "form", "normalized"])
def test_supplement_rejects_changed_or_corrupt_authority(session: Session, mutation):
    _, raw, _, _, _ = source("JACK")
    store = MemoryObjectStore()
    first = persist_supplementary_filing(session, store, raw)
    if mutation == "raw":
        raw = raw.model_copy(update={"raw_bytes": raw.raw_bytes + b"changed"})
    elif mutation == "normalized":
        document = session.get(Document, UUID(first.provider_metadata["supplementary_document_id"]))
        document.normalized_text += "changed"
    else:
        raw = raw.model_copy(
            update={
                "provider_metadata": raw.provider_metadata
                | {"issuer_cik" if mutation == "issuer" else "form": "wrong"}
            }
        )
    with pytest.raises(ValueError, match="supplementary_filing_document"):
        persist_supplementary_filing(session, store, raw)


def test_loader_unions_exact_ids_without_turning_supplement_into_claims_inventory():
    primary, supplement = uuid4(), uuid4()
    metrics = {
        "sec_filing_evidence_manifest": {
            "complete": False,
            "documents": [{"document_id": str(primary)}],
        },
        "supplementary_source_documents": {
            "documents": [{"document_id": str(supplement)}, {"document_id": "invalid"}]
        },
    }
    assert filing_source_document_ids(metrics) == {primary, supplement}
    assert metrics["sec_filing_evidence_manifest"]["complete"] is False
