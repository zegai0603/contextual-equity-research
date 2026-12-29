from copy import deepcopy
from dataclasses import replace
from datetime import UTC, timedelta
from uuid import UUID

import pytest
import respx
from sqlalchemy import event, select

from quant_research.adapters.sec import issuer_filing_manifest
from quant_research.db.models import Document, FundamentalSnapshot, Security
from quant_research.domain.source_schemas import RawDocument
from quant_research.orchestration import fundamental_assets
from quant_research.services import sec_filing_evidence
from quant_research.services.sec_filing_evidence import (
    issuer_filing_manifest_hash,
    retained_issuer_filing_evidence,
)
from tests.test_fundamental_manifest_recovery import refresh as refresh
from tests.test_fundamental_manifest_recovery import selected_body_refresh as selected_body_refresh
from tests.test_resumable_sec_acquisition import large_issuer as large_issuer
from tests.test_resumable_sec_acquisition import latest


def _checkpoint(session, prior, payload):
    snapshot = FundamentalSnapshot(
        security_id=prior.security_id,
        as_of=prior.as_of + timedelta(microseconds=1),
        period_end=prior.period_end,
        fiscal_period=prior.fiscal_period,
        calculation_version=prior.calculation_version,
        metrics=prior.metrics | {"sec_filing_evidence_manifest": payload},
        source_document_ids=prior.source_document_ids,
    )
    session.add(snapshot)
    session.flush()
    return snapshot


def _current(session, refresh, state):
    return issuer_filing_manifest(
        state.submissions,
        refresh.security.cik,
        latest(session).as_of + timedelta(seconds=1),
        max_filings=None,
    )


@pytest.mark.parametrize(
    "interruption",
    [
        "empty",
        "partial",
        "invalid",
        "malformed",
        "malformed_accession",
        "malformed_header_key",
        "malformed_release_index_key",
    ],
)
def test_history_closes_remaining_acquisition_after_newer_checkpoint(
    session, refresh, large_issuer, monkeypatch, interruption
):
    state = large_issuer
    refresh.run(bounded=True)
    prior = latest(session)
    saved = deepcopy(prior.metrics["sec_filing_evidence_manifest"])
    if interruption in {"empty", "partial"}:
        # Interrupt the ordinary next refresh before, or during, retained reads.
        source = fundamental_assets.SecCompanyFactsSource
        facts = source.get_companyfacts
        expired = False
        reads = 0
        get = state.store.get_immutable

        async def acquire(self, cik):
            nonlocal expired
            result = await facts(self, cik)
            expired = interruption == "empty"
            return result

        def read(key):
            nonlocal reads, expired
            value = get(key)
            reads += 1
            if reads == 2:
                expired = True
            return value

        with monkeypatch.context() as changed:
            changed.setattr(source, "get_companyfacts", acquire)
            changed.setattr(state.store, "get_immutable", read)
            changed.setattr(fundamental_assets, "monotonic", lambda: 750 if expired else 0)
            changed.setattr(sec_filing_evidence, "monotonic", lambda: 750 if expired else 0)
            refresh.run(force=True, bounded=True)
        newer = latest(session).metrics["sec_filing_evidence_manifest"]
        assert newer["complete"] is False
        assert newer["listed_accessions"] == saved["listed_accessions"]
        assert sum(row["status"] == "persisted" for row in newer["documents"]) == (
            0 if interruption == "empty" else 1
        )
        assert len(state.header_calls) == len(state.body_calls) == 100
    else:
        payload = saved | {"manifest_hash": "invalid"}
        if interruption == "malformed":
            payload = saved | {"documents": None}
            payload["manifest_hash"] = issuer_filing_manifest_hash(payload)
        elif interruption == "malformed_accession":
            payload["documents"][0]["accession"] = []
            payload["manifest_hash"] = issuer_filing_manifest_hash(payload)
        elif interruption in {"malformed_header_key", "malformed_release_index_key"}:
            from botocore.exceptions import ParamValidationError

            first = payload["documents"][0]["accession"]
            if interruption == "malformed_header_key":
                payload["clock_sources"][first]["object_key"] = []
            else:
                payload["clock_sources"][first]["public_release_index"] = {"object_key": []}
            payload["manifest_hash"] = issuer_filing_manifest_hash(payload)
            get = state.store.get_immutable

            def sdk_read(key):
                if not isinstance(key, str):
                    raise ParamValidationError(report="invalid object Key type")
                return get(key)

            monkeypatch.setattr(state.store, "get_immutable", sdk_read)
        _checkpoint(session, prior, payload)
    refresh.run(force=True, bounded=True)
    final = latest(session).metrics["sec_filing_evidence_manifest"]
    assert final["complete"] is True
    assert len(final["clock_sources"]) == len(final["documents"]) == 115
    assert len(state.header_calls) == len(state.body_calls) == 115


