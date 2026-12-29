from __future__ import annotations

from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    CapitalStructureSnapshot,
    Document,
    EvidenceItem,
    FeatureSnapshot,
    FundamentalSnapshot,
    PortfolioSnapshot,
    ResearchSnapshot,
    ValuationRun,
)
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.financial_metric_payload import typed_metric_payload
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.autonomous_research import AutonomousResearchPolicy
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_policy import decision_sensitivity_contract
from quant_research.services.reverse_expectations_scan import (
    REVERSE_EXPECTATIONS_CALCULATION_VERSION,
    build_reverse_expectations_finding,
)
from quant_research.services.sec_evidence_resolution import scan_claim_occurrences
from quant_research.services.sec_obligation_resolution import (
    CLAIMS_GAP,
    candidate_claims_resolution,
    resolve_cash_obligations,
    verified_claims_adjustment,
)
from tests.share_basis_support import share_basis_metrics
from tests.test_trade_ready_detection import (
    _add_sec_claims_coverage,
    _operating_cash_metric,
    _security,
)
from tests.trade_ready_support import _capital_structure, _fixture_store, _workflow

# A supported filing shape, deliberately a fictional issuer (not inferred UPBD accounting).
DEFERRED = (
    "As of June 30, 2026, the Company owes former shareholders remaining aggregate deferred "
    "consideration of $5 million, recorded in other liabilities. Cash payments are classified "
    "as financing activities."
)
CONTINGENT = (
    "As of June 30, 2026, the Company is obligated to pay former shareholders maximum aggregate "
    "remaining earnout of $10 million, recorded in accrued liabilities. Cash payments are "
    "classified as financing activities."
)


def _previous_claim_candidate(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    *,
    version: str = "reverse-expectations.v21",
):
    def previous_resolution(*args, **kwargs):
        resolution = resolve_cash_obligations(*args, **kwargs)
        if resolution["status"] == "bounded":
            resolution["upper_bound"] = "1"
        else:
            resolution["blockers"][0]["code"] = "filing_claim_attribution_unresolved"
        return resolution

    # Persist a previous interpretation before reading it with the current producer.
    # Both receipts retain the same authenticated fictional-issuer test disclosures.
    with monkeypatch.context() as previous:
        previous.setattr(
            "quant_research.services.coverage_authentication.resolve_cash_obligations",
            previous_resolution,
        )
        previous.setattr(
            "quant_research.services.reverse_expectations_scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION",
            version,
        )
        candidate, _ = _candidate(session, text)
    return candidate


