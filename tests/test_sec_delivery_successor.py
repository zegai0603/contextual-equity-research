from __future__ import annotations

import json
from base64 import b64decode
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import func, select

from quant_research.adapters.sec import SecIssuerFiling, SecIssuerFilingManifest
from quant_research.db.models import Document, FundamentalSnapshot, Security, Source
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.normalize import normalize_document
from quant_research.services.sec_filing_evidence import (
    _TERMINAL_DELIVERY_SCRIPT,
    manifest_entry_authentication_failure,
    persist_issuer_filing_manifest,
    retained_issuer_filing_evidence,
)
from quant_research.storage import MemoryObjectStore

_CASES = json.loads((Path(__file__).parent / "fixtures/sec-cross-role-delivery.json").read_text())[
    "records"
]


def _native_case(session, index=0):
    case = _CASES[index]
    fields = case["security"]
    security = Security(
        **(
            fields
            | {"id": UUID(fields["id"]), "active_from": date.fromisoformat(fields["active_from"])}
        )
    )
    source = Source(
        name="sec_edgar", source_type=SourceType.SEC, evidence_tier=EvidenceTier.PRIMARY
    )
    session.add_all([security, source])
    session.flush()
    retained = case["retained_candidates"][0]
    body = b64decode(retained["raw_bytes_base64"], validate=True)
    raw = RawDocument.model_validate(
        case["fresh"]["envelope"]
        | {"raw_bytes": b64decode(case["fresh"]["raw_bytes_base64"], validate=True)}
    )
    old_raw = raw.model_copy(
        update={
            "raw_bytes": body,
            "canonical_url": retained["url"],
            "content_type": retained["content_type"],
            "title": retained["title"],
            "provider_metadata": retained["provider_metadata"],
            **{
                field: datetime.fromisoformat(retained[field])
                for field in ("published_at", "first_seen_at", "retrieved_at", "effective_at")
            },
        }
    )
    normalized = normalize_document(old_raw)
    assert normalized.sha256 == retained["sha256"]
    assert sha256(normalized.text.encode()).hexdigest() == retained["normalized_text_sha256"]
    document = Document(
        id=UUID(retained["id"]),
        source_id=source.id,
        provider_id=old_raw.provider_id,
        canonical_url=str(old_raw.canonical_url),
        title=old_raw.title,
        content_type=old_raw.content_type,
        object_key=retained["object_key"],
        normalized_text=normalized.text,
        normalized_text_sha256=retained["normalized_text_sha256"],
        sha256=retained["sha256"],
        simhash=normalized.simhash,
        market_session=normalized.market_session,
        published_at=old_raw.published_at,
        first_seen_at=old_raw.first_seen_at,
        retrieved_at=old_raw.retrieved_at,
        effective_at=old_raw.effective_at,
        provider_metadata=deepcopy(old_raw.provider_metadata),
    )
    session.add(document)
    session.flush()
    entry, clock = case["manifest_entry"], case["clock_source"]
    filing = SecIssuerFiling(
        entry["accession"],
        entry["form"],
        datetime.fromisoformat(entry["accepted_at"]),
        entry["primary_document"],
        api_accepted_at=clock["api_accepted_at"],
        public_available_at=datetime.fromisoformat(entry["public_available_at"]),
    )
    header_bytes = b64decode(case["native_header_base64"], validate=True)
    assert sha256(header_bytes).hexdigest() == clock["sha256"]
    header = raw.model_copy(
        update={
            "canonical_url": clock["source_url"],
            "raw_bytes": header_bytes,
            "provider_metadata": {
                "authenticated_origin": "https://www.sec.gov",
                "accession": filing.accession,
                "form": filing.form,
                "issuer_cik": security.cik,
            },
        }
    )
    manifest = SecIssuerFilingManifest(security.cik, raw.retrieved_at, None, None, (filing,), True)
    store = MemoryObjectStore()
    store.objects[document.object_key] = body
    return security, manifest, raw, header, document, store


def _persist(session, case):
    security, manifest, raw, header, _, store = case
    canonical = {}
    payload = persist_issuer_filing_manifest(
        session,
        store,
        security,
        manifest,
        {raw.provider_id: raw},
        clock_headers={raw.provider_id: header} if header is not None else None,
        canonical_filings=canonical,
    )
    return payload, canonical


def _read_failure(entry, document, security, manifest):
    filing = manifest.filings[0]
    return manifest_entry_authentication_failure(
        entry,
        document,
        accession=filing.accession,
        form=filing.form,
        primary_document=filing.primary_document,
        issuer_cik=security.cik,
        accepted_at=filing.accepted_at,
        public_available_at=filing.available_at,
        manifest_cutoff=manifest.cutoff,
    )


