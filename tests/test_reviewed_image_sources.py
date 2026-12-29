"""Reviewed primary images pass the ordinary writer and immutable claims readback."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from functools import partial
from hashlib import sha256
from uuid import UUID

import pytest
from sqlalchemy import select

from quant_research.adapters.sec import SecIssuerFiling, SecIssuerFilingManifest
from quant_research.db.models import Document, FundamentalSnapshot, Security
from quant_research.processing.normalize import normalize_document
from quant_research.processing.reviewed_images import (
    IMAGE_INTERPRETATION_METADATA_KEY,
    ReviewedImageDependency,
)
from quant_research.services.issuer_financial_sources import retained_source_raw
from quant_research.services.pipeline_documents import (
    DocumentIngestor,
    has_current_normalization_proof,
)
from quant_research.services.reviewed_image_sources import (
    authenticated_image_source,
    retained_image_dependency,
)
from quant_research.services.sec_filing_evidence import (
    filing_source_document_ids,
    manifest_entry_authentication_failure,
    persist_issuer_filing_manifest,
    persist_supplementary_filing,
)
from quant_research.services.sec_obligation_resolution import authenticate_reserve_originals
from quant_research.storage import MemoryObjectStore
from tests.test_fundamental_manifest_recovery import refresh, selected_body_refresh  # noqa: F401
from tests.test_reviewed_image_filings import (
    ADDITIONAL_FILINGS,
    NOTICE_FILINGS,
    additional_originals,
    notice_originals,
    originals,
    second_originals,
)


def packet(
    session, factory=originals, *, store=None, legacy=False, observed_at=None, with_clocks=False
):
    original, submission = factory()
    original = original.model_copy(
        update={
            "provider_metadata": original.provider_metadata
            | {
                "primary_document_resolved": True,
                "header_accepted_at": original.published_at.isoformat(),
            }
        }
    )
    store = store or MemoryObjectStore()
    if legacy:
        previous = DocumentIngestor(session, store).ingest(original)
        assert previous and previous.record.normalized_text == ""
    raw = persist_supplementary_filing(session, store, submission)
    complete = session.get(Document, UUID(raw.provider_metadata["supplementary_document_id"]))
    assert complete.normalized_text == ""
    dependency = ReviewedImageDependency(retained_source_raw(complete, submission.raw_bytes))
    cik = original.provider_metadata["issuer_cik"]
    security = session.scalar(select(Security).where(Security.cik == cik))
    if security is None:
        security = Security(
            ticker="SSL" if cik == "0000314590" else cik,
            name="Reviewed filing issuer",
            cik=cik,
            exchange="NYSE",
            active_from=date(1980, 1, 1),
        )
        session.add(security)
        session.flush()
    filing = SecIssuerFiling(
        original.provider_id,
        original.provider_metadata["form"],
        original.published_at,
        original.provider_metadata["primary_document"],
        api_accepted_at=original.published_at.isoformat() if with_clocks else None,
    )
    manifest = SecIssuerFilingManifest(
        security.cik,
        observed_at or original.retrieved_at,
        original.published_at,
        None,
        (filing,),
        True,
    )
    headers = None
    if with_clocks:
        from tests.test_sec_filing_evidence import _clock_headers

        headers = _clock_headers(security, manifest, manifest.cutoff)
        headers[original.provider_id] = headers[original.provider_id].model_copy(
            update={"raw_bytes": submission.raw_bytes.split(b"<DOCUMENT>", 1)[0]}
        )
    result = persist_issuer_filing_manifest(
        session,
        store,
        security,
        manifest,
        {original.provider_id: original},
        image_dependencies={original.provider_id: dependency},
        clock_headers=headers,
    )
    assert result["complete"] is True, result
    rows = {str(row.id): row for row in session.scalars(select(Document))}
    entry = result["documents"][0]
    document = rows[entry["document_id"]]
    cutoff = max(
        datetime.fromisoformat(dependency.receipt(original)["known_by"]),
        observed_at or original.retrieved_at,
    ) + timedelta(seconds=1)
    snapshot = FundamentalSnapshot(
        security_id=security.id,
        as_of=cutoff,
        calculation_version="image-fixture",
        fiscal_period="FY",
        metrics={
            "sec_filing_evidence_manifest": result,
            "supplementary_source_documents": {
                "documents": [{"document_id": str(complete.id), "source_name": "sec_edgar"}]
            },
        },
    )
    return original, dependency, store, manifest, result, rows, document, snapshot


@pytest.mark.parametrize(
    "factory",
    [
        originals,
        second_originals,
        *[partial(additional_originals, n) for n in ADDITIONAL_FILINGS],
        *[partial(notice_originals, ticker) for ticker in NOTICE_FILINGS],
    ],
)
@pytest.mark.parametrize("legacy", [False, True])
def test_ordinary_writer_retained_original_and_claims_readback(session, factory, legacy):
    original, dependency, store, manifest, result, rows, document, snapshot = packet(
        session, factory, legacy=legacy
    )
    entry = result["documents"][0]
    assert has_current_normalization_proof(document, document.sha256, document.content_type)
    assert authenticated_image_source(document, rows, snapshot.as_of)
    assert document.first_seen_at.replace(tzinfo=UTC) == original.first_seen_at
    assert document.retrieved_at.replace(tzinfo=UTC) == original.retrieved_at
    assert filing_source_document_ids(snapshot.metrics) == {
        document.id,
        UUID(dependency.submission.provider_metadata["supplementary_document_id"]),
    }
    assert (
        manifest_entry_authentication_failure(
            entry,
            document,
            accession=original.provider_id,
            form=original.provider_metadata["form"],
            primary_document=original.provider_metadata["primary_document"],
            issuer_cik=original.provider_metadata["issuer_cik"],
            accepted_at=original.published_at,
            manifest_cutoff=manifest.cutoff,
            source_documents=rows,
            decision_cutoff=snapshot.as_of,
        )
        is None
    )
    retained = retained_image_dependency(session, store, snapshot, original)
    assert retained and retained.receipt(original) == dependency.receipt(original)
    authenticate_reserve_originals(
        {
            "status": "assumed_reserve",
            "obligations": [],
            "inventory": [{"document_id": str(document.id)}],
        },
        rows,
        object_store=store,
        cutoff=snapshot.as_of,
    )
    assert (
        document.normalized_text == normalize_document(original, image_dependency=dependency).text
    )
    with pytest.raises(ValueError):
        authenticated_image_source(
            document,
            rows,
            datetime.fromisoformat(entry["image_interpretation"]["known_by"])
            - timedelta(microseconds=1),
        )


def test_identical_frames_keep_separate_reviewed_image_authority(session):
    first = packet(session)
    second = packet(session, second_originals, store=first[2])
    assert first[0].raw_bytes == second[0].raw_bytes
    assert first[6].id != second[6].id
    assert first[6].normalized_text != second[6].normalized_text
    assert (
        first[4]["documents"][0]["image_interpretation"]["complete_submission"]
        != second[4]["documents"][0]["image_interpretation"]["complete_submission"]
    )


@pytest.mark.parametrize("order", [("CSR", "IRT"), ("IRT", "CSR")])
def test_shared_merger_filing_preserves_frozen_owner_and_each_requested_scope(session, order):
    observed_at = max(notice_originals(ticker)[0].retrieved_at for ticker in order)
    first = packet(session, partial(notice_originals, order[0]), observed_at=observed_at)
    frozen_metadata = deepcopy(first[6].provider_metadata)
    second = packet(
        session, partial(notice_originals, order[1]), store=first[2], observed_at=observed_at
    )
    assert first[0].raw_bytes == second[0].raw_bytes
    assert first[6].id == second[6].id
    assert second[6].provider_metadata == frozen_metadata
    assert first[1].submission.provider_metadata["issuer_cik"] == "0000798359"
    for value in (first, second):
        original, dependency, store, manifest, result, rows, document, snapshot = value
        entry = result["documents"][0]
        assert (
            manifest_entry_authentication_failure(
                entry,
                document,
                accession=original.provider_id,
                form="425",
                primary_document=original.provider_metadata["primary_document"],
                issuer_cik=original.provider_metadata["issuer_cik"],
                accepted_at=original.published_at,
                manifest_cutoff=manifest.cutoff,
                source_documents=rows,
                decision_cutoff=snapshot.as_of,
            )
            is None
        )
        assert retained_image_dependency(session, store, snapshot, original)
        authenticate_reserve_originals(
            {
                "status": "assumed_reserve",
                "obligations": [],
                "inventory": [{"document_id": str(document.id)}],
            },
            rows,
            object_store=store,
            cutoff=snapshot.as_of,
        )
        repeated = persist_issuer_filing_manifest(
            session,
            store,
            session.get(Security, snapshot.security_id),
            manifest,
            {original.provider_id: original},
            image_dependencies={original.provider_id: dependency},
        )
        assert repeated["complete"] and repeated["documents"] == result["documents"]
    assert second[6].provider_metadata == frozen_metadata


@pytest.mark.parametrize(
    "factory",
    [originals, second_originals, *[partial(additional_originals, n) for n in ADDITIONAL_FILINGS]],
)
def test_reviewed_prior_image_receipt_reuses_authority_and_replays_current_code(
    session, monkeypatch, factory
):
    from quant_research.processing import reviewed_images
    from quant_research.services.pipeline_documents import _IMAGE_COMPATIBLE_INTERPRETATIONS

    current_contract = reviewed_images.interpretation_contract_sha256(factory()[0])
    prior_contract = _IMAGE_COMPATIBLE_INTERPRETATIONS[current_contract]
    with monkeypatch.context() as previous:
        previous.setattr(
            reviewed_images, "interpretation_contract_sha256", lambda _: prior_contract
        )
        original, dependency, store, manifest, result, rows, document, snapshot = packet(
            session, factory
        )
    metadata = deepcopy(document.provider_metadata)
    count = len(rows)
    assert has_current_normalization_proof(document, document.sha256, document.content_type)
    assert authenticated_image_source(document, rows, snapshot.as_of)
    authenticate_reserve_originals(
        {
            "status": "assumed_reserve",
            "obligations": [],
            "inventory": [{"document_id": str(document.id)}],
        },
        rows,
        object_store=store,
        cutoff=snapshot.as_of,
    )
    repeated = persist_issuer_filing_manifest(
        session,
        store,
        session.get(Security, snapshot.security_id),
        manifest,
        {original.provider_id: original},
        image_dependencies={original.provider_id: dependency},
    )
    assert repeated["complete"] and repeated["documents"] == result["documents"]
    assert document.provider_metadata == metadata
    assert len(list(session.scalars(select(Document)))) == count
    fresh = normalize_document(original, image_dependency=dependency)
    assert (
        fresh.raw.provider_metadata[IMAGE_INTERPRETATION_METADATA_KEY][
            "interpretation_contract_sha256"
        ]
        == current_contract
    )


@pytest.mark.parametrize(
    "field",
    [
        "request_sha256",
        "original_sha256",
        "complete_submission",
        "source_documents",
        "review_record_sha256",
        "reviewed_at",
        "known_by",
        "normalized_text_sha256",
        "section_offsets_sha256",
        "normalization_contract_sha256",
        "contract",
        "interpretation_contract_sha256",
    ],
)
def test_code_compatibility_never_accepts_changed_evidence_or_unknown_contract(field):
    from quant_research.services.pipeline_documents import (
        _IMAGE_COMPATIBLE_INTERPRETATIONS,
        normalization_receipt_matches,
    )

    original, submission = originals()
    current = normalize_document(original, image_dependency=ReviewedImageDependency(submission))
    reproduced = current.raw.provider_metadata[IMAGE_INTERPRETATION_METADATA_KEY]
    retained = reproduced | {
        "interpretation_contract_sha256": _IMAGE_COMPATIBLE_INTERPRETATIONS[
            reproduced["interpretation_contract_sha256"]
        ]
    }
    assert normalization_receipt_matches(retained, reproduced)
    assert not normalization_receipt_matches(reproduced, retained)
    assert not normalization_receipt_matches(retained | {field: "changed"}, reproduced)
    assert not normalization_receipt_matches(retained, reproduced | {field: ["changed"]})


@pytest.mark.parametrize("damage", ["missing", "hash", "metadata", "proof", "bytes", "future"])
def test_dependency_damage_never_authorizes_claims_absence(session, damage):
    original, dependency, store, manifest, result, rows, document, snapshot = packet(session)
    complete = rows[dependency.submission.provider_metadata["supplementary_document_id"]]
    if damage == "missing":
        del rows[str(complete.id)]
    elif damage == "hash":
        complete.sha256 = "0" * 64
    elif damage == "metadata":
        complete.provider_metadata = complete.provider_metadata | {"issuer_cik": "0000000001"}
    elif damage == "proof":
        document.provider_metadata = document.provider_metadata | {
            IMAGE_INTERPRETATION_METADATA_KEY: {}
        }
    elif damage == "future":
        complete.retrieved_at = snapshot.as_of + timedelta(days=1)
    else:
        store.objects[complete.object_key] = b"changed"
    if damage != "bytes":
        with pytest.raises(ValueError):
            authenticated_image_source(document, rows, snapshot.as_of)
    with pytest.raises((ValueError, KeyError)):
        authenticate_reserve_originals(
            {
                "status": "assumed_reserve",
                "obligations": [],
                "inventory": [{"document_id": str(document.id)}],
            },
            rows,
            object_store=store,
            cutoff=snapshot.as_of,
        )


def test_changed_interpretation_cannot_rewrite_frozen_same_text_authority(session, monkeypatch):
    from quant_research.processing import reviewed_images

    original, dependency, store, manifest, result, rows, document, snapshot = packet(session)
    before = deepcopy(document.provider_metadata)
    profile = deepcopy(reviewed_images._RECORDS[original.provider_id])
    profile["reviewed_at"] = (
        datetime.fromisoformat(profile["reviewed_at"]) + timedelta(seconds=1)
    ).isoformat()
    monkeypatch.setitem(reviewed_images._RECORDS, original.provider_id, profile)
    assert not has_current_normalization_proof(document, document.sha256, document.content_type)
    with pytest.raises(ValueError, match="migration"):
        retained_image_dependency(session, store, snapshot, original)
    ingested = DocumentIngestor(session, store).ingest_validated(
        original, lambda _: None, image_dependency=dependency
    )
    assert ingested.stored is None
    assert document.provider_metadata == before


@pytest.mark.parametrize(
    "factory", [originals, *[partial(notice_originals, ticker) for ticker in NOTICE_FILINGS]]
)
def test_ordinary_acquisition_recovers_after_free_source_transport_failure(
    session,
    monkeypatch,
    refresh,  # noqa: F811
    selected_body_refresh,  # noqa: F811
    factory,
):
    from httpx import ConnectError

    from quant_research.adapters.sec import issuer_filing_manifest
    from quant_research.db.models import DeadLetter, WorkflowRun
    from quant_research.orchestration import fundamental_assets
    from quant_research.services.research_recovery import research_session_from_context
    from tests.test_sec_filing_evidence import _clock_headers

    original, complete = factory()
    original = original.model_copy(
        update={
            "provider_metadata": original.provider_metadata
            | {
                "primary_document_resolved": True,
                "header_accepted_at": original.published_at.isoformat(),
            }
        }
    )
    state = selected_body_refresh
    refresh.security.cik, refresh.security.name, refresh.security.ticker = (
        original.provider_metadata["issuer_cik"],
        "Reviewed source issuer",
        "REVIEWED",
    )
    session.commit()
    state.submissions["cik"] = refresh.security.cik
    recent = state.submissions["filings"]["recent"]
    recent.update(
        accessionNumber=[original.provider_id, "0001205613-26-000001"],
        form=[original.provider_metadata["form"], "20-F"],
        acceptanceDateTime=[
            original.published_at.isoformat(),
            (original.published_at - timedelta(days=2)).isoformat(),
        ],
        primaryDocument=[original.provider_metadata["primary_document"], "annual.htm"],
    )
    manifest = issuer_filing_manifest(state.submissions, refresh.security.cik, state.observed)
    state.headers = _clock_headers(refresh.security, manifest, state.observed)
    state.headers[original.provider_id] = state.headers[original.provider_id].model_copy(
        update={"raw_bytes": complete.raw_bytes.split(b"<DOCUMENT>", 1)[0]}
    )
    source = fundamental_assets.SecCompanyFactsSource
    old_body, old_complete = source.get_primary_filing, source.get_indexed_filing
    attempts = {"fail": True, "complete_gets": 0}

    async def body(self, cik, filing):
        if filing.accession == original.provider_id:
            return original
        return await old_body(self, cik, filing)

    async def submission(self, filing):
        if filing.accession == original.provider_id:
            attempts["complete_gets"] += 1
            if attempts["fail"]:
                raise ConnectError("free SEC transport unavailable")
            return complete
        return await old_complete(self, filing)

    monkeypatch.setattr(source, "get_primary_filing", body)
    monkeypatch.setattr(source, "get_indexed_filing", submission)
    first = refresh.run(bounded=True)
    assert first["retry_security_ids"] == [str(refresh.security.id)]
    assert first["source_fetch_failures"] > 0
    assert not refresh.persisted_manifests[-1]["complete"]
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            status="blocked",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            metrics=first
            | {"research_session": research_session_from_context(object()).isoformat()},
        )
    )
    session.commit()
    attempts["fail"] = False
    before = attempts["complete_gets"]
    second = refresh.run(bounded=True)
    assert second["source_fetch_failures"] == 0
    assert second["retry_security_ids"] == []
    assert refresh.persisted_manifests[-1]["complete"]
    entry = next(
        row
        for row in refresh.persisted_manifests[-1]["documents"]
        if row["accession"] == original.provider_id
    )
    assert (
        entry["image_interpretation"]["complete_submission"]["raw_sha256"]
        == sha256(complete.raw_bytes).hexdigest()
    )
    assert attempts["complete_gets"] - before == 1
    assert session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None))) is None


def test_claims_absence_requires_complete_image_original_and_review_clock(session, monkeypatch):
    from quant_research.services import coverage_authentication as coverage
    from quant_research.services.sec_evidence_resolution import scan_claim_occurrences

    original, dependency, _, _, _, rows, _, snapshot = packet(session)
    security = session.get(Security, snapshot.security_id)
    calls = []

    def empty_occurrences(text, form, **kwargs):
        calls.append(form)
        return scan_claim_occurrences("", form, **kwargs)

    monkeypatch.setattr(coverage, "scan_claim_occurrences", empty_occurrences)
    before, _ = coverage.claims_coverage_screen(security, snapshot, snapshot.as_of, rows)
    assert before["unresolved_accessions"] == []
    assert calls == ["6-K"]
    assert before["coverage_status"] == "incomplete"  # This fixture has no periodic report.
    calls.clear()
    source_id = dependency.submission.provider_metadata["supplementary_document_id"]
    after, _ = coverage.claims_coverage_screen(
        security,
        snapshot,
        snapshot.as_of,
        {key: row for key, row in rows.items() if key != source_id},
    )
    assert original.provider_id in after["unresolved_accessions"]
    assert calls == []
    decision = snapshot.as_of
    snapshot.as_of = datetime.fromisoformat(dependency.receipt(original)["known_by"]) - timedelta(
        microseconds=1
    )
    early, _ = coverage.claims_coverage_screen(security, snapshot, decision, rows)
    assert original.provider_id in early["unresolved_accessions"]
    assert calls == []


@pytest.mark.parametrize("order", [("CSR", "IRT"), ("IRT", "CSR")])
def test_shared_merger_retained_header_body_pair_repeats_without_crossing_identity(session, order):
    from dataclasses import replace

    from quant_research.services.sec_filing_evidence import retained_issuer_filing_evidence

    observed = max(notice_originals(ticker)[0].retrieved_at for ticker in order)
    first = packet(
        session, partial(notice_originals, order[0]), observed_at=observed, with_clocks=True
    )
    second = packet(
        session,
        partial(notice_originals, order[1]),
        store=first[2],
        observed_at=observed,
        with_clocks=True,
    )
    original, _, store, manifest, _, _, document, snapshot = second
    session.add(snapshot)
    session.flush()
    current = replace(manifest, cutoff=snapshot.as_of + timedelta(seconds=1))
    headers, bodies = retained_issuer_filing_evidence(
        session,
        store,
        session.get(Security, snapshot.security_id),
        current,
    )
    assert original.provider_id in headers and original.provider_id not in bodies
    # Ordinary acquisition supplies the requested participant's own captured identity and clocks.
    bodies[original.provider_id] = original
    frozen_metadata = deepcopy(document.provider_metadata)
    dependency = retained_image_dependency(session, store, snapshot, original)
    assert dependency
    assert dependency.text_and_sections(original)[0] == document.normalized_text
    result = persist_issuer_filing_manifest(
        session,
        store,
        session.get(Security, snapshot.security_id),
        current,
        bodies,
        clock_headers=headers,
        image_dependencies={original.provider_id: dependency},
    )
    assert result["complete"] is True
    assert result["documents"][0]["document_id"] == str(document.id)
    assert document.provider_metadata == frozen_metadata
