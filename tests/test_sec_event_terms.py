from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import Document, EvidenceItem, MarketEvent, ModelRun, Security
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import ExtractedEvent
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.processing.validate import claim_numeric_attribution_issue
from quant_research.services.event_underwriting import (
    _model_run_terms,
    _require_term_evidence,
    event_underwritten_research_assumptions,
)
from quant_research.services.pipeline import ResearchPipeline
from quant_research.services.pipeline_documents import DocumentIngestor
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.sec_event_terms import (
    merger_agreement_dates,
    referenced_event_filings,
    resolved_event_model_run,
)
from quant_research.storage import MemoryObjectStore
from tests.event_candidate_support import event_candidate
from tests.test_event_underwriting import _candidate, _raw_document
from tests.trade_ready_support import _fixture_store

DISCLOSURES = json.loads(
    (Path(__file__).parent / "fixtures/events/payo-merger-disclosures.json").read_text()
)


def test_primary_merger_disclosure_retains_financial_incidence_and_bounded_timing() -> None:
    text = DISCLOSURES["original_excerpt"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer="Payoneer Global Inc.")
    assert terms.cash_consideration_per_share is not None
    assert terms.cash_consideration_per_share.value == Decimal("7.40")
    assert terms.cash_consideration_per_share.recipient == "issuer_shareholders"
    assert terms.termination_fee is not None
    assert terms.termination_fee.value == Decimal("89000000")
    assert terms.termination_fee.payer == "issuer_target"
    assert terms.termination_fee.conditions
    assert terms.close_date is None
    assert terms.close_window_end == date(2027, 9, 12)
    for span in (
        terms.cash_consideration_per_share.evidence,
        terms.termination_fee.evidence,
        terms.close_window_end_evidence,
        *terms.conditions,
    ):
        assert span is not None and text[span.start : span.end] == span.text
    assert (
        DeterministicModelProvider()
        ._underwriting_terms(text, issuer="Neon Maple Parent Inc.")
        .cash_consideration_per_share
        is None
    )

    unextended = text.replace(
        ", subject to an extension for three months "
        "in order to obtain required regulatory approvals",
        "",
    )
    no_extension_terms = DeterministicModelProvider()._underwriting_terms(
        unextended, issuer="Payoneer Global Inc."
    )
    assert no_extension_terms.close_window_end == date(2027, 6, 12)


@pytest.mark.parametrize("issuer", ["Payoneer Global Inc.", "Generic Target Corp."])
def test_supplement_keeps_event_but_not_adviser_revenue_or_form_number(issuer: str) -> None:
    text = (DISCLOSURES["update_excerpt"] + "\n" + DISCLOSURES["attribution_excerpt"]).replace(
        "Payoneer Global Inc.", issuer
    )
    claims = DeterministicModelProvider()._claims(text, issuer)
    assert claims
    assert any("Merger" in claim.evidence.text for claim in claims)
    assert all(claim.value is None for claim in claims)
    assert all(claim.metric != "revenue" for claim in claims)
    assert "revenue" not in DeterministicModelProvider()._drivers(text, issuer)
    assert claim_numeric_attribution_issue(DISCLOSURES["attribution_excerpt"], issuer, "revenue")


@pytest.mark.parametrize(
    "text",
    [
        "Payoneer’s revenue increased to $100 million.",
        "The Company’s revenue increased to $100 million.",
        "Revenue | 100 | 90",
        "Revenue for Payoneer Global Inc. was $100 million.",
        "Reports More Than US$180 Million in Revenue for June-August Period",
        "Revenue for the Second Quarter was $100 million.",
        "Revenue for Fiscal Year 2026 was $100 million.",
    ],
)
def test_issuer_names_aliases_and_consolidated_rows_remain_usable(text: str) -> None:
    assert claim_numeric_attribution_issue(text, "Payoneer Global Inc.", "revenue") is None


