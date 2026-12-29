from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from quant_research.processing import normalize
from tests.raw_document_support import storage_raw_document


def test_zero_width_font_page_preserves_readable_source_and_offsets():
    # ADP ARS 0001308179-26-000411, page 102; the native layout parser divides by zero.
    path = Path(__file__).parent / "fixtures/sec/adp-2026-zero-space-width.pdf"
    raw = storage_raw_document("adp-zero-width-font").model_copy(
        update={"raw_bytes": path.read_bytes(), "content_type": "application/pdf"}
    )
    result = normalize.normalize_document(raw)
    text, offsets = result.text, result.section_offsets
    assert " ".join(text.split()) == " ".join(PdfReader(path).pages[0].extract_text().split())
    assert "GAAP Net Income ($ Millions)" in text
    assert "NASDAQ Dividend Achievers Select Index" in text
    assert offsets == {"page:1": (0, len(text))}


def test_page_offsets_remain_valid_after_whitespace_and_empty_pages(monkeypatch):
    texts = [" \n First   page\n\n\nbody \n", " \n ", " Second\tpage \n"]
    monkeypatch.setattr(
        normalize,
        "PdfReader",
        lambda _: SimpleNamespace(
            pages=[SimpleNamespace(extract_text=lambda text=text, **_: text) for text in texts],
            close=lambda: None,
        ),
    )
    raw = storage_raw_document("pdf-page-spans").model_copy(
        update={"raw_bytes": b"source", "content_type": "application/pdf"}
    )
    result = normalize.normalize_document(raw)
    assert result.text == "First page\n\nbody\nSecond page"
    for page, expected in enumerate(("First page\n\nbody", "", "Second page"), 1):
        start, end = result.section_offsets[f"page:{page}"]
        assert result.text[start:end] == expected


@pytest.mark.parametrize("failure", [ValueError("corrupt"), MemoryError("allocation")])
def test_other_pdf_errors_are_not_hidden(monkeypatch, failure):
    def extract(**kwargs):
        raise failure

    monkeypatch.setattr(
        normalize,
        "PdfReader",
        lambda _: SimpleNamespace(
            pages=[SimpleNamespace(extract_text=extract)], close=lambda: None
        ),
    )
    with pytest.raises(type(failure), match=str(failure)):
        normalize._pdf_to_text(b"source")


def rotated_pdf():
    from io import BytesIO

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=400, height=400)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    content = DecodedStreamObject()
    content.set_data(
        b"BT /F1 12 Tf 30 350 Td (Test Systems ordinary disclosure.) Tj "
        rb"0 -20 Td (Test Systems \(NASDAQ: TEST\) lowered revenue guidance by 12 percent "
        b"and expects $120 million of free cash flow after "
        b"$60 million restructuring savings.) Tj ET "
        b"q 0 1 -1 0 100 30 cm BT /F1 12 Tf (Preferred stock obligation 125 million.) Tj ET Q"
    )
    page[NameObject("/Contents")] = writer._add_object(content)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_rotated_disclosure_is_preserved_without_dropping_ordinary_text():
    raw = storage_raw_document("rotated-obligation").model_copy(
        update={"raw_bytes": rotated_pdf(), "content_type": "application/pdf"}
    )
    result = normalize.normalize_document(raw)
    assert "Test Systems ordinary disclosure." in result.text
    assert "Preferred stock obligation 125 million." in result.text
    assert result.section_offsets == {"page:1": (0, len(result.text))}


async def test_changed_pdf_representation_preserves_old_reviewed_original(session, monkeypatch):
    from copy import deepcopy
    from hashlib import sha256
    from io import BytesIO

    from sqlalchemy import select

    from quant_research.db.models import Decision, Document, EventDocument
    from quant_research.domain.enums import DecisionType
    from quant_research.processing.extract import DeterministicModelProvider
    from quant_research.services import pipeline_documents
    from quant_research.services.pipeline import ResearchPipeline
    from quant_research.services.pipeline_documents import DocumentIngestor
    from quant_research.storage import MemoryObjectStore

    raw = storage_raw_document("rotated-obligation-history").model_copy(
        update={"raw_bytes": rotated_pdf(), "content_type": "application/pdf"}
    )
    current = normalize.normalize_document(raw)
    reader = PdfReader(BytesIO(raw.raw_bytes))
    old_text = reader.pages[0].extract_text(extraction_mode="layout").strip()
    reader.close()
    old = current.model_copy(
        update={"text": old_text, "section_offsets": {"page:1": (0, len(old_text))}}
    )
    real = pipeline_documents.normalize_document
    monkeypatch.setattr(pipeline_documents, "normalize_document", lambda _: old)
    store = MemoryObjectStore()
    ingestor = DocumentIngestor(session, store)
    candidate = await ResearchPipeline(
        session, store, DeterministicModelProvider()
    ).process_document(raw)
    assert candidate is not None
    historic = session.scalar(select(Document).where(Document.provider_id == raw.provider_id))
    session.add(
        Decision(
            candidate_id=candidate.id,
            decision=DecisionType.REJECT,
            rationale="Reviewed historical source, no entry authorization.",
            reviewer="test",
            model_version="test",
        )
    )
    session.flush()
    old_links = [(row.id, row.document_id) for row in session.scalars(select(EventDocument))]
    historic.provider_metadata = historic.provider_metadata | {
        pipeline_documents.NORMALIZATION_PROOF_METADATA_KEY: pipeline_documents.normalization_proof(
            historic, historic.sha256
        )
        | {"contract_sha256": pipeline_documents._PREVIOUS_PDF_CONTRACT}
    }
    old_state = (
        historic.id,
        historic.normalized_text,
        deepcopy(historic.provider_metadata),
        historic.object_key,
    )
    monkeypatch.setattr(pipeline_documents, "normalize_document", real)
    upgraded = ingestor.ingest(raw).record
    assert upgraded.id != historic.id
    assert old_links == [
        (row.id, row.document_id) for row in session.scalars(select(EventDocument))
    ]
    assert (
        historic.id,
        historic.normalized_text,
        historic.provider_metadata,
        historic.object_key,
    ) == old_state
    assert upgraded.sha256 == historic.sha256 == sha256(raw.raw_bytes).hexdigest()
    assert store.get_immutable(historic.object_key) == raw.raw_bytes
    assert len(list(session.scalars(select(Document)))) == 2
    assert "Preferred stock obligation 125 million." in upgraded.normalized_text
    assert not pipeline_documents.has_current_normalization_proof(
        historic, historic.sha256, raw.content_type
    )
