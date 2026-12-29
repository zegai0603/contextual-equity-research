from datetime import UTC, datetime

from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import NormalizedDocument, RawDocument
from quant_research.processing.normalize import normalize_document


def normalize(content: str) -> NormalizedDocument:
    now = datetime(2026, 9, 9, tzinfo=UTC)
    return normalize_document(
        RawDocument(
            provider_id="0001628280-26-057463",
            source_name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url="https://www.sec.gov/Archives/edgar/data/1747777/filing.htm",
            title="497AD",
            raw_bytes=content.encode(),
            content_type="text/html",
            published_at=now,
            first_seen_at=now,
            retrieved_at=now,
            effective_at=now,
        )
    )


def test_div_font_disclosures_and_mixed_table_text_are_complete_in_source_order():
    result = normalize(
        "<html><body><div><font>Issuer announcement</font></div>"
        "<div>Notes <b>due 2029</b><br>Settlement August 20</div>"
        "<table><tr><td><p>Coupon</p></td><td><div>6.5%</div></td></tr></table>"
        "<div><p>Prospectus disclosure</p><ul><li><p>Settlement risk</p></li></ul></div>"
        "<div>Final footnote</div></body></html>"
    )
    assert result.text == (
        "Issuer announcement\nNotes due 2029\nSettlement August 20\nCoupon | 6.5%\n"
        "Prospectus disclosure\nSettlement risk\nFinal footnote"
    )


def test_hidden_xbrl_metadata_and_scripts_are_not_claimable_text():
    result = normalize(
        "<html><head><title>Metadata title</title></head><body>"
        "<!-- comment --><script>script secret</script><style>style secret</style>"
        "<ix:header><ix:hidden>hidden fact</ix:hidden></ix:header>"
        "<div hidden>hidden attribute</div><div style='display: none !important'>hidden style</div>"
        "<div style='color:red; visibility: hidden;'>hidden visibility</div>"
        "<header>Visible heading</header><div>Reported <ix:nonfraction>0.525</ix:nonfraction></div>"
        "</body></html>"
    )
    assert result.text == "Visible heading\nReported 0.525"


def test_primary_sec_document_wrapper_excludes_sgml_metadata():
    result = normalize(
        "<DOCUMENT>\n<TYPE>497AD\n<SEQUENCE>1\n<FILENAME>announcement.htm\n"
        "<DESCRIPTION>Metadata description\n<TEXT>\n<html><head><title>Document</title></head>"
        "<body><div><font>Registered senior unsecured notes</font></div></body></html>"
        "\n</TEXT>\n</DOCUMENT>"
    )
    assert result.text == "Registered senior unsecured notes"


def test_heading_offsets_match_normalized_text_after_whitespace_and_nested_blocks():
    result = normalize(
        "<body><div> Opening &nbsp; text </div><h4>  Risk <b> factors </b></h4>"
        "<div>Content</div><h2>Terms</h2><p>More content</p></body>"
    )
    assert result.text == "Opening text\nRisk factors\nContent\nTerms\nMore content"
    for heading, (start, end) in result.section_offsets.items():
        assert result.text[start:end] == heading


def test_empty_or_hidden_only_filing_remains_empty():
    assert (
        normalize("<html><body><div> </div><ix:hidden>secret</ix:hidden></body></html>").text == ""
    )


def test_native_line_breaks_keep_existing_claim_boundaries():
    result = normalize("<p>Deferred consideration of $5 million.\nEarnout of $10 million.</p>")
    assert result.text == "Deferred consideration of $5 million.\nEarnout of $10 million."
