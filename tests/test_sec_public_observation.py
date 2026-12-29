"""Public observations bound current availability, never historical publication."""

import gzip
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import orjson
import pytest
from httpx import ConnectError, Request, Response
from sqlalchemy import select

from quant_research.adapters.sec import (
    SEC_PUBLIC_OBSERVED_BASIS,
    SecCompanyFactsSource,
    SecIssuerFiling,
    issuer_filing_manifest,
    reconciled_sec_acceptance_clock,
    sec_submission_header,
)
from quant_research.db.models import DeadLetter, Document, FundamentalSnapshot, Security
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.orchestration import fundamental_assets
from quant_research.services.sec_filing_evidence import (
    _find_retained_scope,
    issuer_filing_manifest_hash,
    persist_issuer_filing_manifest,
    retained_issuer_filing_evidence,
)
from quant_research.storage import MemoryObjectStore
from tests.test_fundamental_manifest_recovery import refresh as refresh
from tests.test_fundamental_manifest_recovery import selected_body_refresh as selected_body_refresh
from tests.test_sec_filing_evidence import _clock_headers
from tests.test_sec_public_availability import ACCEPTED, HEADER, PUBLIC, _proof

FIXTURE = Path(__file__).parent / "fixtures/sec_public_observation"
RECEIPT = orjson.loads((FIXTURE / "receipt.json").read_bytes())
CIK = RECEIPT["issuer_cik"]


def _original(index=0):
    entry = RECEIPT["documents"][index]
    content = gzip.decompress((FIXTURE / entry["artifact"]).read_bytes())
    assert sha256(content).hexdigest() == entry["raw_sha256"]
    item = entry["submissions_entry"]
    accepted = datetime.fromisoformat(item["api_accepted_at"].replace("Z", "+00:00"))
    filing = SecIssuerFiling(
        item["accession"], item["form"], accepted, item["primary_document"], item["api_accepted_at"]
    )
    observed = datetime.fromisoformat(entry["verified_at"])
    header = sec_submission_header(content)
    assert header is not None
    raw = RawDocument(
        provider_id=filing.accession,
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=entry["source_url"],
        title="Original public SEC archive header",
        raw_bytes=content,
        published_at=observed,
        first_seen_at=observed,
        retrieved_at=observed,
        effective_at=header.accepted_at,
        provider_metadata={
            "authenticated_origin": "https://www.sec.gov",
            "issuer_cik": CIK,
            "accession": filing.accession,
            "form": filing.form,
            "public_availability_basis": SEC_PUBLIC_OBSERVED_BASIS,
            "public_observation": {
                "source_url": entry["source_url"],
                "http_status": entry["status"],
                "raw_sha256": entry["raw_sha256"],
                "requested_at": entry["started_at"],
                "verified_at": entry["verified_at"],
            },
        },
    )
    return filing, raw


def _clock(filing, raw, **kwargs):
    return reconciled_sec_acceptance_clock(
        filing.accepted_at,
        sec_submission_header(raw.raw_bytes),
        accession=filing.accession,
        form=filing.form,
        cik=CIK,
        public_observation=raw,
        **kwargs,
    )


@pytest.mark.parametrize("index", [0, 1])
def test_original_private_headers_preserve_acceptance_and_actual_observation(index):
    filing, raw = _original(index)
    clock = _clock(filing, raw)
    assert clock is not None
    assert clock.public_availability_basis == SEC_PUBLIC_OBSERVED_BASIS
    assert clock.public_available_at == raw.first_seen_at == raw.retrieved_at
    assert clock.accepted_at == raw.effective_at and clock.accepted_at.year == 2015
    assert clock.api_accepted_at == filing.accepted_at


