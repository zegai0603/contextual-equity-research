"""Indexed originals preserve complete claims inventory without a virtual SGML filing."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
import respx
from httpx import Response
from sqlalchemy import select

from quant_research.adapters.sec import (
    SecCompanyFactsSource,
    SecIssuerFiling,
    sec_filing_component_inventory,
)
from quant_research.db.models import Document, FundamentalSnapshot, Security
from quant_research.payload_hash import hash_payload
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.sec_filing_components import (
    component_body_proof,
    component_source_documents,
    retained_component_filings,
)
from quant_research.services.sec_filing_evidence import (
    document_identity_sha256,
    filing_source_document_ids,
    issuer_filing_manifest_hash,
    persist_issuer_filing_manifest,
    persist_supplementary_filing,
)
from quant_research.storage import MemoryObjectStore
from tests.test_sec_filing_evidence import _clock_headers, _documents_by_id, _fetch_manifest

CIK = "0000123456"
ACCESSION = CIK + "-26-000002"
BASE = f"https://www.sec.gov/Archives/edgar/data/123456/{ACCESSION.replace('-', '')}/"
BODY = b"<html><body>The issuer has outstanding preferred stock.</body></html>"


def filing():
    return SecIssuerFiling(
        ACCESSION, "8-K", datetime.now(UTC).replace(microsecond=0) - timedelta(days=2), "event.htm"
    )


def index_source(selected=None, body=BODY):
    selected = selected or filing()
    accepted = selected.accepted_at.astimezone(ZoneInfo("America/New_York")).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    return f'''<html><title>EDGAR Filing Documents for {ACCESSION}</title>
    <div class="infoHead">Accepted</div><div>{accepted}</div>
    <span class="companyName">Test Systems (Filer) CIK : {CIK} (see all)</span>
    <table class="tableFile"><tr><th>Seq</th></tr>
    <tr><td>1</td><td>Report</td><td><a href="{BASE}event.htm">event.htm</a></td>
    <td>8-K</td><td>100</td></tr>
    <tr><td>2</td><td>Exhibit</td><td><a href="{BASE}ex99.htm">ex99.htm</a></td>
    <td>EX-99.1</td><td>{len(body)}</td></tr>
    <tr><td>3</td><td>Graphic</td><td><a href="{BASE}image.jpg">image.jpg</a></td>
    <td>GRAPHIC</td><td>99</td></tr>
    <tr><td></td><td>Complete submission text file</td>
    <td><a href="{BASE}{ACCESSION}.txt">{ACCESSION}.txt</a></td>
    <td></td><td>999999999</td></tr>
    </table></html>'''.encode()


async def acquired(selected=None, body=BODY):
    selected = selected or filing()
    respx.get(BASE + ACCESSION + "-index.htm").respond(
        200, content=index_source(selected, body), headers={"content-type": "text/html"}
    )
    respx.get(BASE + "ex99.htm").respond(200, content=body, headers={"content-type": "text/html"})
    source = SecCompanyFactsSource(
        user_agent="Contextual tests test@example.com", requests_per_second=10000
    )
    raw = {}
    try:
        await source.get_filing_components(CIK, selected, raw)
    finally:
        await source.client.close()
    return raw


async def packet(session, body=BODY):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    now = datetime.now(UTC).replace(microsecond=0)
    respx.get(
        url__regex=r"https://www.sec.gov/Archives/edgar/data/.*/(?:quarterly|event)\.htm$"
    ).mock(return_value=Response(200, text="<html><p>Routine issuer report.</p></html>"))
    manifest, originals = await _fetch_manifest(security, now)
    selected = next(item for item in manifest.filings if item.form == "8-K")
    store = MemoryObjectStore()
    payload = persist_issuer_filing_manifest(
        session,
        store,
        security,
        manifest,
        originals,
        clock_headers=_clock_headers(security, manifest, now),
    )
    raw = await acquired(selected, body)
    receipts = [persist_supplementary_filing(session, store, item) for item in raw.values()]
    entries = []
    for item in receipts:
        entries.append(
            {
                "document_id": item.provider_metadata["supplementary_document_id"],
                "provider_id": item.provider_id,
                "raw_sha256": sha256(item.raw_bytes).hexdigest(),
                "canonical_url": str(item.canonical_url),
                "form": item.provider_metadata["form"],
                "issuer_cik": CIK,
                "component_proof_sha256": hash_payload(item.provider_metadata["sec_component"]),
                "document_identity_sha256": item.provider_metadata["document_identity_sha256"],
                **{
                    key: getattr(item, key).isoformat()
                    for key in ("published_at", "first_seen_at", "retrieved_at", "effective_at")
                },
            }
        )
    payload["component_accessions"] = [ACCESSION]
    payload["manifest_hash"] = issuer_filing_manifest_hash(payload)
    metrics = {
        "sec_filing_evidence_manifest": payload,
        "supplementary_source_documents": {"documents": entries},
    }
    fund = FundamentalSnapshot(
        security_id=security.id,
        as_of=datetime.now(UTC),
        period_end=date(2026, 6, 30),
        fiscal_period="latest_available",
        metrics=metrics,
        source_document_ids=[],
        calculation_version="fixture.v1",
    )
    session.add(fund)
    session.flush()
    return security, fund, raw, store, selected


@pytest.mark.parametrize(
    "mutation",
    [
        "issuer",
        "clock",
        "accession",
        "traversal",
        "duplicate",
        "type",
        "extra_primary",
        "size",
        "sequence",
    ],
)
def test_index_refuses_unbound_inventory(mutation):
    selected = filing()
    raw = index_source(selected)
    if mutation == "issuer":
        raw = raw.replace(b"(Filer) CIK : 0000123456", b"(Filer) CIK : 0000999999")
    elif mutation == "clock":
        raw = raw.replace(
            selected.accepted_at.astimezone(ZoneInfo("America/New_York"))
            .strftime("%Y-%m-%d %H:%M:%S")
            .encode(),
            b"2030-01-01 12:00:00",
        )
    elif mutation == "accession":
        raw = raw.replace(
            b"Documents for " + ACCESSION.encode(), b"Documents for 0000123456-26-000099"
        )
    elif mutation == "traversal":
        raw = raw.replace(b"ex99.htm", b"../ex99.htm")
    elif mutation == "duplicate":
        raw = raw.replace(
            b"</table>", raw[raw.index(b"<tr><td>2") : raw.index(b"<tr><td>3")] + b"</table>"
        )
    elif mutation == "type":
        raw = raw.replace(b"EX-99.1", b"UNKNOWN")
    elif mutation == "extra_primary":
        raw = raw.replace(b"EX-99.1", b"8-K")
    elif mutation == "size":
        raw = raw.replace(f"<td>{len(BODY)}</td>".encode(), b"<td>100000001</td>")
    else:
        raw = raw.replace(b"<td>2</td>", b"<td>1</td>")
    with pytest.raises(ValueError):
        sec_filing_component_inventory(raw, cik=CIK, filing=selected)


@pytest.mark.parametrize("mutation", ["short", "long", "fake_script", "media", "pdf_spoof"])
def test_component_byte_and_representation_proof(mutation):
    row = {"filename": "ex99.htm", "declared_bytes": len(BODY)}
    body = BODY
    media = "text/html"
    if mutation == "short":
        body = body[:-1]
    elif mutation == "long":
        body += b"X"
    elif mutation == "fake_script":
        body = body.replace(b"</body>", b"<script>hidden</script></body>")
    elif mutation == "media":
        media = "application/octet-stream"
    else:
        row["filename"] = "ex.pdf"
        media = "application/pdf"
    with pytest.raises(ValueError):
        component_body_proof(body, row, media)


def test_only_known_terminal_delivery_script_can_explain_index_size():
    row = {"filename": "ex99.htm", "declared_bytes": len(BODY)}
    body = BODY.replace(
        b"</body>", b'<script type="text/javascript"  src="/opaque/path"></script></body>'
    )
    proof = component_body_proof(body, row, "text/html")
    assert proof["raw_bytes"] == len(body) and proof["index_bytes"] == len(BODY)
    assert proof["delivery_script_sha256"]


@respx.mock
async def test_component_acquisition_persistence_claims_and_reuse(session):
    security, fund, raw, store, selected = await packet(session)
    docs = _documents_by_id(session)
    selected_docs = component_source_documents(fund.metrics, docs, datetime.now(UTC))
    assert len(selected_docs) == 1
    assert filing_source_document_ids(fund.metrics) == {UUID(key) for key in docs}
    screen, held = claims_coverage_screen(security, fund, datetime.now(UTC), docs)
    assert held and screen["coverage_status"] == "complete"
    assert any(
        row["component_type"] == "EX-99.1"
        and row["form"] == "8-K"
        and row["term"] == "preferred stock"
        for row in screen["matching_claim_documents"]
    )
    old = [
        (doc.id, doc.first_seen_at, doc.retrieved_at, deepcopy(doc.provider_metadata))
        for doc in docs.values()
    ]
    reused = {}
    assert retained_component_filings(session, store, CIK, selected, reused)
    for item in reused.values():
        persist_supplementary_filing(session, store, item)
    assert old == [
        (doc.id, doc.first_seen_at, doc.retrieved_at, doc.provider_metadata)
        for doc in docs.values()
    ]
    assert not any("complete-submission" in doc.provider_id for doc in selected_docs)


@respx.mock
@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "extra",
        "index",
        "clock",
        "normalized",
        "rehashed_normalized",
        "missing_document_identity",
        "parent_entries",
        "parent_entries_shape",
        "parent_entries_missing",
        "row",
        "parent",
        "marker",
        "body",
        "script",
    ],
)
async def test_component_readback_failures_keep_claims_incomplete(session, mutation):
    security, fund, raw, store, _ = await packet(session)
    docs = _documents_by_id(session)
    component = next(doc for doc in docs.values() if ":component:" in doc.provider_id)
    if mutation == "missing":
        docs.pop(str(component.id))
    elif mutation == "extra":
        fund.metrics["supplementary_source_documents"]["documents"].append(
            deepcopy(fund.metrics["supplementary_source_documents"]["documents"][-1])
        )
    elif mutation == "clock":
        component.retrieved_at = datetime.now(UTC) + timedelta(days=1)
    elif mutation == "normalized":
        component.normalized_text += "changed"
    elif mutation == "rehashed_normalized":
        from quant_research.services.pipeline_documents import record_normalization_proof

        component.normalized_text = "Routine report without claims."
        component.normalized_text_sha256 = sha256(component.normalized_text.encode()).hexdigest()
        record_normalization_proof(component, component.sha256)
    elif mutation == "missing_document_identity":
        for entry in fund.metrics["supplementary_source_documents"]["documents"]:
            entry.pop("document_identity_sha256")
    elif mutation == "parent":
        fund.metrics["sec_filing_evidence_manifest"]["documents"][-1]["status"] = "missing"
    elif mutation == "parent_entries":
        fund.metrics["sec_filing_evidence_manifest"]["documents"] = ["not a source entry"]
    elif mutation == "parent_entries_shape":
        fund.metrics["sec_filing_evidence_manifest"]["documents"] = {}
    elif mutation == "parent_entries_missing":
        fund.metrics["sec_filing_evidence_manifest"].pop("documents")
    elif mutation == "marker":
        fund.metrics["sec_filing_evidence_manifest"].pop("component_accessions")
    elif mutation == "index":
        index = next(doc for doc in docs.values() if doc.provider_id.endswith(":component-index"))
        index.provider_metadata = deepcopy(index.provider_metadata)
        index.provider_metadata["sec_component"]["raw_index_base64"] = "broken"
    else:
        component.provider_metadata = deepcopy(component.provider_metadata)
        if mutation == "row":
            component.provider_metadata["sec_component"]["row"]["declared_bytes"] += 1
        elif mutation == "script":
            component.provider_metadata["sec_component"]["body"]["raw_bytes"] += 118
            component.provider_metadata["sec_component"]["body"]["delivery_script_sha256"] = (
                "a" * 64
            )
        else:
            component.provider_metadata["sec_component"]["body"]["raw_bytes"] -= 1
    screen, held = claims_coverage_screen(security, fund, datetime.now(UTC), docs)
    assert held and screen["coverage_status"] == "incomplete"


@respx.mock
@pytest.mark.parametrize("damage", ["missing", "corrupt"])
async def test_component_original_repair_requires_exact_digest(session, damage):
    _, fund, raw, store, selected = await packet(session)
    docs = _documents_by_id(session)
    component = next(doc for doc in docs.values() if ":component:" in doc.provider_id)
    key = component.object_key
    if damage == "missing":
        store.objects.pop(key)
    else:
        store.objects[key] = b"corrupt"
    assert not retained_component_filings(session, store, CIK, selected, {})
    persist_supplementary_filing(session, store, raw[component.provider_id])
    assert store.get_immutable(key) == raw[component.provider_id].raw_bytes
    changed = raw[component.provider_id].model_copy(update={"raw_bytes": b"not the original"})
    with pytest.raises(ValueError):
        persist_supplementary_filing(session, store, changed)


@respx.mock
async def test_retained_reader_has_one_aggregate_deadline(session):
    from time import monotonic

    _, _, _, store, selected = await packet(session)
    assert not retained_component_filings(
        session, store, CIK, selected, {}, deadline=monotonic() - 1
    )


@pytest.mark.parametrize("damage", ["disguised_exhibit", "duplicate_complete"])
def test_complete_submission_row_cannot_hide_an_exhibit(damage):
    selected = filing()
    raw = index_source(selected)
    if damage == "disguised_exhibit":
        raw = raw.replace(b"<td>Exhibit</td>", b"<td>Complete submission text file</td>")
    else:
        start = raw.index(b"<tr><td></td><td>Complete")
        raw = raw.replace(b"</table>", raw[start : raw.index(b"</tr>", start) + 5] + b"</table>")
    with pytest.raises(ValueError):
        sec_filing_component_inventory(raw, cik=CIK, filing=selected)


@pytest.mark.parametrize("ticker", ["AU", "XPEV"])
def test_authentic_component_indexes_and_exact_delivery_lengths(ticker):
    import gzip
    import json
    from base64 import b64decode

    data = json.loads(
        gzip.decompress(
            (Path(__file__).parent / "fixtures/sec/indexed-components.json.gz").read_bytes()
        )
    )[ticker]
    selected = SecIssuerFiling(
        data["accession"], "6-K", datetime.fromisoformat(data["accepted_at"]), data["primary"]
    )
    inventory = sec_filing_component_inventory(
        b64decode(data["index"]), cik=data["cik"], filing=selected
    )
    assert len([row for row in inventory if row["form"] != "GRAPHIC"]) == 5
    if ticker == "XPEV":
        row = next(row for row in inventory if row["sequence"] == 2)
        proof = component_body_proof(b64decode(data["html"]), row, "text/html")
        assert proof["raw_bytes"] == 4815 and proof["index_bytes"] == 4697
        assert proof["delivery_script_sha256"]


@respx.mock
@pytest.mark.parametrize(
    "damage", ["manifest", "supplement", "entries", "accessions", "proof", "body"]
)
async def test_malformed_component_metadata_is_an_explicit_hold(session, damage):
    security, fund, _, _, _ = await packet(session)
    docs = _documents_by_id(session)
    if damage == "manifest":
        fund.metrics["sec_filing_evidence_manifest"] = []
    elif damage == "supplement":
        fund.metrics["supplementary_source_documents"] = []
    elif damage == "entries":
        fund.metrics["supplementary_source_documents"]["documents"] = [None]
    elif damage == "accessions":
        fund.metrics["sec_filing_evidence_manifest"]["component_accessions"] = [{}]
    else:
        doc = next(doc for doc in docs.values() if ":component:" in doc.provider_id)
        doc.provider_metadata = deepcopy(doc.provider_metadata)
        if damage == "proof":
            doc.provider_metadata["sec_component"] = []
        else:
            doc.provider_metadata["sec_component"]["body"] = []
    with pytest.raises(ValueError):
        component_source_documents(fund.metrics, docs, datetime.now(UTC))


@respx.mock
async def test_fundamental_producer_freezes_component_proof(session):
    from quant_research.services.fundamentals import persist_fundamentals

    security, fund, raw, store, _ = await packet(session)
    receipts = [persist_supplementary_filing(session, store, item) for item in raw.values()]
    current = persist_fundamentals(
        session,
        security,
        {},
        datetime.now(UTC),
        filing_evidence_manifest=fund.metrics["sec_filing_evidence_manifest"],
        supplementary_filing_documents=receipts,
    )
    documents = _documents_by_id(session)
    assert len(component_source_documents(current.metrics, documents, datetime.now(UTC))) == 1
    for entry in current.metrics["supplementary_source_documents"]["documents"]:
        assert entry["component_proof_sha256"] == hash_payload(
            documents[entry["document_id"]].provider_metadata["sec_component"]
        )
        assert entry["document_identity_sha256"] == document_identity_sha256(
            documents[entry["document_id"]]
        )


def test_component_manifest_hash_binds_inventory_without_changing_legacy_shape():
    legacy = {"schema_version": "test", "issuer_cik": CIK}
    old = issuer_filing_manifest_hash(legacy)
    current = legacy | {"component_accessions": [ACCESSION]}
    assert issuer_filing_manifest_hash(current) != old
    assert issuer_filing_manifest_hash(current) != issuer_filing_manifest_hash(
        current | {"component_accessions": []}
    )
    current.pop("component_accessions")
    assert issuer_filing_manifest_hash(current) == old


@respx.mock
async def test_retained_components_ignore_superseded_normalization_without_deleting_history(
    session,
):
    from quant_research.services.pipeline_documents import NORMALIZATION_PROOF_METADATA_KEY

    _, _, _, store, selected = await packet(session)
    current = next(
        doc for doc in session.scalars(select(Document)) if ":component:" in doc.provider_id
    )
    values = {
        column.name: getattr(current, column.name)
        for column in Document.__table__.columns
        if column.name not in {"id", "created_at"}
    }
    values["provider_metadata"] = deepcopy(values["provider_metadata"])
    values["provider_metadata"][NORMALIZATION_PROOF_METADATA_KEY]["contract_sha256"] = (
        "superseded-parser"
    )
    values["normalized_text"] += " legacy omitted representation"
    values["normalized_text_sha256"] = sha256(values["normalized_text"].encode()).hexdigest()
    prior = Document(**values)
    session.add(prior)
    session.flush()
    assert retained_component_filings(session, store, CIK, selected, {})
    assert session.get(Document, prior.id) is prior
