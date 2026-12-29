from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from html import escape
from uuid import UUID

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from quant_research.adapters.sec import SecIssuerFiling, SecIssuerFilingManifest
from quant_research.db.models import (
    Candidate,
    CandidateStatusTransition,
    CapitalStructureSnapshot,
    DetectorRun,
    Document,
    EventCluster,
    EventDocument,
    EvidenceItem,
    FeatureSnapshot,
    FundamentalSnapshot,
    MarketEvent,
    PriceBar,
    Security,
    SecurityEligibilitySnapshot,
    Source,
    SourceCursor,
)
from quant_research.domain.enums import (
    CandidateStatus,
    DetectorMaturity,
    DetectorType,
    EventArchetype,
    EvidenceTier,
    SourceType,
)
from quant_research.domain.source_schemas import (
    RawDocument,
)
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.financial_metric_payload import typed_metric_payload
from quant_research.processing.reverse_expectations import reverse_expectations_finding
from quant_research.processing.valuation import (
    ReverseDCFOutOfBoundsError,
    equity_value_from_bridge,
    solve_implied_growth,
)
from quant_research.services.autonomous_assumptions import (
    lineage_aware_research_assumptions,
)
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.daily_universe_scans import run_resumable_universe_scans
from quant_research.services.detector_scan_context import DISCOVERY_INPUT_FINGERPRINT_KEY
from quant_research.services.evaluation import audit_candidate_evidence
from quant_research.services.market_features import refresh_all_candidate_market_features
from quant_research.services.pipeline_documents import DocumentIngestor
from quant_research.services.research_candidates import finding_qualifies_for_candidate
from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
from quant_research.services.reverse_expectations_scan import (
    REVERSE_EXPECTATIONS_CALCULATION_VERSION,
    build_reverse_expectations_finding,
    run_reverse_expectations_scan,
)
from quant_research.services.sec_filing_evidence import (
    issuer_filing_manifest_hash,
    persist_issuer_filing_manifest,
)
from quant_research.services.universe import (
    active_security_inputs,
    refresh_point_in_time_universe,
)
from tests.share_basis_support import share_basis_metrics
from tests.trade_ready_support import (
    _capital_structure,
    _finding,
    _fixture_store,
    _workflow,
)
from tests.trade_ready_support import (
    _security as _fixture_security,
)


def _security(session: Session) -> Security:
    # Explicit synthetic completed-price provenance for these detector mechanism tests.
    # Security's current price alone cannot establish historical availability.
    from quant_research.clock import utc_now
    from quant_research.services.market_calendar import latest_completed_us_equity_session

    security = _fixture_security(session)
    observed = utc_now()
    day = latest_completed_us_equity_session(observed)
    timestamp = datetime(day.year, day.month, day.day, tzinfo=UTC)
    if (
        session.scalar(
            select(PriceBar.id).where(
                PriceBar.security_id == security.id,
                PriceBar.timestamp == timestamp,
                PriceBar.feed == "sip",
            )
        )
        is None
    ):
        session.add(
            PriceBar(
                security_id=security.id,
                timestamp=timestamp,
                open=security.last_price,
                high=security.last_price,
                low=security.last_price,
                close=security.last_price,
                volume=1_000_000,
                feed="sip",
                delay_seconds=900,
                created_at=observed,
            )
        )
        session.flush()
    return security


def _operating_cash_metric(value: str, accession: str = "0000000000-26-000001") -> dict:
    return {
        "value": value,
        "unit": "USD",
        "concept": "NetCashProvidedByUsedInOperatingActivities",
        "accession": accession,
        "start": "2025-07-01",
        "end": "2026-06-30",
    }


def _operating_cash_html(cik: str, value: str, text: str) -> bytes:
    # Fictional source prerequisites preserve the mechanism's original cash amount.
    income = "".join(
        f'<tr><td>{label}</td><td><ix:nonfraction name="us-gaap:{concept}" '
        f'contextref="cash" unitref="USD" decimals="0">{amount}</ix:nonfraction></td></tr>'
        for label, concept, amount in (
            ("Revenue", "RevenueFromContractWithCustomerExcludingAssessedTax", Decimal(value) * 2),
            ("Expenses", "CostsAndExpenses", value),
            ("Operating income", "OperatingIncomeLoss", value),
            (
                "Income before taxes",
                "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                value,
            ),
            ("Income tax expense", "IncomeTaxExpenseBenefit", "0"),
            ("Net income", "NetIncomeLoss", value),
        )
    )
    return (
        '<html xmlns:us-gaap="http://fasb.org/us-gaap/2026" '
        'xmlns:xbrli="http://www.xbrl.org/2003/instance" '
        'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
        'xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"><body>'
        '<xbrli:context id="cash"><xbrli:entity>'
        f'<xbrli:identifier scheme="http://www.sec.gov/CIK">{cik.zfill(10)}</xbrli:identifier>'
        "</xbrli:entity><xbrli:period><xbrli:startdate>2025-07-01</xbrli:startdate>"
        "<xbrli:enddate>2026-06-30</xbrli:enddate></xbrli:period></xbrli:context>"
        '<xbrli:unit id="USD"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
        f"<table>{income}</table><table><tr><td>Net income</td><td>"
        '<ix:nonfraction name="us-gaap:NetIncomeLoss" '
        f'contextref="cash" unitref="USD" decimals="0">{value}</ix:nonfraction></td></tr>'
        "<tr><td>Net cash provided by operating activities</td><td>"
        '<ix:nonfraction name="us-gaap:NetCashProvidedByUsedInOperatingActivities" '
        f'contextref="cash" unitref="USD" decimals="0">{value}</ix:nonfraction>'
        f"</td></tr></table><p>{escape(text)}</p></body></html>"
    ).encode()


def _add_sec_claims_coverage(
    session: Session,
    security_id: UUID,
    as_of: datetime,
    *,
    accession: str = "0000000000-26-000001",
    text: str = "Form 10-Q quarterly financial statements and explanatory notes.",
    operating_cash_flow: str | None = None,
) -> dict[str, object]:
    security = session.get(Security, security_id)
    assert security is not None and security.cik is not None
    as_of = as_of.replace(microsecond=0)
    accepted_at = as_of - timedelta(days=10)
    source = session.scalar(select(Source).where(Source.name == "sec_edgar")) or Source(
        name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
    )
    source.retrieval_policy = {
        "cadence": "hourly",
        "coverage": {
            "contract": "gap_free_sec_cursor.v1",
            "covered_since": (as_of - timedelta(days=11)).isoformat(),
            "through": as_of.isoformat(),
            "verified_at": as_of.isoformat(),
        },
    }
    source.enabled = True
    source.last_success_at = as_of
    session.add(source)
    session.flush()
    raw = RawDocument(
        provider_id=accession,
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=(
            f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/"
            f"{accession.replace('-', '')}/example.htm"
        ),
        title="Example Corp Form 10-Q",
        raw_bytes=(
            _operating_cash_html(security.cik, operating_cash_flow, text)
            if operating_cash_flow is not None
            else f"<html><body><p>{text}</p></body></html>".encode()
        ),
        content_type="text/html",
        published_at=accepted_at,
        first_seen_at=accepted_at,
        retrieved_at=accepted_at,
        effective_at=accepted_at,
        provider_metadata={
            "form": "10-K" if operating_cash_flow is not None else "10-Q",
            "accession": accession,
            "issuer_cik": security.cik.zfill(10),
            "primary_document": "example.htm",
            "primary_document_resolved": True,
            "authenticated_origin": "https://www.sec.gov",
        },
    )
    store = _fixture_store(session)
    stored = DocumentIngestor(session, store).ingest(raw)
    assert stored is not None
    document = stored.record
    session.flush()
    cluster = EventCluster(
        canonical_document_id=document.id,
        cluster_key=f"fixture:{accession}",
        headline="Example Corp Form 10-Q",
    )
    session.add(cluster)
    session.flush()
    session.add_all(
        [
            EventDocument(event_cluster_id=cluster.id, document_id=document.id),
            MarketEvent(
                event_cluster_id=cluster.id,
                security_id=security_id,
                archetype=EventArchetype.EARNINGS_GUIDANCE,
                subtype="periodic_filing_no_current_event",
                headline="Example Corp Form 10-Q",
                summary="Quarterly filing",
                confidence=0.99,
                entity_confidence=0.99,
                financial_drivers=[],
                published_at=document.published_at,
                model_run_id=None,
            ),
            SourceCursor(
                source_id=source.id,
                cursor_value=as_of.isoformat(),
                last_polled_at=as_of,
                created_at=as_of - timedelta(days=11),
            ),
        ]
    )
    session.flush()
    return _retained_capital_manifest(session, security, as_of, raw)


