"""Current class counts require actual cover contexts and the original economic rights."""

import base64
import gzip
import json
from datetime import timedelta
from pathlib import Path

import pytest

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.shares import primary_common_class_shares
from quant_research.services.sec_event_terms import financial_supplement_filings
from tests.test_referenced_earnings_exhibit import source


def supplements():
    return json.loads(
        gzip.decompress(
            (Path(__file__).parent / "fixtures/sec/financial-supplements.json.gz").read_bytes()
        )
    )


def original(ticker):
    value = supplements()["sources"][ticker]
    return RawDocument.model_validate(
        {key: value[key] for key in RawDocument.model_fields if key in value}
        | {"raw_bytes": gzip.decompress(base64.b64decode(value["original_gzip_base64"]))}
    )


def class_shares(mutate_current=lambda raw: raw, mutate_rights=lambda raw: raw):
    packet, _, current, cutoff, _ = source("MA")
    annual = original("MA")
    cutoff = max(cutoff, annual.retrieved_at) + timedelta(seconds=1)
    return primary_common_class_shares(
        {"cik": packet["cik"]}, cutoff, [mutate_current(current)], [mutate_rights(annual)]
    )


def replace(old, new):
    def mutate(raw):
        assert old in raw.raw_bytes
        return raw.model_copy(update={"raw_bytes": raw.raw_bytes.replace(old, new)})

    return mutate


def test_original_cover_classes_and_equal_rights_sum_without_weighted_average():
    result = class_shares()
    assert result["value"] == "876009940"
    assert result["end"] == "2026-07-27"
    proof = result["class_share_reconciliation"]
    assert proof["cover"]["classes"]["us-gaap:CommonClassAMember"]["value"] == "869464115"
    assert proof["cover"]["classes"]["us-gaap:CommonClassBMember"]["value"] == "6545825"
    assert proof["rights"]["exhibit_filename"] == "exb438-12312025.htm"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"us-gaap:CommonClassBMember", b"us-gaap:CommonClassCMember"),
        (b"us-gaap:StatementClassOfStockAxis", b"us-gaap:OtherAxis"),
        (
            b"<xbrli:instant>2026-07-27</xbrli:instant>",
            b"<xbrli:instant>2027-07-27</xbrli:instant>",
        ),
        (b"http://xbrl.org/2006/xbrldi", b"http://wrong.invalid/xbrldi"),
        (b"xbrli:shares", b"iso4217:USD"),
        (b"869,464,115", b"0"),
        (b"there were ", b"there may be "),
    ],
)
def test_wrong_class_scope_unit_namespace_or_future_cover_holds(old, new):
    assert class_shares(mutate_current=replace(old, new)) is None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"share equally", b"do not share equally"),
        (b"receive ratably", b"receive preferentially"),
        (b"one-for-one", b"two-for-one"),
    ],
)
def test_economic_rights_must_be_source_proven(old, new):
    assert class_shares(mutate_rights=replace(old, new)) is None


def test_missing_rights_keeps_unknown_class_denominator():
    packet, _, current, cutoff, _ = source("MA")
    assert primary_common_class_shares({"cik": packet["cik"]}, cutoff, [current], []) is None


@pytest.mark.parametrize("damage", ["hidden_cover", "extra_class", "negated_rights"])
def test_entire_visible_cover_and_current_rights_are_required(damage):
    from bs4 import BeautifulSoup

    def mutate(raw):
        if damage == "negated_rights":
            old = b"Our Class A common stock and Class B common stock share equally"
            assert old in raw.raw_bytes
            body = raw.raw_bytes.replace(old, b"The following no longer applies: " + old, 1)
        else:
            soup = BeautifulSoup(raw.raw_bytes, "lxml")
            fact = soup.find(
                "ix:nonfraction", attrs={"name": "dei:EntityCommonStockSharesOutstanding"}
            )
            paragraph = next(node for node in fact.parents if node.name in {"p", "div"})
            if damage == "hidden_cover":
                paragraph["style"] = "display:none"
            else:
                paragraph.append(" An additional 10,000,000 shares of Class C were outstanding.")
            body = str(soup).encode()
            soup.decompose()
        return raw.model_copy(update={"raw_bytes": body})

    kwargs = {"mutate_rights" if damage == "negated_rights" else "mutate_current": mutate}
    assert class_shares(**kwargs) is None


@pytest.mark.parametrize("ticker", ["MA", "JACK"])
def test_ordinary_discovery_selects_authentic_rights_or_separation_filing(ticker):
    packet, _, current, cutoff, _ = source(ticker)
    row = supplements()["rows"][ticker]
    recent = {key: [value] for key, value in row.items()}
    result = financial_supplement_filings(
        {"cik": packet["cik"], "filings": {"recent": recent}}, packet["cik"], cutoff, current
    )
    assert [filing.accession for filing in result] == [row["accessionNumber"]]
    wrong = {"cik": "9999999999", "filings": {"recent": recent}}
    assert financial_supplement_filings(wrong, packet["cik"], cutoff, current) == ()


