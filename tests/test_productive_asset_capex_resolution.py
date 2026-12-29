"""Source-derived SEC excerpts with disposable manifest/document identity bindings."""

from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

import pytest

from quant_research.db.models import Document, FundamentalSnapshot, Security, Source
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.normalize import normalize_document
from quant_research.processing.reverse_cash_flows import select_cash_flows
from quant_research.services.coverage_authentication import (
    claims_coverage_screen,
    resolved_capex_coverage,
)
from quant_research.services.sec_evidence_resolution import resolve_issuer_reported_total_capex
from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash
from tests.test_current_financial_source_normalization import _packet


def _source_scope(ticker):
    facts, raws, cutoff = _packet(ticker)
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=raws)
    accession = metrics["capital_expenditure_ltm"]["accession"]
    security = Security(id=uuid4(), ticker=ticker, cik=str(facts["cik"]).zfill(10))
    source = Source(
        name="sec_edgar", source_type=raws[0].source_type, evidence_tier=raws[0].evidence_tier
    )
    documents = {}
    entries = []
    for raw in raws:
        normalized = normalize_document(raw)
        document = Document(
            id=uuid4(),
            source=source,
            provider_id=raw.provider_id,
            canonical_url=str(raw.canonical_url),
            content_type=raw.content_type,
            object_key=f"source-excerpt/{normalized.sha256}",
            sha256=normalized.sha256,
            normalized_text=normalized.text,
            normalized_text_sha256=sha256(normalized.text.encode()).hexdigest(),
            provider_metadata=deepcopy(raw.provider_metadata),
            published_at=raw.published_at,
            first_seen_at=raw.first_seen_at,
            retrieved_at=raw.retrieved_at,
            effective_at=raw.effective_at,
        )
        documents[str(document.id)] = document
        entries.append(
            {
                "document_id": str(document.id),
                "accession": raw.provider_id,
                "form": raw.provider_metadata["form"],
                "primary_document": raw.provider_metadata["primary_document"],
                "accepted_at": raw.published_at.isoformat(),
                "status": "persisted",
                "sha256": document.sha256,
                "object_key": document.object_key,
            }
        )
    current = next(raw for raw in raws if raw.provider_id == accession)
    manifest = {
        "schema_version": "sec-issuer-filing-manifest.v2",
        "issuer_security_id": str(security.id),
        "issuer_cik": security.cik,
        "cutoff": cutoff.isoformat(),
        "window_start": current.published_at.isoformat(),
        "latest_periodic_accession": accession,
        "complete": True,
        "documents": entries,
        "listed_accessions": [entry["accession"] for entry in entries],
        "clock_sources": {
            entry["accession"]: {
                "form": entry["form"],
                "accepted_at": entry["accepted_at"],
                "api_accepted_at": entry["accepted_at"],
                "object_key": f"source-excerpt-clock/{entry['accession']}",
                "sha256": entry["sha256"],
            }
            for entry in entries
        },
    }
    manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    metrics["sec_filing_evidence_manifest"] = manifest
    fundamental = FundamentalSnapshot(
        as_of=cutoff, metrics=metrics, calculation_version=COMPANYFACTS_CALCULATION_VERSION
    )
    screen, _ = claims_coverage_screen(security, fundamental, cutoff, documents)
    assert screen["authenticated_periodic_filing"] is not None
    return security, fundamental, screen, documents, cutoff


def _resolve(scope):
    security, fundamental, screen, documents, cutoff = scope
    flows = select_cash_flows(fundamental.metrics)
    assert flows is not None
    return resolved_capex_coverage(security, fundamental, flows, screen, documents, cutoff)


@pytest.mark.parametrize("ticker,ltm", [("GIII", "34375000"), ("XRAY", "176000000")])
def test_authenticated_full_productive_asset_measure_reaches_capex_consumer(ticker, ltm):
    scope = _source_scope(ticker)
    coverage = _resolve(scope)
    assert coverage["status"] == "issuer_reported_total"
    proof = coverage["issuer_reported_total_resolution"]
    assert proof["reproduced_ltm"] and proof["selected_ltm_value"] == ltm
    assert {source["period"] for source in proof["productive_asset_source_periods"]} == {
        "annual",
        "current_ytd",
        "prior_ytd",
    }
    if ticker == "XRAY":
        # The broad source cash measure supplies coverage; Other remains unclassified.
        assert proof["unclassified_investing_rows"] == ["Other investing activities | 7 | | | — |"]
        annual = next(
            s for s in proof["productive_asset_source_periods"] if s["period"] == "annual"
        )
        assert any(
            "Other investing activities, net" in row and "3" in row
            for row in annual["unclassified_investing_rows"]
        )


