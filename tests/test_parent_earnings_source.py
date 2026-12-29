"""Original ENS sources; disposable identity bindings are never production authority."""

import gzip
import json
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from bs4 import BeautifulSoup

from quant_research.db.models import Document, FundamentalSnapshot, Security, Source
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.normalization import (
    normalize_companyfacts,
    primary_financial_reconciliation_accessions,
)
from quant_research.processing.companyfacts.parent_earnings import (
    _primary_parent_common_earnings,
    primary_earnings_gain_incidence,
)
from quant_research.processing.inline_xbrl import primary_earnings_other_income_ambiguous
from quant_research.processing.normalize import normalize_document
from quant_research.services.sec_evidence_resolution import authenticated_parent_earnings_model
from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash
from quant_research.storage import MemoryObjectStore
from tests.helpers.historical_inputs import public_reconstruction_financial_document

_SOURCE_OBJECTS: dict[str, bytes] = {}


def original_source_store(documents):
    store = MemoryObjectStore()
    missing = {d.sha256 for d in documents.values()} - _SOURCE_OBJECTS.keys()
    if missing:
        from tests.test_primary_source_cell_coordinates import _originals

        _, raws = _originals()
        _SOURCE_OBJECTS.update({sha256(r.raw_bytes).hexdigest(): r.raw_bytes for r in raws})
    store.objects = {
        d.object_key: _SOURCE_OBJECTS[d.sha256]
        for d in documents.values()
        if d.sha256 in _SOURCE_OBJECTS
    }
    return store


@lru_cache
def _packet():
    with gzip.open(Path(__file__).parent / "fixtures/parent-earnings/ENS-originals.json.gz") as f:
        packet = json.load(f)
    raw = [
        RawDocument.model_validate(
            {k: v for k, v in item.items() if k in RawDocument.model_fields}
            | {"raw_bytes": item["raw_text"].encode()}
        )
        for item in packet["documents"]
    ]
    cutoff = datetime.fromisoformat(packet["cutoff"])
    return (
        packet,
        raw,
        cutoff,
        normalize_companyfacts(packet["facts"], cutoff, primary_documents=raw),
    )


