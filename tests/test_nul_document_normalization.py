"""NUL representation and proof compatibility; fixture identities are not financial approval."""

import copy
import gzip
import json
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import func, select

from quant_research.db.models import Document
from quant_research.processing import normalize, pdf_type3
from quant_research.services import pipeline_documents as persistence
from quant_research.storage import MemoryObjectStore
from tests.raw_document_support import storage_raw_document

FIXTURE = Path(__file__).parent / "fixtures/rush_nul"
PREVIOUS = "cd376f5c1109bb0c510e812f0a176bea3b48cb25f4e342d8a51a3227ebe30c93"


def test_authentic_rush_pdf_changes_only_eleven_unknown_glyphs():
    expected = json.loads((FIXTURE / "expected.json").read_text())
    body = gzip.decompress((FIXTURE / "original.pdf.gz").read_bytes())
    assert sha256(body).hexdigest() == expected["raw_sha256"]
    raw = storage_raw_document("rush-nul-original").model_copy(
        update={"raw_bytes": body, "content_type": "application/pdf"}
    )
    result = normalize.normalize_document(raw)
    assert result.raw == raw
    assert result.sha256 == expected["raw_sha256"]
    assert "\x00" not in result.text
    assert sha256(result.text.encode()).hexdigest() == expected["revised_text_sha256"]
    assert result.section_offsets == {k: tuple(v) for k, v in expected["sections"].items()}
    restored = list(result.text)
    for index in expected["nul_positions"]:
        assert restored[index] == "\ufffd"
        restored[index] = "\x00"
    assert len(expected["nul_positions"]) == 11
    assert sha256("".join(restored).encode()).hexdigest() == expected["previous_text_sha256"]


@pytest.mark.parametrize("text", ["\0", "\0Yes\0No\0", "1\x00000", "-\x0012.50", "a\0\0b"])
def test_unknown_control_is_visible_and_never_joins_numeric_tokens(text):
    raw = storage_raw_document().model_copy(update={"raw_bytes": text.encode()})
    result = normalize.normalize_document(raw)
    assert result.text == text.replace("\0", "\ufffd")
    assert len(result.text) == len(text)
    assert result.raw == raw
    assert result.sha256 == sha256(raw.raw_bytes).hexdigest()


def test_section_labels_and_character_offsets_stay_aligned(monkeypatch):
    text = "Terms\0\nAmount 1\x00000"
    monkeypatch.setattr(normalize, "_html_to_text", lambda *_, **__: (text, {"Terms\0": (0, 6)}))
    raw = storage_raw_document().model_copy(update={"content_type": "text/html"})
    result = normalize.normalize_document(raw)
    assert result.section_offsets == {"Terms\ufffd": (0, 6)}
    assert result.text[:6] == "Terms\ufffd"


def test_writer_preserves_raw_clocks_hash_and_idempotency(session):
    raw = storage_raw_document().model_copy(update={"raw_bytes": b"Yes\x00; No"})
    store = MemoryObjectStore()
    writer = persistence.DocumentIngestor(session, store)
    stored = writer.ingest(raw)
    assert stored is not None
    document = stored.record
    assert document.normalized_text == "Yes\ufffd; No"
    assert document.sha256 == sha256(raw.raw_bytes).hexdigest()
    for name in ("published_at", "effective_at", "first_seen_at", "retrieved_at"):
        assert getattr(document, name) == getattr(raw, name)
    assert store.get_immutable(document.object_key) == raw.raw_bytes
    assert persistence.has_current_normalization_proof(document, document.sha256, raw.content_type)
    assert writer.ingest(raw) is None
    assert session.scalar(select(func.count()).select_from(Document)) == 1


