from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.db.models import MarketEvent, ModelRun, ResearchApproval
from quant_research.domain.enums import DecisionType, DetectorMaturity, DetectorType, SourceType
from quant_research.domain.research_schemas import PortfolioSnapshotInput, ResearchDecisionRequest
from quant_research.processing.classify import classify_event
from quant_research.processing.extract import (
    DETERMINISTIC_MODEL_VERSION,
    DeterministicModelProvider,
    event_classification_text,
)
from quant_research.processing.normalize import normalize_document
from quant_research.services.event_underwriting import _model_run_terms
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.sec_event_terms import noncurrent_event_classification
from quant_research.storage import MemoryObjectStore
from tests.event_candidate_support import event_candidate
from tests.test_pipeline import raw_document
from tests.test_semantic_event_scoring import _security
from tests.trade_ready_support import (
    _capital_structure,
    _finding,
    _valuation_assumptions,
    _workflow,
)
from tests.trade_ready_support import (
    _security as persisted_security,
)


def _part(kind: str, body: str) -> bytes:
    return f"<DOCUMENT>\n<TYPE>{kind}\n<FILENAME>event.htm\n<TEXT>{body}</TEXT></DOCUMENT>".encode()


def _submission(parts: bytes, form: str = "8-K"):
    accession = "0000123456-26-000099"
    raw = raw_document(accession, source_name="sec_edgar")
    return raw.model_copy(
        update={
            "source_type": SourceType.SEC,
            "title": "Test Systems current report",
            "canonical_url": f"https://www.sec.gov/Archives/edgar/data/123456/{accession}.txt",
            "raw_bytes": b"<SEC-DOCUMENT>\n" + parts,
            "provider_metadata": {
                "form": form,
                "complete_submission": True,
                "accession": accession,
                "issuer_cik": "0000123456",
                "filer_ciks": ["0000123456"],
                "authenticated_origin": "https://www.sec.gov",
                "acceptance_source": "submission_header",
                "header_accepted_at": raw.published_at.isoformat(),
                "public_available_at": raw.published_at.isoformat(),
            },
        }
    )


@pytest.mark.parametrize("form", ["8-K", "8-K/A", "6-K", "6-K/A"])
async def test_classification_excludes_legal_covenants_but_keeps_full_claim_spans(form):
    announcement = "Test Systems entered into an amendment to its credit agreement."
    covenant = "Lenders may enter into any merger or consolidation or effect any restructuring."
    release = "Test Systems revenue was $100 million."
    normalized = normalize_document(
        _submission(
            _part(form, announcement) + _part("EX-10.1", covenant) + _part("EX-99.1", release), form
        )
    )
    full_text = normalized.text
    selected = event_classification_text(normalized)
    assert announcement in selected and release in selected and covenant not in selected
    event = await DeterministicModelProvider().extract(
        normalized, [_security("TEST", "Test Systems", "0000123456")]
    )
    assert event.subtype == "financing"
    assert normalized.text == full_text and covenant in full_text
    assert event.claims
    for claim in event.claims:
        span = claim.evidence
        assert full_text[span.start : span.end] == span.text


@pytest.mark.parametrize("kind", ["EX-990", "EX-99.1-other", "EX-2.1", "EX-10.1"])
def test_announcement_exhibit_type_is_exact(kind):
    normalized = normalize_document(
        _submission(
            _part("8-K", "Test Systems investor presentation.")
            + _part(kind, "Test Systems announced restructuring and layoffs.")
        )
    )
    assert "restructuring" not in event_classification_text(normalized)
    assert classify_event(event_classification_text(normalized)).subtype == "unclassified"


