"""Authentic separation originals; disposable source admission, never native approval."""

import gzip
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from bs4 import BeautifulSoup

from quant_research.adapters.sec import sec_submission_header
from quant_research.db.models import Document, FundamentalSnapshot, Source
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.continuing_parent_earnings import primary_continuing_parent_earnings
from quant_research.processing.normalize import _html_to_text, normalize_document
from quant_research.services.pipeline_documents import record_normalization_proof
from quant_research.services.sec_evidence_resolution import authenticated_parent_earnings_model
from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash
from quant_research.storage import MemoryObjectStore

FIXTURE = Path(__file__).parent / "fixtures/continuing_parent_earnings"
CUTOFF = datetime(2026, 10, 13, 9, 30, tzinfo=UTC)
ISSUER = "0000807882"
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


@lru_cache
def originals():
    rows = json.loads((FIXTURE / "sources.json").read_text())
    raws = []
    for row in rows:
        body = gzip.decompress((FIXTURE / row["file"]).read_bytes())
        assert sha256(body).hexdigest() == row["sha256"]
        if clock := row.get("reconciled_clock"):
            header_bytes = gzip.decompress((FIXTURE / clock["file"]).read_bytes())
            assert sha256(header_bytes).hexdigest() == clock["sha256"]
            header = sec_submission_header(header_bytes)
            assert header and header.accession == row["provider_id"] and header.cik == ISSUER
            assert header.accepted_at == datetime.fromisoformat(row["published_at"])
            assert row["provider_metadata"]["header_accepted_at"] == header.accepted_at.isoformat()
        raws.append(
            RawDocument.model_validate(
                {k: v for k, v in row.items() if k in RawDocument.model_fields}
                | {"raw_bytes": body}
            )
        )
    facts_body = gzip.decompress((FIXTURE / "companyfacts.json.gz").read_bytes())
    assert (
        sha256(facts_body).hexdigest()
        == "155b9873a7628eb5511d19a3524ef00c9ef7f458ddd1310d4a9201847841812a"
    )
    return tuple(raws), json.loads(facts_body)


@lru_cache
def original_metrics():
    raws, facts = originals()
    return normalize_companyfacts(
        facts,
        CUTOFF,
        primary_documents=[r for r in raws if r.provider_metadata["form"] != "8-K/A"],
        supplementary_documents=[r for r in raws if r.provider_metadata["form"] == "8-K/A"],
    )


def source_scope():
    raws, _ = originals()
    source = Source(
        name="sec_edgar", source_type=raws[0].source_type, evidence_tier=raws[0].evidence_tier
    )
    documents, entries, supplements = {}, [], []
    store = MemoryObjectStore()
    for raw in raws:
        normalized = normalize_document(raw)
        supplementary = raw.provider_metadata["form"] == "8-K/A"
        document = Document(
            id=uuid4(),
            source=source,
            provider_id=raw.provider_id + (":complete-submission" if supplementary else ""),
            title=raw.title,
            canonical_url=str(raw.canonical_url),
            content_type=raw.content_type,
            object_key=f"sec_edgar/{normalized.sha256[:2]}/{normalized.sha256}-{raw.provider_id}",
            sha256=normalized.sha256,
            normalized_text=normalized.text,
            simhash=normalized.simhash,
            market_session=normalized.market_session,
            normalized_text_sha256=sha256(normalized.text.encode()).hexdigest(),
            provider_metadata=deepcopy(raw.provider_metadata),
            published_at=raw.published_at,
            first_seen_at=raw.first_seen_at,
            retrieved_at=raw.retrieved_at,
            effective_at=raw.effective_at,
        )
        record_normalization_proof(document, document.sha256)
        documents[str(document.id)] = document
        store.objects[document.object_key] = raw.raw_bytes
        if supplementary:
            supplements.append(
                {
                    "document_id": str(document.id),
                    "provider_id": raw.provider_id,
                    "raw_sha256": document.sha256,
                    "canonical_url": str(raw.canonical_url),
                    "form": raw.provider_metadata["form"],
                    "issuer_cik": ISSUER,
                    **{
                        key: getattr(raw, key).isoformat()
                        for key in ("published_at", "first_seen_at", "retrieved_at")
                    },
                }
            )
        else:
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
    security_id = uuid4()
    current = next(r for r in raws if r.provider_metadata["form"] == "10-Q")
    manifest = {
        "schema_version": "sec-issuer-filing-manifest.v2",
        "issuer_security_id": str(security_id),
        "issuer_cik": ISSUER,
        "cutoff": CUTOFF.isoformat(),
        "window_start": current.published_at.isoformat(),
        "latest_periodic_accession": current.provider_id,
        "complete": True,
        "documents": entries,
        "listed_accessions": [e["accession"] for e in entries],
        "clock_sources": {},
    }
    manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    metrics = deepcopy(original_metrics())
    metrics["sec_filing_evidence_manifest"] = manifest
    metrics["supplementary_source_documents"] = {
        "contract": "supplementary-financial-sources.v1",
        "documents": supplements,
    }
    fundamental = FundamentalSnapshot(
        id=uuid4(),
        security_id=security_id,
        as_of=CUTOFF,
        fiscal_period="forecast",
        metrics=metrics,
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        source_document_ids=[str(d.id) for d in documents.values()],
    )
    return fundamental, documents, store