@pytest.mark.parametrize("period", ["annual", "current_ytd", "prior_ytd"])
@pytest.mark.parametrize(
    "damage",
    [
        "hash",
        "issuer",
        "clock",
        "naive_clock",
        "missing_document",
        "source_url",
        "source_concept",
        "concept",
        "context",
        "classification",
        "currency",
        "value",
        "missing_proof",
        "accession",
        "period",
    ],
)
def test_every_productive_asset_period_requires_authenticated_source(period, damage):
    scope = _source_scope("XRAY")
    _, fundamental, _, documents, cutoff = scope
    payload = fundamental.metrics["capital_expenditure_ltm"]["components"][
        "capital_expenditure_reported_total"
    ]["components"][period]
    proof = payload["primary_reconciliation"]
    document = next(d for d in documents.values() if d.provider_id == payload["accession"])
    if damage == "hash":
        proof["raw_sha256"] = "0" * 64
    elif damage == "issuer":
        document.provider_metadata["issuer_cik"] = "0000000001"
    elif damage == "clock":
        proof["accepted_at"] = cutoff.replace(year=2027).isoformat()
    elif damage == "naive_clock":
        proof["accepted_at"] = document.published_at.replace(tzinfo=None).isoformat()
    elif damage == "missing_document":
        documents.pop(str(document.id))
    elif damage == "source_url":
        proof["source_url"] = "https://www.sec.gov/Archives/edgar/data/1/other.htm"
    elif damage == "source_concept":
        proof["source_concept"] = "PaymentsToAcquirePropertyPlantAndEquipment"
    elif damage == "concept":
        payload["concept"] = "PaymentsToAcquirePropertyPlantAndEquipment"
    elif damage == "context":
        proof["context_id"] = ""
    elif damage == "classification":
        proof["cash_flow_classification"] = "financing"
    elif damage == "currency":
        payload["unit"] = "EUR"
    elif damage == "missing_proof":
        payload.pop("primary_reconciliation")
    elif damage == "accession":
        proof["accession"] = "0000000001-26-000001"
    elif damage == "period":
        payload["start"] = "2020-01-01"
    else:
        payload["value"] = "1"
    assert _resolve(scope)["status"] == "broader_economic_capex"


@pytest.mark.parametrize("damage", ["partial", "partial_total", "extra_component", "old_version"])
def test_reported_total_cannot_hide_partial_or_different_measure(damage):
    scope = _source_scope("XRAY")
    _, fundamental, _, _, _ = scope
    payload = fundamental.metrics["capital_expenditure_ltm"]
    if damage == "partial":
        payload["coverage"]["status"] = "partial"
    elif damage == "partial_total":
        fundamental.metrics["capital_expenditure_total_coverage"] = {"status": "partial"}
    elif damage == "extra_component":
        payload["components"]["capital_expenditure_ppe"] = deepcopy(
            payload["components"]["capital_expenditure_reported_total"]
        )
    else:
        fundamental.calculation_version = "sec-companyfacts.v11"
    assert _resolve(scope)["status"] != "issuer_reported_total"


def test_productive_asset_source_must_be_public_by_the_effective_cutoff():
    security, fundamental, screen, documents, _ = _source_scope("XRAY")
    current = next(d for d in documents.values() if d.provider_metadata["form"] == "10-Q")
    scope = (security, fundamental, screen, documents, current.published_at - timedelta(seconds=1))
    assert _resolve(scope)["status"] != "issuer_reported_total"


@pytest.mark.parametrize("other", ["7", "( 7 )"])
@pytest.mark.parametrize("verified", [False, True])
def test_other_sign_does_not_supply_or_remove_aggregate_source_scope(other, verified):
    facts, documents, cutoff = _packet("XRAY")
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=documents)
    total = metrics["capital_expenditure_ltm"]
    current = next(d for d in documents if d.provider_id == total["accession"])
    text = normalize_document(current).text.replace(
        "Other investing activities | 7", f"Other investing activities | {other}"
    )
    proof = resolve_issuer_reported_total_capex(
        text=text,
        document_id=current.provider_id,
        accession=current.provider_id,
        form=current.provider_metadata["form"],
        issuer_cik=str(facts["cik"]),
        expected_issuer_cik=str(facts["cik"]),
        cutoff=cutoff.date(),
        capex_payload=total,
        authenticated_productive_asset_total=verified,
    )
    assert (proof is not None) is verified
    if proof is not None:
        assert proof["selected_ltm_value"] == "176000000"
        assert proof["unclassified_investing_rows"] == [
            f"Other investing activities | {other} | | | — |"
        ]


@pytest.mark.parametrize(
    "label",
    [
        "Capitalized software costs",
        "Purchases of intangible assets",
        "Purchases of property and equipment",
        "Payments for productive assets",
    ],
)
def test_authenticated_total_cannot_absorb_separate_investing_capital_spend(label):
    scope = _source_scope("XRAY")
    _, _, _, documents, _ = scope
    current = next(d for d in documents.values() if d.provider_metadata["form"] == "10-Q")
    current.normalized_text = current.normalized_text.replace(
        "Net cash used in investing activities",
        f"{label} | ( 1 ) | ( 1 )\nNet cash used in investing activities",
        1,
    )
    # Preserve the source proof's raw hash but accurately record changed normalized text.
    current.normalized_text_sha256 = sha256(current.normalized_text.encode()).hexdigest()
    assert _resolve(scope)["status"] != "issuer_reported_total"
