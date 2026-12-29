"""The same reviewed presentation has two SEC issuers and distinct inventory/page orders."""

from copy import deepcopy
from hashlib import sha256

import pytest

from quant_research.processing import reviewed_images
from quant_research.processing.normalize import normalize_document
from quant_research.processing.reviewed_images import ReviewedImageDependency
from tests.test_reviewed_image_filings import notice_originals


@pytest.mark.parametrize("ticker", ["MDT", "MMED"])
def test_exact_presentation_preserves_page_order_and_financial_qualifications(ticker):
    original, submission = notice_originals(ticker)
    profile = reviewed_images.reviewed_image_profile(original)
    assert profile is not None
    assert profile["complete_graphic_order"] != [p["html_image"]["src"] for p in profile["pages"]]
    result = normalize_document(original, image_dependency=ReviewedImageDependency(submission))
    assert len(result.section_offsets) == 44
    assert sha256(result.text.encode()).hexdigest() == profile["normalized_text_sha256"]
    for number in range(1, 45):
        begin, end = result.section_offsets[f"page:{number}"]
        assert result.text[begin:end] == profile["pages"][number - 1]["regions"][0]["primary_text"]
    assert "SCRIPT CARE" in result.text and "SCRIPT=CARE" not in result.text
    assert "162" in result.text and "threshold" in result.text


@pytest.mark.parametrize(
    "change", ["duplicate", "missing", "added", "inventory_order", "page_order", "placement"]
)
def test_complete_inventory_and_execution_sequence_are_both_bound(monkeypatch, change):
    original, submission = notice_originals("MDT")
    profile = deepcopy(reviewed_images._RECORDS[original.provider_id])
    names = profile["complete_graphic_order"]
    if change == "duplicate":
        names[1] = names[0]
    elif change == "missing":
        names.pop()
    elif change == "added":
        names.append("unreviewed.jpg")
    elif change == "inventory_order":
        names[0], names[1] = names[1], names[0]
    elif change == "page_order":
        profile["pages"][0], profile["pages"][1] = profile["pages"][1], profile["pages"][0]
    else:
        profile["pages"][0]["html_image"]["style"] += ";display:none"
    monkeypatch.setitem(reviewed_images._RECORDS, original.provider_id, profile)
    with pytest.raises(ValueError, match="inventory|execution"):
        ReviewedImageDependency(submission).text_and_sections(original)


@pytest.mark.parametrize("ticker", ["MDT", "MMED"])
def test_ordinary_writer_and_original_readback_use_finite_larger_source(session, ticker):
    from time import monotonic

    from quant_research.services.reviewed_image_sources import read_image_dependency
    from quant_research.services.sec_obligation_resolution import authenticate_reserve_originals
    from tests.test_reviewed_image_sources import packet

    original, dependency, store, _, _, documents, document, snapshot = packet(
        session, lambda: notice_originals(ticker), with_clocks=True
    )
    calls = []
    read = store.get_immutable_for_decision

    def capture(key, **limits):
        calls.append(limits)
        return read(key, **limits)

    store.get_immutable_for_decision = capture
    recovered = read_image_dependency(
        original, document, documents, snapshot.as_of, store, deadline=monotonic() + 15
    )
    assert recovered.receipt(original) == dependency.receipt(original)
    assert calls == [{"maximum_bytes": 11_495_967, "timeout_seconds": 10}]
    authenticate_reserve_originals(
        {
            "status": "assumed_reserve",
            "obligations": [],
            "inventory": [{"document_id": str(document.id)}],
        },
        documents,
        object_store=store,
        cutoff=snapshot.as_of,
    )
    assert document.normalized_text == recovered.text_and_sections(original)[0]
