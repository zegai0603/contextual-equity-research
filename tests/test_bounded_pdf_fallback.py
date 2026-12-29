import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf.errors import LimitReachedError, PdfReadError

from quant_research.processing import normalize, pdf_fallback
from tests.test_fundamental_manifest_recovery import refresh as refresh
from tests.test_fundamental_manifest_recovery import selected_body_refresh as selected_body_refresh


@pytest.fixture
def parser(monkeypatch):
    state = SimpleNamespace(output=b"First page\f\fLast page\f", returncode=0, error=None, calls=[])
    monkeypatch.setattr(pdf_fallback, "_check_parser_version", lambda: None)

    def run(command, **kwargs):
        state.calls.append((command, kwargs))
        assert Path(command[-2]).read_bytes() == b"%PDF-source"
        assert command[:5] == ["prlimit", "--as=536870912", "--cpu=25", "--fsize=10000000", "--"]
        assert kwargs["timeout"] == 30
        if state.error:
            raise state.error
        kwargs["stdout"].write(state.output)
        return SimpleNamespace(returncode=state.returncode)

    monkeypatch.setattr(pdf_fallback.subprocess, "run", run)
    return state


def test_complete_page_inventory_and_temporary_cleanup(parser):
    assert pdf_fallback.bounded_pdf_pages(b"%PDF-source", 3) == ["First page", "", "Last page"]
    assert not Path(parser.calls[0][0][-2]).exists()


@pytest.mark.parametrize(
    "output", [b"First\fLast\f", b"First\f\fLast", b"First\f\fLast\ftail", b"\xff\f\f\f"]
)
def test_partial_or_invalid_output_never_becomes_source(parser, output):
    parser.output = output
    with pytest.raises(PdfReadError):
        pdf_fallback.bounded_pdf_pages(b"%PDF-source", 3)


@pytest.mark.parametrize("code", [1, 2, 99, -9, -24, -25])
def test_child_failure_never_returns_partial_text(parser, code):
    parser.returncode = code
    with pytest.raises((PdfReadError, LimitReachedError)):
        pdf_fallback.bounded_pdf_pages(b"%PDF-source", 3)


def test_deadline_and_missing_binary_fail_closed(parser):
    for error in [subprocess.TimeoutExpired("pdftotext", 30), FileNotFoundError("prlimit")]:
        parser.error = error
        with pytest.raises(LimitReachedError):
            pdf_fallback.bounded_pdf_pages(b"%PDF-source", 3)
        assert not Path(parser.calls[-1][0][-2]).exists()


def test_output_bound(parser, monkeypatch):
    monkeypatch.setattr(pdf_fallback, "MAXIMUM_OUTPUT_BYTES", 8)
    parser.output = b"too much output\f\f\f"

    # The child limit is also finite; permit this smaller controlled test budget.
    def run(command, **kwargs):
        kwargs["stdout"].write(parser.output)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pdf_fallback.subprocess, "run", run)
    with pytest.raises(LimitReachedError, match="output_limit"):
        pdf_fallback.bounded_pdf_pages(b"%PDF-source", 3)


def test_input_and_page_limits_precede_child_launch(parser):
    class Oversized(bytes):
        def __len__(self):
            return 100_000_001

    for content, count in [(Oversized(b"x"), 1), (b"%PDF-source", 0), (b"%PDF-source", 10001)]:
        with pytest.raises(LimitReachedError, match="input_limit"):
            pdf_fallback.bounded_pdf_pages(content, count)
    assert not parser.calls


def test_concurrent_parser_refuses_without_child(parser, monkeypatch):
    def busy(*args):
        raise BlockingIOError()

    monkeypatch.setattr(pdf_fallback.fcntl, "flock", busy)
    with pytest.raises(LimitReachedError, match="busy"):
        pdf_fallback.bounded_pdf_pages(b"%PDF-source", 3)
    assert not parser.calls


@pytest.mark.parametrize("version", [b"25.03.0-5+deb13u4", b"26.08.0", b""])
def test_parser_version_is_bound(monkeypatch, version):
    pdf_fallback._check_parser_version.cache_clear()

    def run(command, **kwargs):
        return SimpleNamespace(stdout=version, stderr=b"pdftotext version 25.03.0\n")

    monkeypatch.setattr(pdf_fallback.subprocess, "run", run)
    if version == pdf_fallback.POPPLER_PACKAGE_VERSION.encode():
        pdf_fallback._check_parser_version()
    else:
        with pytest.raises(LimitReachedError, match="version_mismatch"):
            pdf_fallback._check_parser_version()
    pdf_fallback._check_parser_version.cache_clear()


def test_only_resource_failure_uses_complete_fallback_and_closes_reader(monkeypatch, parser):
    state = SimpleNamespace(closed=False)

    def extract(**kwargs):
        raise LimitReachedError("bounded stream")

    monkeypatch.setattr(
        normalize,
        "PdfReader",
        lambda _: SimpleNamespace(
            pages=[SimpleNamespace(extract_text=extract)] * 3,
            close=lambda: setattr(state, "closed", True),
        ),
    )
    text, offsets = normalize._pdf_to_text(b"%PDF-source")
    assert state.closed
    assert text == "First page\nLast page"
    assert offsets == {"page:1": (0, 10), "page:2": (10, 10), "page:3": (11, 20)}