@pytest.mark.parametrize(
    "index", range(4), ids=[f"{c['ticker']}-{c['manifest_entry']['form']}" for c in _CASES]
)
def test_native_cross_role_delivery_preserves_history_and_reuses_target_scope(session, index):
    case = _native_case(session, index)
    security, manifest, raw, header, original, store = case
    before = {
        column.name: deepcopy(getattr(original, column.name))
        for column in Document.__table__.columns
    }
    payload, canonical = _persist(session, case)
    entry = payload["documents"][0]
    assert payload["complete"] is True
    successor = session.get(Document, UUID(entry["document_id"]))
    assert successor.id != original.id
    assert (
        successor.provider_id == f"{raw.provider_id}:delivery:{sha256(raw.raw_bytes).hexdigest()}"
    )
    assert successor.provider_metadata["delivery_variant_of"] == str(original.id)
    assert successor.provider_metadata["issuer_cik"] == security.cik
    assert entry["sha256"] == successor.sha256 == sha256(raw.raw_bytes).hexdigest()
    assert entry["fetch_provenance"]["provider_id"] == raw.provider_id
    assert canonical[raw.provider_id] == raw
    assert store.get_immutable(successor.object_key) == raw.raw_bytes
    assert _read_failure(entry, successor, security, manifest) is None
    assert _persist(session, case)[0] == payload
    assert session.scalar(select(func.count()).select_from(Document)) == 2

    # A normal persisted source receipt supplies the genuine current-target scope.
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=manifest.cutoff,
            period_end=manifest.cutoff.date(),
            fiscal_period="source-replay",
            calculation_version="source-replay",
            metrics={"sec_filing_evidence_manifest": payload},
        )
    )
    session.flush()
    rotated = raw.model_copy(
        update={
            "raw_bytes": _TERMINAL_DELIVERY_SCRIPT.sub(
                b'<script type="text/javascript"  src="/RotatedNativeNamespace/abc"></script>',
                raw.raw_bytes,
                count=1,
            )
        }
    )
    assert rotated.raw_bytes != raw.raw_bytes
    latest, canonical = _persist(session, (security, manifest, rotated, header, original, store))
    rotated_entry = latest["documents"][0]
    assert latest["complete"] is True
    assert rotated_entry["document_id"] == str(successor.id)
    assert rotated_entry["sha256"] == successor.sha256
    assert rotated_entry["delivery_variation"]["sha256"] == sha256(rotated.raw_bytes).hexdigest()
    assert _read_failure(rotated_entry, successor, security, manifest) is None
    assert canonical[raw.provider_id].provider_id == raw.provider_id
    assert canonical[raw.provider_id].raw_bytes == raw.raw_bytes
    # SQLite reloads the retained UTC fixture without tzinfo.
    assert canonical[raw.provider_id].retrieved_at == successor.retrieved_at.replace(tzinfo=UTC)
    assert session.scalar(select(func.count()).select_from(Document)) == 2
    headers, bodies = retained_issuer_filing_evidence(session, store, security, manifest)
    assert headers[raw.provider_id].raw_bytes == header.raw_bytes
    assert bodies[raw.provider_id].provider_id == raw.provider_id
    assert bodies[raw.provider_id].raw_bytes == raw.raw_bytes
    assert {
        column.name: getattr(original, column.name) for column in Document.__table__.columns
    } == before
    assert store.get_immutable(original.object_key) == b64decode(
        _CASES[index]["retained_candidates"][0]["raw_bytes_base64"], validate=True
    )