def read(scope):
    fundamental, documents, store = scope
    return authenticated_parent_earnings_model(
        fundamental, documents, ISSUER, CUTOFF, object_store=store
    )


def test_unchanged_evidence_keeps_model_identity_across_refreshes():
    raws, _ = originals()
    first = primary_continuing_parent_earnings(ISSUER, CUTOFF, raws)
    assert first["status"] == "supported"
    assert primary_continuing_parent_earnings(ISSUER, CUTOFF + timedelta(days=1), raws) == first


def test_separation_model_reproduces_from_originals_and_keeps_cash_scope_hold():
    metrics = original_metrics()
    model = read(source_scope())
    bridge = model.earnings_bridge
    assert bridge.starting_metric.value == Decimal("58876000")
    assert bridge.output_metric.value == Decimal("2115051")
    assert bridge.starting_metric.status.value == bridge.output_metric.status.value == "assumed"
    assert bridge.output_metric.period_type.value == "forecast"
    assert sorted(-a.amount for a in bridge.adjustments) == [
        Decimal(x) for x in (1500000, 1731000, 3275000, 9122000, 18900000, "22232949")
    ]
    assert "operating_cash_flow_ltm" not in metrics
    assert Decimal(metrics["operating_cash_flow"]["value"]) == Decimal("162358000")
    proof = json.loads(model.source_proof.location)
    assert proof["forecast_policy"]["excluded_transaction_adjustment"] == "3503000"
    assert len(proof["source_documents"]) == 3


@pytest.mark.parametrize(
    "damage",
    [
        "model_multiple",
        "reserve",
        "assumption",
        "source_hash",
        "source_issuer",
        "source_clock",
        "source_bytes",
        "supplement_member",
        "supplement_clock",
        "current_shares",
        "latest_periodic",
        "stale_producer",
    ],
)
def test_publication_rejects_changed_financial_or_source_authority(damage):
    scope = source_scope()
    fundamental, documents, store = scope
    model = fundamental.metrics["parent_common_earnings"]["model"]
    proof = json.loads(model["source_proof"]["location"])
    supplement = next(d for d in documents.values() if d.provider_metadata["form"] == "8-K/A")
    if damage == "model_multiple":
        model["base_multiple"] = "11"
    elif damage == "reserve":
        model["earnings_bridge"]["adjustments"][0]["amount"] = "0"
    elif damage == "assumption":
        proof["forecast_policy"]["excluded_transaction_adjustment"] = "0"
        model["source_proof"]["location"] = json.dumps(proof)
    elif damage == "source_hash":
        supplement.sha256 = "0" * 64
    elif damage == "source_issuer":
        supplement.provider_metadata["issuer_cik"] = "0000000001"
    elif damage == "source_clock":
        supplement.effective_at += timedelta(seconds=1)
    elif damage == "source_bytes":
        store.objects[supplement.object_key] += b"changed"
    elif damage == "supplement_member":
        fundamental.metrics["supplementary_source_documents"]["documents"] = []
    elif damage == "supplement_clock":
        supplement.first_seen_at = CUTOFF + timedelta(days=1)
    elif damage == "current_shares":
        fundamental.metrics["current_shares"]["value"] = "1"
    elif damage == "latest_periodic":
        manifest = fundamental.metrics["sec_filing_evidence_manifest"]
        manifest["latest_periodic_accession"] = "0000000000-26-000001"
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    else:
        fundamental.calculation_version = "sec-companyfacts.v0"
    with pytest.raises(ValueError, match="authenticated current source"):
        read(scope)


