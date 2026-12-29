import json
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select

from quant_research.db.models import Document, FundamentalSnapshot
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.sec_evidence_resolution import scan_claim_occurrences
from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash
from tests.test_trade_ready_detection import _add_sec_claims_coverage
from tests.trade_ready_support import _security

FIXTURE = json.loads((Path(__file__).parent / "fixtures/cri-expired-rights.json").read_text())
EXPIRY = (
    "As a result, the Rights Agreement is no longer in effect, and the associated "
    "preferred stock purchase rights have expired and are no longer exercisable."
)


def _screen_inputs(session, *, periodic_text="Periodic financial statements."):
    security = _security(session)
    security.cik = FIXTURE["security"]["cik"]
    cutoff = datetime(2026, 10, 2, 9, tzinfo=UTC)
    manifest = _add_sec_claims_coverage(
        session, security.id, cutoff - timedelta(days=8), text=periodic_text
    )
    manifest["cutoff"] = cutoff.isoformat()
    documents = {str(d.id): d for d in session.scalars(select(Document))}
    for source in deepcopy(FIXTURE["documents"]):
        record = source["record"]
        for key in ("id", "source_id"):
            record[key] = UUID(record[key])
        for key in ("published_at", "first_seen_at", "retrieved_at", "effective_at"):
            record[key] = datetime.fromisoformat(record[key])
        document = Document(**record)
        document.source = next(iter(documents.values())).source
        documents[str(document.id)] = document
        entry = source["manifest_entry"]
        manifest["documents"].append(entry)
        manifest["listed_accessions"].append(entry["accession"])
        manifest["clock_sources"][entry["accession"]] = source["clock_proof"]
    manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=cutoff,
        period_end=date(2026, 7, 4),
        metrics={
            "sec_filing_evidence_manifest": manifest,
            "operating_cash_flow_ltm": {"value": "1", "unit": "USD", "end": "2026-07-04"},
        },
    )
    return security, fundamentals, cutoff, documents


def test_authentic_expiry_and_registered_class_clear_only_the_expired_rights(session):
    security, fundamentals, cutoff, documents = _screen_inputs(session)
    for source in FIXTURE["documents"]:
        assert sha256(source["raw_text"].encode()).hexdigest() == source["record"]["sha256"]
    screen, required = claims_coverage_screen(security, fundamentals, cutoff, documents)
    assert required is False
    assert screen["status"] == "clear"
    assert screen["coverage_status"] == "complete"
    dismissed = screen["dismissed_claim_documents"]
    assert [item["resolution_reason"] for item in dismissed] == [
        "expired_preferred_stock_purchase_rights",
        "registered_rights_class_expired",
    ]
    assert (
        dismissed[1]["corroborating_extinction"]["document_id"]
        == FIXTURE["documents"][0]["record"]["id"]
    )
    assert screen["claim_occurrence_count"] == 2


@pytest.mark.parametrize(
    "text",
    [
        EXPIRY.replace("have expired", "will expire"),
        EXPIRY.replace("have expired", "have not expired"),
        EXPIRY.replace("are no longer exercisable", "remain exercisable"),
        "If approved, " + EXPIRY,
        'Management quoted: "' + EXPIRY + '"',
        "Preferred Stock Purchase Rights (Description of class of securities)",
        "Preferred stock issued and outstanding remains redeemable for cash.",
    ],
)
def test_future_conditional_quoted_active_or_unknown_rights_remain_claims(text):
    result = scan_claim_occurrences(text, "8-K")
    assert len(result.retained) == 1
    assert result.dismissed == ()


@pytest.mark.parametrize("form", ["25-NSE", "SC 13D", "425", "4", "FWP"])
def test_associated_report_cannot_prove_issuer_extinction(form):
    assert len(scan_claim_occurrences(EXPIRY, form).retained) == 1


def test_expiry_does_not_dismiss_new_rights_or_outstanding_preferred_shares():
    result = scan_claim_occurrences(
        EXPIRY + "\nNew preferred stock purchase rights are exercisable."
        "\nThe Company has preferred shares outstanding.",
        "8-K",
    )
    assert len(result.dismissed) == 1
    assert len(result.retained) == 2