def _retained_capital_manifest(session, security, as_of, raw):
    """Include the actual retained share/cash originals in the synthetic filing inventory."""
    accession = raw.provider_id
    store = _fixture_store(session)
    from tests.test_sec_filing_evidence import _clock_headers

    originals = {accession: raw}
    capital_metrics = getattr(security, "_fixture_cash_metrics", {})
    accessions = {
        capital_metrics.get(key, {}).get("accession") for key in ("cash", "current_shares")
    } | {
        item.get("accession")
        for item in capital_metrics.get("operating_cash_flow_ltm", {})
        .get("components", {})
        .values()
    }
    accessions -= {None, accession}
    for retained in session.scalars(select(Document).where(Document.provider_id.in_(accessions))):
        originals[retained.provider_id] = RawDocument(
            provider_id=retained.provider_id,
            source_name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=retained.canonical_url,
            title=retained.title,
            raw_bytes=store.get_immutable(retained.object_key),
            content_type=retained.content_type,
            published_at=retained.published_at.replace(tzinfo=UTC),
            first_seen_at=retained.first_seen_at.replace(tzinfo=UTC),
            retrieved_at=retained.retrieved_at.replace(tzinfo=UTC),
            effective_at=retained.effective_at.replace(tzinfo=UTC),
            provider_metadata=deepcopy(retained.provider_metadata),
        )
    manifest = SecIssuerFilingManifest(
        cik=security.cik,
        cutoff=as_of,
        window_start=min(item.published_at for item in originals.values()),
        latest_periodic_accession=accession,
        filings=tuple(
            SecIssuerFiling(
                accession=item.provider_id,
                form=item.provider_metadata["form"],
                accepted_at=item.published_at,
                api_accepted_at=item.published_at.isoformat(),
                primary_document=item.provider_metadata["primary_document"],
            )
            for item in originals.values()
        ),
        metadata_complete=True,
    )
    payload = persist_issuer_filing_manifest(
        session,
        store,
        security,
        manifest,
        originals,
        clock_headers=_clock_headers(security, manifest, as_of),
    )
    return payload


def test_positive_implied_growth_is_not_a_reverse_expectations_candidate() -> None:
    price = Decimal("34.78")
    shares = Decimal("181412399")
    cash = Decimal("541004000")
    debt = Decimal("1256574000")
    market_cap = price * shares
    finding = reverse_expectations_finding(
        security_id=UUID("f51c786a-15e3-5aea-bfdb-54495cf4ef4e"),
        as_of=datetime(2024, 1, 2, 23, 59, tzinfo=UTC),
        reference_price=price,
        selected_shares=shares,
        market_cap=market_cap,
        enterprise_value=market_cap + debt - cash,
        cash=cash,
        debt=debt,
        other_senior_claims=Decimal("0"),
        operating_cash_flow=Decimal("528534000"),
        capital_expenditure=Decimal("56004000"),
        interest_paid=Decimal("52268000"),
        stock_based_compensation=Decimal("86329000"),
        missing_core_evidence=(),
        maturity=DetectorMaturity.MATURE,
    )

    assert finding.preliminary_valuation["expectations_gap_present"] is False
    assert "does not identify a negative-expectations valuation gap" in finding.variant_wedge
    assert finding_qualifies_for_candidate(finding) is False


def test_reverse_scan_does_not_double_deduct_tagged_tra_cash(session: Session) -> None:
    security = _security(session)
    _capital_structure(session, security)
    as_of = datetime.now(UTC)
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=as_of,
            period_end=date(2026, 6, 30),
            fiscal_period="LTM",
            metrics={
                **share_basis_metrics(as_of),
                "operating_cash_flow_ltm": {"value": "120000000", "unit": "USD"},
                "capital_expenditure_ltm": typed_metric_payload(
                    "capital_expenditure_ltm",
                    {
                        "accession": "0000000000-26-000001",
                        "fiscal_period": "LTM",
                        "value": "20000000",
                        "unit": "USD",
                        "coverage": {
                            "status": "broader_economic_capex",
                            "included": [
                                "capital_expenditure_ppe",
                                "capital_expenditure_software",
                                "capital_expenditure_intangibles",
                            ],
                        },
                    },
                    as_of,
                ),
                "restructuring_cash_ltm": {"value": "5000000", "unit": "USD"},
                "tra_payments_ltm": {"value": "7000000", "unit": "USD"},
                "cash_flow_quality": {"status": "supported", "reasons": []},
                "share_count_quality": {"status": "ok"},
            },
            source_document_ids=["fixture-companyfacts"],
            calculation_version="fixture.v1",
        )
    )
    session.commit()

    finding = build_reverse_expectations_finding(session, security, as_of)

    assert finding is not None
    assert finding.preliminary_valuation["status"] == "blocked_unreconciled_transition_cash"
    assert finding.preliminary_valuation.get("valuation_contract") is None
    assert "TRA cash-flow statement incidence and common-equity treatment" in (
        finding.missing_core_evidence
    )


