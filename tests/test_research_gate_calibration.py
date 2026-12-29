from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import CandidateStatusTransition
from quant_research.domain.enums import CandidateStatus, DetectorMaturity
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.evaluation import audit_candidate_evidence
from quant_research.services.reverse_expectations_scan import (
    REVERSE_EXPECTATIONS_CALCULATION_VERSION,
    run_reverse_expectations_scan,
)
from quant_research.services.sec_evidence_resolution import resolve_issuer_reported_total_capex
from tests.test_sec_evidence_resolution import _capex_payload
from tests.trade_ready_support import _finding, _fixture_store, _security, _workflow


@pytest.mark.parametrize("unit", ["USD_million", "USD_Million", "USD_per_share"])
def test_supported_extractor_currency_units_are_usable(unit):
    from quant_research.db.models import Claim
    from quant_research.services.evaluation import _claim_quality

    text = "The Company reported earnings of $5 million, or $5 per share."
    claim = Claim(
        id=uuid4(),
        actor="Company",
        metric="earnings",
        value=Decimal(5),
        unit=unit,
        evidence_text=text,
        evidence_start=0,
        evidence_end=len(text),
        confidence=0.95,
    )
    assert _claim_quality(claim, text)["reliable_for_valuation"]


def test_bounded_capital_remains_unvalued_in_reverse_model_without_endpoint_support():
    from quant_research.db.models import CapitalStructureSnapshot
    from quant_research.processing.reverse_cash_flows import select_cash_flows
    from quant_research.services.reverse_expectations_scan import _assess_reverse_quality
    from tests.test_fundamental_persistence import _payo_bounded_fundamentals

    fundamental = _payo_bounded_fundamentals()
    for name, value in (
        ("operating_cash_flow_ltm", "100000000"),
        ("capital_expenditure_ltm", "20000000"),
        ("interest_paid_ltm", "1000000"),
    ):
        fundamental.metrics[name] = {
            "value": value,
            "unit": "USD",
            "start": "2025-07-01",
            "end": "2026-06-30",
        }
    flows = select_cash_flows(fundamental.metrics)
    assert flows is not None
    quality = _assess_reverse_quality(
        fundamental,
        CapitalStructureSnapshot(debt=Decimal("8905000")),
        flows,
        has_source_bounded_sbc_treatment=True,
        common_equity_claims_review_required=False,
    )
    assert quality is not None and quality.cash_bridge_unreconciled
    assert (
        "Source-bounded capital sensitivity for the selected valuation model"
        in quality.missing_core
    )


def test_customer_advance_investing_cash_is_deducted_once_with_source_lineage():
    from quant_research.domain.financials import SourceReference
    from quant_research.processing.reverse_cash_flows import build_reverse_cash_flows

    inputs = dict(
        security_id=uuid4(),
        as_of=datetime.now(UTC),
        operating_cash_flow=Decimal("425454000"),
        capital_expenditure=Decimal("69502000"),
        interest_paid=Decimal("0"),
        assumed_tax_rate=Decimal("0.25"),
        restructuring_cash=Decimal("0"),
        tra_payments=Decimal("0"),
        restructuring_in_cfo=True,
        tra_in_cfo=True,
    )
    reported = build_reverse_cash_flows(**inputs)
    funding = reported.reported_operating_cash_flow.model_copy(
        update={
            "metric_id": "source:ltm-customer-advance-funding",
            "metric_name": "net_customer_cash_advance_funding_in_investing",
            "value": Decimal("58227000") + Decimal("42559000") - Decimal("28529000"),
            "source": SourceReference(
                document="issuer-annual-and-current-quarter",
                location="Net originations and collections of customer cash advances; investing",
            ),
        }
    )
    corrected = build_reverse_cash_flows(**inputs, customer_cash_advance_funding=funding)
    assert corrected.reported_operating_cash_flow.value == Decimal("425454000")
    assert corrected.owner_cash == Decimal("283695000")
    assert corrected.owner_cash - Decimal("49837000") == Decimal("233858000")
    deductions = corrected.owner_cash_bridge.adjustments
    assert [item.amount for item in deductions] == [Decimal("-69502000"), Decimal("-72257000")]
    assert funding in corrected.owner_cash_bridge.source_metrics
    assert deductions[1].source_value_factors == {funding.metric_id: Decimal("-1")}