def test_referenced_original_selection_uses_issuer_dates_and_cutoff() -> None:
    submissions = {
        "cik": "1845815",
        "filings": {
            "recent": {
                "accessionNumber": [
                    "0000950103-26-008945",
                    "0000950103-26-012001",
                    "0000950103-26-012002",
                ],
                "form": ["8-K", "DEF14A", "8-K"],
                "filingDate": ["2026-06-15", "2026-08-11", "2026-07-01"],
                "acceptanceDateTime": [
                    "2026-06-15T12:00:00Z",
                    "2026-08-11T12:00:00Z",
                    "2026-07-01T12:00:00Z",
                ],
                "primaryDocument": ["original.htm", "proxy.htm", "unrelated.htm"],
            }
        },
    }
    assert merger_agreement_dates(DISCLOSURES["update_excerpt"]) == {date(2026, 6, 12)}
    args = (
        submissions,
        "1845815",
        datetime(2026, 9, 9, tzinfo=UTC),
        [DISCLOSURES["update_excerpt"]],
    )
    assert [row.primary_document for row in referenced_event_filings(*args)] == [
        "original.htm",
        "proxy.htm",
    ]
    assert referenced_event_filings(submissions, "123", args[2], args[3]) == ()
    assert (
        referenced_event_filings(submissions, "1845815", datetime(2026, 6, 1, tzinfo=UTC), args[3])
        == ()
    )


@pytest.mark.parametrize(
    "invalid_source",
    [None, "other_issuer", "different_agreement", "untrusted_origin", "terminated_update"],
)
async def test_original_document_recovery_is_source_bound_and_idempotent(
    session: Session,
    invalid_source: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    original = re.sub(r"Payoneer\s+Global Inc\.", security.name, DISCLOSURES["original_excerpt"])
    if invalid_source == "different_agreement":
        original = original.replace("June 12, 2026", "June 11, 2026")
    raw = _raw_document("0000950103-26-008945", original).model_copy(
        update={
            "source_name": "sec_edgar",
            "source_type": SourceType.SEC,
            "evidence_tier": EvidenceTier.PRIMARY,
            "canonical_url": "https://www.sec.gov/Archives/edgar/data/123456/0000950103-26-008945.txt",
            "published_at": datetime(2026, 6, 15, tzinfo=UTC),
            "provider_metadata": {
                "issuer_cik": "0000123456" if invalid_source != "other_issuer" else "0000999999",
                "accession": "0000950103-26-008945",
                "authenticated_origin": "https://www.sec.gov"
                if invalid_source != "untrusted_origin"
                else "https://example.com",
                "acceptance_source": "submission_header",
                "header_accepted_at": "2026-06-15T00:00:00+00:00",
            },
        }
    )
    stored = DocumentIngestor(session, _fixture_store(session)).ingest(raw)
    assert stored is not None
    update = re.sub(r"Payoneer\s+Global Inc\.", security.name, DISCLOSURES["update_excerpt"])
    update = f"{security.name} announced a merger agreement update.\n" + update
    if invalid_source == "terminated_update":
        update += "\nThe Merger Agreement has been terminated."
    candidate = await _candidate(session, "linked-original", update)
    event = session.get(MarketEvent, candidate.market_event_id)
    assert event is not None
    origin_id = event.model_run_id
    terms, run, _ = _model_run_terms(session, candidate)
    if invalid_source:
        assert run.id == origin_id
        assert terms["cash_consideration_per_share"] is None
        return
    assert run.id != origin_id
    assert event.model_run_id == origin_id
    assert terms["cash_consideration_per_share"]["value"] == "7.40"
    assert terms["close_window_end"] == "2027-09-12"
    # Component recovery does not supply a missing financial bridge or resurrect
    # the rejected update into new automatic research.
    with pytest.raises(ResearchReadinessError, match="common_equity_bridge"):
        event_underwritten_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )
    evidence = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )
    assert _require_term_evidence(
        session,
        evidence,
        terms,
        ("cash_consideration_per_share", "termination_fee", "close_window_end", "condition"),
        model_run=run,
        corporate_issuer=security,
    ) == [str(stored.record.id)]
    counts = len(evidence), len(list(session.scalars(select(ModelRun))))
    assert _model_run_terms(session, candidate)[1].id == run.id
    assert counts == (
        len(
            list(
                session.scalars(
                    select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id)
                )
            )
        ),
        len(list(session.scalars(select(ModelRun)))),
    )
    monkeypatch.setattr(
        "quant_research.services.sec_event_terms.DETERMINISTIC_MODEL_VERSION", "next-test-version"
    )
    with pytest.raises(ResearchReadinessError, match="event_classification_requires_reextraction"):
        _model_run_terms(session, candidate)
    primary = session.get(ModelRun, origin_id)
    successor = resolved_event_model_run(
        session, candidate, primary, ExtractedEvent.model_validate(primary.response_payload)
    )
    assert successor.id != run.id
    assert successor.response_payload == run.response_payload
    assert successor.request_payload["term_extractor_version"] == "next-test-version"
    assert event.model_run_id == origin_id
    assert (
        resolved_event_model_run(
            session, candidate, primary, ExtractedEvent.model_validate(primary.response_payload)
        ).id
        == successor.id
    )
    with pytest.raises(ResearchReadinessError, match="event_classification_requires_reextraction"):
        _model_run_terms(session, candidate)