@pytest.mark.parametrize(
    "change",
    [
        "financial_text",
        "html_comment",
        "second_script",
        "remote_script",
        "current_role",
        "original_role",
        "header_origin",
        "header_path",
        "header_clock",
        "header_form",
        "header_accession",
        "missing_header",
        "missing_api_clock",
        "wrong_current_path",
        "retained_bytes",
        "missing_object",
        "retained_hash",
        "retained_text",
        "retained_proof",
        "retained_clock",
        "retained_first_seen",
        "fresh_effective",
        "fresh_first_seen",
        "fresh_retrieved",
        "future_public_clock",
        "unrelated_retained_issuer",
    ],
)
def test_delivery_successor_rejects_unproven_source_changes(session, change):
    security, manifest, raw, header, original, store = _native_case(session)
    filing = manifest.filings[0]
    if change in {"financial_text", "html_comment"}:
        addition = (
            b"<p>Cash consideration USD 999</p>"
            if change == "financial_text"
            else b"<!-- substantive source change -->"
        )
        raw = raw.model_copy(
            update={"raw_bytes": raw.raw_bytes.replace(b"</body>", addition + b"</body>")}
        )
    elif change in {"second_script", "remote_script"}:
        script = _TERMINAL_DELIVERY_SCRIPT.search(raw.raw_bytes).group()
        replacement = (
            script * 2
            if change == "second_script"
            else script.replace(b'src="/', b'src="https://evil.example/')
        )
        raw = raw.model_copy(update={"raw_bytes": raw.raw_bytes.replace(script, replacement)})
    elif change in {"current_role", "original_role", "header_form", "header_accession"}:
        target = (
            security.cik.encode()
            if change == "current_role"
            else original.provider_metadata["issuer_cik"].encode()
            if change == "original_role"
            else b"<TYPE>4\n"
            if change == "header_form"
            else filing.accession.encode()
        )
        replacement = (
            b"0000999999"
            if change.endswith("role")
            else b"<TYPE>8-K\n"
            if change == "header_form"
            else b"0000000000-26-999999"
        )
        assert target in header.raw_bytes
        header = header.model_copy(
            update={"raw_bytes": header.raw_bytes.replace(target, replacement)}
        )
    elif change == "header_origin":
        header = header.model_copy(
            update={
                "provider_metadata": header.provider_metadata
                | {"authenticated_origin": "https://evil.example"}
            }
        )
    elif change == "header_path":
        header = header.model_copy(
            update={
                "canonical_url": str(header.canonical_url).replace(str(int(security.cik)), "999999")
            }
        )
    elif change == "header_clock":
        header = header.model_copy(
            update={"published_at": header.published_at + timedelta(seconds=1)}
        )
    elif change == "missing_header":
        header = None
    elif change == "missing_api_clock":
        manifest = replace(manifest, filings=(replace(filing, api_accepted_at=None),))
    elif change == "wrong_current_path":
        raw = raw.model_copy(
            update={
                "canonical_url": str(raw.canonical_url).replace(str(int(security.cik)), "999999")
            }
        )
    elif change == "retained_bytes":
        store.objects[original.object_key] += b"changed"
    elif change == "missing_object":
        del store.objects[original.object_key]
    elif change == "retained_hash":
        original.sha256 = "0" * 64
    elif change == "retained_text":
        original.normalized_text += "Changed financial text"
    elif change == "retained_proof":
        original.provider_metadata = original.provider_metadata | {
            "_contextual_normalization_proof": None
        }
    elif change == "retained_clock":
        original.effective_at += timedelta(seconds=1)
    elif change == "retained_first_seen":
        original.first_seen_at = filing.available_at - timedelta(seconds=1)
    elif change == "fresh_effective":
        raw = raw.model_copy(update={"effective_at": raw.effective_at + timedelta(seconds=1)})
    elif change == "fresh_first_seen":
        raw = raw.model_copy(update={"first_seen_at": filing.available_at - timedelta(seconds=1)})
    elif change == "fresh_retrieved":
        raw = raw.model_copy(update={"retrieved_at": raw.first_seen_at - timedelta(seconds=1)})
    elif change == "future_public_clock":
        manifest = replace(manifest, cutoff=filing.available_at - timedelta(seconds=1))
    elif change == "unrelated_retained_issuer":
        original.provider_metadata = original.provider_metadata | {"issuer_cik": "0000999999"}
        original.canonical_url = original.canonical_url.replace("1521036", "999999")
    payload, canonical = _persist(session, (security, manifest, raw, header, original, store))
    assert payload["complete"] is False
    assert payload["documents"][0]["status"] == "unresolved"
    assert not canonical
    assert session.scalar(select(func.count()).select_from(Document)) == 1


def test_third_native_role_uses_original_predecessor_and_exact_foreign_bytes(session):
    security, manifest, raw, header, original, store = _native_case(session)
    initial, _ = _persist(session, (security, manifest, raw, header, original, store))
    assert initial["complete"] is True
    third = Security(
        ticker="ROLE3",
        name="Third native role",
        cik="0000999999",
        active_from=date(2020, 1, 1),
        exchange="NYSE",
    )
    session.add(third)
    session.flush()
    raw = raw.model_copy(
        update={
            "canonical_url": str(raw.canonical_url).replace("/728387/", "/999999/"),
            "provider_metadata": raw.provider_metadata | {"issuer_cik": third.cik},
        }
    )
    header = header.model_copy(
        update={
            "canonical_url": str(header.canonical_url).replace("/728387/", "/999999/"),
            "provider_metadata": header.provider_metadata | {"issuer_cik": third.cik},
            "raw_bytes": header.raw_bytes.replace(
                b"</SEC-HEADER>",
                b"<REPORTING-OWNER>\n<CIK>0000999999\n</REPORTING-OWNER>\n</SEC-HEADER>",
                1,
            ),
        }
    )
    manifest = replace(manifest, cik=third.cik)
    same, _ = _persist(session, (third, manifest, raw, header, original, store))
    assert same["complete"] is True
    assert same["documents"][0]["document_id"] == initial["documents"][0]["document_id"]
    shared = session.get(Document, UUID(same["documents"][0]["document_id"]))
    assert _read_failure(same["documents"][0], shared, third, manifest) is None
    changed = raw.model_copy(
        update={
            "raw_bytes": _TERMINAL_DELIVERY_SCRIPT.sub(
                b'<script type="text/javascript"  src="/ThirdNativeRole/abc"></script>',
                raw.raw_bytes,
                count=1,
            )
        }
    )
    latest, _ = _persist(session, (third, manifest, changed, header, original, store))
    assert latest["complete"] is True
    successor = session.get(Document, UUID(latest["documents"][0]["document_id"]))
    assert successor.provider_metadata["delivery_variant_of"] == str(original.id)
    assert successor.provider_metadata["issuer_cik"] == third.cik
    assert _read_failure(latest["documents"][0], successor, third, manifest) is None
    assert session.scalar(select(func.count()).select_from(Document)) == 3