@pytest.mark.parametrize(
    "damage",
    [
        "hash",
        "bytes",
        "origin",
        "path",
        "issuer",
        "accession",
        "form",
        "basis",
        "status",
        "boolean_status",
        "missing",
        "naive",
        "requested_after_verified",
        "before_acceptance",
        "future_bound",
        "first_seen",
        "retrieved",
        "effective",
        "corrupt_index",
    ],
)
def test_observation_proof_corruption_does_not_become_public_authority(damage):
    filing, raw = _original()
    metadata = deepcopy(raw.provider_metadata)
    proof = metadata["public_observation"]
    changes = {"provider_metadata": metadata}
    kwargs = {}
    if damage == "hash":
        proof["raw_sha256"] = "0" * 64
    elif damage == "bytes":
        changes["raw_bytes"] = raw.raw_bytes + b"changed"
    elif damage in {"origin", "path"}:
        changes["canonical_url"] = str(raw.canonical_url).replace(
            "www.sec.gov" if damage == "origin" else filing.accession,
            "example.invalid" if damage == "origin" else "0000000000-15-030063",
        )
        proof["source_url"] = changes["canonical_url"]
    elif damage == "issuer":
        metadata["issuer_cik"] = "0009999999"
    elif damage == "accession":
        metadata["accession"] = "0000000000-15-030063"
    elif damage == "form":
        metadata["form"] = "10-Q"
    elif damage == "basis":
        metadata["public_availability_basis"] = "reported_release"
    elif damage == "status":
        proof["http_status"] = 404
    elif damage == "boolean_status":
        proof["http_status"] = True
    elif damage == "missing":
        metadata.pop("public_observation")
    elif damage == "naive":
        proof["verified_at"] = raw.published_at.replace(tzinfo=None).isoformat()
    elif damage == "requested_after_verified":
        proof["requested_at"] = (raw.published_at + timedelta(seconds=1)).isoformat()
    elif damage == "before_acceptance":
        proof["requested_at"] = "2010-01-01T00:00:00+00:00"
    elif damage == "future_bound":
        future = datetime.now(UTC) + timedelta(days=1)
        proof.update(requested_at=future.isoformat(), verified_at=future.isoformat())
        changes.update(published_at=future, first_seen_at=future, retrieved_at=future)
    elif damage in {"first_seen", "retrieved", "effective"}:
        field = {
            "first_seen": "first_seen_at",
            "retrieved": "retrieved_at",
            "effective": "effective_at",
        }[damage]
        changes[field] = getattr(raw, field) + timedelta(seconds=1)
    else:
        kwargs["public_release_index"] = {"sha256": "0" * 64}
    assert _clock(filing, raw.model_copy(update=changes), **kwargs) is None


def test_authenticated_earlier_daily_index_takes_precedence_over_new_observation():
    filing, raw = _original()
    raw = raw.model_copy(update={"raw_bytes": HEADER})
    clock = reconciled_sec_acceptance_clock(
        ACCEPTED,
        sec_submission_header(HEADER),
        accession="0001213900-26-077755",
        cik="0002074973",
        form="DRS",
        public_release_index=_proof(),
        public_observation=raw,
    )
    assert clock.public_available_at == PUBLIC
    assert clock.public_availability_basis == "sec_daily_public_release_next_midnight_et"


@pytest.mark.asyncio
@pytest.mark.parametrize("index_failure", ["missing", "timeout", "network", "server"])
async def test_adapter_keeps_verified_header_under_bounded_index_failure(index_failure):
    filing, raw = _original()
    calls = []

    async def get(url, **kwargs):
        calls.append((url, kwargs))
        if "daily-index" not in url:
            return Response(200, content=raw.raw_bytes, headers={"content-type": "text/html"})
        if index_failure == "timeout":
            raise TimeoutError("index deadline")
        if index_failure == "network":
            raise ConnectError("index unavailable")
        response = Response(
            503 if index_failure == "server" else 404,
            request=Request("GET", url),
        )
        response.raise_for_status()

    source = SimpleNamespace(client=SimpleNamespace(get=get), _public_release_indexes={})
    actual = await SecCompanyFactsSource.get_filing_index_header(source, CIK, filing)
    clock = _clock(filing, actual)
    assert clock is not None and clock.public_availability_basis == SEC_PUBLIC_OBSERVED_BASIS
    assert actual.effective_at.year == 2015 and actual.raw_bytes == raw.raw_bytes
    assert (
        actual.provider_metadata["public_observation"]["raw_sha256"]
        == sha256(raw.raw_bytes).hexdigest()
    )
    assert len(calls) <= 17 and len(source._public_release_indexes) <= 16