ITGR_DISCLOSURES = json.loads(
    (Path(__file__).parent / "fixtures/events/itgr-merger-disclosures.json").read_text()
)


@pytest.mark.parametrize("issuer", ["Integer Holdings Corp", "Integer Holdings Corporation"])
def test_integer_source_contract_preserves_target_fee_and_all_required_terms(issuer: str) -> None:
    text = ITGR_DISCLOSURES["original_excerpt"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=issuer)
    assert terms.cash_consideration_per_share.value == Decimal("127")
    assert terms.cash_consideration_per_share.recipient == "issuer_shareholders"
    assert terms.termination_fee.value == Decimal("154000000")
    assert terms.termination_fee.payer == "issuer_target"
    assert "Superior" in terms.termination_fee.conditions
    assert terms.close_window_end == date(2027, 5, 2)
    assert terms.close_window_basis == "contractual_outside_date"
    assert terms.conditions and "not subject to any" in terms.conditions[0].text
    for span in (
        terms.cash_consideration_per_share.evidence,
        terms.termination_fee.evidence,
        terms.close_window_end_evidence,
        *terms.conditions,
    ):
        assert span is not None and text[span.start : span.end] == span.text


@pytest.mark.parametrize("invalid", ["buyer", "stock", "mixed", "reverse_fee", "extension"])
def test_integer_source_contract_rejects_unbound_or_unsupported_terms(invalid: str) -> None:
    text = ITGR_DISCLOSURES["original_excerpt"]
    issuer = "Armstrong Parent, Inc." if invalid == "buyer" else "Integer Holdings Corp"
    if invalid == "stock":
        text = text.replace("$127 in cash", "127 shares of Parent common stock")
    elif invalid == "mixed":
        text = text.replace(
            "$127 in cash, without interest", "$127 in cash, without interest and one Parent share"
        )
    elif invalid == "reverse_fee":
        text = re.sub(
            r"The Company will be obligated to pay Parent a termination fee"
            r".*?months of such termination\.",
            "",
            text,
            flags=re.S,
        )
    elif invalid == "extension":
        text = text.replace(
            "(the “Outside Date”),",
            "(the “Outside Date”), subject to an extension for three months,",
        )
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=issuer)
    if invalid in {"buyer", "stock", "mixed"}:
        assert terms.cash_consideration_per_share is None
    elif invalid == "reverse_fee":
        assert terms.termination_fee is None  # Parent reverse fee307m remains in the source.
    else:
        assert terms.close_window_end is None