def source_scope(raws=None):
    packet, original_raws, cutoff, original = _packet()
    if raws is None:
        raws = original_raws
    else:
        original = normalize_companyfacts(packet["facts"], cutoff, primary_documents=raws)
    metrics = deepcopy(original)
    metrics["share_actions_coverage"] = deepcopy(packet["share_actions_coverage"])
    security = Security(
        id=uuid4(), ticker="ENS", exchange="NYSE", cik=str(packet["facts"]["cik"]).zfill(10)
    )
    source = Source(
        name="sec_edgar", source_type=raws[0].source_type, evidence_tier=raws[0].evidence_tier
    )
    documents, entries = {}, []
    for raw in raws:
        normalized = normalize_document(raw)
        document = Document(
            id=uuid4(),
            source=source,
            provider_id=raw.provider_id,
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
        documents[str(document.id)] = document
        _SOURCE_OBJECTS[normalized.sha256] = raw.raw_bytes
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
    current = next(raw for raw in raws if raw.provider_metadata["form"] == "10-Q")
    manifest = {
        "schema_version": "sec-issuer-filing-manifest.v2",
        "issuer_security_id": str(security.id),
        "issuer_cik": security.cik,
        "cutoff": cutoff.isoformat(),
        "window_start": current.published_at.isoformat(),
        "latest_periodic_accession": current.provider_id,
        "complete": True,
        "documents": entries,
        "listed_accessions": [e["accession"] for e in entries],
        "clock_sources": {
            e["accession"]: {
                "form": e["form"],
                "accepted_at": e["accepted_at"],
                "api_accepted_at": e["accepted_at"],
                "object_key": f"clock/{e['accession']}",
                "sha256": e["sha256"],
            }
            for e in entries
        },
    }
    manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    metrics["sec_filing_evidence_manifest"] = manifest
    fundamental = FundamentalSnapshot(
        id=uuid4(),
        security_id=security.id,
        as_of=cutoff,
        fiscal_period="LTM",
        metrics=metrics,
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        source_document_ids=[str(d.id) for d in documents.values()],
    )
    return security, fundamental, documents, cutoff


def test_native_common_earnings_and_normalization_reproduce_without_book_or_dividends():
    security, fundamental, documents, cutoff = source_scope()
    model = authenticated_parent_earnings_model(
        fundamental, documents, security.cik, cutoff, object_store=original_source_store(documents)
    )
    assert model.earnings_bridge.starting_metric.value == Decimal("352549000")
    assert model.earnings_bridge.output_metric.value == Decimal("350718000")
    assert sorted(-a.amount for a in model.earnings_bridge.adjustments) == [
        Decimal("644000"),
        Decimal("1187000"),
    ]
    # Income and CF report the same held-for-sale gain with different QNames; once only.
    proof = json.loads(model.source_proof.location)
    assert any("2,849" in line for line in proof["periods"][0]["accounting_signals"])
    assert all(p["sbc_expense_rows"] for p in proof["periods"])


@pytest.mark.parametrize(
    "damage",
    [
        "value",
        "gain_sign",
        "common",
        "hash",
        "issuer",
        "clock",
        "source_text",
        "old_version",
        "redeemable",
        "manifest",
        "period",
        "gain_inventory",
        "table_inventory",
        "sbc_inventory",
    ],
)
def test_source_common_income_exception_is_fail_closed(damage):
    security, fundamental, documents, cutoff = source_scope()
    coverage = fundamental.metrics["parent_common_earnings"]
    model = coverage["model"]
    proof = json.loads(model["source_proof"]["location"])
    if damage == "value":
        model["earnings_bridge"]["starting_metric"]["value"] = "352550000"
    elif damage == "gain_sign":
        proof["periods"][0]["gain_rows"][0]["earnings_gain"] = "-1"
    elif damage == "common":
        proof["periods"][0]["common_value"] = "1"
    elif damage == "hash":
        proof["periods"][0]["primary_proof"]["raw_sha256"] = "0" * 64
    elif damage == "issuer":
        next(iter(documents.values())).provider_metadata["issuer_cik"] = "0000000001"
    elif damage == "clock":
        proof["periods"][0]["primary_proof"]["accepted_at"] = cutoff.replace(year=2027).isoformat()
    elif damage == "source_text":
        next(iter(documents.values())).normalized_text = "corrupted"
    elif damage == "old_version":
        fundamental.calculation_version = "sec-companyfacts.v14"
    elif damage == "redeemable":
        fundamental.metrics["noncontrolling_ownership"]["observations"][
            "redeemable_noncontrolling_interest_book_equity"
        ] = {"value": "1"}
    elif damage == "manifest":
        fundamental.metrics["sec_filing_evidence_manifest"]["issuer_security_id"] = str(uuid4())
    elif damage == "period":
        proof["periods"][0]["end"] = "2026-03-30"
    elif damage == "gain_inventory":
        proof["periods"][0]["gain_rows"] = []
    elif damage == "table_inventory":
        proof["periods"][0]["normalization_tables"] = [
            proof["periods"][0]["normalization_tables"][0]
        ]
    else:
        proof["periods"][0]["sbc_expense_rows"] = []
    model["source_proof"]["location"] = json.dumps(proof, sort_keys=True)
    with pytest.raises(ValueError, match="authenticated current source"):
        authenticated_parent_earnings_model(
            fundamental,
            documents,
            security.cik,
            cutoff,
            object_store=original_source_store(documents),
        )


def test_original_annual_is_supported_until_newer_reported_period_requires_its_source():
    packet, raws, _, _ = _packet()
    annual = next(raw for raw in raws if raw.provider_metadata["form"] == "10-K")
    annual_cutoff = datetime.fromisoformat("2026-06-01T00:00:00+00:00")
    metrics = normalize_companyfacts(
        packet["facts"],
        annual_cutoff,
        primary_documents=[public_reconstruction_financial_document(annual, annual_cutoff)],
    )
    coverage = metrics["parent_common_earnings"]
    assert coverage["status"] == "supported"
    assert len(json.loads(coverage["model"]["source_proof"]["location"])["periods"]) == 1
    security, fundamental, documents, _ = source_scope()
    manifest = fundamental.metrics["sec_filing_evidence_manifest"]
    entries = [e for e in manifest["documents"] if e["accession"] == annual.provider_id]
    manifest = manifest | {
        "cutoff": annual_cutoff.isoformat(),
        "window_start": annual.published_at.isoformat(),
        "latest_periodic_accession": annual.provider_id,
        "documents": entries,
        "listed_accessions": [annual.provider_id],
        "clock_sources": {annual.provider_id: manifest["clock_sources"][annual.provider_id]},
    }
    manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    metrics["sec_filing_evidence_manifest"] = manifest
    fundamental.metrics, fundamental.as_of = metrics, annual_cutoff
    model = authenticated_parent_earnings_model(
        fundamental,
        documents,
        security.cik,
        annual_cutoff,
        object_store=original_source_store(documents),
    )
    assert model.earnings_bridge.starting_metric.value == Decimal("293557000")
    assert model.earnings_bridge.output_metric.value == Decimal("291726000")
    # Original public-clock reconstruction is a source test, not a native historical trade.
    current_cutoff = datetime.fromisoformat(packet["cutoff"])
    current = normalize_companyfacts(packet["facts"], current_cutoff, primary_documents=[annual])
    assert current["parent_common_earnings"] == {
        "status": "unsupported",
        "reason": "missing_current_source_common_earnings_periods",
    }


def test_ordinary_ownership_requests_exact_periodic_common_income_sources():
    packet, raws, cutoff, _ = _packet()
    annual = next(raw for raw in raws if raw.provider_metadata["form"] == "10-K")
    current = next(raw for raw in raws if raw.provider_metadata["form"] == "10-Q")
    assert {annual.provider_id, current.provider_id} <= (
        primary_financial_reconciliation_accessions(packet["facts"], cutoff)
    )
    annual_cutoff = datetime.fromisoformat("2026-06-01T00:00:00+00:00")
    selected = primary_financial_reconciliation_accessions(packet["facts"], annual_cutoff)
    assert annual.provider_id in selected
    assert current.provider_id not in selected


@pytest.mark.parametrize("future", [False, True])
def test_persisted_earnings_readback_keeps_utc_cutoff_and_future_rejection(session, future):
    from datetime import timedelta

    security, fundamental, documents, cutoff = source_scope()
    security.name = "Original ENS source fixture"
    security.active_from = cutoff.date()
    if future:
        fundamental.as_of = cutoff + timedelta(seconds=1)
    session.add_all([security, fundamental, *documents.values()])
    session.commit()
    session.expire_all()
    assert fundamental.as_of.tzinfo is None  # SQLite persists UTC without the offset.
    if future:
        with pytest.raises(ValueError, match="authenticated current source") as rejected:
            authenticated_parent_earnings_model(
                fundamental,
                documents,
                security.cik,
                cutoff,
                object_store=original_source_store(documents),
            )
        assert str(rejected.value.__cause__) == "earnings source cutoff differs"
    else:
        model = authenticated_parent_earnings_model(
            fundamental,
            documents,
            security.cik,
            cutoff,
            object_store=original_source_store(documents),
        )
        assert model.earnings_bridge.output_metric.value == Decimal("350718000")


def _alter_annual_other_income(*, label="Other income, net", negative=False, qname="custom"):
    _, raws, _, _ = _packet()
    annual = next(raw for raw in raws if raw.provider_metadata["form"] == "10-K")
    soup = BeautifulSoup(annual.raw_bytes, "lxml")
    tag = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:OtherNonoperatingIncomeExpense", "contextref": "c-1"},
    )
    row = tag.find_parent("tr")
    tag.attrs.pop("sign", None)
    tag.string = "28553"
    if negative:
        tag.insert_before("(")
        tag.insert_after(")")
    if qname == "custom":
        tag["name"] = "ens:OtherNonoperatingIncomeExpense"
    elif qname == "untagged":
        tag.unwrap()
    cells = row.find_all("td", recursive=False)
    cells[0].clear()
    cells[0].append(label)
    return [
        annual.model_copy(update={"raw_bytes": str(soup).encode()}) if raw is annual else raw
        for raw in raws
    ]