@pytest.mark.parametrize("text", ["The issuer has outstanding convertible notes.", DEFERRED])
def test_stale_detector_claim_mismatch_requires_refresh_without_old_authority(
    session: Session, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    candidate = _previous_claim_candidate(session, monkeypatch, text)
    feature = session.get(FeatureSnapshot, candidate.feature_snapshot_id)
    assert feature is not None
    evidence = session.scalar(
        select(EvidenceItem).where(
            EvidenceItem.candidate_id == candidate.id,
            EvidenceItem.evidence_type == "common_equity_bridge",
        )
    )
    assert evidence is not None
    provenance = deepcopy(evidence.provenance)
    resolution = provenance["common_equity_claims_screen"]["obligation_resolution"]
    counts = (
        session.query(ResearchSnapshot).count(),
        session.query(ValuationRun).count(),
    )
    monkeypatch.setattr(
        "quant_research.services.reverse_expectations_scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION",
        "reverse-expectations.v23",
    )

    with pytest.raises(ResearchReadinessError, match="requires_detector_refresh"):
        candidate_claims_resolution(session, candidate)
    with pytest.raises(ResearchReadinessError, match="requires_detector_refresh"):
        verified_claims_adjustment(
            session, candidate, {"common_equity_claims_resolution": resolution}, None
        )

    prepared: list[dict[str, str]] = []
    blocked: list[dict[str, str]] = []
    policy = AutonomousResearchPolicy(
        session, cast(Any, None), cast(Any, None), object_store=_fixture_store(session)
    )
    policy._prepare_candidate(candidate, PortfolioSnapshot(), _workflow(session), prepared, blocked)
    assert prepared == []
    assert blocked[0]["category"] == "financial_eligibility"
    assert "requires_detector_refresh" in blocked[0]["reason"]

    assert counts == (
        session.query(ResearchSnapshot).count(),
        session.query(ValuationRun).count(),
    )
    session.refresh(evidence)
    assert evidence.provenance == provenance
    assert feature.calculation_version == "reverse-expectations.v21"


@pytest.mark.parametrize(
    "version",
    [
        REVERSE_EXPECTATIONS_CALCULATION_VERSION,
        "reverse-expectations.v99",
        "fixture.v1",
        "",
        "reverse-expectations.v0",
    ],
)
def test_claim_mismatch_requires_a_known_older_detector_generation(
    session: Session, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    candidate = _previous_claim_candidate(session, monkeypatch, DEFERRED, version=version)
    with pytest.raises(ValueError, match="authenticated filing evidence"):
        candidate_claims_resolution(session, candidate)


@pytest.mark.parametrize(
    "invalid",
    ["missing_feature", "foreign_feature", "wrong_detector", "source_text", "source_hash"],
)
def test_stale_claim_mismatch_preserves_identity_and_source_authentication(
    session: Session, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    candidate = _previous_claim_candidate(session, monkeypatch, DEFERRED)
    feature = session.get(FeatureSnapshot, candidate.feature_snapshot_id)
    assert feature is not None
    if invalid == "missing_feature":
        candidate.feature_snapshot_id = UUID(int=1)
    elif invalid == "foreign_feature":
        feature.security_id = UUID(int=1)
    elif invalid == "wrong_detector":
        from quant_research.domain.enums import DetectorType

        candidate.detector_type = DetectorType.CONTINGENT_ASSET
    else:
        evidence = session.scalar(
            select(EvidenceItem).where(
                EvidenceItem.candidate_id == candidate.id,
                EvidenceItem.evidence_type == "common_equity_bridge",
            )
        )
        assert evidence is not None
        claim = evidence.provenance["common_equity_claims_screen"]["obligation_resolution"][
            "obligations"
        ][0]
        document = session.get(Document, UUID(claim["document_id"]))
        assert document is not None
        if invalid == "source_text":
            document.normalized_text += " Changed source."
        else:
            document.sha256 = "tampered"
    with session.no_autoflush, pytest.raises(ValueError, match="authenticated filing evidence"):
        candidate_claims_resolution(session, candidate)


def test_older_exact_claim_proof_still_reauthenticates_without_rewriting_history(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as previous:
        previous.setattr(
            "quant_research.services.reverse_expectations_scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION",
            "reverse-expectations.v21",
        )
        candidate, _ = _candidate(session)
    evidence = session.scalar(
        select(EvidenceItem).where(
            EvidenceItem.candidate_id == candidate.id,
            EvidenceItem.evidence_type == "common_equity_bridge",
        )
    )
    assert evidence is not None
    original = deepcopy(evidence.provenance)
    resolution = candidate_claims_resolution(session, candidate)
    assert resolution == original["common_equity_claims_screen"]["obligation_resolution"]
    assert resolution is not None and resolution["status"] == "bounded"
    capital = session.scalar(
        select(CapitalStructureSnapshot).where(
            CapitalStructureSnapshot.security_id == candidate.security_id
        )
    )
    assert (
        verified_claims_adjustment(
            session, candidate, {"common_equity_claims_resolution": resolution}, capital
        )
        == 15_000_000
    )
    session.refresh(evidence)
    assert evidence.provenance == original


def _resolve(text: str, **screen_updates: object) -> dict:
    document = Document(
        id=UUID(int=1),
        normalized_text=text,
        sha256="test-body",
        canonical_url="https://www.sec.gov/Archives/example.htm",
    )
    scan = scan_claim_occurrences(text, "10-Q")
    screen = {
        "coverage_status": "complete",
        "issuer_cik": "0000000001",
        "claim_match_overflow": scan.overflow,
        "manifest_hash": "test-manifest",
        "matching_claim_documents": [
            dict(item) | {"document_id": str(document.id), "accession": "test-accession"}
            for item in scan.retained
        ],
    } | screen_updates
    return resolve_cash_obligations(
        screen, {str(document.id): document}, date(2026, 6, 30), currency="USD"
    )


def test_bounds_preserve_units_ownership_incidence_and_source_spans() -> None:
    result = _resolve(DEFERRED + "\n" + CONTINGENT)
    assert result["status"] == "bounded"
    assert Decimal(result["lower_bound"]) == 5_000_000
    assert Decimal(result["upper_bound"]) == 15_000_000
    assert result["obligations"][0]["evidence_text"] == DEFERRED
    assert result["obligations"][1]["cash_flow_incidence"] == "financing"
    assert result["obligations"][0]["ownership"] == "issuer_cash_to_former_owners"


@pytest.mark.parametrize(
    "text",
    [
        DEFERRED.replace("June 30, 2026", "June 30, 2025"),
        DEFERRED.replace("$5 million", "5"),
        DEFERRED.replace("$5 million", "C$5 million"),
        DEFERRED.replace("$5 million", "$5 million CAD"),
        DEFERRED.replace("other liabilities", "long-term debt"),
        DEFERRED.replace("recorded in", "not recorded in"),
        DEFERRED + " Shares may be issued instead of cash.",
        DEFERRED.replace("financing activities", "operating activities"),
        DEFERRED.replace("former shareholders", "our subsidiaries"),
        DEFERRED.replace("$5 million", "$5 million net of a $2 million offset"),
    ],
)
def test_unsupported_or_ambiguous_claims_take_the_untagged_haircut_not_a_bound(
    text: str,
) -> None:
    result = _resolve(text)
    assert result["status"] == "bounded"
    assert result["obligations"] == []
    assert Decimal(result["upper_bound"]) == 0
    assert result["untagged_claim_haircut"] == "0.10"
    assert [item["evidence_text"] for item in result["untagged_claim_lines"]] == [text]


def test_an_untagged_line_beside_a_bound_keeps_both() -> None:
    result = _resolve(DEFERRED + "\nA convertible debt issue remains outstanding.")
    assert result["status"] == "bounded"
    assert [item["evidence_text"] for item in result["obligations"]] == [DEFERRED]
    assert [item["evidence_text"] for item in result["untagged_claim_lines"]] == [
        "A convertible debt issue remains outstanding."
    ]
    assert result["untagged_claim_haircut"] == "0.10"


@pytest.mark.parametrize(
    "text",
    [
        DEFERRED.replace("$5 million", "$1000001 million"),
        DEFERRED + "\n" + DEFERRED,
    ],
)
def test_invalid_or_repeated_bounds_still_hold(text: str) -> None:
    assert _resolve(text)["status"] == "blocked"


@pytest.mark.parametrize(
    "updates",
    [
        {"coverage_status": "incomplete"},
        {"claim_match_overflow": True},
    ],
)
def test_incomplete_coverage_and_overflow_never_clear(updates: dict) -> None:
    result = _resolve(DEFERRED, **updates)
    assert result["status"] == "blocked"
    assert "upper_bound" not in result


def test_upbd_remaining_installments_and_earnout_maximum_are_deducted() -> None:
    # Actual amounts and contract structure in SEC accession 0001193125-26-326420,
    # Note 2, https://www.sec.gov/Archives/edgar/data/933036/000119312526326420/upbd-20260630.htm
    # Partial quantity arithmetic is feasible ($75m-$37.5m+$60m=$97.5m), but purchase-date
    # fair values and amounts paid cannot establish all present obligations/incidence.
    source = (
        "Pursuant to the terms of the Merger Agreement, we will also pay the Brigit "
        "Securityholders $ 75 million, payable in multiple installments (the “Deferred "
        "Consideration”). The first installment of $ 37.5 million was paid during the six "
        "months ended June 30, 2026 with remaining installments payable no later than 30 days "
        "following the second anniversary of the Closing Date. The payment of the Deferred "
        "Consideration is subject to acceleration if certain acceleration events specified in "
        "the Merger Agreement occur prior to the payment of the Deferred Consideration. The "
        "estimated fair value of the Deferred Consideration at the Closing Date was "
        "approximately $ 66.1 million, discounted to estimate the present value of the "
        "installment payments that will be made over a 2-year period as described above. The "
        "Brigit Securityholders may also receive up to $ 60 million in earnout payments based "
        "on the achievement of certain financial performance metrics for the Brigit business in"
        " 2026. The estimated fair value of the earnout payments at the Closing Date was "
        "approximately $ 10.6 million. The fair value of the earnout payments was estimated "
        "using a Monte Carlo simulation model based on our estimated long-range cash flow "
        "projections for the Brigit business."
    )
    result = _resolve(source)
    assert result["status"] == "bounded"
    quantified = result["quantified_claims"][0]
    assert quantified["evidence_text"] == source
    assert Decimal(quantified["remaining_deferred_cash"]) == 37_500_000
    assert Decimal(quantified["earnout_maximum"]) == 60_000_000
    assert Decimal(quantified["combined_remaining_cash_maximum"]) == 97_500_000
    # The remaining installments plus the full earnout maximum are deducted at once.
    (obligation,) = result["obligations"]
    assert obligation["evidence_text"] == source
    assert Decimal(result["lower_bound"]) == 37_500_000
    assert Decimal(result["upper_bound"]) == 97_500_000


def test_hzo_cash_merger_prevents_standalone_target() -> None:
    # Controlling terms: accession 0001193125-26-341302, d135056d8k.htm, merger consideration.
    source = (
        "Pursuant to the Merger Agreement, each share of Company Common Stock issued and "
        "outstanding will be converted automatically into the right to receive an amount "
        "in cash equal to $53.00 per share, without interest."
    )
    result = _resolve(source)
    assert result["status"] == "blocked"
    assert result["transaction"]["kind"] == "cash_merger"
    assert result["blockers"][0]["code"] == "cash_merger_requires_transaction_underwriting"


def _candidate(
    session: Session,
    text: str = DEFERRED + "\n" + CONTINGENT,
    *,
    expect_claims_gap: bool = True,
    legacy_claims: bool = False,
):
    security = _security(session)
    _capital_structure(session, security)
    as_of = datetime.now(UTC)
    manifest = _add_sec_claims_coverage(
        session, security.id, as_of, text=text, operating_cash_flow="300000000"
    )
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
            "operating_cash_flow_ltm": _operating_cash_metric("300000000"),
            "capital_expenditure_ltm": typed_metric_payload(
                "capital_expenditure_ltm",
                {
                    "accession": "0000000000-26-000001",
                    "fiscal_period": "LTM",
                    "end": "2026-06-30",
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
            "interest_paid_ltm": {"value": "10000000", "unit": "USD"},
            "stock_based_compensation_ltm": {
                "value": "5000000",
                "unit": "USD",
                "accession": "0000000000-26-000001",
            },
            "cash_flow_quality": {"status": "supported", "reasons": []},
            "share_count_quality": {"status": "ok"},
            "sec_filing_evidence_manifest": manifest,
        },
        source_document_ids=["0000000000-26-000001"],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )
    for metric in ("capital_expenditure_ltm", "interest_paid_ltm", "stock_based_compensation_ltm"):
        fundamentals.metrics[metric].update(start="2025-07-01", end="2026-06-30")
    fundamentals.period_end = date(
        2026, 7, 23
    )  # Current shares can have a later date than cash flows.
    session.add(fundamentals)
    session.commit()
    finding = build_reverse_expectations_finding(
        session, security, as_of, object_store=_fixture_store(session)
    )
    assert finding is not None
    assert (CLAIMS_GAP in finding.missing_core_evidence) == expect_claims_gap
    if legacy_claims:
        for item in finding.evidence:
            if item.evidence_type == "common_equity_bridge":
                item.provenance["common_equity_claims_screen"]["obligation_resolution"][
                    "schema_version"
                ] = "sec-cash-obligation-bounds.v1"
    return _workflow(session).record_finding(finding), security


def test_authenticated_filing_to_automatic_sensitivity_and_publication(session: Session) -> None:
    candidate, security = _candidate(session)
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["valuation_role"] == "underwritten_target"
    contract = assumptions["valuation_contract"]
    assert (
        Decimal(contract["scenario"]["capital_structure"]["other_senior_claims"]["value"])
        == 15_000_000
    )
    assert (
        contract["scenario"]["capital_structure"]
        == contract["dcf_calculation_lineage"]["scenario"]["capital_structure"]
    )
    sensitivity, failures = decision_sensitivity_contract(
        assumptions, unresolved_gaps=[CLAIMS_GAP], current_price=security.last_price
    )
    assert failures == []
    assert sensitivity["covered_gaps"] == [CLAIMS_GAP]
    assert assumptions["underwriting_resolution"]["status"] == "ready"
    capital = session.scalar(
        select(CapitalStructureSnapshot).where(CapitalStructureSnapshot.security_id == security.id)
    )
    assert verified_claims_adjustment(session, candidate, assumptions, capital) == 15_000_000
    snapshot = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    assert (
        snapshot.payload["assumptions"]["common_equity_claims_resolution"]
        == assumptions["common_equity_claims_resolution"]
    )
    assert (
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )
        == assumptions
    )
    forged = deepcopy(assumptions)
    forged["common_equity_claims_resolution"]["upper_bound"] = "1"
    with pytest.raises(ValueError, match="authenticated source resolution"):
        verified_claims_adjustment(session, candidate, forged, capital)
    counts = (
        session.scalar(select(func.count()).select_from(ResearchSnapshot)),
        session.scalar(select(func.count()).select_from(ValuationRun)),
    )
    with pytest.raises(ValueError, match="authenticated source resolution"):
        _workflow(session).create_research_snapshot(candidate.id, forged)
    assert counts == (
        session.scalar(select(func.count()).select_from(ResearchSnapshot)),
        session.scalar(select(func.count()).select_from(ValuationRun)),
    )
    source_id = assumptions["common_equity_claims_resolution"]["obligations"][0]["document_id"]
    document = session.get(Document, UUID(source_id))
    assert document is not None
    original_text = document.normalized_text
    document.normalized_text = original_text.replace("$5 million", "$1 million")
    with pytest.raises(ValueError, match="authenticated filing evidence"):
        _workflow(session).create_research_snapshot(candidate.id, assumptions)
    document.normalized_text = original_text
    assert counts == (
        session.scalar(select(func.count()).select_from(ResearchSnapshot)),
        session.scalar(select(func.count()).select_from(ValuationRun)),
    )
    assert capital is not None
    capital.other_senior_claims = Decimal("1000000")
    with pytest.raises(ValueError, match="overlap"):
        verified_claims_adjustment(session, candidate, assumptions, capital)


def test_untagged_leftover_claim_haircuts_the_entry_test_not_the_target(
    session: Session,
) -> None:
    text = DEFERRED + "\n" + CONTINGENT + "\nA convertible debt issue remains outstanding."
    candidate, security = _candidate(session, text)
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["valuation_role"] == "underwritten_target"
    resolution = assumptions["common_equity_claims_resolution"]
    assert resolution["untagged_claim_haircut"] == "0.10"
    contract = assumptions["valuation_contract"]
    # The stated bounds are still deducted once; the haircut never enters the target itself.
    assert (
        Decimal(contract["scenario"]["capital_structure"]["other_senior_claims"]["value"])
        == 15_000_000
    )
    (item,) = assumptions["decision_sensitivities"]
    shares = Decimal(contract["scenario"]["share_schedule"]["projected_shares"]["value"])
    base = Decimal(contract["base_equity_value"]["value"])
    downside = Decimal(contract["downside_equity_value"]["value"])
    assert Decimal(item["base_value_per_share"]) == base * Decimal("0.90") / shares
    assert Decimal(item["downside_value_per_share"]) == downside * Decimal("0.90") / shares
    assert "untagged claim haircut" in item["calculation"]


def test_cash_merger_keeps_root_blocker_in_diagnostic(session: Session) -> None:
    candidate, security = _candidate(
        session,
        "Merger Agreement: each share of Company Common "
        "Stock will be converted into the right to receive $53 in cash.",
    )
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["valuation_role"] == "screen_diagnostic"
    blockers = assumptions["underwriting_resolution"]["blockers"]
    assert blockers[0]["category"] == "unsupported_processing"
    assert blockers[0]["code"] == "cash_merger_requires_transaction_underwriting"
    assert "decision_sensitivities" not in assumptions


@pytest.mark.parametrize(
    ("text", "status"),
    [
        (DEFERRED + "\n" + CONTINGENT, "bounded"),
        ("No new financial obligations were reported.", "clear"),
        (
            "Merger Agreement: each share of Company Common Stock will be converted into "
            "the right to receive $53 in cash.",
            "blocked",
        ),
    ],
)
def test_legacy_claim_resolution_reauthenticates_without_rewriting_history(
    session: Session,
    text: str,
    status: str,
) -> None:
    candidate, security = _candidate(
        session, text, expect_claims_gap=status != "clear", legacy_claims=True
    )
    evidence = session.scalar(
        select(EvidenceItem).where(
            EvidenceItem.candidate_id == candidate.id,
            EvidenceItem.evidence_type == "common_equity_bridge",
            EvidenceItem.status == "active",
        )
    )
    assert evidence is not None
    current = candidate_claims_resolution(session, candidate)
    assert current is not None and current["status"] == status
    legacy = deepcopy(evidence.provenance)
    assert legacy["common_equity_claims_screen"]["obligation_resolution"]["schema_version"] == (
        "sec-cash-obligation-bounds.v1"
    )
    assert current["schema_version"] == "sec-cash-obligation-bounds.v3"
    assert candidate_claims_resolution(session, candidate) == current
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    snapshot = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    if status == "bounded":
        assert snapshot.payload["assumptions"]["common_equity_claims_resolution"] == current
        capital = session.scalar(
            select(CapitalStructureSnapshot).where(
                CapitalStructureSnapshot.security_id == security.id
            )
        )
        assert verified_claims_adjustment(session, candidate, assumptions, capital) == 15_000_000
    elif status == "blocked":
        assert assumptions["valuation_role"] == "screen_diagnostic"
        assert any(
            item["code"] == "cash_merger_requires_transaction_underwriting"
            for item in assumptions["underwriting_resolution"]["blockers"]
        )
    session.refresh(evidence)
    assert evidence.provenance == legacy


@pytest.mark.parametrize(
    "tamper",
    [
        "unknown_version",
        "missing_version",
        "status",
        "unit",
        "period_end",
        "manifest_hash",
        "issuer_cik",
        "upper_bound",
        "extra_field",
        "missing_field",
        "source_text",
        "source_hash",
        "claim_hash",
        "claim_span",
        "future_reproduction",
    ],
)
def test_legacy_claim_compatibility_preserves_exact_authentication(
    session: Session,
    tamper: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate, _ = _candidate(session)
    evidence = session.scalar(
        select(EvidenceItem).where(
            EvidenceItem.candidate_id == candidate.id,
            EvidenceItem.evidence_type == "common_equity_bridge",
            EvidenceItem.status == "active",
        )
    )
    assert evidence is not None
    provenance = deepcopy(evidence.provenance)
    resolution = provenance["common_equity_claims_screen"]["obligation_resolution"]
    resolution["schema_version"] = "sec-cash-obligation-bounds.v1"
    if tamper == "unknown_version":
        resolution["schema_version"] = "sec-cash-obligation-bounds.v99"
    elif tamper == "missing_version":
        del resolution["schema_version"]
    elif tamper == "missing_field":
        del resolution["blockers"]
    elif tamper == "future_reproduction":
        monkeypatch.setattr(
            "quant_research.services.sec_obligation_resolution.CONTRACT",
            "sec-cash-obligation-bounds.v4",
        )
    elif tamper in {"claim_hash", "claim_span"}:
        key = "document_sha256" if tamper == "claim_hash" else "evidence_start"
        resolution["obligations"][0][key] = "tampered"
    elif tamper in {"source_text", "source_hash"}:
        document = session.get(Document, UUID(resolution["obligations"][0]["document_id"]))
        assert document is not None
        if tamper == "source_text":
            document.normalized_text = document.normalized_text.replace("$5 million", "$1 million")
        else:
            document.sha256 = "tampered"
    else:
        resolution[tamper] = "tampered"
    evidence.provenance = provenance
    with session.no_autoflush, pytest.raises(ValueError, match="authenticated filing evidence"):
        candidate_claims_resolution(session, candidate)