@pytest.mark.parametrize(
    "reason",
    [
        "bounded_pdf_output_limit",
        "bounded_pdf_input_limit",
        "bounded_pdf_parser_busy",
        "bounded_pdf_parser_unavailable_or_deadline",
        "bounded_pdf_parser_unavailable",
        "bounded_pdf_parser_resource_limit",
    ],
)
def test_reference_scan_pdf_limit_preserves_siblings_and_deferred_hold(
    session, refresh, selected_body_refresh, monkeypatch, reason
):
    from datetime import UTC, datetime

    from sqlalchemy import select

    from quant_research.db.models import DeadLetter, Document, FundamentalSnapshot, WorkflowRun
    from quant_research.orchestration import fundamental_assets
    from quant_research.services import pipeline_documents
    from quant_research.services.research_recovery import research_session_from_context

    state = selected_body_refresh
    for values in state.submissions["filings"]["recent"].values():
        values.pop()  # The unrelated private historical clock is outside this proof.
    accession = next(iter(state.headers))
    original = normalize.normalize_document

    def limit(raw, **kwargs):
        if raw.provider_id == accession:
            raise LimitReachedError(reason)
        return original(raw, **kwargs)

    monkeypatch.setattr(fundamental_assets, "normalize_document", limit)
    monkeypatch.setattr(pipeline_documents, "normalize_document", limit)
    terminal = reason in {"bounded_pdf_input_limit", "bounded_pdf_output_limit"}
    first = refresh.run(bounded=True)
    snapshot = session.scalar(select(FundamentalSnapshot))
    manifest = snapshot.metrics["sec_filing_evidence_manifest"]
    assert not manifest["complete"]
    entry = next(e for e in manifest["documents"] if e["accession"] == accession)
    assert entry["failure"] == {"type": "LimitReachedError", "message": reason}
    assert entry["document_id"] is None and entry["sha256"] is None
    assert entry["rejected_receipt"]["object_key"] in state.store.objects
    assert session.scalar(select(Document).where(Document.provider_id != accession)) is not None
    incident = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    if not terminal:
        assert incident.exception_message.startswith("filing_body_authentication:")
        assert reason in incident.exception_message
        assert first["source_fetch_failures"] == 1
        assert first["retry_security_ids"] == [str(refresh.security.id)]
        assert first["filing_text_extraction_limitations"] == 0
        return
    assert first["filing_text_extraction_limitations"] == 1
    assert first["source_fetch_failures"] == 0 and first["retry_security_ids"] == []
    assert incident.exception_message.startswith("filing_text_extraction_unavailable:")
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            status="succeeded",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            metrics=first
            | {
                "research_session": research_session_from_context(object()).isoformat(),
                "backlog_remaining": False,
            },
        )
    )
    session.commit()
    before = len(state.body_calls)
    second = refresh.run(bounded=True)
    assert second["facts"] == 0 and second["filing_text_extraction_limitations_deferred"] == 1
    assert len(state.body_calls) == before


@pytest.mark.parametrize("kind", ["malformed", "encrypted"])
def test_unsupported_source_is_not_rerouted_to_fallback(monkeypatch, kind):
    from io import BytesIO

    from pypdf import PdfWriter
    from pypdf.errors import PyPdfError

    if kind == "encrypted":
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.encrypt("private-password")
        target = BytesIO()
        writer.write(target)
        content = target.getvalue()
    else:
        content = b"%PDF-1.7\ntruncated"

    def forbidden(*args):
        raise AssertionError("only a resource error may use fallback")

    monkeypatch.setattr(pdf_fallback, "bounded_pdf_pages", forbidden)
    with pytest.raises(PyPdfError):
        normalize._pdf_to_text(content)


def test_resource_refusal_cannot_disguise_wrong_source_identity(
    session, refresh, selected_body_refresh, monkeypatch
):
    from sqlalchemy import select

    from quant_research.db.models import DeadLetter, FundamentalSnapshot
    from quant_research.orchestration import fundamental_assets
    from quant_research.services import pipeline_documents

    state = selected_body_refresh
    for values in state.submissions["filings"]["recent"].values():
        values.pop()
    state.body_metadata["issuer_cik"] = "0000000001"
    accession = next(iter(state.headers))
    original = normalize.normalize_document

    def limited(raw, **kwargs):
        if raw.provider_id == accession:
            raise LimitReachedError("bounded_pdf_output_limit")
        return original(raw, **kwargs)

    monkeypatch.setattr(fundamental_assets, "normalize_document", limited)
    monkeypatch.setattr(pipeline_documents, "normalize_document", limited)
    result = refresh.run(bounded=True)
    assert result["source_fetch_failures"] == 1
    assert result["filing_text_extraction_limitations"] == 0
    assert result["retry_security_ids"] == [str(refresh.security.id)]
    manifest = session.scalar(select(FundamentalSnapshot)).metrics["sec_filing_evidence_manifest"]
    assert not manifest["complete"]
    assert all("rejected_receipt" not in e for e in manifest["documents"])
    incident = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    assert "issuer_cik_mismatch" in incident.exception_message