async def test_retained_integer_original_reaches_unchanged_current_model_with_exact_spans(session):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    security.name, security.cik = "Integer Holdings Corp", "0001114483"
    public_at = datetime(2026, 8, 4, 20, 32, 37, tzinfo=UTC)
    original_raw = _raw_document(
        "0000950103-26-011881", ITGR_DISCLOSURES["original_excerpt"]
    ).model_copy(
        update={
            "source_name": "sec_edgar",
            "source_type": SourceType.SEC,
            "canonical_url": ITGR_DISCLOSURES["source_url"],
            "published_at": public_at,
            "provider_metadata": {
                "issuer_cik": security.cik,
                "accession": "0000950103-26-011881",
                "authenticated_origin": "https://www.sec.gov",
                "acceptance_source": "submission_header",
                "header_accepted_at": public_at.isoformat(),
            },
        }
    )
    original = DocumentIngestor(session, MemoryObjectStore()).ingest(original_raw)
    assert original is not None
    update = (
        f"{security.name} (NASDAQ: TEST) announced a merger agreement update.\n"
        + ITGR_DISCLOSURES["update_excerpt"]
    )
    candidate = await _candidate(session, "integer-update", update)
    event = session.get(MarketEvent, candidate.market_event_id)
    prior_id = event.model_run_id
    prior_response = session.get(ModelRun, prior_id).response_payload.copy()
    terms, run, _ = _model_run_terms(session, candidate)
    assert run.id != prior_id
    assert terms["cash_consideration_per_share"]["value"] == "127"
    assert terms["termination_fee"]["value"] == "154000000"
    assert _require_term_evidence(
        session,
        list(
            session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
        ),
        terms,
        ("cash_consideration_per_share", "termination_fee", "close_window_end", "condition"),
        model_run=run,
        corporate_issuer=security,
    ) == [str(original.record.id)]
    assert event.model_run_id == prior_id
    assert session.get(ModelRun, prior_id).response_payload == prior_response
    assert _model_run_terms(session, candidate)[1].id == run.id


