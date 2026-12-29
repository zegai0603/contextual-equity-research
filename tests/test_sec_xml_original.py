import gzip
import json
from base64 import b64decode, b64encode
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
import respx
from sqlalchemy import select

from quant_research.adapters.sec import (
    SecCompanyFactsSource,
    SecIssuerFiling,
    SecIssuerFilingManifest,
    sec_primary_document_url_matches,
    sec_xml_primary_url,
)
from quant_research.db.models import Document, FundamentalSnapshot, Security
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.normalize import normalize_document
from quant_research.services.sec_filing_evidence import (
    manifest_entry_authentication_failure,
    persist_issuer_filing_manifest,
    retained_issuer_filing_evidence,
)
from quant_research.storage import MemoryObjectStore

FIXTURE = json.loads(
    gzip.decompress((Path(__file__).parent / "fixtures/sec_xml_original/bbva.json.gz").read_bytes())
)
IDENTITY = {k: FIXTURE[k] for k in ("issuer_cik", "accession", "form", "primary_document")}


def body(kind):
    row = FIXTURE["documents"][kind]
    content = b64decode(row["raw_bytes_base64"])
    assert sha256(content).hexdigest() == row["sha256"]
    return content


def proof():
    row = FIXTURE["documents"]["index"]
    return {
        "source_url": row["url"],
        "sha256": row["sha256"],
        "raw_bytes_base64": row["raw_bytes_base64"],
    }


@pytest.mark.asyncio
async def test_authentic_xml_reaches_manifest_and_retained_reuse(session):
    source = SecCompanyFactsSource("Fixture audit test@example.com", retry_attempts=1)
    accepted = datetime.fromisoformat(FIXTURE["accepted_at"])
    filing = SecIssuerFiling(
        FIXTURE["accession"],
        FIXTURE["form"],
        accepted,
        FIXTURE["primary_document"],
        api_accepted_at=FIXTURE["accepted_at"],
    )
    with respx.mock(assert_all_called=True) as mock:
        for kind in ("display", "index", "original"):
            row = FIXTURE["documents"][kind]
            mock.get(row["url"]).respond(
                200, content=body(kind), headers={"content-type": row["content_type"]}
            )
        raw = await source.get_primary_filing(FIXTURE["issuer_cik"], filing)
    assert str(raw.canonical_url) == FIXTURE["documents"]["original"]["url"]
    assert raw.raw_bytes == body("original")
    assert len(normalize_document(raw).text) == 10208
    display = raw.model_copy(update={"raw_bytes": body("display"), "content_type": "text/html"})
    assert normalize_document(display).text == ""
    observed = datetime.now(UTC)
    security = Security(
        ticker="BBVA",
        name="BANCO BILBAO VIZCAYA ARGENTARIA, S.A.",
        cik=FIXTURE["issuer_cik"],
        exchange="NYSE",
        active_from=accepted.date(),
    )
    session.add(security)
    session.flush()
    manifest = SecIssuerFilingManifest(
        FIXTURE["issuer_cik"], observed, accepted, None, (filing,), True
    )
    header_row = FIXTURE["documents"]["header"]
    header = RawDocument(
        provider_id=filing.accession,
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=header_row["url"],
        title="Original SEC header",
        raw_bytes=body("header"),
        content_type=header_row["content_type"],
        published_at=accepted,
        first_seen_at=observed,
        retrieved_at=observed,
        effective_at=accepted,
        provider_metadata={
            "authenticated_origin": "https://www.sec.gov",
            "accession": filing.accession,
            "form": filing.form,
            "issuer_cik": FIXTURE["issuer_cik"],
        },
    )
    store = MemoryObjectStore()
    result = persist_issuer_filing_manifest(
        session,
        store,
        security,
        manifest,
        {filing.accession: raw},
        clock_headers={filing.accession: header},
    )
    assert result["complete"] is True, [row.get("failure") for row in result["documents"]]
    entry = result["documents"][0]
    document = session.scalar(select(Document).where(Document.provider_id == filing.accession))
    assert document is not None
    assert (
        manifest_entry_authentication_failure(
            entry, document, **IDENTITY, accepted_at=accepted, manifest_cutoff=observed
        )
        is None
    )
    original_clocks = (document.published_at, document.first_seen_at, document.retrieved_at)
    original_metadata = deepcopy(document.provider_metadata)
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=observed,
            fiscal_period="fixture",
            calculation_version="test",
            source_document_ids=[],
            metrics={"sec_filing_evidence_manifest": result},
        )
    )
    session.commit()
    retained_headers, retained = retained_issuer_filing_evidence(session, store, security, manifest)
    assert isinstance(retained[filing.accession], RawDocument)
    assert retained[filing.accession].raw_bytes == body("original")
    assert retained[filing.accession].provider_metadata["xml_primary_index"] == proof()
    assert document.provider_metadata == original_metadata
    assert (document.published_at, document.first_seen_at, document.retrieved_at) == original_clocks
    assert store.get_immutable(document.object_key) == body("original")
    repeated = persist_issuer_filing_manifest(
        session, store, security, manifest, retained, clock_headers=retained_headers
    )
    assert repeated == result
    assert document.provider_metadata == original_metadata
    assert (document.published_at, document.first_seen_at, document.retrieved_at) == original_clocks
    altered = deepcopy(entry)
    altered["fetch_provenance"]["xml_primary_index"]["sha256"] = "0" * 64
    assert (
        manifest_entry_authentication_failure(
            altered, document, **IDENTITY, accepted_at=accepted, manifest_cutoff=observed
        )
        == "filing_authentication_failed:primary_document_path_mismatch"
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "cross_accession",
        "cross_issuer",
        "cross_origin",
        "wrong_form",
        "duplicate",
        "wrong_sequence",
        "unbound_path",
        "corrupt_hash",
        "oversize",
    ],
)
def test_xml_alias_requires_exact_official_index_binding(mutation):
    identity = dict(IDENTITY)
    p = proof()
    original_url = FIXTURE["documents"]["original"]["url"]
    content = body("index")
    if mutation == "cross_accession":
        identity["accession"] = "0000842180-26-000010"
    elif mutation == "cross_issuer":
        identity["issuer_cik"] = "0000000001"
    elif mutation == "cross_origin":
        original_url = original_url.replace("www.sec.gov", "evil.example")
    elif mutation == "wrong_form":
        identity["form"] = "6-K"
    elif mutation == "unbound_path":
        identity["primary_document"] = "../primary_doc.xml"
    elif mutation == "corrupt_hash":
        p["sha256"] = "0" * 64
    elif mutation == "oversize":
        p["raw_bytes_base64"] = "A" * 1_333_337
    else:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(content, "lxml")
        row = next(
            r
            for r in soup.select("table.tableFile tr")
            if r.find_all("td") and r.find_all("td")[3].get_text(strip=True) == FIXTURE["form"]
        )
        if mutation == "duplicate":
            row.insert_after(deepcopy(row))
        else:
            row.find_all("td")[0].string = "2"
        content = str(soup).encode()
        p.update(sha256=sha256(content).hexdigest(), raw_bytes_base64=b64encode(content).decode())
    assert not sec_primary_document_url_matches(original_url, {"xml_primary_index": p}, **identity)


def test_direct_original_keeps_existing_identity_path():
    url = FIXTURE["documents"]["original"]["url"]
    assert sec_primary_document_url_matches(
        url, {}, **(IDENTITY | {"primary_document": "primary_doc.xml"})
    )
    assert (
        sec_xml_primary_url(FIXTURE["documents"]["index"]["url"], body("index"), **IDENTITY) == url
    )
