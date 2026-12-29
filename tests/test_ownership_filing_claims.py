from datetime import date
from uuid import UUID

import pytest

from quant_research.db.models import Document
from quant_research.services.sec_evidence_resolution import scan_claim_occurrences
from quant_research.services.sec_obligation_resolution import resolve_cash_obligations
from tests.test_paper_underwriting_resolution import DEFERRED, _resolve


@pytest.mark.parametrize("form", ["5", "5/A"])
def test_form5_header_dismissal_preserves_real_reporting_holder_claim(form):
    text = (
        "Table II - Derivative Securities Acquired, Disposed of, or Beneficially Owned "
        "(e.g., puts, calls, warrants, options, convertible securities)\n" + DEFERRED
    )
    scan = scan_claim_occurrences(text, form)
    assert len(scan.dismissed) == len(scan.retained) == 1
    result = _resolve(
        text,
        matching_claim_documents=[
            dict(item)
            | {"document_id": str(UUID(int=1)), "accession": "test-accession", "form": form}
            for item in scan.retained
        ],
    )
    assert result["status"] == "blocked"
    assert result["blockers"][0]["code"] == "filing_claim_attribution_unresolved"
    assert result["obligations"] == []
    assert "upper_bound" not in result


@pytest.mark.parametrize(
    "form",
    [
        "3",
        "4/A",
        "5",
        "144",
        "SC 13D",
        "SC 13G/A",
        "SCHEDULE 13D/A",
        "SCHEDULE 13G",
        "FWP",
        "425",
        "25-NSE",
        "PX14A6G",
        "F-N",
        "SC TO-I",
        "SC TO-I/A",
        "SC TO-C",
        "SC TO-T",
        "SC TO-T/A",
        "SC 13E3",
        "SC 13E3/A",
        "DFAN14A",
        "PREC14A",
        "PRRN14A",
        "DEFC14A",
        "F-X",
        "F-6 POS",
        "CB",
        "CB/A",
    ],
)
@pytest.mark.parametrize(
    "text",
    [
        DEFERRED,
        "Pursuant to the Merger Agreement, each share of Company Common Stock issued and "
        "outstanding will be converted automatically into the right to receive an amount "
        "in cash equal to $53.00 per share, without interest.",
    ],
)
def test_ownership_reports_cannot_assign_subject_claims_to_the_reporting_holder(form, text):
    matches = [
        dict(item) | {"document_id": str(UUID(int=1)), "accession": "test-accession", "form": form}
        for item in scan_claim_occurrences(text, form).retained
    ]
    assert matches

    result = _resolve(text, matching_claim_documents=matches)

    assert result["status"] == "blocked"
    assert result["blockers"][0]["code"] == "filing_claim_attribution_unresolved"
    assert result["obligations"] == []
    assert "upper_bound" not in result
    assert "transaction" not in result


def test_issuer_report_still_quantifies_the_same_explicit_obligation():
    result = _resolve(DEFERRED)

    assert result["status"] == "bounded"
    assert result["upper_bound"] == "5000000"


@pytest.mark.parametrize(
    "form", ["425", "FWP", "SC TO-I/A", "SC TO-T", "SC TO-T/A", "PX14A6G", "CB/A"]
)
@pytest.mark.parametrize("issuer_form", ["10-Q", "10-K/A", "20-F", "40-F"])
def test_exact_issuer_periodic_corroboration_counts_claim_once(form, issuer_form):
    result = _mixed_claims(form=form, issuer_form=issuer_form)
    assert result["status"] == "bounded"
    assert result["upper_bound"] == "5000000"
    assert len(result["obligations"]) == 1
    assert result["obligations"][0]["document_id"] == str(UUID(int=2))
    assert result["corroborated_associated_claims"][0]["issuer_document_id"] == str(UUID(int=2))


@pytest.mark.parametrize(
    "updates",
    [
        {"issuer_text": DEFERRED.replace("$5 million", "$6 million")},
        {"issuer_text": DEFERRED.replace("June 30", "March 31")},
        {"issuer_text": DEFERRED.replace("the Company", "another company")},
        {"issuer_form": "8-K"},
        {"missing_document": True},
        {"invalid_span": True},
        {"coverage_status": "incomplete"},
    ],
)
@pytest.mark.parametrize("form", ["SC TO-I", "SC TO-T", "SC TO-T/A"])
def test_associated_claim_corroboration_requires_exact_current_complete_source(updates, form):
    result = _mixed_claims(form=form, **updates)
    assert result["status"] == "blocked"
    assert "upper_bound" not in result


def _mixed_claims(
    *,
    form="SC TO-I",
    issuer_form="10-Q",
    issuer_text=DEFERRED,
    missing_document=False,
    invalid_span=False,
    coverage_status="complete",
):
    documents = {}
    matches = []
    for index, text, source_form in (
        (1, DEFERRED, form),
        (2, issuer_text, issuer_form),
        (3, issuer_text, issuer_form),
    ):
        doc_id = str(UUID(int=index))
        documents[doc_id] = Document(
            id=UUID(int=index),
            normalized_text=text,
            sha256="source-" + str(index),
            canonical_url="https://www.sec.gov/Archives/source-" + str(index),
        )
        matches.extend(
            dict(item)
            | {"document_id": doc_id, "accession": "acc-" + str(index), "form": source_form}
            for item in scan_claim_occurrences(text, source_form).retained
        )
    if missing_document:
        del documents[str(UUID(int=2))]
        del documents[str(UUID(int=3))]
    if invalid_span:
        matches[0]["evidence_end"] = len(DEFERRED) + 1
    return resolve_cash_obligations(
        {
            "coverage_status": coverage_status,
            "issuer_cik": "0000000001",
            "manifest_hash": "authenticated-current-manifest",
            "matching_claim_documents": matches,
        },
        documents,
        date(2026, 6, 30),
        currency="USD",
    )
