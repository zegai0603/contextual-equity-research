"""Authentic issuer source join; this fixture does not claim financial approval."""

import gzip
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import Date, DateTime, Numeric, Uuid, select

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import (
    Candidate,
    Document,
    EvidenceItem,
    FundamentalSnapshot,
    MarketEvent,
    ModelRun,
    Security,
    Source,
)
from quant_research.domain.source_schemas import ExtractedEvent
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.services.pipeline_documents import NORMALIZATION_PROOF_METADATA_KEY
from quant_research.services.sec_event_terms import (
    _corroborated_period_terms,
    period_corroboration_is_current,
    resolved_event_model_run,
)
from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

FIXTURE = json.loads(
    gzip.decompress(
        (Path(__file__).parent / "fixtures/events/yelp-linked-period.json.gz").read_bytes()
    )
)


def _clone(model, values):
    result = {}
    for column in model.__table__.columns:
        if column.key not in values:
            continue
        value = values[column.key]
        if value is not None:
            if isinstance(column.type, Numeric):
                value = Decimal(value)
            elif isinstance(column.type, DateTime):
                value = datetime.fromisoformat(value)
            elif isinstance(column.type, Date):
                value = date.fromisoformat(value)
            elif isinstance(column.type, Uuid):
                value = UUID(value)
        result[column.key] = value
    return model(**result)


def _setup(session):
    data = json.loads(json.dumps(FIXTURE))
    session.add_all(_clone(Source, item) for item in data["sources"])
    security = _clone(Security, data["security"])
    fund = _clone(FundamentalSnapshot, data["fundamentals"])
    run = _clone(ModelRun, data["event_model_run"])
    candidate = _clone(Candidate, data["candidate"])
    session.add_all([security, fund, run, candidate, _clone(MarketEvent, data["market_event"])])
    documents = [_clone(Document, item) for item in data["documents"]]
    session.add_all(documents)
    session.flush()
    event = next(item for item in documents if item.provider_id == "0001345016-26-000059")
    periodic = next(item for item in documents if item.provider_id == "0001345016-26-000066")
    return security, fund, run, candidate, event, periodic


def _change_source_text(document, old, new):
    """Adverse semantic controls; only the authentic unmodified fixture is positive."""
    assert old in document.normalized_text
    document.normalized_text = document.normalized_text.replace(old, new)
    document.normalized_text_sha256 = sha256(document.normalized_text.encode()).hexdigest()
    proof = document.provider_metadata[NORMALIZATION_PROOF_METADATA_KEY]
    document.provider_metadata = document.provider_metadata | {
        NORMALIZATION_PROOF_METADATA_KEY: proof
        | {
            "normalized_text_sha256": document.normalized_text_sha256,
        }
    }


def test_real_earnings_cash_and_later_periodic_shares_are_bound_and_reproduced(session):
    security, fund, origin, candidate, event, periodic = _setup(session)
    now = datetime.fromisoformat(FIXTURE["as_of"])
    with use_clock(SimulationClock(now)):
        resolved = resolved_event_model_run(
            session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
        )
        assert resolved.id != origin.id
        terms = ExtractedEvent.model_validate(resolved.response_payload).underwriting_terms
        assert terms.repurchase_cash.value == 174_000_000
        assert terms.repurchased_shares.value == 7_097_439
        assert terms.repurchase_period_end == date(2026, 6, 30)
        assert terms.effective_date is None
        proof = resolved.request_payload["period_corroboration"]
        assert proof["event_document_id"] == str(event.id)
        assert proof["periodic_document_id"] == str(periodic.id)
        assert proof["original_cash"]["value"] == "174000000"
        assert proof["source_clocks"][str(event.id)]["published_at"] == "2026-08-06T20:06:59+00:00"
        assert (now - event.published_at.replace(tzinfo=now.tzinfo)).days == 65
        assert event.first_seen_at.date() == date(2026, 10, 11)
        assert period_corroboration_is_current(
            session,
            resolved,
            security,
            fund,
            candidate=candidate,
            as_of=datetime.fromisoformat(FIXTURE["as_of"]),
        )
        count = len(list(session.scalars(select(EvidenceItem))))
        assert (
            resolved_event_model_run(
                session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
            ).id
            == resolved.id
        )
        assert len(list(session.scalars(select(EvidenceItem)))) == count
        assert count == 3
        # The manifest/source invariant is replayed after publication, not trusted by hash.
        periodic.retrieved_at = now + timedelta(seconds=1)
        assert not period_corroboration_is_current(
            session,
            resolved,
            security,
            fund,
            candidate=candidate,
            as_of=datetime.fromisoformat(FIXTURE["as_of"]),
        )