@pytest.mark.parametrize(
    "parts",
    [
        _part("EX-99.1", "Test Systems announced restructuring."),
        _part("8-K", "one") + _part("8-K", "two"),
        _part("8-K", "one") + _part("6-K", "two"),
        _part("8-K", "one").replace(b"</TEXT>", b""),
        _part("8-K", "one").replace(b"</DOCUMENT>", b""),
        _part("8-K", "one") + b"<DOCUMENT><TYPE>8-K\nmissing text</DOCUMENT>",
        _part("8-K", ""),
    ],
)
def test_missing_ambiguous_or_malformed_primary_is_a_source_hold(parts):
    with pytest.raises(ValueError, match="event_classification_primary_source_invalid"):
        event_classification_text(normalize_document(_submission(parts)))


def test_malformed_unselected_legal_attachment_does_not_block_primary_announcement():
    text = "Test Systems announced a refinancing of senior notes."
    normalized = normalize_document(
        _submission(_part("8-K", text) + b"<DOCUMENT><TYPE>EX-10.1\nmissing text</DOCUMENT>")
    )
    assert text in event_classification_text(normalized)


@pytest.mark.parametrize(
    "text",
    [
        "A platform designed to compound growth through acquisition.",
        "Potential future restructuring or acquisition could change these estimates.",
    ],
)
def test_substring_and_hypothetical_plans_are_not_current_actions(text):
    assert classify_event(text).subtype == "unclassified"


def test_periodic_historical_actions_remain_non_events():
    assert (
        classify_event("FORM 10-Q. The company announced a restructuring in 2020.").subtype
        == "periodic_filing_no_current_event"
    )


@pytest.mark.parametrize(
    "model,provider,expected",
    [
        (DETERMINISTIC_MODEL_VERSION, "deterministic", None),
        ("rules-v5", "deterministic", "event_classification_requires_reextraction"),
        ("rules-v999", "deterministic", "event_classification_requires_reextraction"),
        ("independent-import", "manual", None),
    ],
)
async def test_primary_classification_version_is_independent_of_linked_terms(
    session: Session,
    model,
    provider,
    expected,
):
    candidate = await event_candidate(session, MemoryObjectStore(), raw_document("model-version"))
    assert candidate is not None
    event = session.get(MarketEvent, candidate.market_event_id)
    run = session.get(ModelRun, event.model_run_id)
    run.provider, run.model_name = provider, model
    run.request_payload = run.request_payload | {
        "term_extractor_version": DETERMINISTIC_MODEL_VERSION
    }
    session.commit()
    assert noncurrent_event_classification(run) is bool(expected)
    if expected:
        with pytest.raises(ResearchReadinessError, match=expected):
            _model_run_terms(session, candidate)


@pytest.mark.parametrize("policy", [False, True])
async def test_retired_event_candidate_is_never_newly_approved(session, policy):
    security = persisted_security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    finding = _finding(security, DetectorMaturity.MATURE).model_copy(
        update={"detector_type": DetectorType.CAPITAL_ALLOCATION}
    )
    candidate = workflow.record_finding(finding)
    workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))
    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    workflow.create_risk_proposal(candidate.id)
    request = ResearchDecisionRequest(
        decision=DecisionType.APPROVE,
        rationale="A passing packet does not reopen the retired event entry path.",
        typed_ticker="TEST",
        waived_gates={"event_detector_entry_path_retired": "Attempted waiver must be refused."},
    )
    with pytest.raises(ResearchReadinessError, match="event_detector_entry_path_retired"):
        workflow.decide(candidate.id, request, policy=policy)
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


def _pdf_part(body: bytes | None = None, *, form: str = "6-K") -> bytes:
    import binascii

    encoded = binascii.b2a_uu(b"%PDF-1.7\nSynthetic binary fixture.\n")
    payload = (
        body
        if body is not None
        else b"<PDF>\nbegin 644 attachment.pdf\n" + encoded + b"`\nend\n</PDF>"
    )
    return (
        f"<DOCUMENT>\n<TYPE>{form}\n<FILENAME>attachment.pdf\n<TEXT>\n".encode()
        + payload
        + b"\n</TEXT>\n</DOCUMENT>"
    )