def class_source_scope(session):
    from hashlib import sha256
    from uuid import UUID, uuid4

    from quant_research.adapters.sec import SecIssuerFiling, SecIssuerFilingManifest
    from quant_research.db.models import Document, FundamentalSnapshot, Security
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.processing.normalize import sec_submission_documents
    from quant_research.services.sec_filing_evidence import (
        persist_issuer_filing_manifest,
        persist_supplementary_filing,
    )
    from quant_research.storage import MemoryObjectStore

    packet, _, current, cutoff, _ = source("MA")
    rights = original("MA")
    cutoff = max(cutoff, rights.retrieved_at) + timedelta(seconds=1)
    part = next(p for p in sec_submission_documents(rights.raw_bytes) if p.document_type == "10-K")
    annual = rights.model_copy(
        update={
            "raw_bytes": part.content,
            "content_type": "text/html",
            "canonical_url": (
                f"https://www.sec.gov/Archives/edgar/data/{int(packet['cik'])}/"
                f"{rights.provider_id.replace('-', '')}/{part.filename}"
            ),
            "provider_metadata": rights.provider_metadata
            | {"primary_document": part.filename, "primary_document_resolved": True},
        }
    )
    security = Security(
        id=uuid4(),
        ticker="MA",
        name="Mastercard Incorporated",
        exchange="NYSE",
        cik=packet["cik"],
        active_from=annual.published_at,
    )
    session.add(security)
    session.flush()
    store = MemoryObjectStore()
    rights = persist_supplementary_filing(session, store, rights)
    filings = tuple(
        SecIssuerFiling(
            r.provider_id,
            r.provider_metadata["form"],
            r.published_at,
            r.provider_metadata["primary_document"],
        )
        for r in (annual, current)
    )
    manifest = persist_issuer_filing_manifest(
        session,
        store,
        security,
        SecIssuerFilingManifest(
            security.cik,
            cutoff,
            annual.published_at,
            current.provider_id,
            filings,
            True,
            None,
        ),
        {r.provider_id: r for r in (annual, current)},
    )
    assert manifest["complete"]
    shares = primary_common_class_shares({"cik": security.cik}, cutoff, [annual, current], [rights])
    assert shares is not None
    metrics = {
        "current_shares": shares,
        "cash": {
            "value": "11291000000",
            "end": "2026-06-30",
            "accession": current.provider_id,
            "concept": "CashAndCashEquivalentsAtCarryingValue",
        },
        "sec_filing_evidence_manifest": manifest,
        "supplementary_source_documents": {
            "contract": "supplementary-financial-sources.v1",
            "documents": [
                {
                    "document_id": rights.provider_metadata["supplementary_document_id"],
                    "provider_id": rights.provider_id,
                    "raw_sha256": sha256(rights.raw_bytes).hexdigest(),
                    "canonical_url": str(rights.canonical_url),
                    "form": "10-K",
                    "issuer_cik": security.cik,
                    **{
                        k: getattr(rights, k).isoformat()
                        for k in ("published_at", "first_seen_at", "retrieved_at")
                    },
                }
            ],
        },
    }
    fundamental = FundamentalSnapshot(
        id=uuid4(),
        security_id=security.id,
        as_of=cutoff,
        fiscal_period="current",
        metrics=metrics,
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        source_document_ids=[],
    )
    ids = [UUID(e["document_id"]) for e in manifest["documents"]] + [
        UUID(rights.provider_metadata["supplementary_document_id"])
    ]
    documents = {str(i): session.get(Document, i) for i in ids}
    return fundamental, documents, security.cik, cutoff, store


def test_class_current_capital_replays_cover_and_annual_rights(session):
    from quant_research.services.sec_evidence_resolution import (
        authenticated_current_capital_documents,
    )

    fundamental, documents, cik, cutoff, store = class_source_scope(session)
    result = authenticated_current_capital_documents(
        fundamental, documents, cik, cutoff, object_store=store
    )
    assert set(result) == {fundamental.metrics["current_shares"]["accession"]}