@pytest.mark.parametrize(
    "damage",
    [
        "operating_crossfoot",
        "untagged_income",
        "wrong_namespace",
        "future_source",
        "missing_supplement",
        "interest_dates",
    ],
)
def test_genuine_source_contradictions_never_become_forecast_authority(damage):
    originals_, _ = originals()
    raws = list(originals_)
    current = next(r for r in raws if r.provider_metadata["form"] == "10-Q")
    if damage == "missing_supplement":
        raws = [r for r in raws if r.provider_metadata["form"] != "8-K/A"]
    elif damage == "future_source":
        raws = [
            r.model_copy(update={"retrieved_at": CUTOFF + timedelta(days=1)}) if r == current else r
            for r in raws
        ]
    else:
        soup = BeautifulSoup(current.raw_bytes, "lxml")
        if damage == "interest_dates":
            table = next(
                t
                for t in soup.find_all("table")
                if "Interest income" in t.get_text() and "Interest expense, net" in t.get_text()
            )
            before = table.get_text()
            for node in table.find_all(string=True):
                if "July" in node:
                    node.replace_with(str(node).replace("July", "January"))
            assert table.get_text() != before
        else:
            fact = soup.find(
                "ix:nonfraction",
                attrs={"name": "us-gaap:OperatingIncomeLoss", "contextref": "c-22"},
            )
            if damage == "operating_crossfoot":
                fact.string = "999,903"
            elif damage == "wrong_namespace":
                fact["xmlns:us-gaap"] = "urn:wrong"
            else:
                row = soup.new_tag("tr")
                for value in ("Additional investment income", "10,000"):
                    cell = soup.new_tag("td")
                    cell.string = value
                    row.append(cell)
                fact.find_parent("table").append(row)
        changed = str(soup).encode()
        soup.decompose()
        raws = [r.model_copy(update={"raw_bytes": changed}) if r == current else r for r in raws]
    assert primary_continuing_parent_earnings(ISSUER, CUTOFF, raws)["status"] == "unsupported"


@pytest.mark.parametrize(
    "damage",
    [
        "principal_crossfoot",
        "variable_rate_date",
        "extra_debt_row",
        "fee_wrong_instrument",
        "repayment_wrong_instrument",
        "capitalized_interest",
        "capitalized_compensation",
    ],
)
def test_forward_financing_reserves_require_complete_current_source(damage):
    raws = list(originals()[0])
    current = next(r for r in raws if r.provider_metadata["form"] == "10-Q")
    soup = BeautifulSoup(current.raw_bytes, "lxml")
    table = next(
        t
        for t in soup.find_all("table")
        if "Total debt |" in _html_to_text(str(t).encode())[0]
        and "Variable Funding Notes" in t.get_text()
    )
    changed = False
    if damage == "principal_crossfoot":
        row = next(
            r
            for r in table.find_all("tr")
            if "Series 2026-1" in r.get_text() and "7.624" in r.get_text()
        )
        next(
            t for t in row.find_all("ix:nonfraction") if "500,000" in t.get_text()
        ).string = "450,000"
        changed = True
    elif damage == "extra_debt_row":
        row = soup.new_tag("tr")
        for value in ("Additional fixed debt at 25%", "100,000", "0"):
            cell = soup.new_tag("td")
            cell.string = value
            row.append(cell)
        table.append(row)
        changed = True
    elif damage.startswith("capitalized_"):
        text = (
            "We capitalized $10 million of interest in the current period."
            if damage == "capitalized_interest"
            else "Share-based compensation of $10 million was capitalized in the current period."
        )
        paragraph = soup.new_tag("p")
        paragraph.string = text
        soup.body.append(paragraph)
        changed = True
    else:
        nodes = (
            table.find_all(string=True)
            if damage == "variable_rate_date"
            else soup.find_all(string=True)
        )
        old, new = (
            ("July", "January")
            if damage == "variable_rate_date"
            else (
                (
                    "In connection with the 2026 Class A-2 Notes",
                    "In connection with the 2022 Class A-2 Notes",
                )
                if damage == "fee_wrong_instrument"
                else (
                    "Net proceeds from the sale of the 2026 Class A-2 Notes",
                    "Net proceeds from the sale of the 2022 Class A-2 Notes",
                )
            )
        )
        for node in nodes:
            if old in str(node):
                node.replace_with(str(node).replace(old, new))
                changed = True
    assert changed
    body = str(soup).encode()
    soup.decompose()
    result = primary_continuing_parent_earnings(
        ISSUER,
        CUTOFF,
        [r.model_copy(update={"raw_bytes": body}) if r == current else r for r in raws],
    )
    assert result["status"] == "unsupported"