def _submissions(filing, observed):
    periodic = "0001084048-26-000001"
    return {
        "cik": CIK,
        "filings": {
            "recent": {
                "accessionNumber": [periodic, filing.accession],
                "form": ["10-Q", filing.form],
                "acceptanceDateTime": [
                    (observed - timedelta(days=30)).replace(microsecond=0).isoformat(),
                    filing.api_accepted_at,
                ],
                "primaryDocument": ["quarter.htm", filing.primary_document],
            }
        },
    }


def _resolved_manifest(submissions, filing, raw, cutoff):
    clock = _clock(filing, raw)
    return issuer_filing_manifest(
        submissions,
        CIK,
        cutoff,
        acceptance_overrides={filing.accession: clock.accepted_at},
        public_availability_overrides={filing.accession: clock.public_available_at},
    )


@pytest.mark.parametrize("damage", [None, "missing_body", "wrong_body", "corrupt_body"])
def test_partial_header_checkpoint_resumes_required_body_without_resetting_observation(
    session,
    damage,
):
    filing, raw = _original(1)
    security = session.scalar(select(Security))
    security.cik = CIK
    store = MemoryObjectStore()
    submissions = _submissions(filing, raw.published_at)
    first = _resolved_manifest(
        submissions, filing, raw, raw.published_at - timedelta(microseconds=1)
    )
    headers = _clock_headers(security, first, raw.published_at)
    headers[filing.accession] = raw
    payload = persist_issuer_filing_manifest(
        session, store, security, first, {}, clock_headers=headers
    )
    assert payload["complete"] is False
    assert payload["incomplete_reason"].startswith("filing_public_observation_after_cutoff")
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=raw.published_at,
            period_end=raw.published_at.date(),
            fiscal_period="source-test",
            calculation_version="source-test",
            metrics={"sec_filing_evidence_manifest": payload},
            source_document_ids=[],
        )
    )
    session.flush()
    second = _resolved_manifest(submissions, filing, raw, datetime.now(UTC) + timedelta(seconds=2))
    retained, bodies = retained_issuer_filing_evidence(session, store, security, second)
    assert retained[filing.accession].first_seen_at == raw.first_seen_at
    assert (
        retained[filing.accession].provider_metadata["public_observation"]
        == raw.provider_metadata["public_observation"]
    )
    assert not bodies
    body_calls = []

    async def get(url, **kwargs):
        body_calls.append(url)
        return Response(
            200,
            content=f"<html><p>2015 correspondence: {url}.</p></html>".encode(),
            headers={"content-type": "text/html"},
        )

    import asyncio

    fetched = {}
    for item in second.filings:
        body = asyncio.run(
            SecCompanyFactsSource.get_primary_filing(
                SimpleNamespace(
                    client=SimpleNamespace(get=get), _filing_body_maximum_response_bytes=10000
                ),
                CIK,
                item,
            )
        )
        if item.accession == filing.accession:
            if damage == "missing_body":
                continue
            if damage == "wrong_body":
                body = body.model_copy(update={"effective_at": raw.published_at})
            if damage == "corrupt_body":
                body = body.model_copy(
                    update={
                        "provider_metadata": body.provider_metadata | {"issuer_cik": "0009999999"}
                    }
                )
        fetched[item.accession] = body
    after = persist_issuer_filing_manifest(
        session, store, security, second, fetched, clock_headers=retained
    )
    assert after["complete"] is (damage is None), (after["incomplete_reason"], after["documents"])
    assert len(body_calls) == len(second.filings) == 2
    assert (
        after["clock_sources"][filing.accession]["public_observation"]
        == payload["clock_sources"][filing.accession]["public_observation"]
    )
    if damage is None:
        entry = next(e for e in after["documents"] if e["accession"] == filing.accession)
        document = session.get(Document, UUID(entry["document_id"]))
        assert document.effective_at.replace(tzinfo=UTC) == raw.effective_at
        assert "2015 correspondence" in document.normalized_text
        session.add(
            FundamentalSnapshot(
                security_id=security.id,
                as_of=second.cutoff,
                period_end=second.cutoff.date(),
                fiscal_period="source-test",
                calculation_version="source-test",
                metrics={"sec_filing_evidence_manifest": after},
                source_document_ids=[],
            )
        )
        session.flush()
        assert (
            _find_retained_scope(
                session, security, document, second.filings[1], store, second.cutoff
            )
            is not None
        )


