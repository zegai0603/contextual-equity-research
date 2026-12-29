import gzip
import json
from copy import deepcopy
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest

from quant_research.db.models import Document, FundamentalSnapshot, Security, Source
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.sec_evidence_resolution import (
    MAX_CLAIM_OCCURRENCES,
    scan_claim_occurrences,
)
from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

_FIXTURE_PATH = (
    Path(__file__).parent / "fixtures/current_claim_classification/native-current.json.gz"
)
FIXTURE = json.loads(gzip.decompress(_FIXTURE_PATH.read_bytes()))
RDVT_PERIODIC = "0001193125-26-342598"
RDVT_AWARD = "0001193125-26-371390"


def _source(ticker, accession):
    return next(
        item["record"]
        for item in FIXTURE["issuers"][ticker]["documents"]
        if item["record"]["provider_id"] == accession
    )


def _inputs(ticker="RDVT"):
    fixture = deepcopy(FIXTURE["issuers"][ticker])
    fixture["security"]["id"] = UUID(fixture["security"]["id"])
    security = Security(**fixture["security"])
    record = fixture["fundamentals"]
    record["id"] = UUID(record["id"])
    record["as_of"] = datetime.fromisoformat(record["as_of"])
    record["period_end"] = date.fromisoformat(record["period_end"])
    fundamentals = FundamentalSnapshot(security_id=security.id, **record)
    documents = {}
    for item in fixture["documents"]:
        record = item["record"]
        for key in ("id", "source_id"):
            record[key] = UUID(record[key])
        for key in ("published_at", "first_seen_at", "retrieved_at", "effective_at"):
            record[key] = datetime.fromisoformat(record[key])
        document = Document(**record)
        source = item["source"]
        source["id"] = UUID(source["id"])
        source["source_type"] = SourceType(source["source_type"])
        source["evidence_tier"] = EvidenceTier(source["evidence_tier"])
        document.source = Source(**source)
        documents[str(document.id)] = document
    return security, fundamentals, datetime.fromisoformat(FIXTURE["cutoff"]), documents


def test_authentic_rdvt_complete_manifest_clears_only_claim_classification():
    security, fundamentals, cutoff, documents = _inputs()
    before_metrics = deepcopy(fundamentals.metrics)
    for document in documents.values():
        assert (
            sha256(document.normalized_text.encode()).hexdigest() == document.normalized_text_sha256
        )
    screen, required = claims_coverage_screen(security, fundamentals, cutoff, documents)
    assert required is False
    assert screen["coverage_status"] == "complete"
    assert screen["status"] == screen["obligation_resolution"]["status"] == "clear"
    assert screen["matching_claim_documents"] == []
    dismissed = screen["dismissed_claim_documents"]
    assert len(dismissed) == screen["claim_occurrence_count"] == 7
    assert [item["resolution_reason"] for item in dismissed].count(
        "issuer_common_stock_rsu_conversion"
    ) == 5
    assert [item["resolution_reason"] for item in dismissed].count(
        "current_preferred_stock_zero_outstanding"
    ) == 1
    assert [item["resolution_reason"] for item in dismissed].count(
        "standard_form_3_4_derivative_table_boilerplate"
    ) == 1
    for item in dismissed:
        body = documents[item["document_id"]].normalized_text
        assert body[item["evidence_start"] : item["evidence_end"]] == item["evidence_text"]
    # Classification supplies neither missing capex nor a debt/SBC/dilution waiver.
    assert fundamentals.metrics == before_metrics
    assert fundamentals.metrics["capital_expenditure_ltm"]["coverage"]["status"] != (
        "issuer_reported_total"
    )
    assert "debt_total" not in fundamentals.metrics
    assert fundamentals.metrics["debt_upper_bound"]["status"] == "bounded_unclassified_liabilities"
    assert fundamentals.metrics["debt_upper_bound"]["upper_bound"] == "4894000"


def test_authentic_opch_zero_row_does_not_clear_other_claims():
    security, fundamentals, cutoff, documents = _inputs("OPCH")
    screen, required = claims_coverage_screen(security, fundamentals, cutoff, documents)
    assert required is True
    assert screen["status"] == "review_required"
    assert screen["coverage_status"] == "complete"
    assert screen["claim_match_overflow"] is False
    assert screen["claim_occurrence_count"] == 127
    assert len(screen["matching_claim_documents"]) == 126
    dismissed = screen["dismissed_claim_documents"]
    assert len(dismissed) == 1
    assert dismissed[0]["evidence_start"] == 8339
    assert dismissed[0]["resolution_reason"] == "current_preferred_stock_zero_outstanding"
    # The merger agreement and its financing were filed after the 10-Q: a pending deal holds.
    assert {item["code"] for item in screen["obligation_resolution"]["blockers"]} == {
        "pending_transaction_requires_underwriting"
    }