@pytest.mark.parametrize(
    ("metric", "text", "value", "valuation"),
    [
        (
            "restructuring_charge",
            "The Company reported a cash restructuring charge of $25 million.",
            "25",
            True,
        ),
        ("debt", "The Company has term loan obligations of $100 million.", "100", True),
        (None, "The Company filed Form 8-K regarding the merger.", "8", False),
        ("revenue", "Annual revenue for Davis Polk was $6 million.", "6", False),
    ],
)
def test_claim_reliability_checks_financial_meaning_and_supported_aliases(
    metric, text, value, valuation
):
    from quant_research.db.models import Claim
    from quant_research.services.evaluation import _claim_quality

    claim = Claim(
        id=uuid4(),
        actor="Company",
        metric=metric,
        value=Decimal(value),
        unit="USD_million",
        evidence_text=text,
        evidence_start=0,
        evidence_end=len(text),
        confidence=0.95,
    )
    quality = _claim_quality(claim, text)
    assert quality["reliable_for_valuation"] is valuation
    assert quality["exact_span"] is True


@pytest.mark.parametrize(
    "status",
    [
        "blocked_unreconciled_cash_bridge",
        "blocked_unreconciled_transition_cash",
        "blocked_unreconciled_finance_lease_claims",
        "blocked_unreconciled_common_equity_ownership",
    ],
)
def test_source_correction_retains_existing_research_across_version_change(
    session, monkeypatch, status
):
    security = _security(session)
    as_of = datetime.now(UTC)
    finding = _finding(security, DetectorMaturity.EXPERIMENTAL)
    prior = _workflow(session).record_finding(
        finding.model_copy(
            update={"as_of": as_of - timedelta(days=1), "calculation_version": "previous-version"}
        )
    )
    prior.status = CandidateStatus.READY_FOR_REVIEW
    session.commit()
    diagnostic = finding.model_copy(
        update={
            "as_of": as_of,
            "calculation_version": REVERSE_EXPECTATIONS_CALCULATION_VERSION,
            "research_priority_score": 31,
            "preliminary_valuation": {
                "status": status,
                "quality_adjustments": ["reported_ocf_requires_normalization"],
            },
            "market_implied_assumption": "Not calculated: current cash bridge unresolved.",
            "missing_core_evidence": ("Current cash-interest add-back",),
            "missing_confirmatory_evidence": ("Evidence that operating retention is stabilizing",),
        }
    )
    monkeypatch.setattr(
        "quant_research.services.reverse_expectations_scan.build_reverse_expectations_finding",
        lambda *a, **kw: diagnostic,
    )
    successors = run_reverse_expectations_scan(session, as_of)
    assert len(successors) == 1
    successor = successors[0]
    assert successor.status == CandidateStatus.SCORED
    assert successor.final_score == 31
    assert "valuation_contract" not in successor.research_priority["preliminary_valuation"]
    audit = audit_candidate_evidence(session, successor)
    assert audit["audit"]["research_action"] == "advance_to_diligence"
    assert audit["audit"]["calibration"] == "stage_calibrated"
    assert not audit["evidence"]["valuation_present"]
    assert not audit["evidence"]["expectations_gap_present"]
    assert (
        "missing_valuation_or_market_implied_expectations"
        in audit["audit"]["core_execution_blockers"]
    )
    assumptions = lineage_aware_research_assumptions(
        session, successor, security, object_store=_fixture_store(session)
    )
    assert "valuation_contract" not in assumptions
    snapshot = _workflow(session).create_research_snapshot(successor.id, assumptions)
    assert snapshot.valuation_run_id is None
    assert snapshot.payload["assumptions"]["underwriting_resolution"]["status"] == "blocked"
    assert "missing_typed_valuation_contract" in snapshot.readiness_failures
    retry = _workflow(session).create_research_snapshot(successor.id, assumptions)
    assert retry.id == snapshot.id
    assert audit["audit"]["confirmatory_gaps_not_automatic_blockers"] == [
        "Evidence that operating retention is stabilizing"
    ]
    session.refresh(prior)
    assert prior.status == CandidateStatus.EXPIRED
    assert (
        session.scalar(
            select(CandidateStatusTransition.reason).where(
                CandidateStatusTransition.candidate_id == prior.id
            )
        )
        == "evidence_input_superseded"
    )