@pytest.mark.parametrize(
    "ownership_status", [None, "explicit_zero_observations", "reported_interests"]
)
def test_source_complete_reverse_discovery_reaches_automatic_underwriting(
    session: Session,
    ownership_status: str | None,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    as_of = datetime.now(UTC)
    filing_manifest = _add_sec_claims_coverage(
        session, security.id, as_of, operating_cash_flow="120000000"
    )
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=as_of,
            period_end=date(2026, 6, 30),
            fiscal_period="LTM",
            metrics={
                **share_basis_metrics(as_of),
                **{
                    name: security._fixture_cash_metrics[name]
                    for name in (
                        "cash",
                        "debt_total",
                        "current_shares",
                        "share_actions_coverage",
                        "share_basis",
                        "current_capital_reconciliation",
                    )
                },
                "operating_cash_flow_ltm": _operating_cash_metric("120000000"),
                "capital_expenditure_ltm": typed_metric_payload(
                    "capital_expenditure_ltm",
                    {
                        "accession": "0000000000-26-000001",
                        "fiscal_period": "LTM",
                        "value": "20000000",
                        "unit": "USD",
                        "coverage": {
                            "status": "broader_economic_capex",
                            "included": [
                                "capital_expenditure_ppe",
                                "capital_expenditure_software",
                                "capital_expenditure_intangibles",
                            ],
                        },
                        "start": "2025-07-01",
                        "end": "2026-06-30",
                    },
                    as_of,
                ),
                "interest_paid_ltm": {
                    "value": "10000000",
                    "unit": "USD",
                    "start": "2025-07-01",
                    "end": "2026-06-30",
                },
                "stock_based_compensation_ltm": {
                    "value": "5000000",
                    "unit": "USD",
                    "accession": "0000000000-26-000001",
                    "start": "2025-07-01",
                    "end": "2026-06-30",
                },
                "cash_flow_quality": {"status": "supported", "reasons": []},
                "share_count_quality": {"status": "ok"},
                "sec_filing_evidence_manifest": filing_manifest,
                **(
                    {"noncontrolling_ownership": {"status": ownership_status}}
                    if ownership_status
                    else {}
                ),
                "weighted_average_diluted_shares": {
                    "value": "105000000",
                    "unit": "shares",
                    "accession": "0000000000-26-000001",
                },
            },
            source_document_ids=["0000000000-26-000001"],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    session.commit()

    finding = build_reverse_expectations_finding(
        session, security, as_of, object_store=_fixture_store(session)
    )

    assert finding is not None
    if ownership_status == "reported_interests":
        from quant_research.services.event_underwriting import _event_flow_inputs
        from quant_research.services.research_errors import ResearchReadinessError
        from tests.trade_ready_support import _valuation_assumptions

        assert finding.preliminary_valuation["status"] == (
            "blocked_unreconciled_common_equity_ownership"
        )
        assert "valuation_contract" not in finding.preliminary_valuation
        assert finding.preliminary_valuation["limitation_type"] == "automatic_model_coverage"
        assert finding.preliminary_valuation["method"] == "consolidated_enterprise_ownership_screen"
        assert finding_qualifies_for_candidate(finding)
        screen = finding.preliminary_valuation
        assert Decimal(screen["ownership_claim_capacity"]) == (
            Decimal(screen["flat_case_consolidated_enterprise_value"])
            - Decimal(screen["selected_net_claims_excluding_outside_ownership"])
            - Decimal(screen["parent_market_cap"])
        )
        assert "flat_case_equity_value" not in screen
        assert "reverse_dcf_result" not in screen
        assert "Conditional maximum research score" in screen["ranking_basis"]
        candidate = _workflow(session).record_finding(finding)
        assert audit_candidate_evidence(session, candidate)["audit"]["research_action"] == (
            "advance_to_diligence"
        )
        assumptions = lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )
        snapshot = _workflow(session).create_research_snapshot(candidate.id, assumptions)
        assert snapshot.valuation_run_id is None
        assert "outside automatic model coverage" in assumptions["catalyst_or_evidence_window"]
        ownership_blockers = [
            item
            for item in assumptions["underwriting_resolution"]["blockers"]
            if item["gap"] == "Parent ownership valuation of consolidated cash flow"
        ]
        assert len(ownership_blockers) == 1
        assert ownership_blockers[0]["category"] == "unsupported_processing"
        with pytest.raises(ValueError, match="noncontrolling ownership"):
            _workflow(session).create_research_snapshot(
                candidate.id, _valuation_assumptions(security)
            )
        fundamental = session.scalar(
            select(FundamentalSnapshot)
            .where(FundamentalSnapshot.security_id == security.id)
            .order_by(FundamentalSnapshot.as_of.desc())
        )
        assert fundamental is not None
        with pytest.raises(
            ResearchReadinessError, match="noncontrolling_ownership_model_unsupported"
        ):
            _event_flow_inputs(fundamental, as_of)
        return
    assert finding.missing_core_evidence == ()
    cash_bridge = finding.preliminary_valuation["cash_flow_bridges"][0]
    assert [item["adjustment_id"] for item in cash_bridge["adjustments"]] == [
        "deduct-economic-capex"
    ]
    cash_evidence = next(
        item for item in finding.evidence if item.evidence_type == "sec_xbrl_cash_flow_bridge"
    )
    assert cash_evidence.provenance["untagged_transition_cash_treatment"] == {
        "categories": ["restructuring", "TRA"],
        "reported_cash_flow_metric": "operating_cash_flow_ltm",
        "treatment": "no_addback_retained_in_reported_ocf",
    }
    scenario = finding.preliminary_valuation["valuation_contract"]
    assert scenario["sbc_method"] == "owner_earnings"
    assert Decimal(scenario["share_schedule"]["projected_shares"]["value"]) == Decimal("100000000")
    assert scenario["share_schedule"]["projected_shares"]["share_count_definition"] == (
        "fixed_current"
    )
    assert Decimal(scenario["selected_cash_flow"]["value"]) == Decimal("102500000")
    workflow = _workflow(session)
    candidate = workflow.record_finding(finding)
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["valuation_role"] == "underwritten_target"
    assert [item["action"] for item in assumptions["falsifiers"]] == ["break", "review"]
    lineage = assumptions["valuation_contract"]["dcf_calculation_lineage"]
    treasury = json.loads(scenario["source_assumption_snapshot"]["treasury_income_assessment"])
    assert treasury["status"] == "not_identified" and "value" not in treasury
    assert (
        lineage["scenario"]["source_assumption_snapshot"]["treasury_income_assessment"]
        == (scenario["source_assumption_snapshot"]["treasury_income_assessment"])
    )
    assert (
        assumptions["valuation_contract"]["scenario"]["source_assumption_snapshot"][
            "treasury_income_assessment"
        ]
        == scenario["source_assumption_snapshot"]["treasury_income_assessment"]
    )
    assert lineage["scenario"]["target"] == "enterprise_value"
    assert lineage["scenario"]["selected_cash_flow"]["capital_claim"] == "enterprise_level"
    assert Decimal(lineage["downside_growth"]) < Decimal(lineage["base_growth"])
    tampered = deepcopy(assumptions)
    tampered["valuation_contract"]["base_equity_value"]["value"] = str(
        Decimal(tampered["valuation_contract"]["base_equity_value"]["value"]) + 1
    )
    with pytest.raises(
        ValueError,
        match="DCF target values do not reproduce from their calculation lineage",
    ):
        workflow.create_research_snapshot(candidate.id, tampered)

    candidate.research_priority = dict(candidate.research_priority or {}) | {
        "underwritten_target_assumptions": assumptions
        | {"falsifiers": ["Narrative downside", "Narrative evidence refresh"]}
    }
    rejected_narrative_packet = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert rejected_narrative_packet["valuation_role"] == "screen_diagnostic"
    assert "falsifiers" not in rejected_narrative_packet


