"""Public release→original and ECB receipts; no native financial authority writes."""

import gzip
import json
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select

from quant_research.adapters.issuer_financials import (
    ECB_URL,
    IssuerFinancialSource,
    ecb_reference_rate,
    issuer_release_attachment,
    issuer_report_identity,
)
from quant_research.db.models import Document, FundamentalSnapshot, Source
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.ifrs_parent_earnings import equity_currency_translation
from quant_research.services.issuer_financial_sources import retained_issuer_report
from quant_research.services.sec_filing_evidence import persist_supplementary_filing
from quant_research.storage import MemoryObjectStore

FIXTURE = Path(__file__).parent / "fixtures/issuer_financials"
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


def raw_from_row(row):
    path = FIXTURE / row["file"]
    body = gzip.decompress(path.read_bytes()) if path.suffix == ".gz" else path.read_bytes()
    assert sha256(body).hexdigest() == row["sha256"]
    return RawDocument.model_validate(
        {k: v for k, v in row.items() if k in RawDocument.model_fields} | {"raw_bytes": body}
    )


def originals():
    return [raw_from_row(row) for row in json.loads((FIXTURE / "sources.json").read_text())]


def anchor():
    return raw_from_row(json.loads((FIXTURE / "anchor.json").read_text()))


def test_actual_release_pdf_and_ecb_originals():
    release, pdf, fx = originals()
    identity = issuer_report_identity(anchor())
    assert identity == ("0000924613", date(2026, 6, 30))
    assert issuer_release_attachment(release, *identity) == str(pdf.canonical_url)
    assert str(ecb_reference_rate(fx)[1]) == "1.1181"
    shifted = fx.model_copy(
        update={
            name: getattr(fx, name).astimezone(timezone(timedelta(hours=-11)))
            for name in ("published_at", "effective_at", "retrieved_at", "first_seen_at")
        }
    )
    assert ecb_reference_rate(shifted) == ecb_reference_rate(fx)


@pytest.mark.parametrize("damage", ["author", "title", "date", "attachment", "origin", "naive"])
def test_release_identity_is_required(damage):
    release = originals()[0]
    if damage == "origin":
        release = release.model_copy(update={"canonical_url": "https://example.com/release"})
    elif damage == "naive":
        release = release.model_copy(
            update={"retrieved_at": release.retrieved_at.replace(tzinfo=None)}
        )
    else:
        old, new = {
            "author": (
                b'content="Nokia Oyj" name="author"',
                b'content="Another issuer" name="author"',
            ),
            "title": (
                b"Nokia Corporation Report for Q2 and Half Year 2026",
                b"Nokia Corporation Report for Q1 2026",
            ),
            "date": (b"2026-07-23T05:00:00Z", b"2026-07-24T05:00:00Z"),
            "attachment": (
                b"ml-eu.globenewswire.com/Resource/Download/",
                b"example.com/Resource/Download/",
            ),
        }[damage]
        # The original distributor uses either HTML attribute order; test the exact bytes.
        if old not in release.raw_bytes and damage == "author":
            old, new = (
                b'name="author" content="Nokia Oyj"',
                b'name="author" content="Another issuer"',
            )
        assert old in release.raw_bytes
        release = release.model_copy(update={"raw_bytes": release.raw_bytes.replace(old, new)})
    with pytest.raises(ValueError):
        issuer_release_attachment(release, "0000924613", date(2026, 6, 30))