@pytest.mark.parametrize(
    "defect",
    [None, "missing_component", "wrong_period", "balance_sheet_only", "duplicate", "unknown"],
)
def test_capex_accepts_separate_source_spending_without_nonexistent_software_tag(defect):
    accession = "0000837465-26-000022"
    payload = _capex_payload(
        accession=accession,
        annual="31800000",
        current="18400000",
        prior="16100000",
        selected="34200000",
    )
    intangible = deepcopy(payload["components"]["capital_expenditure_ppe"])
    for period, amount in [("annual", "800000"), ("current_ytd", "0"), ("prior_ytd", "700000")]:
        intangible["components"][period]["value"] = amount
    payload["components"]["capital_expenditure_intangibles"] = intangible
    payload["components"]["capital_expenditure_ppe"]["value"] = "34100000"
    intangible["value"] = "100000"
    text = (
        "Cash flows from investing activities:\n"
        "Capital expenditures | ( 18.4 ) | | | ( 16.1 ) |\n"
        "Investment in golf-related ventures | ( 0.6 ) | ( 0.6 )\n"
        "Acquisition of intangible assets | — | | | ( 0.7 ) |\n"
        "Distributions from equity method investments | 5.6 | | | — |\n"
        "Proceeds from sale of business line, net of cash retained | 820.1 | | | 286.0 |\n"
        "Net cash provided by investing activities - continuing operations"
    )
    if defect == "missing_component":
        del payload["components"]["capital_expenditure_intangibles"]
        payload["value"] = "34100000"
    elif defect == "wrong_period":
        intangible["components"]["prior_ytd"]["end"] = "2025-03-31"
    elif defect == "balance_sheet_only":
        text = text.replace("Acquisition of intangible assets", "Intangible assets, net")
    elif defect == "duplicate":
        text = text.replace(
            "Net cash", "Acquisition of intangible assets | — | ( 0.7 ) |\nNet cash"
        )
    elif defect == "unknown":
        text = text.replace("Net cash", "Other investing outflows | ( 0.6 ) | ( 0.6 )\nNet cash")
    result = resolve_issuer_reported_total_capex(
        text=text,
        document_id="primary",
        accession=accession,
        form="10-Q",
        issuer_cik="837465",
        expected_issuer_cik="837465",
        cutoff=date(2026, 9, 9),
        capex_payload=payload,
    )
    if defect:
        assert result is None
    else:
        assert result is not None
        assert result["selected_ltm_value"] == "34200000"
        assert len(result["component_rows"]) == 2
        assert "capital_expenditure_software" not in result["component_keys"]
        assert text[result["evidence_start"] : result["evidence_end"]] == result["evidence_text"]


@pytest.mark.parametrize("missing_software", [False, True])
def test_combined_purchase_row_does_not_hide_separate_capitalized_software(missing_software):
    accession = "0001104659-26-091988"
    payload = _capex_payload(
        accession=accession,
        annual="26874000",
        current="21116000",
        prior="7304000",
        selected="40686000" if missing_software else "106290000",
    )
    if not missing_software:
        software = deepcopy(payload["components"]["capital_expenditure_ppe"])
        for period, value in [
            ("annual", "60855000"),
            ("current_ytd", "34742000"),
            ("prior_ytd", "29993000"),
        ]:
            software["components"][period]["value"] = value
        payload["components"]["capital_expenditure_software_development"] = software
        payload["components"]["capital_expenditure_ppe"]["value"] = "40686000"
        software["value"] = "65604000"
    text = (
        "Cash Flows from Investing Activities\n"
        "Purchase of property, equipment and software | ( 21,116 ) | ( 7,304 )\n"
        "Capitalization of internal use software | ( 34,742 ) | ( 29,993 )\n"
        "Net cash provided by investing activities"
    )
    result = resolve_issuer_reported_total_capex(
        text=text,
        document_id="primary",
        accession=accession,
        form="10-Q",
        issuer_cik="1845815",
        expected_issuer_cik="1845815",
        cutoff=date(2026, 9, 9),
        capex_payload=payload,
    )
    if missing_software:
        assert result is None
    else:
        assert result is not None
        assert result["selected_ltm_value"] == "106290000"
        assert {row["component"] for row in result["component_rows"]} == {
            "capital_expenditure_ppe",
            "capital_expenditure_software_development",
        }
        assert text[result["evidence_start"] : result["evidence_end"]] == result["evidence_text"]