@pytest.mark.parametrize(
    ("family", "invalid_source"),
    [
        (family, invalid)
        for family in ("earnings_guidance", "restructuring", "capital_allocation", "financing")
        for invalid in (
            None,
            "accession",
            "issuer",
            "public_clock",
            "proof",
            "origin_host",
            "origin_proof",
            "origin_auth",
        )
    ]
    + [("financing", "conflict")],
)
async def test_pre_retained_same_accession_complete_terms_reach_primary_event_consumers(
    session, family, invalid_source
):
    from tests.test_event_underwriting import _event_text

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    public_at = datetime.now(UTC)
    effective = public_at.date().strftime("%B %-d, %Y")
    future = date(public_at.year + 1, public_at.month, public_at.day).strftime("%B %-d, %Y")
    text = _event_text(family, effective, future)
    accession = "0000123456-26-000001"
    original = _raw_document(
        f"{accession}-index.htm",
        f"{security.name} (NASDAQ: TEST) "
        + {
            "earnings_guidance": "reported earnings guidance",
            "restructuring": "announced restructuring",
            "capital_allocation": "completed a share repurchase",
            "financing": "announced refinancing",
        }[family]
        + ". Details are furnished in Exhibit99.1.",
    ).model_copy(
        update={
            "source_name": "sec_edgar",
            "source_type": SourceType.SEC,
            "canonical_url": "https://www.sec.gov/Archives/edgar/data/123456/000012345626000001/event.htm",
            "published_at": public_at,
            "effective_at": public_at,
            "provider_metadata": {"form": "8-K", "authenticated_origin": "https://www.sec.gov"},
        }
    )
    if invalid_source == "conflict":
        original = original.model_copy(
            update={
                "raw_bytes": original.raw_bytes
                + b"\n"
                + text.split(". ")[0].replace("$210 million", "$211 million").encode()
                + b".",
            }
        )
    complete = original.model_copy(
        update={
            "provider_id": f"{accession}:complete-submission",
            "canonical_url": f"https://www.sec.gov/Archives/edgar/data/123456/{accession}.txt",
            "raw_bytes": b"<SEC-DOCUMENT>\n<DOCUMENT><TYPE>8-K\n<TEXT>"
            + original.raw_bytes
            + b"</TEXT></DOCUMENT>\n<DOCUMENT><TYPE>EX-99.1\n<TEXT>"
            + text.encode()
            + b"</TEXT></DOCUMENT>",
            "provider_metadata": {
                "form": "8-K",
                "accession": accession,
                "issuer_cik": "0000123456",
                "filer_ciks": ["0000123456"],
                "complete_submission": True,
                "acceptance_source": "submission_header",
                "authenticated_origin": "https://www.sec.gov",
                "header_accepted_at": public_at.isoformat(),
                "public_available_at": public_at.isoformat(),
            },
        }
    )
    store = MemoryObjectStore()
    retained = DocumentIngestor(session, store).ingest(complete)
    assert retained is not None  # Fundamental acquisition precedes feed extraction.
    pipeline = ResearchPipeline(session, store, DeterministicModelProvider())
    candidate = await event_candidate(session, store, original)
    assert candidate is not None
    if invalid_source == "accession":
        retained.record.provider_metadata = retained.record.provider_metadata | {
            "accession": "0000123456-26-000002"
        }
    elif invalid_source == "issuer":
        retained.record.provider_metadata = retained.record.provider_metadata | {
            "issuer_cik": "0000999999"
        }
    elif invalid_source == "public_clock":
        retained.record.provider_metadata = retained.record.provider_metadata | {
            "public_available_at": "2026-01-01T00:00:00+00:00"
        }
    elif invalid_source == "proof":
        retained.record.normalized_text = (
            "Changed normalized evidence without a matching source proof."
        )
    elif invalid_source in {"origin_host", "origin_proof", "origin_auth"}:
        original_record = session.scalar(
            select(Document).where(Document.provider_id == original.provider_id)
        )
        assert original_record is not None
        if invalid_source == "origin_host":
            original_record.canonical_url = original_record.canonical_url.replace(
                "www.sec.gov", "wwwxsecxgov"
            )
        elif invalid_source == "origin_proof":
            original_record.normalized_text = "Changed original event without a matching proof."
        else:
            original_record.provider_metadata = original_record.provider_metadata | {
                "authenticated_origin": "https://other.test"
            }
    session.flush()
    event = session.get(MarketEvent, candidate.market_event_id)
    if invalid_source:
        assert _model_run_terms(session, candidate)[1].id == event.model_run_id
        return
    reused = await pipeline.process_document(complete)
    # At most the existing event is corroborated.
    assert reused is None or reused.id == candidate.market_event_id
    event = session.get(MarketEvent, candidate.market_event_id)
    prior_id, prior_clock = event.model_run_id, event.published_at
    terms, linked, _ = _model_run_terms(session, candidate)
    assert linked.id != prior_id
    required = {
        "earnings_guidance": (
            "guidance_prior_revenue",
            "guidance_new_revenue",
            "forecast_period_end",
            "effective_date",
        ),
        "restructuring": (
            "annual_cash_savings",
            "cash_restructuring_charge",
            "cash_charge_date",
            "forecast_period_end",
            "effective_date",
        ),
        "capital_allocation": ("repurchase_cash", "repurchased_shares", "effective_date"),
        "financing": (
            "new_debt_principal",
            "retired_debt_principal",
            "cash_proceeds",
            "cash_repayment",
            "financing_fees",
            "financing_debt_terms",
            "effective_date",
        ),
    }[family]
    assert _require_term_evidence(
        session,
        list(
            session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
        ),
        terms,
        required,
        model_run=linked,
    ) == [str(retained.record.id)]
    assert event.model_run_id == prior_id and event.published_at == prior_clock
    assert _model_run_terms(session, candidate)[1].id == linked.id