def test_authenticated_broad_capex_row_resolves_existing_ltm_bridge(
    session: Session,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    as_of = datetime.now(UTC)
    accession = "0000000000-26-000001"
    filing_manifest = _add_sec_claims_coverage(
        session,
        security.id,
        as_of,
        accession=accession,
        operating_cash_flow=None,
        text=(
            "Cash flows from investing activities:\n"
            "Capital Expenditures | $ | ( 10 ) | $ | ( 5 )\n"
            "Net cash used in investing activities"
        ),
    )
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=as_of,
            period_end=date(2026, 6, 30),
            fiscal_period="LTM",
            metrics={
                **share_basis_metrics(as_of),
                **{
                    name: security._fixture_cash_metrics[name]
                    for name in (
                        "cash",
                        "debt_total",
                        "current_shares",
                        "share_actions_coverage",
                        "share_basis",
                        "current_capital_reconciliation",
                    )
                },
                "operating_cash_flow_ltm": deepcopy(
                    security._fixture_cash_metrics["operating_cash_flow_ltm"]
                ),
                "capital_expenditure_ltm": typed_metric_payload(
                    "capital_expenditure_ltm",
                    {
                        "accession": accession,
                        "fiscal_period": "LTM",
                        "value": "45000000",
                        "unit": "currency",
                        "currency": "USD",
                        "components": {
                            "capital_expenditure_ppe": {
                                "accession": accession,
                                "fiscal_period": "LTM",
                                "value": "45000000",
                                "unit": "USD",
                                "components": {
                                    "annual": {
                                        "value": "40000000",
                                        "unit": "USD",
                                        "form": "10-K",
                                        "accession": "0000000000-26-000000",
                                        "start": "2025-01-01",
                                        "end": "2025-12-31",
                                    },
                                    "current_ytd": {
                                        "value": "10000000",
                                        "unit": "USD",
                                        "form": "10-Q",
                                        "accession": accession,
                                        "start": "2026-01-01",
                                        "end": "2026-06-30",
                                    },
                                    "prior_ytd": {
                                        "value": "5000000",
                                        "unit": "USD",
                                        "form": "10-Q",
                                        "accession": accession,
                                        "start": "2025-01-01",
                                        "end": "2025-06-30",
                                    },
                                },
                                "start": "2025-07-01",
                                "end": "2026-06-30",
                            }
                        },
                        "coverage": {
                            "status": "ppe_only",
                            "included": ["capital_expenditure_ppe"],
                        },
                        "start": "2025-07-01",
                        "end": "2026-06-30",
                    },
                    as_of,
                ),
                "interest_paid_ltm": {
                    "value": "10000000",
                    "unit": "USD",
                    "start": "2025-07-01",
                    "end": "2026-06-30",
                },
                "stock_based_compensation_ltm": {
                    "value": "5000000",
                    "unit": "USD",
                    "accession": accession,
                    "start": "2025-07-01",
                    "end": "2026-06-30",
                },
                "cash_flow_quality": {"status": "supported", "reasons": []},
                "share_count_quality": {"status": "ok"},
                "sec_filing_evidence_manifest": filing_manifest,
            },
            source_document_ids=[accession, "0000000000-26-000000"],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    session.commit()

    finding = build_reverse_expectations_finding(
        session, security, as_of, object_store=_fixture_store(session)
    )

    assert finding is not None
    assert "Complete economic-capex bridge" not in finding.missing_core_evidence
    assert finding.preliminary_valuation["normalized_owner_cash_flow"] == "310000000"
    cash_evidence = next(
        item for item in finding.evidence if item.evidence_type == "sec_xbrl_cash_flow_bridge"
    )
    coverage = cash_evidence.provenance["capital_expenditure_coverage"]
    assert coverage["status"] == "issuer_reported_total"
    resolution = coverage["issuer_reported_total_resolution"]
    assert resolution["accession"] == accession
    assert resolution["source_current_ytd_value"] == "10000000"
    assert resolution["source_prior_ytd_value"] == "5000000"
    assert resolution["selected_ltm_value"] == "45000000"
    assert resolution["reproduced_ltm"] is True
    assert cash_evidence.provenance["economic_capex_bridge"]["coverage"] == coverage


def test_legacy_same_hash_periodic_content_reaches_authenticated_underwriting(
    session: Session,
) -> None:
    security = _security(session)
    assert security.cik is not None
    from quant_research.clock import SimulationClock, use_clock

    as_of = datetime.now(UTC).replace(microsecond=0)
    with use_clock(SimulationClock(as_of - timedelta(seconds=1))):
        _capital_structure(session, security)
    accepted_at = as_of - timedelta(days=1)
    accession = "0000123456-26-900001"
    accession_path = accession.replace("-", "")
    primary_document = "quarterly.htm"
    target_url = (
        f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/"
        f"{accession_path}/{primary_document}"
    )
    target = RawDocument(
        provider_id=accession,
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=target_url,
        title="Target quarterly filing",
        raw_bytes=_operating_cash_html(
            security.cik,
            "120000000",
            "Cash flows from investing activities:\n"
            "Capital Expenditures | $ | ( 10 ) | $ | ( 10 )\n"
            "Net cash used in investing activities",
        ),
        content_type="text/html",
        published_at=accepted_at,
        first_seen_at=as_of,
        retrieved_at=as_of,
        effective_at=accepted_at,
        provider_metadata={
            "form": "10-Q",
            "accession": accession,
            "issuer_cik": security.cik,
            "primary_document": primary_document,
            "primary_document_resolved": True,
            "authenticated_origin": "https://www.sec.gov",
        },
    )
    legacy = target.model_copy(
        update={
            "provider_id": f"{accession}-index.htm",
            "canonical_url": (
                f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/"
                f"{accession_path}/{accession}-index.htm"
            ),
        }
    )
    store = _fixture_store(session)
    stored = DocumentIngestor(session, store).ingest(legacy)
    assert stored is not None
    legacy_document = stored.record
    filing_manifest = _retained_capital_manifest(session, security, as_of, target)
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=as_of,
        period_end=date(2026, 6, 30),
        fiscal_period="LTM",
        metrics={
            **share_basis_metrics(as_of),
            **{
                name: security._fixture_cash_metrics[name]
                for name in (
                    "cash",
                    "debt_total",
                    "current_shares",
                    "share_actions_coverage",
                    "share_basis",
                    "current_capital_reconciliation",
                )
            },
            "operating_cash_flow_ltm": deepcopy(
                security._fixture_cash_metrics["operating_cash_flow_ltm"]
            ),
            "capital_expenditure_ltm": typed_metric_payload(
                "capital_expenditure_ltm",
                {
                    "accession": accession,
                    "fiscal_period": "LTM",
                    "value": "20000000",
                    "unit": "currency",
                    "currency": "USD",
                    "components": {
                        "capital_expenditure_ppe": {
                            "accession": accession,
                            "fiscal_period": "LTM",
                            "value": "20000000",
                            "unit": "USD",
                            "components": {
                                "annual": {
                                    "value": "20000000",
                                    "unit": "USD",
                                    "form": "10-K",
                                    "accession": "0000123456-26-000000",
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                },
                                "current_ytd": {
                                    "value": "10000000",
                                    "unit": "USD",
                                    "form": "10-Q",
                                    "accession": accession,
                                    "start": "2026-01-01",
                                    "end": "2026-06-30",
                                },
                                "prior_ytd": {
                                    "value": "10000000",
                                    "unit": "USD",
                                    "form": "10-Q",
                                    "accession": accession,
                                    "start": "2025-01-01",
                                    "end": "2025-06-30",
                                },
                            },
                            "start": "2025-07-01",
                            "end": "2026-06-30",
                        }
                    },
                    "coverage": {
                        "status": "ppe_only",
                        "included": ["capital_expenditure_ppe"],
                    },
                    "start": "2025-07-01",
                    "end": "2026-06-30",
                },
                as_of,
            ),
            "interest_paid_ltm": {
                "value": "10000000",
                "unit": "USD",
                "start": "2025-07-01",
                "end": "2026-06-30",
            },
            "stock_based_compensation_ltm": {
                "value": "5000000",
                "unit": "USD",
                "accession": accession,
                "start": "2025-07-01",
                "end": "2026-06-30",
            },
            "cash_flow_quality": {"status": "supported", "reasons": []},
            "share_count_quality": {"status": "ok"},
            "sec_filing_evidence_manifest": filing_manifest,
            "weighted_average_diluted_shares": {
                "value": "105000000",
                "unit": "shares",
                "accession": accession,
            },
        },
        source_document_ids=[accession, "0000123456-26-000000"],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )
    session.add(fundamentals)
    session.commit()
    documents_by_id = {str(doc.id): doc for doc in session.scalars(select(Document))}

    claims, review_required = claims_coverage_screen(
        security,
        fundamentals,
        as_of,
        documents_by_id,
    )
    capital = session.scalar(
        select(CapitalStructureSnapshot)
        .where(CapitalStructureSnapshot.security_id == security.id)
        .order_by(CapitalStructureSnapshot.as_of.desc())
    )
    assert capital is not None
    finding = build_reverse_expectations_finding(
        session,
        security,
        as_of,
        inputs=ReverseExpectationsInputs(
            fundamentals=fundamentals,
            capital=capital,
            price=(Decimal("8.50"), as_of, None),
            maturity=DetectorMaturity.EXPERIMENTAL,
            filing_documents_by_id=documents_by_id,
        ),
        object_store=_fixture_store(session),
    )

    assert review_required is False
    assert claims["status"] == "clear"
    assert finding is not None
    assert finding.missing_core_evidence == ()
    cash_evidence = next(
        item for item in finding.evidence if item.evidence_type == "sec_xbrl_cash_flow_bridge"
    )
    coverage = cash_evidence.provenance["capital_expenditure_coverage"]
    assert coverage["status"] == "issuer_reported_total"
    resolution = coverage["issuer_reported_total_resolution"]
    assert resolution["accession"] == accession
    assert resolution["filing_provenance"]["canonical_url"] == target_url
    assert resolution["filing_provenance"]["linked_content"]["document_id"] == str(
        legacy_document.id
    )
    candidate = _workflow(session).record_finding(finding)
    assert (
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )["valuation_role"]
        == "underwritten_target"
    )
    session.refresh(legacy_document)
    assert legacy_document.provider_id == f"{accession}-index.htm"
    assert legacy_document.canonical_url.endswith(f"/{accession}-index.htm")

    tampered_provenance = deepcopy(filing_manifest)
    tampered_provenance["documents"][0]["fetch_provenance"]["provider_id"] = "wrong"  # type: ignore[index]
    tampered_provenance["manifest_hash"] = issuer_filing_manifest_hash(tampered_provenance)
    tampered_hash = deepcopy(filing_manifest)
    tampered_hash["manifest_hash"] = "0" * 64
    for tampered in (tampered_provenance, tampered_hash):
        fundamentals.metrics = {**fundamentals.metrics, "sec_filing_evidence_manifest": tampered}
        blocked, blocker = claims_coverage_screen(
            security,
            fundamentals,
            as_of,
            documents_by_id,
        )
        assert blocker is True
        assert blocked["status"] == "unknown"