@pytest.mark.parametrize("kind", ["plain", "pdf", "decoded", "image"])
def test_unchanged_predecessor_proofs_remain_immutable(session, monkeypatch, kind):
    raw = storage_raw_document()
    document = persistence.DocumentIngestor(session, MemoryObjectStore()).ingest(raw).record
    if kind in {"pdf", "decoded"}:
        document.content_type = "application/pdf"
    if kind in {"decoded", "image"}:
        receipt = {
            "contract": "pdf-type3-original-font-decoding.v1"
            if kind == "decoded"
            else "reviewed-primary-image-regions.v1",
            "normalization_contract_sha256": PREVIOUS,
            "original_sha256": document.sha256,
            "normalized_text_sha256": document.normalized_text_sha256,
        }
        if kind == "decoded":
            key = normalize.PDF_DECODING_METADATA_KEY
            receipt["decoder_sha256"] = sha256(Path(pdf_type3.__file__).read_bytes()).hexdigest()
        else:
            key = normalize.IMAGE_INTERPRETATION_METADATA_KEY
            receipt |= {
                "interpretation_contract_sha256": "selected-image",
                "review_record_sha256": "review",
            }
            monkeypatch.setattr(
                persistence, "interpretation_contract_sha256", lambda _: "selected-image"
            )
            monkeypatch.setattr(
                persistence,
                "reviewed_image_profile",
                lambda _: {
                    "normalized_text_sha256": document.normalized_text_sha256,
                    "review_record_sha256": "review",
                },
            )
        document.provider_metadata = document.provider_metadata | {key: receipt}
    document.provider_metadata = document.provider_metadata | {
        persistence.NORMALIZATION_PROOF_METADATA_KEY: persistence.normalization_proof(
            document, document.sha256
        )
        | {"contract_sha256": PREVIOUS}
    }
    before = copy.deepcopy(document.provider_metadata)
    assert persistence.has_current_normalization_proof(
        document, document.sha256, document.content_type
    )
    assert document.provider_metadata == before
    assert not persistence.has_current_normalization_proof(
        document, "changed", document.content_type
    )
    document.normalized_text += "\0"
    document.normalized_text_sha256 = sha256(document.normalized_text.encode()).hexdigest()
    persistence.record_normalization_proof(document, document.sha256)
    assert not persistence.has_current_normalization_proof(
        document, document.sha256, document.content_type
    )


@pytest.mark.parametrize(
    "contract", ["reviewed-primary-image-regions.v1", "pdf-type3-original-font-decoding.v1"]
)
@pytest.mark.parametrize(
    "change",
    [
        None,
        "original_sha256",
        "known_by",
        "normalized_text_sha256",
        "section_offsets_sha256",
        "source_documents",
        "normalization_contract_sha256",
        "contract",
    ],
)
def test_nested_normalizer_compatibility_keeps_every_other_field_exact(contract, change):
    current = {
        "contract": contract,
        "normalization_contract_sha256": normalize.NORMALIZATION_CONTRACT_SHA256,
        "original_sha256": "original",
        "known_by": "2026-10-14T00:00:00+00:00",
        "normalized_text_sha256": "text",
        "section_offsets_sha256": "sections",
        "source_documents": {"original": "retained-source-id"},
    }
    previous = copy.deepcopy(current) | {"normalization_contract_sha256": PREVIOUS}
    if change:
        previous[change] = "different"
    before = copy.deepcopy(previous)
    assert persistence.normalization_receipt_matches(previous, current) is (change is None)
    assert previous == before


def test_unknown_future_normalizer_and_unknown_receipt_contract_do_not_inherit_compatibility(
    monkeypatch,
):
    current = {
        "contract": "unknown",
        "normalization_contract_sha256": normalize.NORMALIZATION_CONTRACT_SHA256,
    }
    previous = current | {"normalization_contract_sha256": PREVIOUS}
    assert not persistence.normalization_receipt_matches(previous, current)
    current["contract"] = previous["contract"] = "reviewed-primary-image-regions.v1"
    monkeypatch.setattr(persistence, "NORMALIZATION_CONTRACT_SHA256", "future")
    assert not persistence.normalization_receipt_matches(previous, current)


@pytest.mark.parametrize("kind", ["image", "decoded"])
def test_existing_component_compatibility_composes_only_with_exact_normalizer_pair(kind):
    if kind == "image":
        field = "interpretation_contract_sha256"
        current_component, previous_component = next(
            iter(persistence._IMAGE_COMPATIBLE_INTERPRETATIONS.items())
        )
        current = {"contract": "reviewed-primary-image-regions.v1"}
    else:
        field = "decoder_sha256"
        current_component, previous_component = next(
            iter(persistence._PDF_COMPATIBLE_DECODERS.items())
        )
        current = {
            "contract": "pdf-type3-original-font-decoding.v1"
        } | persistence._PDF_COMPATIBLE_SOURCE
    current |= {
        field: current_component,
        "normalization_contract_sha256": normalize.NORMALIZATION_CONTRACT_SHA256,
    }
    previous = current | {field: previous_component, "normalization_contract_sha256": PREVIOUS}
    assert persistence.normalization_receipt_matches(previous, current)
    assert not persistence.normalization_receipt_matches(
        previous | {field: "unknown-component"}, current
    )