def test_newer_selected_header_and_body_are_not_overwritten_or_old_objects_read(
    session, refresh, large_issuer, monkeypatch
):
    state = large_issuer
    refresh.run(bounded=True)
    manifest = _current(session, refresh, state)
    headers, bodies = retained_issuer_filing_evidence(
        session, state.store, refresh.security, manifest
    )
    selected = next(iter(bodies))
    header, body = headers[selected], bodies[selected]
    assert isinstance(header, RawDocument) and isinstance(body, RawDocument)
    old = latest(session).metrics["sec_filing_evidence_manifest"]
    forbidden_keys = {
        old["clock_sources"][selected]["object_key"],
        next(row["object_key"] for row in old["documents"] if row["accession"] == selected),
    }
    get = state.store.get_immutable

    def read(key):
        assert key not in forbidden_keys
        return get(key)

    monkeypatch.setattr(state.store, "get_immutable", read)
    retained_issuer_filing_evidence(
        session, state.store, refresh.security, manifest, headers=headers, bodies=bodies
    )
    assert headers[selected] is header and bodies[selected] is body


def test_history_preserves_specific_source_observation_clocks(session, refresh, large_issuer):
    state = large_issuer
    refresh.run(bounded=True)
    prior = latest(session)
    payload = deepcopy(prior.metrics["sec_filing_evidence_manifest"])
    selected = payload["documents"][0]["accession"]
    payload["documents"] = [row for row in payload["documents"] if row["accession"] == selected]
    payload["clock_sources"] = {selected: payload["clock_sources"][selected]}
    payload["manifest_hash"] = issuer_filing_manifest_hash(payload)
    newer = _checkpoint(session, prior, payload)
    headers, bodies = retained_issuer_filing_evidence(
        session, state.store, refresh.security, _current(session, refresh, state)
    )
    assert headers[selected].first_seen_at == newer.as_of.replace(tzinfo=UTC)
    other = next(accession for accession in bodies if accession != selected)
    assert headers[other].first_seen_at == prior.as_of.replace(tzinfo=UTC)
    assert bodies[selected].first_seen_at < newer.as_of.replace(tzinfo=UTC)
    assert bodies[selected].retrieved_at < newer.as_of.replace(tzinfo=UTC)


def test_deadline_between_header_and_body_does_not_start_body_read(
    session, refresh, large_issuer, monkeypatch
):
    state = large_issuer
    refresh.run(bounded=True)
    reads = []
    get = state.store.get_immutable

    def read(key):
        reads.append(key)
        return get(key)

    monkeypatch.setattr(state.store, "get_immutable", read)
    monkeypatch.setattr(sec_filing_evidence, "monotonic", lambda: 750 if reads else 0)
    headers, bodies = retained_issuer_filing_evidence(
        session, state.store, refresh.security, _current(session, refresh, state), deadline=750
    )
    assert len(reads) == len(headers) == 1 and not bodies


def test_history_query_projects_manifest_streams_and_closes_after_satisfaction(
    session, refresh, large_issuer, monkeypatch
):
    state = large_issuer
    refresh.run(bounded=True)
    prior = latest(session)
    payload = deepcopy(prior.metrics["sec_filing_evidence_manifest"])
    _checkpoint(session, prior, payload)
    observed_queries = []

    def query(conn, cursor, statement, parameters, context, executemany):
        if "FROM fundamental_snapshots" in statement:
            observed_queries.append((statement, context.execution_options))

    event.listen(session.get_bind(), "before_cursor_execute", query)
    try:
        manifest = _current(session, refresh, state)
        # Select exactly the already-acquired current requirements.
        manifest = replace(
            manifest,
            filings=manifest.filings[:100],
            clock_candidates=manifest.clock_candidates[:100],
        )
        get = state.store.get_immutable
        reads = []
        monkeypatch.setattr(state.store, "get_immutable", lambda key: reads.append(key) or get(key))
        headers, bodies = retained_issuer_filing_evidence(
            session, state.store, refresh.security, manifest
        )
        assert len(headers) == len(bodies) == 100 and len(reads) == 200
        statement, options = next(row for row in observed_queries if row[1].get("yield_per") == 1)
        assert "fundamental_snapshots.as_of" in statement
        assert "fundamental_snapshots.source_document_ids" not in statement
        assert "fundamental_snapshots.id DESC" in statement
        # The stream is closed: ordinary subsequent DB work remains usable.
        assert session.scalar(select(Security.id).where(Security.id == refresh.security.id))
    finally:
        event.remove(session.get_bind(), "before_cursor_execute", query)