def _retained_h1_event(session: Session):
    """Authentic retained RDVT source/model; only the candidate wrapper is a test fixture."""
    from copy import deepcopy
    from uuid import UUID

    from quant_research.db.models import Candidate, EventCluster, FeatureSnapshot, Source
    from quant_research.domain.enums import DetectorType
    from tests.test_completed_period_repurchase import _source

    source = _source("RDVT")
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    security.name, security.cik, security.ticker = source["issuer"], source["cik"], source["ticker"]
    primary = Source(
        name="sec_edgar", source_type=SourceType.SEC, evidence_tier=EvidenceTier.PRIMARY
    )
    session.add(primary)
    session.flush()
    data = deepcopy(source["document"])
    data["id"] = UUID(data["id"])
    for name in ("published_at", "first_seen_at", "retrieved_at", "effective_at"):
        data[name] = datetime.fromisoformat(data[name])
    document = Document(
        **data,
        source_id=primary.id,
        normalized_text=source["text"],
        simhash=0,
        market_session="after_hours",
    )
    data = deepcopy(source["original_model"])
    data["id"] = UUID(data["id"])
    origin = ModelRun(
        **data,
        provider="deterministic",
        prompt_version="rules-v3",
        schema_version="event.v1",
        latency_ms=0,
        success=True,
    )
    session.add_all([document, origin])
    session.flush()
    cluster = EventCluster(
        canonical_document_id=document.id, cluster_key="rdvt-original", headline=document.title
    )
    session.add(cluster)
    session.flush()
    extracted = ExtractedEvent.model_validate(origin.response_payload)
    event = MarketEvent(
        event_cluster_id=cluster.id,
        security_id=security.id,
        archetype=extracted.archetype,
        subtype=extracted.subtype,
        headline=extracted.headline,
        summary=extracted.summary,
        confidence=extracted.confidence,
        entity_confidence=1.0,
        published_at=document.published_at,
        model_run_id=origin.id,
    )
    session.add(event)
    session.flush()
    feature = FeatureSnapshot(
        market_event_id=event.id,
        security_id=security.id,
        as_of=document.published_at,
        features={},
        source_timestamps={},
        calculation_version="source-term-test",
    )
    session.add(feature)
    session.flush()
    candidate = Candidate(
        market_event_id=event.id,
        security_id=security.id,
        feature_snapshot_id=feature.id,
        detector_type=DetectorType.CAPITAL_ALLOCATION,
        gross_score=0,
        penalty_score=0,
        final_score=0,
        bucket="test",
        score_components={},
        first_rejection="",
        why_surfaced="Source-term integration fixture; no target or financial approval claim.",
        missing_evidence=["Event underwriting source term: effective_date"],
    )
    session.add(candidate)
    session.commit()
    session.expire_all()
    return candidate, document, origin


def test_authentic_h1_source_recovers_one_immutable_successor_and_zero_balance_deltas(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from copy import deepcopy
    from datetime import timedelta

    from quant_research.processing.extract import DETERMINISTIC_MODEL_VERSION
    from quant_research.services.event_underwriting import _event_balance_delta

    candidate, document, origin = _retained_h1_event(session)
    original_request, original_response = (
        deepcopy(origin.request_payload),
        deepcopy(origin.response_payload),
    )
    assert origin.model_name == "rules-v3"
    assert original_response["underwriting_terms"]["repurchase_cash"] is None
    with pytest.raises(ResearchReadinessError, match="event_classification_requires_reextraction"):
        _model_run_terms(session, candidate)
    linked = resolved_event_model_run(
        session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
    )
    terms = ExtractedEvent.model_validate(linked.response_payload).underwriting_terms.model_dump(
        mode="json"
    )
    event = session.get(MarketEvent, candidate.market_event_id)
    assert linked.id != origin.id
    assert linked.request_payload["term_extractor_version"] == DETERMINISTIC_MODEL_VERSION
    assert linked.request_payload["source_event_model_run_id"] == str(origin.id)
    assert linked.request_payload["source_document_hashes"] == {
        str(document.id): document.normalized_text_sha256
    }
    assert terms["repurchase_cash"]["value"] == "3122000"
    assert terms["repurchase_cash"]["unit"] == "USD_absolute"
    assert terms["repurchased_shares"]["value"] == "74500"
    assert terms["effective_date"] is None
    evidence = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )
    assert len(evidence) == 3
    assert {item.provenance["underwriting_term"] for item in evidence} == {
        "repurchase_cash",
        "repurchased_shares",
        "repurchase_period_end",
    }
    assert _require_term_evidence(
        session,
        evidence,
        terms,
        ("repurchase_cash", "repurchased_shares", "repurchase_period_end"),
        model_run=linked,
    ) == [str(document.id)]
    assert any(
        item.provenance["resolves_core_evidence"] == candidate.missing_evidence for item in evidence
    )
    period = date(2026, 6, 30)
    dates = dict(
        cash_end=period, debt_end=period, share_end=period, decision_date=date(2026, 10, 8)
    )
    assert _event_balance_delta(candidate, terms, current_debt=Decimal("0"), **dates) == (
        0,
        0,
        0,
        {"cash": False, "debt": False, "shares": False},
    )
    for key in ("cash_end", "share_end"):
        with pytest.raises(ResearchReadinessError, match="repurchase_period_not_captured"):
            _event_balance_delta(
                candidate,
                terms,
                current_debt=Decimal("0"),
                **(dates | {key: period - timedelta(days=1)}),
            )
    ids = {item.id for item in evidence}
    session.commit()
    session.expire_all()
    assert (
        resolved_event_model_run(
            session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
        ).id
        == linked.id
    )
    assert {item.id for item in session.scalars(select(EvidenceItem))} == ids
    assert len(list(session.scalars(select(ModelRun)))) == 2
    assert event.model_run_id == origin.id
    assert (
        origin.request_payload == original_request and origin.response_payload == original_response
    )
    # A future semantic version has a new immutable digest; unchanged calls reuse it.
    monkeypatch.setattr(
        "quant_research.services.sec_event_terms.DETERMINISTIC_MODEL_VERSION", "next-test-version"
    )
    with pytest.raises(ResearchReadinessError, match="event_classification_requires_reextraction"):
        _model_run_terms(session, candidate)
    successor = resolved_event_model_run(
        session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
    )
    assert successor.id != linked.id
    assert successor.response_payload == linked.response_payload
    assert (
        resolved_event_model_run(
            session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
        ).id
        == successor.id
    )
    with pytest.raises(ResearchReadinessError, match="event_classification_requires_reextraction"):
        _model_run_terms(session, candidate)
    assert event.model_run_id == origin.id
    assert (
        origin.request_payload == original_request and origin.response_payload == original_response
    )