def test_empty_claim_event_store_is_unknown_and_blocks_underwriting(session: Session) -> None:
    security = _security(session)
    _capital_structure(session, security)
    as_of = datetime.now(UTC)
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=as_of,
            period_end=date(2026, 6, 30),
            fiscal_period="LTM",
            metrics={
                **share_basis_metrics(as_of),
                "operating_cash_flow_ltm": {"value": "120000000", "unit": "USD"},
                "capital_expenditure_ltm": typed_metric_payload(
                    "capital_expenditure_ltm",
                    {
                        "accession": "0000000000-26-000001",
                        "fiscal_period": "LTM",
                        "value": "20000000",
                        "unit": "USD",
                        "coverage": {"status": "broader_economic_capex"},
                    },
                    as_of,
                ),
                "interest_paid_ltm": {"value": "10000000", "unit": "USD"},
                "restructuring_cash_ltm": {"value": "0", "unit": "USD"},
                "tra_payments_ltm": {"value": "0", "unit": "USD"},
                "stock_based_compensation_ltm": {
                    "value": "5000000",
                    "unit": "USD",
                    "accession": "0000000000-26-000001",
                },
                "cash_flow_quality": {"status": "supported", "reasons": []},
                "share_count_quality": {"status": "ok"},
            },
            source_document_ids=["0000000000-26-000001"],
            calculation_version="fixture.v1",
        )
    )
    session.commit()

    finding = build_reverse_expectations_finding(session, security, as_of)

    assert finding is not None
    assert (
        "Pro-forma acquisitions, commitments and other mandatory common-equity claims review"
        in (finding.missing_core_evidence)
    )
    claims_screen = finding.evidence[1].provenance["common_equity_claims_screen"]
    assert claims_screen["status"] == "unknown"
    assert claims_screen["coverage_status"] == "incomplete"


def test_unresolved_sec_document_keeps_claims_coverage_unknown(session: Session) -> None:
    security = _security(session)
    as_of = datetime.now(UTC)
    accession = "0000000000-26-000001"
    filing_manifest = _add_sec_claims_coverage(session, security.id, as_of, accession=accession)
    source = session.scalar(select(Source).where(Source.name == "sec_edgar"))
    assert source is not None
    unresolved = Document(
        source_id=source.id,
        provider_id="0000000000-26-000002",
        canonical_url="https://www.sec.gov/Archives/unresolved-index.html",
        title="Example Corp Form 8-K",
        content_type="text/html",
        object_key="fixture/unresolved-index",
        normalized_text="Filing index without the primary body.",
        sha256="a" * 64,
        simhash=2,
        market_session="regular",
        published_at=as_of - timedelta(days=5),
        first_seen_at=as_of - timedelta(days=5),
        retrieved_at=as_of - timedelta(days=5),
        effective_at=as_of - timedelta(days=5),
        provider_metadata={
            "form": "8-K",
            "primary_document_resolved": False,
            "authenticated_origin": "https://www.sec.gov",
        },
    )
    session.add(unresolved)
    session.flush()
    cluster = EventCluster(
        canonical_document_id=unresolved.id,
        cluster_key="fixture:unresolved-8k",
        headline="Example Corp Form 8-K",
    )
    session.add(cluster)
    session.flush()
    session.add_all(
        [
            EventDocument(event_cluster_id=cluster.id, document_id=unresolved.id),
            MarketEvent(
                event_cluster_id=cluster.id,
                security_id=security.id,
                archetype=EventArchetype.CORPORATE_ACTION,
                subtype="unclassified",
                headline="Example Corp Form 8-K",
                summary="Index only",
                confidence=0.5,
                entity_confidence=0.99,
                financial_drivers=[],
                published_at=unresolved.published_at,
                model_run_id=None,
            ),
        ]
    )
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=as_of,
        period_end=date(2026, 6, 30),
        fiscal_period="LTM",
        metrics={
            "sec_filing_evidence_manifest": filing_manifest
            | {
                "complete": False,
                "listed_accessions": [accession, "0000000000-26-000002"],
                "documents": [
                    *filing_manifest["documents"],  # type: ignore[misc]
                    {
                        "accession": "0000000000-26-000002",
                        "form": "8-K",
                        "accepted_at": unresolved.published_at.isoformat(),
                        "primary_document": "unresolved-index.html",
                        "status": "unresolved",
                        "document_id": None,
                        "sha256": None,
                    },
                ],
            }
        },
        source_document_ids=[accession],
        calculation_version="fixture.v1",
    )
    session.add(fundamentals)
    session.flush()

    screen, review_required = claims_coverage_screen(
        security,
        fundamentals,
        as_of,
        {str(document.id): document for document in session.scalars(select(Document))},
    )

    assert review_required is True
    assert screen["status"] == "unknown"
    assert screen["coverage_status"] == "incomplete"
    assert screen["unresolved_accessions"] == ["0000000000-26-000002"]


def test_detector_upgrade_expires_old_screen_even_when_new_scan_has_no_finding(
    session: Session,
) -> None:
    security = _security(session)
    workflow = _workflow(session)
    old_candidate = workflow.record_finding(_finding(security, DetectorMaturity.EXPERIMENTAL))

    def reject_ledger_write(*_: object) -> None:
        raise RuntimeError("controlled detector ledger failure")

    event.listen(CandidateStatusTransition, "before_insert", reject_ledger_write)
    try:
        with pytest.raises(RuntimeError, match="controlled detector ledger failure"):
            run_reverse_expectations_scan(session, datetime.now(UTC))
    finally:
        event.remove(CandidateStatusTransition, "before_insert", reject_ledger_write)
    session.rollback()
    session.refresh(old_candidate)
    assert old_candidate.status == CandidateStatus.SCORED

    assert run_reverse_expectations_scan(session, datetime.now(UTC)) == []

    session.refresh(old_candidate)
    assert old_candidate.status.value == "expired"
    transition = session.scalar(
        select(CandidateStatusTransition).where(
            CandidateStatusTransition.candidate_id == old_candidate.id,
            CandidateStatusTransition.new_status == CandidateStatus.EXPIRED,
        )
    )
    assert transition is not None
    assert transition.reason == "detector_calculation_version_superseded"
    assert transition.workflow_name == "after_close_universe_scans"
    assert transition.expiry_cutoff is not None

    count = session.query(CandidateStatusTransition).count()
    assert run_reverse_expectations_scan(session, datetime.now(UTC)) == []
    assert session.query(CandidateStatusTransition).count() == count