@pytest.mark.parametrize("qname", ["standard", "custom", "untagged"])
def test_unknown_positive_other_income_cannot_disappear_from_selected_source(qname):
    packet, _, cutoff, _ = _packet()
    result = _primary_parent_common_earnings(
        packet["facts"], cutoff, _alter_annual_other_income(qname=qname)
    )
    assert result["status"] == "unsupported"


@pytest.mark.parametrize(
    "label,negative,supported",
    [
        ("Other expense, net", False, True),
        ("Other income, net", True, False),
        ("Other expense (income), net", True, False),
        ("Investment income", False, False),
    ],
)
def test_other_income_direction_keeps_expense_and_never_adds_back(label, negative, supported):
    packet, _, cutoff, _ = _packet()
    result = _primary_parent_common_earnings(
        packet["facts"], cutoff, _alter_annual_other_income(label=label, negative=negative)
    )
    assert (result["status"] == "supported") is supported
    if supported:
        assert Decimal(result["model"]["earnings_bridge"]["output_metric"]["value"]) == 350718000


@pytest.mark.parametrize("qname", ["custom", "untagged"])
def test_reader_rejects_missing_other_income_inventory_and_false_ambiguity(monkeypatch, qname):
    # A hostile producer cannot authorize source income by omitting its row/ambiguity flag.
    with monkeypatch.context() as changed:
        changed.setattr(
            "quant_research.processing.companyfacts.parent_earnings.primary_earnings_other_income_ambiguous",
            lambda *_: False,
        )
        security, fundamental, documents, cutoff = source_scope(
            _alter_annual_other_income(qname=qname)
        )
    proof = json.loads(
        fundamental.metrics["parent_common_earnings"]["model"]["source_proof"]["location"]
    )
    assert proof["periods"][0]["normalization_ambiguous"] is False
    proof["periods"][0]["income_rows"] = [
        row for row in proof["periods"][0]["income_rows"] if "other" not in row["source_text"]
    ]
    fundamental.metrics["parent_common_earnings"]["model"]["source_proof"]["location"] = json.dumps(
        proof
    )
    with pytest.raises(ValueError, match="authenticated current source"):
        authenticated_parent_earnings_model(
            fundamental,
            documents,
            security.cik,
            cutoff,
            object_store=original_source_store(documents),
        )