@pytest.mark.parametrize("tampered", [False, True])
def test_statement_capex_proof_survives_inventory_expiry_without_clearing_new_claims(
    session, tampered
):
    from quant_research.db.models import Document, FundamentalSnapshot
    from quant_research.processing.reverse_cash_flows import select_cash_flows
    from quant_research.services.coverage_authentication import (
        claims_coverage_screen,
        resolved_capex_coverage,
    )
    from tests.test_trade_ready_detection import _add_sec_claims_coverage

    security = _security(session)
    as_of = datetime.now(UTC)
    manifest = _add_sec_claims_coverage(
        session,
        security.id,
        as_of - timedelta(hours=3),
        text="Capital expenditures | ( 8 ) | ( 7 )",
    )
    if tampered:
        manifest["manifest_hash"] = "0" * 64
    capex = _capex_payload(
        accession="0000000000-26-000001",
        annual="20000000",
        current="8000000",
        prior="7000000",
        selected="21000000",
    )
    capex.update(start="2025-07-01", end="2026-06-30", coverage={"status": "ppe_only"})
    fundamental = FundamentalSnapshot(
        as_of=as_of,
        metrics={
            "sec_filing_evidence_manifest": manifest,
            "capital_expenditure_ltm": capex,
            "operating_cash_flow_ltm": {
                "value": "100000000",
                "unit": "USD",
                "start": "2025-07-01",
                "end": "2026-06-30",
            },
        },
    )
    documents = {str(d.id): d for d in session.scalars(select(Document))}
    screen, review_required = claims_coverage_screen(security, fundamental, as_of, documents)
    assert review_required and screen["coverage_status"] == "incomplete"
    assert screen["obligation_resolution"]["status"] == "blocked"
    flows = select_cash_flows(fundamental.metrics)
    assert flows is not None
    resolution = resolved_capex_coverage(security, fundamental, flows, screen, documents, as_of)
    assert resolution["status"] == ("ppe_only" if tampered else "issuer_reported_total")


def test_known_unreconciled_finance_leases_preserve_unvalued_research_without_capital(session):
    from quant_research.db.models import FundamentalSnapshot
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
    from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding

    security = _security(session)
    as_of = datetime.now(UTC)
    metrics = {
        name: {"value": value, "unit": "USD", "start": "2025-07-01", "end": "2026-06-30"}
        for name, value in (
            ("operating_cash_flow_ltm", "318500000"),
            ("capital_expenditure_ltm", "34200000"),
        )
    }
    coverage = {"status": "primary_reconciliation_required", "reason": "nonoverlap_unproven"}
    fundamental = FundamentalSnapshot(
        security_id=security.id,
        as_of=as_of,
        fiscal_period="2026-Q2",
        metrics=metrics | {"finance_lease_claim_coverage": coverage},
        source_document_ids=["companyfacts_sha256:source-fixture"],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )
    session.add(fundamental)
    session.commit()
    inputs = ReverseExpectationsInputs(
        fundamentals=fundamental,
        capital=None,
        price=(Decimal("15.57"), as_of, None),
        maturity=DetectorMaturity.EXPERIMENTAL,
        filing_documents_by_id={},
    )
    finding = build_reverse_expectations_finding(
        session, security, as_of, inputs=inputs, object_store=_fixture_store(session)
    )
    assert finding is not None
    assert finding.preliminary_valuation["status"] == "blocked_unreconciled_finance_lease_claims"
    assert finding.evidence[0].provenance["finance_lease_claim_coverage"] == coverage
    assert "valuation_contract" not in finding.preliminary_valuation
    candidate = _workflow(session).record_finding(finding)
    audit = audit_candidate_evidence(session, candidate)
    assert audit["audit"]["research_action"] == "advance_to_diligence"
    assert not audit["evidence"]["valuation_present"]
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    snapshot = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    assert snapshot.valuation_run_id is None
    assert "missing_typed_valuation_contract" in snapshot.readiness_failures