def test_existing_header_cannot_authenticate_older_body_at_a_different_clock(
    session, refresh, large_issuer
):
    state = large_issuer
    refresh.run(bounded=True)
    current = _current(session, refresh, state)
    selected = current.filings[0].accession
    header = state.headers[selected]
    header = header.model_copy(update={"effective_at": header.effective_at + timedelta(seconds=1)})
    headers, bodies = retained_issuer_filing_evidence(
        session, state.store, refresh.security, current, headers={selected: header}
    )
    assert headers[selected] is header and selected not in bodies
    assert len(bodies) == 99


@pytest.mark.parametrize(
    "change",
    ["issuer", "security", "manifest_hash", "header_url", "body_url", "body_hash", "future"],
)
def test_only_invalid_eligible_history_cannot_create_coverage(
    session, refresh, large_issuer, change
):
    state = large_issuer
    refresh.run(bounded=True)
    prior = latest(session)
    target = Security(
        ticker="OTHER",
        name="Synthetic isolated issuer",
        cik=refresh.security.cik,
        exchange=refresh.security.exchange,
        active_from=refresh.security.active_from,
    )
    session.add(target)
    session.flush()
    saved = deepcopy(prior.metrics["sec_filing_evidence_manifest"])
    saved["issuer_security_id"] = str(target.id)
    first = saved["documents"][0]
    accession = first["accession"]
    if change == "issuer":
        saved["issuer_cik"] = "0000999999"
    elif change == "security":
        saved["issuer_security_id"] = str(refresh.security.id)
    elif change == "header_url":
        saved["clock_sources"][accession]["source_url"] = "https://evil.example/index"
    elif change == "body_url":
        first["fetch_provenance"]["canonical_url"] = "https://evil.example/body"
    elif change == "body_hash":
        first["sha256"] = "0" * 64
    saved["manifest_hash"] = issuer_filing_manifest_hash(saved)
    if change == "manifest_hash":
        saved["manifest_hash"] = "invalid"
    snapshot = FundamentalSnapshot(
        security_id=target.id,
        as_of=prior.as_of + timedelta(seconds=3 if change == "future" else 0),
        period_end=prior.period_end,
        fiscal_period=prior.fiscal_period,
        calculation_version=prior.calculation_version,
        metrics={"sec_filing_evidence_manifest": saved},
        source_document_ids=prior.source_document_ids,
    )
    session.add(snapshot)
    session.flush()
    current = issuer_filing_manifest(
        state.submissions, target.cik, prior.as_of + timedelta(seconds=1), max_filings=None
    )
    headers, bodies = retained_issuer_filing_evidence(session, state.store, target, current)
    assert accession not in bodies
    if change in {"issuer", "security", "manifest_hash", "header_url", "future"}:
        assert accession not in headers
    else:
        assert accession in headers


def test_750_source_start_deadline_keeps_later_issuer_queued(session, refresh, monkeypatch):
    first = refresh.security
    other = Security(
        ticker="ZZZ",
        name="Deferred issuer",
        cik="0000123457",
        exchange=first.exchange,
        sector=first.sector,
        active_from=first.active_from,
        avg_daily_dollar_volume=first.avg_daily_dollar_volume,
        last_price=first.last_price,
        eligibility_price=first.eligibility_price,
        eligibility_price_as_of=first.eligibility_price_as_of,
        market_data_as_of=first.market_data_as_of,
    )
    session.add(other)
    session.commit()
    acquire = fundamental_assets.SecCompanyFactsSource.get_companyfacts
    expired = False

    async def facts(self, cik):
        nonlocal expired
        value = await acquire(self, cik)
        expired = True
        return value

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_companyfacts", facts)
    monkeypatch.setattr(fundamental_assets, "monotonic", lambda: 750 if expired else 0)
    result = refresh.run(bounded=True)
    assert refresh.facts_calls == result["facts"] == 1
    assert result["remaining_security_ids"] == [str(other.id)]
    assert str(other.id) not in result["completed_security_ids"]
    assert (
        session.scalar(
            select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == other.id)
        )
        is None
    )
    assert result["backlog_remaining"] is True