@pytest.mark.parametrize(
    "damage",
    [
        "wrong_namespace",
        "duplicate_usd",
        "negative",
        "nonfinite",
        "future",
        "doctype",
        "naive",
        "sender",
    ],
)
def test_fx_only_accepts_exact_ecb_reference_scope(damage):
    fx = originals()[2]
    if damage == "naive":
        fx = fx.model_copy(update={"first_seen_at": fx.first_seen_at.replace(tzinfo=None)})
    else:
        old, new = {
            "wrong_namespace": (
                b"http://www.ecb.int/vocabulary/2002-08-01/eurofxref",
                b"urn:other",
            ),
            "duplicate_usd": (
                b"<Cube currency='USD' rate='1.1181'/>",
                b"<Cube currency='USD' rate='1.1181'/><Cube currency='USD' rate='2'/>",
            ),
            "negative": (b"rate='1.1181'", b"rate='-1'"),
            "nonfinite": (b"rate='1.1181'", b"rate='NaN'"),
            "future": (b"2026-10-12", b"2036-10-12"),
            "doctype": (b"<gesmes:Envelope", b"<!DOCTYPE foo><gesmes:Envelope"),
            "sender": (b"European Central Bank", b"Other Bank"),
        }[damage]
        assert old in fx.raw_bytes
        fx = fx.model_copy(update={"raw_bytes": fx.raw_bytes.replace(old, new)})
    with pytest.raises(ValueError):
        ecb_reference_rate(fx)


@pytest.mark.parametrize(
    "currency,denominator", [("EUR", "1"), ("GBP", "0.84478"), ("CAD", "1.5946")]
)
def test_actual_same_packet_ecb_cross_rate(currency, denominator):
    fx = originals()[2]
    day, rate = ecb_reference_rate(fx, source_currency=currency)
    assert day == date(2026, 10, 12)
    assert rate == Decimal("1.1181") / Decimal(denominator)
    fx.provider_metadata["supplementary_document_id"] = str(uuid4())
    translation = equity_currency_translation(fx, fx.retrieved_at, source_currency=currency)
    assert translation.source_currency == currency
    assert translation.target_currency == "USD"
    assert translation.rate == rate
    proof = json.loads(translation.source.location)
    assert proof["direction"] == f"USD_per_{currency}"
    assert proof["raw_sha256"] == sha256(fx.raw_bytes).hexdigest()
    assert proof["rate_date"] == day.isoformat()
    if currency == "EUR":
        assert translation == equity_currency_translation(fx, fx.retrieved_at)
        assert proof["contract"] == "ecb-equity-currency-translation.v1"
        assert "calculation" not in proof
    else:
        assert proof["calculation"] == f"USD_per_EUR / {currency}_per_EUR"


@pytest.mark.parametrize("currency,original", [("GBP", "0.84478"), ("CAD", "1.5946")])
@pytest.mark.parametrize(
    "damage", ["missing", "duplicate", "zero", "negative", "nonfinite", "exponent", "malformed"]
)
def test_ecb_cross_rate_requires_both_exact_valid_legs(currency, original, damage):
    fx = originals()[2]
    node = f"<Cube currency='{currency}' rate='{original}'/>".encode()
    replacement = {
        "missing": b"",
        "duplicate": node * 2,
        "zero": node.replace(original.encode(), b"0"),
        "negative": node.replace(original.encode(), b"-1"),
        "nonfinite": node.replace(original.encode(), b"NaN"),
        "exponent": node.replace(original.encode(), b"1E999999999"),
        "malformed": node.replace(original.encode(), b"not-a-rate"),
    }[damage]
    assert fx.raw_bytes.count(node) == 1
    fx = fx.model_copy(update={"raw_bytes": fx.raw_bytes.replace(node, replacement)})
    with pytest.raises(ValueError):
        ecb_reference_rate(fx, source_currency=currency)
    assert ecb_reference_rate(fx) == (date(2026, 10, 12), Decimal("1.1181"))


@pytest.mark.parametrize("currency", ["USD", "JPY", "gbp", "", "GBP/USD"])
def test_unimplemented_or_wrong_direction_fx_cannot_be_selected(currency):
    with pytest.raises(ValueError):
        ecb_reference_rate(originals()[2], source_currency=currency)