@pytest.mark.parametrize("outside_bounds", [False, True])
def test_market_refresh_expiry_is_audited_and_idempotent(
    session: Session, monkeypatch: pytest.MonkeyPatch, outside_bounds: bool
) -> None:
    security = _security(session)
    candidate = _workflow(session).record_finding(_finding(security, DetectorMaturity.EXPERIMENTAL))
    security.market_data_as_of = datetime.now(UTC)
    session.commit()

    def unavailable(*_args: object, **_kwargs: object) -> None:
        if outside_bounds:
            raise ReverseDCFOutOfBoundsError("fixture outside approved range")

    monkeypatch.setattr(
        "quant_research.services.reverse_expectations_scan.build_reverse_expectations_finding",
        unavailable,
    )

    def reject_ledger_write(*_: object) -> None:
        raise RuntimeError("controlled market refresh ledger failure")

    event.listen(CandidateStatusTransition, "before_insert", reject_ledger_write)
    try:
        with pytest.raises(RuntimeError, match="controlled market refresh ledger failure"):
            refresh_all_candidate_market_features(session)
    finally:
        event.remove(CandidateStatusTransition, "before_insert", reject_ledger_write)
    session.rollback()
    session.refresh(candidate)
    assert candidate.status == CandidateStatus.SCORED

    assert (
        refresh_all_candidate_market_features(session, workflow_run_id="market-refresh-test-run")
        == 1
    )
    assert CandidateStatus(candidate.status) == CandidateStatus.EXPIRED
    transition = session.scalar(
        select(CandidateStatusTransition).where(
            CandidateStatusTransition.candidate_id == candidate.id,
            CandidateStatusTransition.new_status == CandidateStatus.EXPIRED,
        )
    )
    assert transition is not None
    assert transition.reason == (
        "reverse_dcf_growth_out_of_bounds"
        if outside_bounds
        else "reverse_expectations_inputs_unavailable_after_market_refresh"
    )
    assert transition.workflow_run_id == "market-refresh-test-run"
    assert transition.expiry_cutoff is not None

    count = session.query(CandidateStatusTransition).count()
    # An expired candidate leaves the refresh scope, so a rerun writes no second expiry.
    assert (
        refresh_all_candidate_market_features(session, workflow_run_id="market-refresh-test-run")
        == 0
    )
    assert session.query(CandidateStatusTransition).count() == count