def _equinor_primary():
    import gzip
    import json
    from pathlib import Path

    packet = json.loads(
        gzip.decompress(Path("tests/fixtures/sec/equinor-multipart-event.json.gz").read_bytes())
    )
    doc = packet["original_document"]
    raw = _submission(packet["primary_block"].encode() + _pdf_part(), "6-K")
    return raw.model_copy(
        update={
            "provider_id": doc["provider_id"],
            "canonical_url": doc["canonical_url"],
            "title": doc["title"],
            "provider_metadata": doc["provider_metadata"],
            **{
                key: datetime.fromisoformat(doc[key])
                for key in ("published_at", "first_seen_at", "retrieved_at", "effective_at")
            },
        }
    )


@pytest.mark.parametrize("zero_line", [True, False])
async def test_authentic_html_with_same_form_binary_keeps_only_obtained_event_text(zero_line):
    raw = _equinor_primary()
    if not zero_line:
        raw = raw.model_copy(update={"raw_bytes": raw.raw_bytes.replace(b"`\nend", b"\nend")})
    normalized = normalize_document(raw)
    selected = event_classification_text(normalized)
    assert "Equinor" in selected and "Capital Markets Day" in selected
    assert "Synthetic binary fixture" not in selected
    event = await DeterministicModelProvider().extract(
        normalized, [_security("EQNR", "EQUINOR ASA", "0001140625")]
    )
    assert event.subtype == classify_event(selected).subtype
    assert all(
        normalized.text[c.evidence.start : c.evidence.end] == c.evidence.text for c in event.claims
    )
    assert normalized.raw == raw  # No source or observation clocks are refreshed.


@pytest.mark.parametrize(
    "attachment",
    [
        _part("6-K", "A second actual current report."),
        _part("8-K", "A different current-report form."),
        _pdf_part(form="8-K"),
        _pdf_part(b"<PDF><html>A conflicting current report.</html></PDF>"),
        _pdf_part().replace(b"</PDF>", b"</PDF><html>Hidden extra announcement.</html>"),
        _pdf_part().replace(b"</TEXT>", b""),
        _pdf_part().replace(b"</DOCUMENT>", b""),
        _pdf_part().replace(b"<PDF>", b"<PDF><DOCUMENT>"),
        _pdf_part().replace(b"end\n", b""),
        _pdf_part().replace(b"<FILENAME>attachment.pdf", b"<FILENAME>announcement.htm"),
        _pdf_part().replace(b"begin 644 attachment.pdf", b"begin 644 other.pdf"),
        _pdf_part().replace(b")5!$1", b"0V]N9"),
        _pdf_part().replace(b"C)5!$", b"A)5!$"),
        _pdf_part().replace(b"C)5!$", b"C)5!x"),
        _pdf_part().replace(b"C)5!$", b"N)5!$"),
        _pdf_part().replace(b"+@H \n", b"+@H  \n"),
        _pdf_part().replace(b"C)5!$", b"end\nC)5!$"),
    ],
)
def test_ignored_binary_never_conceals_conflicting_or_malformed_event(attachment):
    raw = _submission(_part("6-K", "Equinor announced its strategy.") + attachment, "6-K")
    with pytest.raises(ValueError, match="event_classification_primary_source_invalid"):
        event_classification_text(normalize_document(raw))


def test_binary_only_is_not_a_primary_announcement():
    with pytest.raises(ValueError, match="event_classification_primary_source_invalid"):
        event_classification_text(normalize_document(_submission(_pdf_part(), "6-K")))


@pytest.mark.parametrize("tail", [b"+@H!\n", b"+@H\n"])
def test_binary_unused_padding_bits_do_not_become_text(tail):
    # The authentic SEC attachment ends with nonzero unused bits, accepted by its UU framing.
    attachment = _pdf_part().replace(b"+@H \n", tail)
    raw = _submission(_part("6-K", "Equinor current report.") + attachment, "6-K")
    assert event_classification_text(normalize_document(raw)) == "Equinor current report."