@pytest.mark.parametrize(
    "change",
    [
        "future_first_seen",
        "future_retrieved",
        "inverted",
        "before_public",
        "wrong_effective",
    ],
)
def test_retained_body_requires_original_ordered_source_clocks(
    session, refresh, large_issuer, change
):
    state = large_issuer
    refresh.run(bounded=True)
    current = _current(session, refresh, state)
    first = latest(session).metrics["sec_filing_evidence_manifest"]["documents"][0]
    doc = session.get(Document, UUID(first["document_id"]))
    if change == "future_first_seen":
        doc.first_seen_at = current.cutoff + timedelta(seconds=1)
        doc.retrieved_at = current.cutoff + timedelta(seconds=2)
    elif change == "future_retrieved":
        doc.retrieved_at = current.cutoff + timedelta(seconds=1)
    elif change == "inverted":
        doc.retrieved_at = doc.first_seen_at - timedelta(seconds=1)
    elif change == "before_public":
        doc.first_seen_at = doc.published_at - timedelta(seconds=1)
    elif change == "wrong_effective":
        doc.effective_at += timedelta(seconds=1)
    session.flush()
    headers, bodies = retained_issuer_filing_evidence(
        session, state.store, refresh.security, current
    )
    assert first["accession"] in headers and first["accession"] not in bodies
    assert len(bodies) == 99


def test_receipt_observation_before_release_cannot_create_header_proof(
    session, refresh, large_issuer
):
    state = large_issuer
    refresh.run(bounded=True)
    prior = latest(session)
    saved = deepcopy(prior.metrics["sec_filing_evidence_manifest"])
    target = Security(
        ticker="EARLY",
        name="Synthetic early receipt",
        cik=refresh.security.cik,
        exchange=refresh.security.exchange,
        active_from=refresh.security.active_from,
    )
    session.add(target)
    session.flush()
    saved["issuer_security_id"] = str(target.id)
    saved["manifest_hash"] = issuer_filing_manifest_hash(saved)
    first = saved["documents"][0]
    snapshot = FundamentalSnapshot(
        security_id=target.id,
        as_of=state.headers[first["accession"]].published_at - timedelta(seconds=1),
        fiscal_period=prior.fiscal_period,
        calculation_version=prior.calculation_version,
        metrics={"sec_filing_evidence_manifest": saved},
    )
    session.add(snapshot)
    session.flush()
    current = issuer_filing_manifest(state.submissions, target.cik, prior.as_of, max_filings=None)
    headers, bodies = retained_issuer_filing_evidence(session, state.store, target, current)
    assert not headers and not bodies


@pytest.mark.parametrize("cofiler", [False, True])
@respx.mock
async def test_retained_delivery_variant_keeps_original_body_and_source_clocks(session, cofiler):
    from tests.test_sec_filing_evidence import _clock_headers, _cofiler_scope_case, _delivery_case

    if cofiler:
        security, current, doc, store, payload, _, _, _, _ = await _cofiler_scope_case(session)
    else:
        security, current, doc, store, _, _, _, _, fetched = await _delivery_case(session)
        current = replace(current, cutoff=current.cutoff + timedelta(hours=2))
        payload = sec_filing_evidence.persist_issuer_filing_manifest(
            session,
            store,
            security,
            current,
            fetched,
            clock_headers=_clock_headers(security, current, current.cutoff),
        )
    assert payload["complete"] is True
    assert payload["documents"][0].get("delivery_variation")
    checkpoint = FundamentalSnapshot(
        security_id=security.id,
        as_of=current.cutoff,
        fiscal_period="fixture",
        calculation_version="delivery-control",
        metrics={"sec_filing_evidence_manifest": payload},
    )
    session.add(checkpoint)
    session.flush()
    _, bodies = retained_issuer_filing_evidence(session, store, security, current)
    body = bodies[doc.provider_id]
    assert body.raw_bytes == store.get_immutable(doc.object_key)
    assert body.first_seen_at == doc.first_seen_at.replace(tzinfo=UTC)
    assert body.retrieved_at == doc.retrieved_at.replace(tzinfo=UTC)
    assert body.effective_at == doc.effective_at.replace(tzinfo=UTC)