def test_reverse_scan_isolates_and_records_out_of_bounds_security(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_of = datetime.now(UTC)
    run = DetectorRun(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        detector_version="reverse-expectations.v8",
        as_of=as_of,
        universe_as_of=as_of,
        input_manifest={"scope": "fixture"},
        status="running",
        maturity_status=DetectorMaturity.EXPERIMENTAL,
    )
    session.add(run)
    session.flush()

    def outside_bounds(*args: object, **kwargs: object) -> None:
        raise ReverseDCFOutOfBoundsError("fixture outside approved range")

    monkeypatch.setattr(
        "quant_research.services.reverse_expectations_scan.build_reverse_expectations_finding",
        outside_bounds,
    )

    assert run_reverse_expectations_scan(session, as_of, run) == []
    assert run.input_manifest["reverse_dcf_out_of_bounds_count"] == 1
    assert run.input_manifest["reverse_dcf_out_of_bounds_security_ids"] == [
        str(_security(session).id)
    ]


def test_daily_reverse_scan_version_matches_finding_version(session: Session) -> None:
    now = datetime.now(UTC)
    run_resumable_universe_scans(session, now, research_session=now.date())

    run = session.scalar(
        select(DetectorRun).where(DetectorRun.detector_type == DetectorType.REVERSE_EXPECTATIONS)
    )
    assert run is not None
    assert run.detector_version == REVERSE_EXPECTATIONS_CALCULATION_VERSION


def test_current_detector_replaces_old_exact_input_preparation_and_preserves_approvals(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_paper_underwriting_resolution import _candidate

    as_of = datetime.now(UTC)
    _security(session)  # Completed, captured price used by the imported candidate fixture.
    with monkeypatch.context() as previous:
        previous.setattr(
            "quant_research.services.reverse_expectations_scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION",
            "reverse-expectations.v21",
        )
        _, security = _candidate(session)
        old_run = DetectorRun(
            detector_type=DetectorType.REVERSE_EXPECTATIONS,
            detector_version="reverse-expectations.v21",
            as_of=as_of + timedelta(minutes=1),
            universe_as_of=as_of + timedelta(minutes=1),
            input_manifest={},
            status="running",
            maturity_status=DetectorMaturity.EXPERIMENTAL,
        )
        session.add(old_run)
        session.flush()
        old = run_reverse_expectations_scan(session, old_run.as_of, old_run)[0]
    old_feature = session.get(FeatureSnapshot, old.feature_snapshot_id)
    assert old_feature is not None
    old_fingerprint = old_feature.source_timestamps[DISCOVERY_INPUT_FINGERPRINT_KEY]
    assert old_feature.calculation_version != REVERSE_EXPECTATIONS_CALCULATION_VERSION
    old.status = CandidateStatus.VALUATION_READY
    approved = _workflow(session).record_finding(
        _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
            update={"calculation_version": "reverse-expectations.v21", "as_of": as_of}
        )
    )
    approved.status = CandidateStatus.APPROVED_TRADE_INTENT
    session.commit()
    current_run = DetectorRun(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        detector_version=REVERSE_EXPECTATIONS_CALCULATION_VERSION,
        as_of=as_of + timedelta(minutes=2),
        universe_as_of=as_of + timedelta(minutes=2),
        input_manifest={},
        status="running",
        maturity_status=DetectorMaturity.EXPERIMENTAL,
    )
    session.add(current_run)
    session.flush()

    replacement = run_reverse_expectations_scan(session, current_run.as_of, current_run)[0]

    current_feature = session.get(FeatureSnapshot, replacement.feature_snapshot_id)
    assert current_feature is not None
    assert current_feature.calculation_version == REVERSE_EXPECTATIONS_CALCULATION_VERSION
    assert current_feature.source_timestamps[DISCOVERY_INPUT_FINGERPRINT_KEY] == old_fingerprint
    assert current_run.input_manifest["exact_retry_skip_count"] == 0
    session.refresh(old)
    session.refresh(approved)
    assert old.status == CandidateStatus.EXPIRED
    assert approved.status == CandidateStatus.APPROVED_TRADE_INTENT
    transition = session.scalar(
        select(CandidateStatusTransition).where(
            CandidateStatusTransition.candidate_id == old.id,
            CandidateStatusTransition.reason == "evidence_input_superseded",
        )
    )
    assert transition is not None
    session.refresh(old_feature)
    assert old_feature.calculation_version == "reverse-expectations.v21"
    assert old_feature.source_timestamps[DISCOVERY_INPUT_FINGERPRINT_KEY] == old_fingerprint


def test_reverse_scan_replays_eligibility_before_a_later_universe_refresh(
    session: Session,
) -> None:
    security = _security(session)
    scan_as_of = datetime.now(UTC)
    input_as_of = scan_as_of - timedelta(minutes=30)
    from quant_research.services.market_calendar import latest_completed_us_equity_session

    completed_day = latest_completed_us_equity_session(scan_as_of)
    completed_label = datetime(
        completed_day.year, completed_day.month, completed_day.day, 4, tzinfo=UTC
    )
    from quant_research.clock import SimulationClock, use_clock

    with use_clock(SimulationClock(input_as_of)):
        _capital_structure(session, security)
    session.add_all(
        [
            PriceBar(
                security_id=security.id,
                timestamp=completed_label,
                created_at=input_as_of,
                open=Decimal("8.50"),
                high=Decimal("8.50"),
                low=Decimal("8.50"),
                close=Decimal("8.50"),
                volume=1_000_000,
                feed="sip",
                delay_seconds=0,
            ),
        ]
    )
    session.commit()
    historical_snapshot = session.scalar(
        select(SecurityEligibilitySnapshot)
        .where(SecurityEligibilitySnapshot.security_id == security.id)
        .order_by(SecurityEligibilitySnapshot.captured_at.desc())
    )
    assert historical_snapshot is not None

    later = scan_as_of + timedelta(days=1)
    later_input = active_security_inputs(session, later.date())[0].model_copy(
        update={
            "sector": "Financials",
            "market_cap": Decimal("100000000"),
            "market_cap_as_of": later,
            "avg_daily_dollar_volume": Decimal("1000000"),
            "liquidity_as_of": later,
            "eligibility_price": Decimal("1"),
            "eligibility_price_as_of": later,
        }
    )
    refresh_point_in_time_universe(
        session,
        [later_input],
        later.date(),
        captured_at=later,
    )
    run = DetectorRun(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        detector_version=REVERSE_EXPECTATIONS_CALCULATION_VERSION,
        as_of=scan_as_of,
        universe_as_of=scan_as_of,
        input_manifest={"scope": "historical-regression"},
        status="running",
        maturity_status=DetectorMaturity.EXPERIMENTAL,
    )
    session.add(run)
    session.flush()

    candidates = run_reverse_expectations_scan(
        session, scan_as_of, run, object_store=_fixture_store(session)
    )

    assert len(candidates) == 1
    prior = candidates[0]
    prior_snapshot = session.get(FeatureSnapshot, prior.feature_snapshot_id)
    assert prior_snapshot is not None
    prior_fingerprint = prior_snapshot.source_timestamps[DISCOVERY_INPUT_FINGERPRINT_KEY]
    assert run.input_manifest["eligibility_snapshot_ids"] == [str(historical_snapshot.id)]

    exact_run = DetectorRun(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        detector_version=REVERSE_EXPECTATIONS_CALCULATION_VERSION,
        as_of=scan_as_of + timedelta(minutes=1),
        universe_as_of=scan_as_of + timedelta(minutes=1),
        input_manifest={"scope": "same-lineage-retry"},
        status="running",
        maturity_status=DetectorMaturity.EXPERIMENTAL,
    )
    session.add(exact_run)
    session.flush()
    transition_count_before_exact_retry = session.query(CandidateStatusTransition).count()
    assert (
        run_reverse_expectations_scan(
            session,
            scan_as_of + timedelta(minutes=1),
            exact_run,
            object_store=_fixture_store(session),
        )
        == []
    )
    assert exact_run.input_manifest["exact_retry_skip_count"] == 1
    assert exact_run.input_manifest["changed_input_rescan_count"] == 0
    assert session.query(CandidateStatusTransition).count() == transition_count_before_exact_retry

    preparation_candidates: list[Candidate] = []
    for status in (
        CandidateStatus.DAILY_QUEUE,
        CandidateStatus.EVIDENCE_GATHERING,
        CandidateStatus.VALUATION_READY,
        CandidateStatus.READY_FOR_REVIEW,
        CandidateStatus.APPROVED_TRADE_INTENT,
    ):
        candidate = _workflow(session).record_finding(
            _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
                update={
                    "as_of": scan_as_of - timedelta(hours=1),
                    "calculation_version": REVERSE_EXPECTATIONS_CALCULATION_VERSION,
                }
            )
        )
        candidate.status = status
        preparation_candidates.append(candidate)
    session.commit()

    corrected_price_at = scan_as_of + timedelta(minutes=2)
    # Same session, and before the scan when that session completed earlier today.
    corrected_label = min(completed_label.replace(hour=21), scan_as_of - timedelta(minutes=2))
    session.add(
        PriceBar(
            security_id=security.id,
            timestamp=corrected_label,
            created_at=corrected_price_at,
            open=Decimal("8.25"),
            high=Decimal("8.25"),
            low=Decimal("8.25"),
            close=Decimal("8.25"),
            volume=1_000_000,
            feed="sip",
            delay_seconds=0,
        )
    )
    session.commit()
    changed_run = DetectorRun(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        detector_version=REVERSE_EXPECTATIONS_CALCULATION_VERSION,
        as_of=scan_as_of + timedelta(minutes=3),
        universe_as_of=scan_as_of + timedelta(minutes=3),
        input_manifest={"scope": "changed-price-lineage"},
        status="running",
        maturity_status=DetectorMaturity.EXPERIMENTAL,
    )
    session.add(changed_run)
    session.flush()
    changed = run_reverse_expectations_scan(
        session,
        scan_as_of + timedelta(minutes=3),
        changed_run,
        workflow_run_id="reverse-changed-input",
    )
    assert len(changed) == 1
    replacement = changed[0]
    replacement_snapshot = session.get(FeatureSnapshot, replacement.feature_snapshot_id)
    assert replacement_snapshot is not None
    assert (
        replacement_snapshot.source_timestamps[DISCOVERY_INPUT_FINGERPRINT_KEY] != prior_fingerprint
    )
    session.refresh(prior)
    assert prior.status == CandidateStatus.EXPIRED
    assert changed_run.input_manifest["changed_input_rescan_count"] == 1
    assert changed_run.input_manifest["changed_input_replacement_count"] == 1
    assert changed_run.input_manifest["changed_input_no_longer_qualifies_count"] == 0
    assert changed_run.input_manifest["superseded_preparation_candidate_count"] == 5
    assert changed_run.input_manifest["changed_input_rescan_deltas"][0][
        "prior_candidate_id"
    ] == str(prior.id)
    for candidate in preparation_candidates[:-1]:
        session.refresh(candidate)
        assert candidate.status == CandidateStatus.EXPIRED
    approved_candidate = preparation_candidates[-1]
    session.refresh(approved_candidate)
    assert approved_candidate.status == CandidateStatus.APPROVED_TRADE_INTENT
    superseded_ids = {
        candidate_id
        for candidate_id in session.scalars(
            select(CandidateStatusTransition.candidate_id).where(
                CandidateStatusTransition.reason == "evidence_input_superseded"
            )
        )
    }
    expected_superseded_ids = {
        prior.id,
        *(candidate.id for candidate in preparation_candidates[:-1]),
    }
    assert superseded_ids == expected_superseded_ids

    session.add(
        PriceBar(
            security_id=security.id,
            timestamp=corrected_label + timedelta(minutes=1),
            created_at=scan_as_of + timedelta(minutes=4),
            open=Decimal("8.00"),
            high=Decimal("8.00"),
            low=Decimal("8.00"),
            close=Decimal("8.00"),
            volume=1_000_000,
            feed="sip",
            delay_seconds=0,
        )
    )
    session.commit()
    artifact_counts = {
        "candidate": session.query(Candidate).count(),
        "snapshot": session.query(FeatureSnapshot).count(),
        "evidence": session.query(EvidenceItem).count(),
        "transition": session.query(CandidateStatusTransition).count(),
    }
    failed_run = DetectorRun(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        detector_version=REVERSE_EXPECTATIONS_CALCULATION_VERSION,
        as_of=scan_as_of + timedelta(minutes=5),
        universe_as_of=scan_as_of + timedelta(minutes=5),
        input_manifest={"scope": "failed-replacement"},
        status="running",
        maturity_status=DetectorMaturity.EXPERIMENTAL,
    )
    session.add(failed_run)
    session.flush()

    def reject_transition(*_: object) -> None:
        raise RuntimeError("controlled reverse replacement transition failure")

    event.listen(CandidateStatusTransition, "before_insert", reject_transition)
    try:
        with pytest.raises(
            RuntimeError,
            match="controlled reverse replacement transition failure",
        ):
            run_reverse_expectations_scan(
                session,
                scan_as_of + timedelta(minutes=5),
                failed_run,
                workflow_run_id="reverse-failed-replacement",
            )
    finally:
        event.remove(CandidateStatusTransition, "before_insert", reject_transition)
    session.rollback()
    session.refresh(replacement)
    assert replacement.status == CandidateStatus.SCORED
    assert session.query(Candidate).count() == artifact_counts["candidate"]
    assert session.query(FeatureSnapshot).count() == artifact_counts["snapshot"]
    assert session.query(EvidenceItem).count() == artifact_counts["evidence"]
    assert session.query(CandidateStatusTransition).count() == artifact_counts["transition"]