PREFERRED_BODY = _source("RDVT", RDVT_PERIODIC)["normalized_text"]
PREFERRED_LINE = next(
    line for line in PREFERRED_BODY.splitlines() if line.startswith("Preferred stock—")
)
COVER = "For the quarterly period ended June 30, 2026\n"
AWARD_BODY = _source("RDVT", RDVT_AWARD)["normalized_text"]
AWARD_LINES = [line for line in AWARD_BODY.splitlines() if "convertible into common stock" in line]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("0 shares issued and outstanding", "100 shares issued and outstanding"),
        ("0 shares issued and outstanding", "not 0 shares issued and outstanding"),
        ("0 shares issued and outstanding", "if approved, 0 shares issued and outstanding"),
        ("as of June 30, 2026", "as of June 30, 2025"),
        ("| | | - |", "| | | 10 |"),
        ("| | | - | | | | - |", ""),
        ("Preferred stock—", "Preferred stock Class A—100 shares issued; Common stock—"),
        ("Preferred stock—", "Preferred stock Class A—; Class B—"),
        ("and 0 shares", "100 shares issued and 0 shares"),
        ("Preferred stock—", 'Management quoted: "Preferred stock—'),
    ],
)
def test_current_zero_preferred_rejects_contradictions_and_wrong_class(before, after):
    assert before in PREFERRED_LINE
    text = COVER + PREFERRED_LINE.replace(before, after)
    assert scan_claim_occurrences(text, "10-Q").retained


@pytest.mark.parametrize(
    ("cover", "form"),
    [
        ("", "10-Q"),
        (COVER.replace("2026", "2025"), "10-Q"),
        (COVER + COVER.replace("2026", "2025"), "10-Q"),
        (COVER, "4"),
        (COVER, "8-K"),
    ],
)
def test_current_zero_requires_current_periodic_cover(cover, form):
    assert scan_claim_occurrences(cover + PREFERRED_LINE, form).retained


def test_consistent_repeated_cover_and_may_period_are_not_conditional_words():
    text = (COVER + COVER + PREFERRED_LINE).replace("June 30, 2026", "May 31, 2026")
    result = scan_claim_occurrences(text, "10-Q")
    assert result.retained == ()
    assert len(result.dismissed) == 1


def test_zero_preferred_cannot_dismiss_same_line_earnout_or_later_positive_class():
    text = (
        COVER + PREFERRED_LINE + "\n"
        "Preferred stock, 10 shares authorized; none issued; earnout remains payable.\n"
        "Preferred shares issued after quarter end remain outstanding."
    )
    result = scan_claim_occurrences(text, "10-Q")
    assert [item["term"] for item in result.retained] == ["earnout", "preferred shares"]
    assert len(result.dismissed) == 2


@pytest.mark.parametrize(
    "clause",
    [
        "none issued; 10 shares outstanding",
        "none issued; 1 share remains outstanding",
        "none issued; 10 shares remain outstanding",
        "no shares issued and outstanding; 10 shares issued",
        "not none issued",
        "if approved, none issued",
        "none issued, but shares have been issued",
        "none issued except for an outstanding class",
    ],
)
def test_legacy_zero_phrase_cannot_override_same_class_contradictions(clause):
    text = "Preferred stock, 100 shares authorized; " + clause
    assert scan_claim_occurrences(text, "10-Q").retained


@pytest.mark.parametrize("form", ["4", "4/A"])
def test_authentic_granted_rsu_footnotes_are_equity_conversion_only(form):
    result = scan_claim_occurrences(AWARD_BODY, form)
    assert result.retained == ()
    assert [item["resolution_reason"] for item in result.dismissed].count(
        "issuer_common_stock_rsu_conversion"
    ) == 5


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("restricted stock units", "convertible notes"),
        ("RSUs", "WARRANTS"),
        ("originally granted on", "proposed to be granted on"),
        ("common stock of the issuer", "preferred stock of the issuer"),
        ("common stock of the issuer", "common stock of another issuer"),
        ("one-for-one", "two-for-one"),
        ("which vests", "which is outstanding"),
        ("June 4, 2026", "June 45, 2026"),
    ],
)
def test_rsu_classification_requires_exact_award_and_settlement(before, after):
    line = AWARD_LINES[0]
    assert before in line
    result = scan_claim_occurrences(line.replace(before, after), "4")
    assert result.retained


