import gzip
import json
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest

from quant_research.db.models import Document, FundamentalSnapshot, Security, Source
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.sec_evidence_resolution import scan_claim_occurrences
from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

PACKET = json.loads(
    gzip.decompress(
        (
            Path(__file__).parent / "fixtures/sec_evidence/DEC-original-preferred-scope.json.gz"
        ).read_bytes()
    )
)
CUTOFF = datetime(2026, 10, 9, 11, 40, tzinfo=UTC)
CURRENT = "0001922446-26-000067"
ANNUAL = "0001922446-26-000020"
PARAGRAPH = (
    "The Company is authorized to issue 30,000,000 shares of preferred stock, "
    "par value $ 0.01 per share. No preferred shares are issued or\noutstanding."
)


def source_scope():
    packet = deepcopy(PACKET)
    security = Security(
        id=UUID(packet["security"]["id"]), ticker="DEC", cik=packet["security"]["cik"]
    )
    record = packet["snapshots"][0]
    for key in ("id", "security_id"):
        record[key] = UUID(record[key])
    for key in ("as_of", "created_at"):
        record[key] = datetime.fromisoformat(record[key])
    record["period_end"] = date.fromisoformat(record["period_end"])
    fundamental = FundamentalSnapshot(**record)
    documents = {}
    for record in packet["documents"]:
        for key in ("id", "source_id"):
            record[key] = UUID(record[key])
        for key in ("published_at", "first_seen_at", "retrieved_at", "effective_at", "created_at"):
            record[key] = datetime.fromisoformat(record[key])
        record.pop("embedding", None)  # recorded before the column was dropped
        document = Document(**record)
        document.source = Source(
            id=document.source_id,
            name="sec_edgar",
            source_type="sec",
            evidence_tier="tier_1_primary",
        )
        documents[str(document.id)] = document
    return security, fundamental, documents


@pytest.mark.parametrize("accession,remaining", [(CURRENT, 1), (ANNUAL, 4)])
def test_original_full_periodic_sources_dismiss_only_the_exact_two_spans(accession, remaining):
    source = next(x for x in PACKET["documents"] if x["provider_id"] == accession)
    text = source["normalized_text"]
    assert sha256(text.encode()).hexdigest() == source["normalized_text_sha256"]
    result = scan_claim_occurrences(text, source["provider_metadata"]["form"])
    assert len(result.retained) == remaining
    assert [x["term"] for x in result.dismissed] == ["preferred stock", "preferred shares"]
    expected = (
        [(53781, 53796), (53829, 53845)]
        if accession == CURRENT
        else [(355896, 355911), (355944, 355960)]
    )
    assert [(x["evidence_start"], x["evidence_end"]) for x in result.dismissed] == expected
    for item in result.dismissed:
        assert text[item["evidence_start"] : item["evidence_end"]] == item["evidence_text"]


@pytest.mark.parametrize("form", ["10-Q", "10-Q/A", "10-K"])
def test_exact_pair_allows_wrapping_but_preserves_other_claims(form):
    text = PARAGRAPH.replace("The Company", "The\nCompany")
    text += "\nPreferred shares were subsequently issued. Convertible notes remain outstanding."
    result = scan_claim_occurrences(text, form)
    assert len(result.dismissed) == 2
    assert [x["term"] for x in result.retained] == ["preferred shares", "convertible"]


@pytest.mark.parametrize(
    "before,after",
    [
        ("The Company", "If approved, the Company"),
        ("The Company", 'Management quoted: "The Company'),
        ("No preferred", "Not no preferred"),
        ("No preferred", "If approved, no preferred"),
        ("are issued", "may be issued"),
        ("are issued", "would be issued"),
        ("are issued", "will be issued"),
        ("outstanding.", "outstanding except for 10 shares."),
        ("outstanding.", "outstanding unless the option is exercised."),
        ("outstanding.", "outstanding subject to settlement."),
        ("outstanding.", "outstanding; 10 shares are issued."),
        ("preferred stock,", "preferred stock Class A,"),
        ("preferred shares are", "preferred shares Class B are"),
        ("No preferred", "No mandatorily redeemable preferred"),
        ("No preferred", "No participating preferred"),
        ("No preferred", "No convertible preferred"),
        (". No preferred", ".\n\nNo preferred"),
        (". No preferred", ". An unrelated matter. No preferred"),
    ],
)
def test_unknown_or_contradictory_sentences_remain_held(before, after):
    result = scan_claim_occurrences(PARAGRAPH.replace(before, after), "10-Q")
    assert result.retained
    assert not result.dismissed


@pytest.mark.parametrize("form", ["8-K", "4", "unknown"])
def test_nonperiodic_pair_remains_held(form):
    assert len(scan_claim_occurrences(PARAGRAPH, form).retained) == 2


def test_standalone_or_distant_zero_does_not_clear_authorization():
    assert scan_claim_occurrences("No preferred shares are issued or outstanding.", "10-Q").retained
    assert len(scan_claim_occurrences(PARAGRAPH.replace(". No", ".\n\nNo"), "10-Q").retained) == 2


def test_complete_current_inventory_preserves_all_genuine_transaction_terms():
    security, fundamental, documents = source_scope()
    screen, required = claims_coverage_screen(security, fundamental, CUTOFF, documents)
    assert required
    assert screen["coverage_status"] == "complete"
    assert screen["status"] == "review_required"
    assert len(screen["matching_claim_documents"]) == 36
    assert len(screen["dismissed_claim_documents"]) == 13
    assert (
        len([x for x in screen["dismissed_claim_documents"] if x["term"].startswith("preferred")])
        == 2
    )
    assert all(not x["term"].startswith("preferred") for x in screen["matching_claim_documents"])


@pytest.mark.parametrize(
    "field", ["cik", "sha256", "normalized_text_sha256", "provider_id", "published_at", "form"]
)
def test_actual_claims_reader_rejects_changed_source_authentication(field):
    security, fundamental, documents = source_scope()
    document = next(x for x in documents.values() if x.provider_id == CURRENT)
    if field == "cik":
        security.cik = "0000000001"
    elif field in {"provider_id", "published_at", "form"}:
        manifest = fundamental.metrics["sec_filing_evidence_manifest"]
        entry = next(x for x in manifest["documents"] if x["accession"] == CURRENT)
        entry["fetch_provenance"][field] = "changed"
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    else:
        setattr(document, field, "changed")
    screen, required = claims_coverage_screen(security, fundamental, CUTOFF, documents)
    assert required
    assert screen["status"] != "clear"
    assert not any(x["term"].startswith("preferred") for x in screen["dismissed_claim_documents"])


def test_frozen_receipt_authority_survives_shared_content_metadata_aliases():
    security, fundamental, documents = source_scope()
    expected = claims_coverage_screen(security, fundamental, CUTOFF, documents)
    document = next(x for x in documents.values() if x.provider_id == CURRENT)
    document.provider_id = "another-content-alias"
    document.first_seen_at = CUTOFF + timedelta(seconds=1)
    # Targeted fetch receipts authenticate the original acquisition, not later content aliases.
    assert claims_coverage_screen(security, fundamental, CUTOFF, documents) == expected


def test_future_manifest_cannot_certify_current_claim_coverage():
    security, fundamental, documents = source_scope()
    manifest = fundamental.metrics["sec_filing_evidence_manifest"]
    manifest["cutoff"] = (CUTOFF + timedelta(seconds=1)).isoformat()
    manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    screen, required = claims_coverage_screen(security, fundamental, CUTOFF, documents)
    assert required
    assert screen["coverage_status"] != "complete"
    assert screen["status"] != "clear"