@pytest.mark.parametrize(
    "text",
    [
        "The Company has preferred shares outstanding and redeemable for cash.",
        "The Company issued new preferred stock purchase rights that remain exercisable.",
    ],
)
def test_other_outstanding_claims_survive_registered_rights_corroboration(session, text):
    security, fundamentals, cutoff, documents = _screen_inputs(session, periodic_text=text)
    screen, required = claims_coverage_screen(security, fundamentals, cutoff, documents)
    assert required is True
    assert screen["coverage_status"] == "complete"
    assert len(screen["matching_claim_documents"]) == 1
    assert screen["matching_claim_documents"][0]["form"] == "10-Q"


@pytest.mark.parametrize("clock", ["distant", "future", "equal"])
def test_registered_class_requires_prior_contemporaneous_extinction(session, clock):
    security, fundamentals, cutoff, documents = _screen_inputs(session)
    manifest = fundamentals.metrics["sec_filing_evidence_manifest"]
    source_id = FIXTURE["documents"][0]["record"]["id"]
    source = documents[source_id]
    title = documents[FIXTURE["documents"][1]["record"]["id"]]
    old = source.published_at
    public = (
        old - timedelta(days=2)
        if clock == "distant"
        else title.published_at + timedelta(days=1)
        if clock == "future"
        else title.published_at
    )
    old_iso, public_iso = old.isoformat(), public.isoformat()
    for mapping in (source.provider_metadata, manifest):
        replaced = (
            json.dumps(mapping)
            .replace(old_iso, public_iso)
            .replace(
                old.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                public.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            )
        )
        mapping.clear()
        mapping.update(json.loads(replaced))
    source.published_at = source.effective_at = public
    if source.first_seen_at < public:
        source.first_seen_at = source.retrieved_at = public + timedelta(minutes=1)
        variation = manifest["documents"][1]["delivery_variation"]
        variation["retained_first_seen_at"] = source.first_seen_at.isoformat()
        variation["retained_retrieved_at"] = source.retrieved_at.isoformat()
    manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    screen, required = claims_coverage_screen(security, fundamentals, cutoff, documents)
    assert screen["coverage_status"] == "complete"
    assert required is True
    assert [item["form"] for item in screen["matching_claim_documents"]] == ["25-NSE"]


@pytest.mark.parametrize(
    "failure",
    [
        "missing_expiry",
        "issuer",
        "origin",
        "hash",
        "public_clock",
        "normalization",
        "manifest_hash",
    ],
)
def test_registered_title_requires_authenticated_prior_extinction(session, failure):
    security, fundamentals, cutoff, documents = _screen_inputs(session)
    manifest = fundamentals.metrics["sec_filing_evidence_manifest"]
    source_id = FIXTURE["documents"][0]["record"]["id"]
    source = documents[source_id]
    if failure == "missing_expiry":
        entry = manifest["documents"].pop(1)
        manifest["listed_accessions"].remove(entry["accession"])
        manifest["clock_sources"].pop(entry["accession"])
        del documents[source_id]
    elif failure == "issuer":
        source.provider_metadata["issuer_cik"] = "0000000001"
    elif failure == "origin":
        source.provider_metadata["authenticated_origin"] = "https://www.sec.gov.evil.example"
    elif failure == "hash":
        source.sha256 = "0" * 64
    elif failure == "public_clock":
        source.published_at += timedelta(days=2)
    elif failure == "normalization":
        source.normalized_text += "\ncorrupt source"
    if failure == "manifest_hash":
        manifest["manifest_hash"] = "0" * 64
    else:
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    screen, required = claims_coverage_screen(security, fundamentals, cutoff, documents)
    assert required is True
    assert any(item["form"] == "25-NSE" for item in screen["matching_claim_documents"])
    assert not any(
        item["resolution_reason"] == "registered_rights_class_expired"
        for item in screen["dismissed_claim_documents"]
    )