@pytest.mark.parametrize(
    "damage",
    [
        "missing_rights",
        "rights_bytes",
        "short_window",
        "incomplete",
        "cover_count",
        "rights_claim",
        "intervening_amendment",
    ],
)
def test_class_denominator_readback_rejects_missing_or_changed_authority(session, damage):
    from quant_research.services.sec_evidence_resolution import (
        authenticated_current_capital_documents,
    )
    from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

    fundamental, documents, cik, cutoff, store = class_source_scope(session)
    metrics = fundamental.metrics
    rights = metrics["supplementary_source_documents"]["documents"][0]
    manifest = metrics["sec_filing_evidence_manifest"]
    if damage == "missing_rights":
        documents.pop(rights["document_id"])
    elif damage == "rights_bytes":
        store.objects[documents[rights["document_id"]].object_key] = b"changed"
    elif damage == "short_window":
        manifest["window_start"] = cutoff.isoformat()
    elif damage == "incomplete":
        manifest["complete"] = False
    elif damage == "cover_count":
        metrics["current_shares"]["value"] = "999"
    elif damage == "rights_claim":
        metrics["current_shares"]["class_share_reconciliation"]["rights"]["assertions"] = ["equal"]
    else:
        # An authentically revised normalized current filing is still a rights-review trigger.
        from hashlib import sha256

        from quant_research.services.pipeline_documents import record_normalization_proof

        entry = next(
            e
            for e in manifest["documents"]
            if e["accession"] == metrics["current_shares"]["accession"]
        )
        doc = documents[entry["document_id"]]
        doc.normalized_text += " Item 3.03 Material Modification to Rights of Security Holders"
        doc.normalized_text_sha256 = sha256(doc.normalized_text.encode()).hexdigest()
        record_normalization_proof(doc, doc.sha256)
    manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    with pytest.raises((ValueError, OSError), match="class|financial|checksum|original"):
        authenticated_current_capital_documents(
            fundamental, documents, cik, cutoff, object_store=store
        )


def test_rights_window_includes_intervening_filings_without_changing_latest_periodic():
    from datetime import UTC, datetime

    from quant_research.adapters.sec import issuer_filing_manifest

    cutoff = datetime(2026, 10, 13, tzinfo=UTC)
    annual = datetime(2026, 2, 11, 16, 4, 8, tzinfo=UTC)
    recent = {
        "accessionNumber": ["0001141391-26-000013", "0001141391-26-000050", "0001141391-26-000083"],
        "form": ["10-K", "8-K", "10-Q"],
        "acceptanceDateTime": [annual.isoformat(), "2026-05-01T12:00:00Z", "2026-07-30T14:28:40Z"],
        "primaryDocument": ["annual.htm", "amendment.htm", "quarter.htm"],
    }
    submissions = {"cik": "0001141391", "filings": {"recent": recent}}
    default = issuer_filing_manifest(submissions, "0001141391", cutoff)
    extended = issuer_filing_manifest(submissions, "0001141391", cutoff, required_since=annual)
    assert len(default.filings) == 1
    assert len(extended.filings) == 3
    assert extended.window_start == annual
    assert extended.latest_periodic_accession == default.latest_periodic_accession
    assert not issuer_filing_manifest(
        submissions, "0001141391", cutoff, required_since=annual, max_filings=2
    ).metadata_complete
    for wrong in (annual.replace(tzinfo=None), cutoff + timedelta(days=1)):
        with pytest.raises(ValueError, match="coverage start"):
            issuer_filing_manifest(submissions, "0001141391", cutoff, required_since=wrong)


@pytest.mark.parametrize(
    "damage", ["context_scheme", "extra_period", "hidden_rights", "contradictory_rights"]
)
def test_class_context_and_full_visible_rights_scope(damage):
    from bs4 import BeautifulSoup

    from quant_research.processing.normalize import sec_submission_documents

    def mutate(raw):
        rights = damage.endswith("rights")
        part = (
            next(
                p
                for p in sec_submission_documents(raw.raw_bytes)
                if p.filename == "exb438-12312025.htm"
            )
            if rights
            else None
        )
        soup = BeautifulSoup(part.content if part else raw.raw_bytes, "lxml")
        if not rights:
            fact = soup.find(
                "ix:nonfraction", attrs={"name": "dei:EntityCommonStockSharesOutstanding"}
            )
            context = soup.find("xbrli:context", attrs={"id": fact["contextref"]})
            if damage == "context_scheme":
                context.find("xbrli:identifier")["scheme"] = "https://wrong.invalid"
            else:
                child = soup.new_tag("xbrli:startdate")
                child.string = "2020-01-01"
                context.find("xbrli:period").append(child)
        elif damage == "hidden_rights":
            paragraph = next(
                p
                for p in soup.find_all(["p", "div"])
                if not p.find(["p", "div"]) and "stock share equally" in p.get_text()
            )
            hidden = soup.new_tag("span", attrs={"style": "display:none"})
            for child in list(paragraph.contents):
                hidden.append(child.extract())
            paragraph.append(hidden)
        else:
            paragraph = soup.new_tag("p")
            paragraph.string = (
                "Dividend Rights. Notwithstanding the preceding paragraph, "
                "Class B common stock does not participate in Class A dividends."
            )
            soup.body.append(paragraph)
        content = str(soup).encode()
        soup.decompose()
        body = raw.raw_bytes.replace(part.content, content, 1) if part else content
        return raw.model_copy(update={"raw_bytes": body})

    assert (
        class_shares(**{"mutate_rights" if damage.endswith("rights") else "mutate_current": mutate})
        is None
    )