@pytest.mark.parametrize(
    "defect",
    [
        "issuer",
        "cash",
        "quarter",
        "currency",
        "raw_hash",
        "event_future",
        "periodic_future",
        "manifest_missing",
        "manifest_stale",
        "manifest_hash",
        "cash_not_captured",
        "shares_not_captured",
        "untrusted_event",
        "original_quarter_terms",
        "original_point_date",
    ],
)
def test_no_join_for_missing_conflicting_or_future_evidence(session, defect):
    security, fund, origin, candidate, event, periodic = _setup(session)
    now = datetime.fromisoformat(FIXTURE["as_of"])
    if defect == "issuer":
        _change_source_text(
            event, "Yelp Inc. (the “Company”) announced", "Other Inc. (the “Company”) announced"
        )
    elif defect == "cash":
        _change_source_text(event, "(174,000)", "(175,000)")
    elif defect == "quarter":
        _change_source_text(event, "Six Months Ended June 30,", "Three Months Ended June 30,")
    elif defect == "currency":
        _change_source_text(event, "(In thousands)", "(In euros thousands)")
    elif defect == "raw_hash":
        event.sha256 = "0" * 64
    elif defect.endswith("_future"):
        (event if defect == "event_future" else periodic).retrieved_at = now + timedelta(seconds=1)
    elif defect.startswith("manifest"):
        manifest = fund.metrics["sec_filing_evidence_manifest"]
        if defect == "manifest_missing":
            manifest["complete"] = False
        elif defect == "manifest_stale":
            manifest["cutoff"] = (now - timedelta(hours=3)).isoformat()
        manifest["manifest_hash"] = (
            "0" * 64 if defect == "manifest_hash" else issuer_filing_manifest_hash(manifest)
        )
    elif defect == "cash_not_captured":
        fund.metrics["cash"]["end"] = "2026-03-31"
    elif defect == "shares_not_captured":
        fund.metrics["share_basis"]["share_period_end"] = "2026-03-31"
    elif defect == "untrusted_event":
        event.provider_metadata = event.provider_metadata | {
            "authenticated_origin": "https://example.com"
        }
    extracted = ExtractedEvent.model_validate(origin.response_payload)
    if defect in {"original_quarter_terms", "original_point_date"}:
        parsed = DeterministicModelProvider()._underwriting_terms(
            periodic.normalized_text, issuer=security.name
        )
        changes = (
            {
                "repurchase_cash": parsed.repurchase_cash.model_copy(
                    update={"value": Decimal(50_000_000)}
                )
            }
            if defect == "original_quarter_terms"
            else {"effective_date": date(2026, 6, 30)}
        )
        extracted = extracted.model_copy(
            update={"underwriting_terms": parsed.model_copy(update=changes)}
        )
    with use_clock(SimulationClock(now)):
        assert resolved_event_model_run(session, candidate, origin, extracted).id == origin.id


def test_removing_join_proof_or_mutating_bound_terms_fails_readback(session):
    security, fund, origin, candidate, _, _ = _setup(session)
    with use_clock(SimulationClock(datetime.fromisoformat(FIXTURE["as_of"]))):
        resolved = resolved_event_model_run(
            session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
        )
        assert period_corroboration_is_current(
            session,
            resolved,
            security,
            fund,
            candidate=candidate,
            as_of=datetime.fromisoformat(FIXTURE["as_of"]),
        )
        request = resolved.request_payload
        resolved.request_payload = {k: v for k, v in request.items() if k != "period_corroboration"}
        assert not period_corroboration_is_current(
            session,
            resolved,
            security,
            fund,
            candidate=candidate,
            as_of=datetime.fromisoformat(FIXTURE["as_of"]),
        )
        resolved.input_hash = sha256(
            json.dumps(
                [resolved.request_payload, resolved.response_payload], sort_keys=True
            ).encode()
        ).hexdigest()
        assert not period_corroboration_is_current(
            session,
            resolved,
            security,
            fund,
            candidate=candidate,
            as_of=datetime.fromisoformat(FIXTURE["as_of"]),
        )
        resolved.request_payload = request
        resolved.response_payload = resolved.response_payload | {"underwriting_terms": {}}
        assert not period_corroboration_is_current(
            session,
            resolved,
            security,
            fund,
            candidate=candidate,
            as_of=datetime.fromisoformat(FIXTURE["as_of"]),
        )