@pytest.mark.parametrize("damage", ["missing", "hash", "naive", "future", "malformed"])
def test_retained_observation_corruption_requires_independent_older_proof(session, damage):
    filing, raw = _original()
    security = session.scalar(select(Security))
    security.cik = CIK
    store = MemoryObjectStore()
    cutoff = datetime.now(UTC)
    manifest = _resolved_manifest(_submissions(filing, raw.published_at), filing, raw, cutoff)
    headers = _clock_headers(security, manifest, cutoff)
    headers[filing.accession] = raw
    payload = persist_issuer_filing_manifest(
        session, store, security, manifest, {}, clock_headers=headers
    )
    damaged = deepcopy(payload)
    proof = damaged["clock_sources"][filing.accession]["public_observation"]
    if damage == "missing":
        damaged["clock_sources"][filing.accession].pop("public_observation")
    elif damage == "hash":
        proof["raw_sha256"] = "0" * 64
    elif damage == "naive":
        proof["verified_at"] = raw.published_at.replace(tzinfo=None).isoformat()
    elif damage == "future":
        proof["verified_at"] = (cutoff + timedelta(days=1)).isoformat()
    else:
        damaged["clock_sources"][filing.accession]["public_observation"] = []
    damaged["manifest_hash"] = issuer_filing_manifest_hash(damaged)
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=cutoff,
            period_end=cutoff.date(),
            fiscal_period="source-test",
            calculation_version="source-test",
            metrics={"sec_filing_evidence_manifest": damaged},
            source_document_ids=[],
        )
    )
    session.flush()
    later = replace(manifest, cutoff=cutoff + timedelta(seconds=1))
    rejected, _ = retained_issuer_filing_evidence(session, store, security, later)
    assert filing.accession not in rejected
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=cutoff - timedelta(seconds=1),
            period_end=cutoff.date(),
            fiscal_period="source-test",
            calculation_version="source-test",
            metrics={"sec_filing_evidence_manifest": payload},
            source_document_ids=[],
        )
    )
    session.flush()
    recovered, _ = retained_issuer_filing_evidence(session, store, security, later)
    assert recovered[filing.accession].first_seen_at == raw.first_seen_at