@pytest.mark.parametrize(
    "conflict",
    [
        "The RSUs may be settled in cash.",
        "The issuer has the option to change settlement.",
        "The issuer has a settlement choice.",
        "The issuer chooses the settlement security.",
        "The units are redeemable.",
        "The RSUs instead convert to another issuer's shares.",
        "The RSUs instead convert to preferred shares.",
        "The underlying securities are preferred shares.",
    ],
)
def test_source_wide_settlement_conflict_keeps_rsu_claims(conflict):
    result = scan_claim_occurrences(AWARD_BODY + "\n" + conflict, "4")
    assert any(item["term"] == "convertible" for item in result.retained)
    assert not any(
        item["resolution_reason"] == "issuer_common_stock_rsu_conversion"
        for item in result.dismissed
    )


@pytest.mark.parametrize(
    "conflict",
    [
        "These RSUs may be settled in U.S. dollars rather than shares.",
        "These RSUs may be settled in USD rather than shares.",
        "The issuer may instead deliver a monetary payment for these RSUs.",
        "These RSUs are payable in euros.",
        "These RSUs will be paid in JPY.",
        "Payment for these units is denominated in pounds sterling.",
        "The issuer transfers money for these units.",
        "The issuer delivers Canadian dollars for these units.",
        "Alternative settlement terms apply to these units.",
        "Rather than shares, these units entitle holders to a bank transfer.",
        "Instead of shares, holders receive another form of value.",
        "The issuer delivers USD for these units.",
        "The issuer delivers EUR for these units.",
        "These units entitle the holder to euros.",
        "These units entitle the holder to yen.",
        "The units entitle the holder to another currency.",
    ],
)
def test_monetary_or_unknown_settlement_keeps_all_award_occurrences(conflict):
    result = scan_claim_occurrences(AWARD_BODY + "\n" + conflict, "4")
    assert len(result.retained) == 5
    assert all(item["term"] == "convertible" for item in result.retained)
    assert [item["resolution_reason"] for item in result.dismissed] == [
        "standard_form_3_4_derivative_table_boilerplate"
    ]


@pytest.mark.parametrize("suffix", ["", "\n", "\nThe reporting person signed this report."])
def test_unchanged_and_no_op_full_rsu_source_stays_supported(suffix):
    result = scan_claim_occurrences(AWARD_BODY + suffix, "4")
    assert result.retained == ()
    assert len(result.dismissed) == 6
    assert (
        sum(
            item["resolution_reason"] == "issuer_common_stock_rsu_conversion"
            for item in result.dismissed
        )
        == 5
    )


@pytest.mark.parametrize("form", ["3", "5", "10-Q", "8-K", "unknown"])
def test_rsu_rule_does_not_generalize_to_other_forms(form):
    assert scan_claim_occurrences(AWARD_LINES[0], form).retained


def test_undefined_rsu_abbreviation_and_real_same_line_claims_stay_retained():
    assert scan_claim_occurrences(AWARD_LINES[1], "4").retained
    text = (
        AWARD_LINES[0] + " A separate convertible note and purchase agreement remain outstanding."
    )
    result = scan_claim_occurrences(text, "4")
    assert [item["term"] for item in result.retained] == ["convertible", "purchase agreement"]
    assert len(result.dismissed) == 1


@pytest.mark.parametrize(
    "prefix",
    [
        "earnout ",
        "Derivative Securities (e.g., puts, calls, warrants, options, convertible securities)\n",
    ],
)
def test_total_cap_and_unknown_after_large_boilerplate_stay_fail_closed(prefix):
    result = scan_claim_occurrences(prefix * MAX_CLAIM_OCCURRENCES + "An earnout is payable.", "4")
    assert result.overflow is True
    assert result.observed_count == MAX_CLAIM_OCCURRENCES + 1


@pytest.mark.parametrize("mutation", ["text", "raw_hash", "clock", "issuer", "manifest"])
def test_authentic_complete_caller_rejects_tampered_source_or_provenance(mutation):
    security, fundamentals, cutoff, documents = _inputs()
    document = next(d for d in documents.values() if d.provider_id == RDVT_AWARD)
    manifest = fundamentals.metrics["sec_filing_evidence_manifest"]
    if mutation == "text":
        document.normalized_text += "\nThe issuer owes cash."
    elif mutation == "raw_hash":
        document.sha256 = "0" * 64
    elif mutation == "clock":
        manifest["cutoff"] = (cutoff + timedelta(seconds=1)).isoformat()
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    elif mutation == "issuer":
        manifest["issuer_cik"] = "0000000001"
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    else:
        manifest["complete"] = False
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    screen, required = claims_coverage_screen(security, fundamentals, cutoff, documents)
    assert required is True
    assert screen["coverage_status"] == "incomplete"
    assert screen["obligation_resolution"]["status"] == "blocked"