def test_negative_cash_gain_caption_keeps_signed_source_and_explicit_modeled_deduction():
    packet, raws, cutoff, _ = _packet()
    annual = next(raw for raw in raws if raw.provider_metadata["form"] == "10-K")
    soup = BeautifulSoup(annual.raw_bytes, "lxml")
    tag = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:GainLossOnSaleOfPropertyPlantEquipment", "contextref": "c-1"},
    )
    tag.attrs.pop("sign", None)
    tag.string = "644"
    tag.insert_before("(")
    tag.insert_after(")")
    changed_raws = [
        annual.model_copy(update={"raw_bytes": str(soup).encode()}) if raw is annual else raw
        for raw in raws
    ]
    result = _primary_parent_common_earnings(packet["facts"], cutoff, changed_raws)
    assert result["status"] == "supported"
    security, fundamental, documents, cutoff = source_scope(changed_raws)
    model = authenticated_parent_earnings_model(
        fundamental, documents, security.cik, cutoff, object_store=original_source_store(documents)
    )
    proof = json.loads(model.source_proof.location)
    gain = next(
        row
        for row in proof["periods"][0]["gain_rows"]
        if row["concept"] == "GainLossOnSaleOfPropertyPlantEquipment"
    )
    assert (gain["value"], gain["cash_value"], gain["earnings_gain"]) == (
        "644000",
        "-644000",
        "644000",
    )
    assert gain["incidence_assumption"] == "conservative-caption-gain-magnitude.v1"
    adjustment = next(
        a for a in model.earnings_bridge.adjustments if a.adjustment_id == gain["source_text"]
    )
    assert adjustment.amount == -644000
    assert "modeled magnitude" in adjustment.label