@pytest.mark.parametrize(
    "tamper", [None, "missing_bridge", "disconnected_cash", "changed_receipt", "financing_review"]
)
def test_reported_oneoff_receipt_reaches_snapshot_once_and_cannot_be_bypassed(session, tamper):
    import json

    from quant_research.db.models import FundamentalSnapshot
    from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding
    from tests.share_basis_support import share_basis_metrics
    from tests.test_trade_ready_detection import (
        _add_sec_claims_coverage,
        _operating_cash_metric,
        _security,
    )
    from tests.trade_ready_support import _capital_structure

    security = _security(session)
    _capital_structure(session, security)
    as_of = datetime.now(UTC)
    period = {"start": "2025-07-01", "end": "2026-06-30"}
    manifest = _add_sec_claims_coverage(
        session, security.id, as_of, operating_cash_flow="120000000"
    )
    metrics = {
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
        **{
            name: {"value": value, "unit": "USD", "accession": "receipt-source", **period}
            for name, value in (
                ("operating_cash_flow_ltm", "120000000"),
                ("capital_expenditure_ltm", "20000000"),
                ("interest_paid_ltm", "10000000"),
                ("stock_based_compensation_ltm", "5000000"),
            )
        },
        "cash_flow_quality": {"status": "supported", "reasons": []},
        "sec_filing_evidence_manifest": manifest,
        "share_count_quality": {"status": "ok"},
        "weighted_average_diluted_shares": {
            "value": "105000000",
            "unit": "shares",
            "accession": "receipt-source",
        },
        "nonrecurring_operating_cash_receipts_ltm": {
            "value": "20000000",
            "unit": "USD",
            "accession": "receipt-source",
            "filed": "2026-07-20",
            **period,
            "primary_reconciliation": {"operating_cash_receipt": True},
            "tax_treatment": "reported_cash_taxes_retained_no_assumed_reversal",
        },
    }
    metrics["capital_expenditure_ltm"]["coverage"] = {
        "status": "broader_economic_capex",
        "included": [
            "capital_expenditure_ppe",
            "capital_expenditure_software",
            "capital_expenditure_intangibles",
        ],
    }
    from quant_research.processing.financial_metric_payload import typed_metric_payload

    metrics["operating_cash_flow_ltm"] = _operating_cash_metric("120000000")
    metrics["capital_expenditure_ltm"] = typed_metric_payload(
        "capital_expenditure_ltm", metrics["capital_expenditure_ltm"], as_of
    )
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=as_of,
            period_end=date(2026, 6, 30),
            fiscal_period="LTM",
            metrics=metrics,
            source_document_ids=["receipt-source"],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    session.commit()
    finding = build_reverse_expectations_finding(
        session, security, as_of, object_store=_fixture_store(session)
    )
    assert finding is not None
    assert Decimal(finding.preliminary_valuation["normalized_unlevered_cash_flow"]) == Decimal(
        "82500000"
    )
    workflow = _workflow(session)
    candidate = workflow.record_finding(finding)
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    if tamper == "financing_review":
        # The synthetic successor must be available at the publication decision clock.
        with use_clock(SimulationClock(as_of + timedelta(seconds=2))):
            fundamental = session.scalar(
                select(FundamentalSnapshot)
                .where(FundamentalSnapshot.security_id == security.id)
                .order_by(FundamentalSnapshot.as_of.desc())
            )
            reviewed_metrics = fundamental.metrics | {
                "current_financing_claim_review": {
                    "status": "current_lease_split_unreconciled",
                    "period_end": "2026-06-30",
                    "historical_finance_lease_observations": {"total": {"value": "13000000"}},
                }
            }
            session.add(
                FundamentalSnapshot(
                    security_id=security.id,
                    as_of=as_of + timedelta(seconds=1),
                    period_end=fundamental.period_end,
                    fiscal_period="LTM",
                    metrics=reviewed_metrics,
                    source_document_ids=fundamental.source_document_ids,
                    calculation_version=COMPANYFACTS_CALCULATION_VERSION,
                )
            )
            session.commit()
            with pytest.raises(ValueError, match="claim resolution is stale"):
                workflow.create_research_snapshot(candidate.id, assumptions)
            conditional = build_reverse_expectations_finding(
                session,
                security,
                as_of + timedelta(seconds=2),
                object_store=_fixture_store(session),
            )
            assert conditional is not None
            assert conditional.research_priority_score == finding.research_priority_score
            assert conditional.preliminary_valuation["status"] == (
                "blocked_unreconciled_current_financing_claims"
            )
            assert "valuation_contract" not in conditional.preliminary_valuation
            # Changed source scope preserves research but cannot reuse the old target.
            conditional = conditional.model_copy(update={"as_of": as_of + timedelta(seconds=1)})
            successor = workflow.record_finding(conditional)
            review_assumptions = lineage_aware_research_assumptions(
                session, successor, security, object_store=_fixture_store(session)
            )
            research = workflow.create_research_snapshot(successor.id, review_assumptions)
            assert research.valuation_run_id is None
            assert "current_financing_claim_model_unsupported" in {
                item["code"] for item in review_assumptions["underwriting_resolution"]["blockers"]
            }
            return
    scenario = assumptions["valuation_contract"]["scenario"]
    if tamper == "missing_bridge":
        scenario["source_assumption_snapshot"].pop("cash_flow_bridges")
    elif tamper == "disconnected_cash":
        scenario["selected_cash_flow"]["value"] = "95000000"
    elif tamper == "changed_receipt":
        bridges = json.loads(scenario["source_assumption_snapshot"]["cash_flow_bridges"])
        receipt_source = next(
            source
            for source in bridges[0]["source_metrics"]
            if source["metric_name"] == "nonrecurring_operating_cash_receipts_ltm"
        )
        receipt_source["source"]["document"] = "unrelated-receipt"
        scenario["source_assumption_snapshot"]["cash_flow_bridges"] = json.dumps(bridges)
    if tamper:
        with pytest.raises(ValueError, match="nonrecurring cash receipt exclusion"):
            workflow.create_research_snapshot(candidate.id, assumptions)
    else:
        snapshot = workflow.create_research_snapshot(candidate.id, assumptions)
        assert snapshot.valuation_run_id is not None
        assert workflow.create_research_snapshot(candidate.id, assumptions).id == snapshot.id