def test_current_wall_clock_does_not_supply_future_knowledge_to_earlier_cutoff(session):
    security, fund, origin, candidate, event, _ = _setup(session)
    now = datetime.fromisoformat(FIXTURE["as_of"])
    earlier = event.first_seen_at.replace(tzinfo=now.tzinfo) - timedelta(seconds=1)
    with use_clock(SimulationClock(now)):
        extracted = ExtractedEvent.model_validate(origin.response_payload)
        assert (
            resolved_event_model_run(session, candidate, origin, extracted, as_of=earlier).id
            == origin.id
        )
        resolved = resolved_event_model_run(session, candidate, origin, extracted, as_of=now)
        assert resolved.id != origin.id
        assert not period_corroboration_is_current(
            session, resolved, security, fund, candidate=candidate, as_of=earlier
        )


@pytest.mark.parametrize("conflict", ["quarter_cash", "point_date", "different_origin"])
def test_rehashed_join_receipt_still_reproduces_original_event_binding(session, conflict):
    security, fund, origin, candidate, _, _ = _setup(session)
    now = datetime.fromisoformat(FIXTURE["as_of"])
    with use_clock(SimulationClock(now)):
        resolved = resolved_event_model_run(
            session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
        )
        if conflict == "different_origin":
            resolved.request_payload = resolved.request_payload | {
                "source_event_model_run_id": str(resolved.id)
            }
        else:
            terms = json.loads(json.dumps(resolved.response_payload["underwriting_terms"]))
            if conflict == "quarter_cash":
                terms["repurchase_cash"]["value"] = "50000000"
            else:
                terms["effective_date"] = "2026-06-30"
            origin.response_payload = origin.response_payload | {"underwriting_terms": terms}
        resolved.input_hash = sha256(
            json.dumps(
                [resolved.request_payload, resolved.response_payload], sort_keys=True
            ).encode()
        ).hexdigest()
        assert not period_corroboration_is_current(
            session, resolved, security, fund, candidate=candidate, as_of=now
        )


@pytest.mark.parametrize("earlier_periodic", [False, True])
def test_shared_announcement_grammar_and_current_knowledge_join(session, earlier_periodic):
    """Controlled grammar/clock permutations; actual original clocks are tested above."""
    security, fund, origin, candidate, event, periodic = _setup(session)
    now = datetime.fromisoformat(FIXTURE["as_of"])
    _change_source_text(
        event,
        "announced its financial results",
        "issued a press release announcing its financial results",
    )
    if earlier_periodic:
        event.published_at = periodic.published_at.replace(tzinfo=now.tzinfo) + timedelta(minutes=5)
        event.provider_metadata = event.provider_metadata | {
            key: event.published_at.isoformat()
            for key in ("header_accepted_at", "public_available_at")
        }
    with use_clock(SimulationClock(now)):
        resolved = resolved_event_model_run(
            session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
        )
        assert resolved.id != origin.id
        assert period_corroboration_is_current(
            session, resolved, security, fund, candidate=candidate, as_of=now
        )
        # Removing and rehashing cannot discard a cross-accession proof in either chronology.
        resolved.request_payload = {
            key: value
            for key, value in resolved.request_payload.items()
            if key != "period_corroboration"
        }
        resolved.input_hash = sha256(
            json.dumps(
                [resolved.request_payload, resolved.response_payload], sort_keys=True
            ).encode()
        ).hexdigest()
        assert not period_corroboration_is_current(
            session, resolved, security, fund, candidate=candidate, as_of=now
        )


@pytest.mark.parametrize("statements", ["fiscal_only", "mixed_same_period", "mixed_conflicting"])
def test_fiscal_quarter_discovery_does_not_supply_h1_financial_join(session, statements):
    security, fund, origin, candidate, event, _ = _setup(session)
    now = datetime.fromisoformat(FIXTURE["as_of"])
    with use_clock(SimulationClock(now)):
        resolved = resolved_event_model_run(
            session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
        )
        assert period_corroboration_is_current(
            session, resolved, security, fund, candidate=candidate, as_of=now
        )
        if statements == "fiscal_only":
            _change_source_text(event, "second quarter ended", "fiscal quarter ended")
        else:
            end = "March 31" if statements == "mixed_conflicting" else "June 30"
            _change_source_text(
                event,
                "Item 9.01",
                "Yelp Inc. (the “Company”) announced its financial results for the "
                f"fiscal quarter ended {end}, 2026.\nItem 9.01",
            )
        # Source-bound semantic control: even self-consistent normalization cannot grant H1 scope.
        assert _corroborated_period_terms(session, security, event, fund, now) is None
        assert not period_corroboration_is_current(
            session, resolved, security, fund, candidate=candidate, as_of=now
        )