@pytest.mark.parametrize(
    "defect", ["text_hash", "raw_hash", "public_clock", "issuer", "source_tier"]
)
def test_h1_source_recovery_rejects_broken_original_provenance(
    session: Session, defect: str
) -> None:
    candidate, document, origin = _retained_h1_event(session)
    if defect == "text_hash":
        document.normalized_text = document.normalized_text.replace("(3,122 | )", "(9,122 | )")
    elif defect == "raw_hash":
        document.sha256 = "0" * 64
    elif defect == "source_tier":
        document.source.evidence_tier = EvidenceTier.REPUTABLE_NEWS
    else:
        key, value = {
            "public_clock": ("public_available_at", "2026-08-10T21:26:49+00:00"),
            "issuer": ("issuer_cik", "0000999999"),
        }[defect]
        document.provider_metadata = document.provider_metadata | {key: value}
    session.flush()
    assert (
        resolved_event_model_run(
            session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
        ).id
        == origin.id
    )
    with pytest.raises(ResearchReadinessError, match="event_classification_requires_reextraction"):
        _model_run_terms(session, candidate)
    assert len(list(session.scalars(select(ModelRun)))) == 1
    assert not list(session.scalars(select(EvidenceItem)))


@pytest.mark.parametrize("defect", ["missing", "span", "statement", "binding"])
def test_h1_recovered_terms_still_require_exact_persisted_evidence(
    session: Session, defect: str
) -> None:
    from copy import deepcopy
    from uuid import uuid4

    candidate, _, origin = _retained_h1_event(session)
    linked = resolved_event_model_run(
        session, candidate, origin, ExtractedEvent.model_validate(origin.response_payload)
    )
    terms = ExtractedEvent.model_validate(linked.response_payload).underwriting_terms.model_dump(
        mode="json"
    )
    evidence = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )
    cash = next(
        item for item in evidence if item.provenance["underwriting_term"] == "repurchase_cash"
    )
    if defect == "missing":
        evidence.remove(cash)
    elif defect == "span":
        cash.provenance = deepcopy(cash.provenance) | {"start": cash.provenance["start"] + 1}
    elif defect == "statement":
        cash.evidence_text = cash.evidence_text.replace("3,122", "3,123")
    else:
        cash.document_id = uuid4()
    with pytest.raises(ResearchReadinessError):
        _require_term_evidence(
            session,
            evidence,
            terms,
            ("repurchase_cash", "repurchased_shares", "repurchase_period_end"),
            model_run=linked,
        )