@pytest.mark.parametrize(
    "limitation", [None, "tampered_history", "missing_current", "old_anchor", "stale"]
)
async def test_required_financial_history_does_not_break_current_claim_inventory(
    session, limitation
):
    import respx
    from httpx import Response

    from quant_research.adapters.sec import SecCompanyFactsSource, issuer_filing_manifest
    from quant_research.db.models import FundamentalSnapshot
    from quant_research.services.coverage_authentication import claims_coverage_screen
    from quant_research.services.sec_filing_evidence import (
        issuer_filing_manifest_hash,
        persist_issuer_filing_manifest,
    )
    from quant_research.storage import MemoryObjectStore
    from tests.test_sec_filing_evidence import _clock_headers, _documents_by_id, _submissions

    security = _security(session)
    as_of = datetime.now(UTC).replace(microsecond=0)
    submissions = _submissions(as_of)
    old = "0000123456-25-000003"
    recent = submissions["filings"]["recent"]
    for key, value in (
        ("accessionNumber", old),
        ("form", "10-K"),
        ("acceptanceDateTime", (as_of - timedelta(days=300)).isoformat()),
        ("primaryDocument", "annual.htm"),
    ):
        recent[key].append(value)
    manifest = issuer_filing_manifest(
        submissions, security.cik, as_of, required_accessions=frozenset({old})
    )
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1_000)
    with respx.mock:
        respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
            return_value=Response(200, text="<html><p>Routine current filing.</p></html>")
        )
        respx.get(
            f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/"
            f"{old.replace('-', '')}/annual.htm"
        ).mock(
            return_value=Response(
                200, text="<html><p>Historical contingent consideration.</p></html>"
            )
        )
        try:
            fetched = {
                f.accession: await source.get_primary_filing(security.cik, f)
                for f in manifest.filings
            }
        finally:
            await source.client.close()
    proof = persist_issuer_filing_manifest(
        session,
        MemoryObjectStore(),
        security,
        manifest,
        fetched,
        clock_headers=_clock_headers(security, manifest, as_of),
    )
    session.commit()
    assert proof["complete"]
    documents = _documents_by_id(session)
    if limitation == "tampered_history":
        proof["documents"][0]["fetch_provenance"]["raw_sha256"] = "0" * 64
    elif limitation == "missing_current":
        documents.pop(proof["documents"][-1]["document_id"])
    elif limitation == "old_anchor":
        proof["latest_periodic_accession"] = old
    proof["manifest_hash"] = issuer_filing_manifest_hash(proof)
    fundamental = FundamentalSnapshot(
        as_of=as_of, metrics={"sec_filing_evidence_manifest": proof}, period_end=date(2026, 6, 30)
    )
    screen, _ = claims_coverage_screen(
        security,
        fundamental,
        as_of + timedelta(hours=3) if limitation == "stale" else as_of,
        documents,
    )
    assert (screen["coverage_status"] == "complete") == (limitation is None)
    assert not screen["matching_claim_documents"]