@pytest.mark.parametrize("unknown_sibling", [False, True])
def test_actual_ordinary_two_pass_retry_is_not_session_deferred(
    session,
    refresh,
    selected_body_refresh,
    monkeypatch,
    unknown_sibling,
):
    """Real collector/writer/retained flow, synthetic acquisition clock and body only."""
    import quant_research.adapters.sec as adapter
    import tests.test_fundamental_manifest_recovery as support

    state = selected_body_refresh
    filing, original = _original(1)
    base = datetime.now(UTC)
    observation = base + timedelta(seconds=1)
    metadata = deepcopy(original.provider_metadata)
    metadata["public_observation"].update(
        requested_at=base.isoformat(),
        verified_at=observation.isoformat(),
    )
    # This simulates a fresh authenticated HTTP delivery of the genuine bytes;
    # the separately tested retained receipt keeps its actual October10 clocks.
    raw = original.model_copy(
        update={
            "published_at": observation,
            "first_seen_at": observation,
            "retrieved_at": observation,
            "provider_metadata": metadata,
        }
    )
    refresh.security.cik = CIK
    session.commit()
    state.submissions.clear()
    state.submissions.update(_submissions(filing, base))
    initial = issuer_filing_manifest(state.submissions, CIK, base)
    state.headers = _clock_headers(refresh.security, initial, base)
    state.headers[filing.accession] = raw
    if unknown_sibling:
        recent = state.submissions["filings"]["recent"]
        for key, value in {
            "accessionNumber": state.unknown,
            "form": "UPLOAD",
            "acceptanceDateTime": (base - timedelta(days=100)).isoformat(),
            "primaryDocument": "private.pdf",
        }.items():
            recent[key].append(value)
    phase = {"cutoff": base, "persisted": base + timedelta(seconds=2)}

    class CollectorClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return phase["cutoff"]

    class DeliveryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return phase["persisted"]

    source = fundamental_assets.SecCompanyFactsSource
    header_fetch, body_fetch = source.get_filing_index_header, source.get_primary_filing

    async def delivered_header(self, cik, item):
        result = await header_fetch(self, cik, item)
        phase["cutoff"] = phase["persisted"]
        return result

    async def delivered_body(self, cik, item):
        result = await body_fetch(self, cik, item)
        phase["cutoff"] = phase["persisted"]
        return result

    monkeypatch.setattr(source, "get_filing_index_header", delivered_header)
    monkeypatch.setattr(source, "get_primary_filing", delivered_body)
    monkeypatch.setattr(fundamental_assets, "datetime", CollectorClock)
    monkeypatch.setattr(adapter, "datetime", DeliveryClock)
    monkeypatch.setattr(support, "datetime", DeliveryClock)
    first = refresh.run(bounded=True)
    checkpoint = session.scalar(
        select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc())
    )
    before = deepcopy(checkpoint.metrics["sec_filing_evidence_manifest"])
    assert before["complete"] is False
    assert before["incomplete_reason"].startswith(
        "unresolved_filings:" if unknown_sibling else "filing_public_observation_after_cutoff:"
    )
    assert first["retry_security_ids"] == [str(refresh.security.id)]
    assert first["source_fetch_failures"] == 0
    failure = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    assert failure.exception_message.startswith("filing_public_observation_after_cutoff:")
    assert state.header_calls.count(filing.accession) == 1
    assert filing.accession not in [row.accession for row in state.body_calls]
    phase.update(cutoff=base + timedelta(seconds=3), persisted=base + timedelta(seconds=4))
    second = refresh.run(bounded=True)
    latest = session.scalar(select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc()))
    after = latest.metrics["sec_filing_evidence_manifest"]
    assert after["complete"] is (not unknown_sibling)
    assert after["listed_accessions"] == ["0001084048-26-000001", filing.accession]
    assert (
        after["clock_sources"][filing.accession]["public_observation"]
        == metadata["public_observation"]
    )
    assert state.header_calls.count(filing.accession) == 1
    assert [row.accession for row in state.body_calls].count(filing.accession) == 1
    assert second["retry_security_ids"] == []
    assert second["filing_public_clock_limitations_deferred"] == 0
    assert (session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None))) is None) == (
        not unknown_sibling
    )
    document = session.get(
        Document,
        UUID(
            next(e["document_id"] for e in after["documents"] if e["accession"] == filing.accession)
        ),
    )
    assert document.effective_at.replace(tzinfo=UTC) == original.effective_at
    assert checkpoint.metrics["sec_filing_evidence_manifest"] == before