@pytest.mark.parametrize("currency", ["EUR", "GBP", "CAD"])
@pytest.mark.parametrize("clock", ["effective_at", "published_at", "first_seen_at", "retrieved_at"])
@pytest.mark.parametrize("damage", ["future", "naive"])
def test_translation_requires_all_source_clocks_known_by_cutoff(currency, clock, damage):
    fx = originals()[2]
    fx.provider_metadata["supplementary_document_id"] = str(uuid4())
    value = (
        fx.retrieved_at + timedelta(days=1)
        if damage == "future"
        else getattr(fx, clock).replace(tzinfo=None)
    )
    damaged = fx.model_copy(update={clock: value})
    with pytest.raises(ValueError):
        equity_currency_translation(damaged, fx.retrieved_at, source_currency=currency)


@pytest.mark.parametrize("clock", ["published_at", "retrieved_at"])
def test_translation_rejects_reversed_source_clock_order(clock):
    fx = originals()[2]
    fx.provider_metadata["supplementary_document_id"] = str(uuid4())
    damaged = fx.model_copy(update={clock: fx.effective_at - timedelta(seconds=1)})
    with pytest.raises(ValueError):
        equity_currency_translation(damaged, fx.retrieved_at, source_currency="GBP")


def test_repeated_acquisition_reuses_originals_and_original_clocks(session):
    store = MemoryObjectStore()
    rows = originals()
    stored = [persist_supplementary_filing(session, store, raw) for raw in rows]
    for raw, first in zip(rows, stored, strict=True):
        later = raw.model_copy(
            update={
                "first_seen_at": raw.first_seen_at + timedelta(hours=2),
                "retrieved_at": raw.retrieved_at + timedelta(hours=2),
            }
        )
        assert persist_supplementary_filing(session, store, later) == first
    assert len(list(session.scalars(select(Document)))) == 3
    snapshot = FundamentalSnapshot(
        id=uuid4(),
        security_id=uuid4(),
        as_of=datetime.now(UTC),
        metrics={
            "supplementary_source_documents": {
                "documents": [
                    {
                        "document_id": raw.provider_metadata["supplementary_document_id"],
                        "source_name": raw.source_name,
                    }
                    for raw in stored
                ]
            }
        },
    )
    assert retained_issuer_report(session, store, snapshot, anchor()) == rows[:2]
    changed = anchor().model_copy(update={"provider_id": "changed"})
    assert retained_issuer_report(session, store, snapshot, changed) is None
    document = session.get(Document, UUID(stored[0].provider_metadata["supplementary_document_id"]))
    document.normalized_text += "corrupt"
    assert retained_issuer_report(session, store, snapshot, anchor()) is None


@pytest.mark.parametrize("reason", ["logical_byte_limit", "stored_byte_limit", "transport_failure"])
def test_only_stored_corruption_can_trigger_reacquisition(session, monkeypatch, reason):
    store = MemoryObjectStore()
    stored = [persist_supplementary_filing(session, store, raw) for raw in originals()[:2]]
    snapshot = FundamentalSnapshot(
        security_id=uuid4(),
        as_of=datetime.now(UTC),
        metrics={
            "supplementary_source_documents": {
                "documents": [
                    {
                        "document_id": raw.provider_metadata["supplementary_document_id"],
                        "source_name": "issuer_ir",
                    }
                    for raw in stored
                ]
            }
        },
    )

    def unavailable(*args, **kwargs):
        raise OSError(reason)

    monkeypatch.setattr(store, "get_immutable_for_decision", unavailable)
    if reason == "transport_failure":
        with pytest.raises(OSError, match=reason):
            retained_issuer_report(session, store, snapshot, anchor())
        with pytest.raises(OSError, match=reason):
            persist_supplementary_filing(session, store, originals()[1])
    else:
        assert retained_issuer_report(session, store, snapshot, anchor()) is None