@pytest.mark.parametrize("replacement_score", [None, 54])
def test_changed_reverse_inputs_without_a_qualifying_finding_expire_all_preparation_candidates(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    replacement_score: int | None,
) -> None:
    security = _security(session)
    scan_as_of = datetime.now(UTC).replace(microsecond=0)
    statuses = (
        CandidateStatus.SCORED,
        CandidateStatus.DAILY_QUEUE,
        CandidateStatus.EVIDENCE_GATHERING,
        CandidateStatus.VALUATION_READY,
        CandidateStatus.READY_FOR_REVIEW,
        CandidateStatus.APPROVED_TRADE_INTENT,
    )
    prior_candidates: list[Candidate] = []
    for days_ago, status in enumerate(statuses):
        candidate = _workflow(session).record_finding(
            _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
                update={
                    "as_of": scan_as_of - timedelta(days=days_ago),
                    "calculation_version": REVERSE_EXPECTATIONS_CALCULATION_VERSION,
                }
            ),
            input_fingerprint="prior-input-fingerprint",
        )
        candidate.status = status
        prior_candidates.append(candidate)
    session.commit()
    run = DetectorRun(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        detector_version=REVERSE_EXPECTATIONS_CALCULATION_VERSION,
        as_of=scan_as_of + timedelta(minutes=1),
        universe_as_of=scan_as_of + timedelta(minutes=1),
        input_manifest={"scope": "changed-input-no-finding"},
        status="running",
        maturity_status=DetectorMaturity.EXPERIMENTAL,
    )
    session.add(run)
    session.flush()
    monkeypatch.setattr(
        "quant_research.services.reverse_expectations_scan._reverse_input_fingerprint",
        lambda *_: "corrected-input-fingerprint",
    )
    replacement_finding = (
        None
        if replacement_score is None
        else _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
            update={"research_priority_score": replacement_score}
        )
    )
    monkeypatch.setattr(
        "quant_research.services.reverse_expectations_scan.build_reverse_expectations_finding",
        lambda *_, **__: replacement_finding,
    )

    assert (
        run_reverse_expectations_scan(
            session,
            scan_as_of + timedelta(minutes=1),
            run,
            workflow_run_id="reverse-no-longer-qualifies",
        )
        == []
    )

    for candidate in prior_candidates[:-1]:
        session.refresh(candidate)
        assert candidate.status == CandidateStatus.EXPIRED
    approved = prior_candidates[-1]
    session.refresh(approved)
    assert approved.status == CandidateStatus.APPROVED_TRADE_INTENT
    expired_ids = set(
        session.scalars(
            select(CandidateStatusTransition.candidate_id).where(
                CandidateStatusTransition.reason == "discovery_inputs_no_longer_qualify"
            )
        )
    )
    assert expired_ids == {candidate.id for candidate in prior_candidates[:-1]}
    assert run.input_manifest["changed_input_no_longer_qualifies_count"] == 1
    assert run.input_manifest["no_longer_qualifying_preparation_candidate_count"] == 5

    transition_count = session.query(CandidateStatusTransition).count()
    assert (
        run_reverse_expectations_scan(
            session,
            scan_as_of + timedelta(minutes=2),
            workflow_run_id="reverse-no-longer-qualifies-retry",
        )
        == []
    )
    assert session.query(CandidateStatusTransition).count() == transition_count


def test_no_finding_preparation_expiry_rolls_back_as_one_unit(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security = _security(session)
    scan_as_of = datetime.now(UTC).replace(microsecond=0)
    prior_candidates: list[Candidate] = []
    for days_ago, status in enumerate(
        (
            CandidateStatus.SCORED,
            CandidateStatus.DAILY_QUEUE,
            CandidateStatus.EVIDENCE_GATHERING,
            CandidateStatus.VALUATION_READY,
            CandidateStatus.READY_FOR_REVIEW,
        )
    ):
        candidate = _workflow(session).record_finding(
            _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
                update={
                    "as_of": scan_as_of - timedelta(days=days_ago),
                    "calculation_version": REVERSE_EXPECTATIONS_CALCULATION_VERSION,
                }
            ),
            input_fingerprint="prior-input-fingerprint",
        )
        candidate.status = status
        prior_candidates.append(candidate)
    session.commit()
    monkeypatch.setattr(
        "quant_research.services.reverse_expectations_scan._reverse_input_fingerprint",
        lambda *_: "corrected-input-fingerprint",
    )
    monkeypatch.setattr(
        "quant_research.services.reverse_expectations_scan.build_reverse_expectations_finding",
        lambda *_, **__: None,
    )
    transition_count = session.query(CandidateStatusTransition).count()

    def reject_transition(*_: object) -> None:
        raise RuntimeError("controlled no-finding transition failure")

    event.listen(CandidateStatusTransition, "before_insert", reject_transition)
    try:
        with pytest.raises(RuntimeError, match="controlled no-finding transition failure"):
            run_reverse_expectations_scan(
                session,
                scan_as_of + timedelta(minutes=1),
                workflow_run_id="reverse-no-finding-rollback",
            )
    finally:
        event.remove(CandidateStatusTransition, "before_insert", reject_transition)
    session.rollback()

    for candidate in prior_candidates:
        session.refresh(candidate)
    assert [candidate.status for candidate in prior_candidates] == list(
        (
            CandidateStatus.SCORED,
            CandidateStatus.DAILY_QUEUE,
            CandidateStatus.EVIDENCE_GATHERING,
            CandidateStatus.VALUATION_READY,
            CandidateStatus.READY_FOR_REVIEW,
        )
    )
    assert session.query(CandidateStatusTransition).count() == transition_count


def test_reverse_dcf_out_of_bounds_uses_typed_fail_closed_error() -> None:
    with pytest.raises(ReverseDCFOutOfBoundsError):
        solve_implied_growth(Decimal("1000000000000"), Decimal("100"))


def test_invalid_denominator_is_a_calibrated_screen_flag_not_a_false_rejection(
    session: Session,
) -> None:
    security = _security(session)
    finding = _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
        update={
            "research_priority_score": 63,
            "preliminary_valuation": {
                "method": "reverse_equity_dcf",
                "quality_adjustments": ["reported_ocf_requires_normalization"],
            },
        }
    )
    candidate = _workflow(session).record_finding(finding)

    audit = audit_candidate_evidence(session, candidate)

    assert candidate.bucket == "C - screen flag only"
    assert audit["audit"]["research_action"] == "advance_to_diligence"
    assert audit["audit"]["calibration"] == "stage_calibrated"
    implied = solve_implied_growth(Decimal("700"), Decimal("100"))
    assert Decimal("-0.20") < implied < Decimal("0.05")


def test_appn_style_contingent_asset_and_equity_bridge() -> None:
    recovery = Decimal("198.35")
    bridge = equity_value_from_bridge(
        Decimal("900"), Decimal("100"), Decimal("300"), contingent_asset_value=recovery
    )
    assert abs(bridge - (Decimal("700") + recovery)) < Decimal("0.0000001")