@pytest.mark.parametrize(
    "label,displayed,expected,modeled",
    [
        ("gain on disposal", "644", "644", True),
        ("gain on disposal", "-644", "644", True),
        ("loss (gain) on disposal", "644", "-644", False),
        ("loss (gain) on disposal", "-644", "644", False),
        ("gain on disposal (loss)", "644", "-644", False),
    ],
)
def test_gain_incidence_is_precise_and_never_a_general_loss_addback(
    label, displayed, expected, modeled
):
    amount, assumption = primary_earnings_gain_incidence(
        {"incidence": "cash_reconciliation", "cash_value": displayed, "source_text": label}
    )
    assert amount == Decimal(expected)
    assert (assumption is not None) is modeled


@pytest.mark.parametrize(
    "damage", ["proof_assumption", "ledger_label", "metric_incidence", "reported_gaap"]
)
def test_modeled_gain_incidence_cannot_be_relabeled_as_reported_source(damage):
    security, fundamental, documents, cutoff = source_scope()
    model = fundamental.metrics["parent_common_earnings"]["model"]
    proof = json.loads(model["source_proof"]["location"])
    row = next(
        row
        for row in proof["periods"][0]["gain_rows"]
        if row.get("incidence_assumption") is not None
    )
    adjustment = next(
        item
        for item in model["earnings_bridge"]["adjustments"]
        if item["adjustment_id"] == row["source_text"]
    )
    if damage == "proof_assumption":
        row.pop("incidence_assumption")
        model["source_proof"]["location"] = json.dumps(proof)
    elif damage == "ledger_label":
        adjustment["label"] = "Reported source gain"
    else:
        metric = next(
            item
            for item in model["earnings_bridge"]["source_metrics"]
            if item["metric_id"] in adjustment["source_metric_ids"]
        )
        if damage == "reported_gaap":
            metric["status"], metric["gaap_status"] = "reported", "gaap"
        else:
            metric["metric_name"] = "source_earnings_gain"
    with pytest.raises(ValueError, match="authenticated current source"):
        authenticated_parent_earnings_model(
            fundamental,
            documents,
            security.cik,
            cutoff,
            object_store=original_source_store(documents),
        )


def test_unbound_comparative_other_income_cannot_supply_a_current_zero_or_positive_amount():
    statement = "Other income | | — | | 25,000 |"
    # A visible comparative signal without a current-period source cell is ambiguous,
    # not a fabricated current income amount or an assumed zero.
    assert primary_earnings_other_income_ambiguous(statement, [])


def test_cash_reconciliation_cannot_be_reclassified_to_remove_modeled_incidence():
    security, fundamental, documents, cutoff = source_scope()
    model = fundamental.metrics["parent_common_earnings"]["model"]
    proof = json.loads(model["source_proof"]["location"])
    row = next(
        row
        for row in proof["periods"][0]["gain_rows"]
        if row.get("incidence_assumption") is not None
    )
    row["incidence"] = "income_statement"
    row["incidence_assumption"] = None
    model["source_proof"]["location"] = json.dumps(proof)
    adjustment = next(
        item
        for item in model["earnings_bridge"]["adjustments"]
        if item["adjustment_id"] == row["source_text"]
    )
    adjustment["label"] = (
        "Full pretax source gain deduction; modeled common allocation, no tax addback"
    )
    metric = next(
        item
        for item in model["earnings_bridge"]["source_metrics"]
        if item["metric_id"] in adjustment["source_metric_ids"]
    )
    metric["metric_name"] = "source_earnings_gain"
    metric["source"]["location"] = metric["source"]["location"].replace(
        "; conservative-caption-gain-magnitude.v1", ""
    )
    with pytest.raises(ValueError, match="authenticated current source"):
        authenticated_parent_earnings_model(
            fundamental,
            documents,
            security.cik,
            cutoff,
            object_store=original_source_store(documents),
        )