@pytest.mark.asyncio
async def test_ordinary_report_discovery_follows_exact_original_link(monkeypatch):
    release, pdf, fx = originals()
    calls = []
    source = IssuerFinancialSource("Contextual source test contact@example.com")

    async def get(url, **kwargs):
        calls.append(url)
        if "/search/organization/" in url:
            content = (
                f'<a href="{release.canonical_url}">'
                "Nokia Corporation Report for Q2 and Half Year 2026</a>"
            ).encode()
            content_type = "text/html"
        else:
            raw = next(raw for raw in (release, pdf, fx) if str(raw.canonical_url) == url)
            content, content_type = raw.raw_bytes, raw.content_type
        return httpx.Response(
            200,
            content=content,
            headers={"content-type": content_type},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(source.client, "get", get)
    try:
        result = await source.report(anchor())
        reference = await source.fx()
        assert [raw.raw_bytes for raw in result] == [release.raw_bytes, pdf.raw_bytes]
        assert str(reference.canonical_url) == ECB_URL
        assert len(calls) == 4
        assert (
            result[1].provider_metadata["linked_release"]["raw_sha256"]
            == sha256(release.raw_bytes).hexdigest()
        )
    finally:
        await source.client.close()


@pytest.mark.parametrize("damage", ["missing", "corrupt", "oversized"])
def test_reacquisition_repairs_exact_original_without_new_identity(session, damage):
    raw = originals()[1]
    store = MemoryObjectStore()
    first = persist_supplementary_filing(session, store, raw)
    key = first.provider_metadata["supplementary_object_key"]
    if damage == "missing":
        del store.objects[key]
    elif damage == "oversized":
        store.objects[key] = b"x" * 5_000_001
    else:
        store.objects[key] = b"corrupt original"
    second = persist_supplementary_filing(session, store, raw)
    assert second == first and store.get_immutable(key) == raw.raw_bytes
    with pytest.raises(ValueError, match="digest differs"):
        store.restore_immutable(key, b"different content")
    assert len(list(session.scalars(select(Document)))) == 1


@pytest.mark.parametrize("offset", [-11, 14])
@pytest.mark.asyncio
async def test_release_matches_equivalent_sec_clock(monkeypatch, offset):
    release, pdf, _ = originals()
    source = IssuerFinancialSource("Contextual test contact@example.com")

    async def get(url, **kwargs):
        if "/search/organization/" in url:
            body = (
                f'<a href="{release.canonical_url}">'
                "Nokia Corporation Report for Q2 and Half Year 2026</a>"
            ).encode()
            content_type = "text/html"
        else:
            raw = release if url == str(release.canonical_url) else pdf
            body, content_type = raw.raw_bytes, raw.content_type
        return httpx.Response(
            200,
            content=body,
            headers={"content-type": content_type},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(source.client, "get", get)
    shifted = anchor().model_copy(
        update={"published_at": anchor().published_at.astimezone(timezone(timedelta(hours=offset)))}
    )
    try:
        assert len(await source.report(shifted)) == 2
    finally:
        await source.client.close()


def native_retained_pair(session):
    """Exact native originals/metadata captured read-only before the PDF upgrade."""
    from base64 import b64decode

    from quant_research.domain.enums import EvidenceTier, SourceType

    fixture = json.loads(
        gzip.decompress((FIXTURE / "nok-retained-normalization-20261013.json.gz").read_bytes())
    )
    release_body = gzip.decompress(b64decode(fixture["release_original_gzip_base64"]))
    source = Source(
        name="issuer_ir",
        source_type=SourceType.ISSUER_IR,
        evidence_tier=EvidenceTier.PRIMARY,
        retrieval_policy={},
    )
    session.add(source)
    session.flush()
    store, raws, documents = MemoryObjectStore(), [], []
    for row in fixture["documents"]:
        body = (
            originals()[1].raw_bytes if row["content_type"] == "application/pdf" else release_body
        )
        assert sha256(body).hexdigest() == row["sha256"]
        assert sha256(row["normalized_text"].encode()).hexdigest() == row["normalized_text_sha256"]
        raw = RawDocument.model_validate(
            {k: v for k, v in row.items() if k in RawDocument.model_fields}
            | {
                "raw_bytes": body,
                "source_type": SourceType.ISSUER_IR,
                "evidence_tier": EvidenceTier.PRIMARY,
                "provider_metadata": {
                    k: v
                    for k, v in row["provider_metadata"].items()
                    if k != "_contextual_normalization_proof"
                },
            }
        )
        document = Document(
            **{
                k: v
                for k, v in row.items()
                if k in Document.__table__.columns
                and k
                not in {
                    "id",
                    "published_at",
                    "first_seen_at",
                    "retrieved_at",
                    "effective_at",
                    "created_at",
                }
            },
            id=UUID(row["id"]),
            source_id=source.id,
            source=source,
            simhash=0,
            market_session="pre_market",
            **{
                k: datetime.fromisoformat(row[k])
                for k in (
                    "published_at",
                    "first_seen_at",
                    "retrieved_at",
                    "effective_at",
                    "created_at",
                )
            },
        )
        session.add(document)
        store.objects[document.object_key] = body
        raws.append(raw)
        documents.append(document)
    session.flush()
    snapshot = FundamentalSnapshot(
        id=uuid4(),
        security_id=uuid4(),
        as_of=datetime.now(UTC),
        metrics={
            "supplementary_source_documents": {
                "documents": [
                    {"document_id": str(row.id), "source_name": "issuer_ir"} for row in documents
                ]
            }
        },
    )
    return store, snapshot, raws, documents


def test_native_obsolete_pdf_normalization_retains_exact_raw_source_relationship(session):
    from quant_research.services.pipeline_documents import has_current_normalization_proof

    store, snapshot, originals_before, documents = native_retained_pair(session)
    pdf = next(d for d in documents if d.content_type == "application/pdf")
    assert not has_current_normalization_proof(pdf, pdf.sha256, pdf.content_type)
    retained = retained_issuer_report(session, store, snapshot, anchor())
    assert retained is not None
    assert retained == sorted(
        originals_before,
        key=lambda raw: raw.provider_metadata["financial_source_role"] == "issuer_report",
    )
    frozen = {
        d.id: (d.sha256, d.published_at, d.first_seen_at, d.retrieved_at, d.effective_at)
        for d in documents
    }
    persisted = [persist_supplementary_filing(session, store, raw) for raw in retained]
    for raw in persisted:
        doc = session.get(Document, UUID(raw.provider_metadata["supplementary_document_id"]))
        assert has_current_normalization_proof(doc, doc.sha256, doc.content_type)
        assert frozen[doc.id] == (
            doc.sha256,
            doc.published_at,
            doc.first_seen_at,
            doc.retrieved_at,
            doc.effective_at,
        )
    assert len(list(session.scalars(select(Document)))) == 2
    assert [persist_supplementary_filing(session, store, raw) for raw in retained] == persisted


def test_fresh_dynamic_release_relation_is_not_silently_rebound(session):
    store, _, _, documents = native_retained_pair(session)
    pdf = next(d for d in documents if d.content_type == "application/pdf")
    fresh_pdf = originals()[1]
    assert sha256(fresh_pdf.raw_bytes).hexdigest() == pdf.sha256
    assert fresh_pdf.provider_metadata["linked_release"] != pdf.provider_metadata["linked_release"]
    with pytest.raises(ValueError, match="supplementary_source_provenance_mismatch"):
        persist_supplementary_filing(session, store, fresh_pdf)


@pytest.mark.parametrize(
    "damage",
    [
        "missing_raw",
        "changed_raw",
        "text_corruption",
        "missing_proof",
        "wrong_proof_hash",
        "changed_anchor",
        "new_report",
        "link_hash",
        "link_provider",
        "link_url",
        "link_clock",
        "future_source",
        "reversed_source",
    ],
)
def test_retained_raw_upgrade_keeps_source_identity_and_clock_guards(session, damage):
    store, snapshot, _, documents = native_retained_pair(session)
    pdf = next(d for d in documents if d.content_type == "application/pdf")
    current_anchor = anchor()
    if damage == "missing_raw":
        del store.objects[pdf.object_key]
    elif damage == "changed_raw":
        store.objects[pdf.object_key] += b"changed"
    elif damage == "text_corruption":
        pdf.normalized_text += "changed"
    elif damage == "missing_proof":
        pdf.provider_metadata = {
            k: v for k, v in pdf.provider_metadata.items() if k != "_contextual_normalization_proof"
        }
    elif damage == "wrong_proof_hash":
        pdf.provider_metadata = pdf.provider_metadata | {
            "_contextual_normalization_proof": pdf.provider_metadata[
                "_contextual_normalization_proof"
            ]
            | {"raw_sha256": "0" * 64}
        }
    elif damage == "changed_anchor":
        current_anchor = current_anchor.model_copy(
            update={"raw_bytes": current_anchor.raw_bytes + b"changed"}
        )
    elif damage == "new_report":
        current_anchor = current_anchor.model_copy(update={"provider_id": "new-periodic-report"})
    elif damage.startswith("link_"):
        key = {
            "link_hash": "raw_sha256",
            "link_provider": "provider_id",
            "link_url": "url",
            "link_clock": "published_at",
        }[damage]
        pdf.provider_metadata = pdf.provider_metadata | {
            "linked_release": pdf.provider_metadata["linked_release"] | {key: "changed"}
        }
    elif damage == "future_source":
        pdf.retrieved_at = snapshot.as_of + timedelta(seconds=1)
    else:
        pdf.first_seen_at = pdf.retrieved_at + timedelta(seconds=1)
    assert retained_issuer_report(session, store, snapshot, current_anchor) is None


def test_raw_upgrade_appends_changed_normalized_representation_without_rebinding_history(session):
    from quant_research.services.pipeline_documents import has_current_normalization_proof

    store, snapshot, _, documents = native_retained_pair(session)
    pdf = next(d for d in documents if d.content_type == "application/pdf")
    # Controlled obsolete normalizer representation; original bytes remain authentic and unchanged.
    pdf.normalized_text = pdf.normalized_text.replace("Report for Q2", "Report Q2", 1)
    pdf.normalized_text_sha256 = sha256(pdf.normalized_text.encode()).hexdigest()
    pdf.provider_metadata = pdf.provider_metadata | {
        "_contextual_normalization_proof": pdf.provider_metadata["_contextual_normalization_proof"]
        | {"normalized_text_sha256": pdf.normalized_text_sha256}
    }
    old_text, old_metadata = pdf.normalized_text, dict(pdf.provider_metadata)
    retained = retained_issuer_report(session, store, snapshot, anchor())
    assert retained is not None
    raw = next(r for r in retained if r.content_type == "application/pdf")
    upgraded = persist_supplementary_filing(session, store, raw)
    current = session.get(Document, UUID(upgraded.provider_metadata["supplementary_document_id"]))
    assert current.id != pdf.id and current.sha256 == pdf.sha256
    assert current.normalized_text != old_text
    assert has_current_normalization_proof(current, current.sha256, current.content_type)
    assert (pdf.normalized_text, pdf.provider_metadata) == (old_text, old_metadata)
    assert current.provider_metadata["linked_release"] == pdf.provider_metadata["linked_release"]
    for clock_name in ("published_at", "effective_at", "first_seen_at", "retrieved_at"):
        assert getattr(upgraded, clock_name) == getattr(raw, clock_name)
        assert getattr(current, clock_name).replace(tzinfo=UTC) == getattr(pdf, clock_name).replace(
            tzinfo=UTC
        )
