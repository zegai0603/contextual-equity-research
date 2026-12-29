"""Common-equity claim terms are dismissed only when the source text proves the reason.

WGO's 10-Q 0001628280-26-045496 (tests/fixtures/wgo_capex_category) held the claims screen
with 62 matches: ASU 2024-04 boilerplate, the 2030 Convertible Notes already in reported
debt, the matured 2025 notes, dealer floorplan repurchase agreements and a zero-outstanding
preferred caption. Every synthetic text below is an adverse or positive control, not an
issuer disclosure.
"""

from collections import Counter
from copy import deepcopy
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import func, select

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    ResearchApproval,
    ResearchSnapshot,
    RiskProposal,
)
from quant_research.domain.falsifiers import executable_falsifiers
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.sec_evidence_resolution import (
    convertible_debt_claim_dismissals,
    scan_claim_occurrences,
)
from quant_research.services.sec_obligation_resolution import (
    CLAIMS_GAP,
    convertible_conversion_blockers,
)
from tests.test_cash_capex_preparation_category import (  # noqa: F401
    _portfolio,
    candidate,
    originals,
    scope,
)

QUARTERLY = "0001628280-26-045496"
COVER = "FORM 10-Q\nFor the quarterly period ended May 30, 2026\n"


def _quarterly_text(data) -> str:
    return next(d for d in data[2].values() if d.provider_id == QUARTERLY).normalized_text


def _reasons(text: str, form: str = "10-Q") -> list[tuple[str, str]]:
    scan = scan_claim_occurrences(text, form)
    return [
        (str(item["term"]), str(item["resolution_reason"]))
        for item in (*scan.retained, *scan.dismissed)
    ]


def test_wgo_claims_screen_clears_with_every_dismissal_recorded(originals):  # noqa: F811
    data = scope(originals)
    security, fundamental, documents, cutoff, _ = data
    screen, review_required = claims_coverage_screen(security, fundamental, cutoff, documents)
    assert screen["status"] == "clear" and review_required is False
    assert screen["matching_claim_documents"] == []
    quarterly = Counter(
        (item["term"], item["resolution_reason"])
        for item in screen["dismissed_claim_documents"]
        if item["accession"] == QUARTERLY
    )
    assert quarterly == {
        ("convertible", "already_in_reported_debt"): 50,
        ("convertible", "accounting_standard_text"): 3,
        ("convertible", "instrument_not_outstanding"): 1,
        ("purchase agreement", "dealer_floorplan_repurchase_contingency"): 7,
        ("preferred stock", "instrument_not_outstanding"): 1,
    }
    assert sum(quarterly.values()) == 62
    reconciliation = screen["convertible_debt_reconciliation"]
    (notes,) = reconciliation["instruments"]
    assert notes["term"] == "2030 Convertible Notes"
    assert Decimal(notes["principal"]) == Decimal("350000000")
    assert notes["debt_note_total_line"] == "Total debt, gross | 450.0 | | | 550.0 |"
    assert (notes["conversion_price"], notes["conversion_rate_per_1000"]) == ("87.93", "11.3724")
    assert Decimal(notes["if_converted_shares"]) == Decimal("3980340")
    (matured,) = reconciliation["matured_instruments"]
    assert (matured["due_year"], matured["interest_rate_percent"]) == ("2025", "1.5")
    resolution = screen["obligation_resolution"]
    assert resolution["status"] == "clear" and resolution["blockers"] == []
    assert resolution["convertible_conversion_bounds"] == [
        {
            "term": "2030 Convertible Notes",
            "principal": notes["principal"],
            "conversion_price": "87.93",
            "conversion_rate_per_1000": "11.3724",
            "if_converted_shares": notes["if_converted_shares"],
        }
    ]
    # The screen reproduces exactly, as the claims-resolution boundary requires.
    assert claims_coverage_screen(security, fundamental, cutoff, documents)[0] == screen


def test_wgo_reaches_policy_approval_at_quarter_size(session, originals):  # noqa: F811
    from quant_research.services.autonomous_assumptions import (
        lineage_aware_research_assumptions,
    )
    from quant_research.services.autonomous_research import AutonomousResearchPolicy

    data = scope(originals)
    security, _, _, cutoff, store = data
    detected, workflow = candidate(session, originals, data)
    assert CLAIMS_GAP not in detected.research_priority["missing_core_evidence"]
    policy = AutonomousResearchPolicy(session, None, None, object_store=store)
    with use_clock(SimulationClock(cutoff)):
        assumptions = lineage_aware_research_assumptions(
            session, detected, security, object_store=store
        )
        assert assumptions["valuation_role"] == "underwritten_target"
        assert assumptions["underwriting_resolution"] == {
            "schema_version": "underwriting-resolution.v1",
            "status": "ready",
            "blockers": [],
        }
        assert len(executable_falsifiers(assumptions["falsifiers"])) >= 2
        prepared, blocked = [], []
        policy._prepare_candidate(
            detected, _portfolio(workflow, cutoff), workflow, prepared, blocked
        )
        assert blocked == []
        research = session.get(ResearchSnapshot, UUID(prepared[0]["research_snapshot_id"]))
        risk = session.get(RiskProposal, UUID(prepared[0]["risk_proposal_id"]))
        # Case thresholds, valuation lineage and decision sensitivity all pass; only the
        # policy-waivable detector-maturity gate remains.
        assert research.readiness_failures == ["experimental_detector_below_historical_gate"]
        assert risk.readiness_failures == ["experimental_detector_below_historical_gate"]
        assert risk.constraints["unwaivable_research_blockers"] == []
        assert risk.constraints["valuation_role"] == "underwritten_target"
        base = Decimal(research.payload["valuation"]["outputs"]["base_value_per_share"])
        assert Decimal(security.last_price) < base < Decimal("87.93")
        constraints = risk.constraints
        assert constraints["policy_uncertainty_multiplier"] == "0.25"
        assert constraints["capex_reserve_sizing"]["multiplier"] == "0.25"
        assert constraints["treasury_income_sizing"]["multiplier"] == "0.25"
        assert risk.proposed_max_notional == (
            Decimal(constraints["pre_uncertainty_maximum_notional"]) * Decimal("0.25")
        ).quantize(Decimal("0.01"))
        assert session.get(Candidate, detected.id).status.value == "ready_for_review"
        approved, refused = policy.approve_ready_candidates()
    assert refused == []
    assert len(approved) == 1
    intent = session.get(ApprovedTradeIntentRecord, UUID(approved[0]["intent_id"]))
    assert intent is not None
    assert intent.maximum_notional == risk.proposed_max_notional
    approval = session.get(ResearchApproval, UUID(approved[0]["approval_id"]))
    assert approval.approval_mode.value == "policy"
    waived = [
        gate for item in approval.waived_gates for gate in item.values() if gate.endswith("gate")
    ]
    assert waived == ["experimental_detector_below_historical_gate"]
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 1


@pytest.mark.parametrize("conversion_price", ["20.00", "30.00"])
def test_in_the_money_conversion_keeps_the_underwrite_held(
    session,
    monkeypatch,
    originals,  # noqa: F811
    conversion_price,
):
    """Synthetic control: a conversion price below the price or base value holds."""
    from quant_research.services import autonomous_assumptions

    data = scope(originals)
    security, _, _, cutoff, store = data
    detected, _ = candidate(session, originals, data)
    original = autonomous_assumptions.candidate_claims_resolution

    def lowered(*args, **kwargs):
        resolution = deepcopy(original(*args, **kwargs))
        resolution["convertible_conversion_bounds"][0]["conversion_price"] = conversion_price
        return resolution

    monkeypatch.setattr(autonomous_assumptions, "candidate_claims_resolution", lowered)
    with use_clock(SimulationClock(cutoff)):
        assumptions = autonomous_assumptions.lineage_aware_research_assumptions(
            session, detected, security, object_store=store
        )
    assert assumptions["valuation_role"] == "screen_diagnostic"
    assert [item["code"] for item in assumptions["underwriting_resolution"]["blockers"]] == [
        "convertible_conversion_not_out_of_the_money"
    ]


def test_conversion_blockers_require_both_prices_below_the_lowest_conversion_price():
    bounds = {
        "convertible_conversion_bounds": [
            {"conversion_price": "87.93"},
            {"conversion_price": "40.00"},
        ]
    }
    assert (
        convertible_conversion_blockers(None, base_value_per_share=None, current_price=None) == []
    )
    assert (
        convertible_conversion_blockers(
            bounds, base_value_per_share=Decimal("39.99"), current_price=Decimal("22")
        )
        == []
    )
    for base, price in (("40.00", "22"), ("30", "40.00"), (None, "22"), ("30", None)):
        (blocker,) = convertible_conversion_blockers(
            bounds,
            base_value_per_share=Decimal(base) if base else None,
            current_price=Decimal(price) if price else None,
        )
        assert blocker["code"] == "convertible_conversion_not_out_of_the_money"
        assert blocker["gap"] == CLAIMS_GAP
    malformed = {"convertible_conversion_bounds": [{"conversion_price": "n/a"}]}
    assert convertible_conversion_blockers(
        malformed, base_value_per_share=Decimal("1"), current_price=Decimal("1")
    )


@pytest.mark.parametrize(
    "line,term",
    [
        # Outstanding convertible preferred stays held, on both of its terms.
        (
            "Series A convertible preferred stock, $ 0.01 par value; 10,000 shares authorized; "
            "10,000 shares issued and outstanding | 10.0 | | | 10.0 |",
            None,
        ),
        ("There were 10,000 shares of preferred stock issued and outstanding.", None),
        ("No shares of preferred stock will be outstanding following the offering.", None),
        ("Preferred stock: none issued | 25.0 | | | — |", None),
        ("As of December 31, 2019, no shares of preferred stock were outstanding.", None),
        ("No shares of preferred stock are outstanding other than the Series B shares.", None),
        (
            "On April 1, 2026, we entered into a merger agreement to acquire Acme Corp. for "
            "$ 200.0 million, plus contingent consideration of up to $ 50.0 million.",
            None,
        ),
        (
            "In accordance with ASU 2021-08, we recorded contingent consideration of $ 25.0 "
            "million at fair value.",
            None,
        ),
        (
            "Our convertible preferred stock is classified as mezzanine equity under ASC 480-10.",
            None,
        ),
        ("We entered into an accelerated share repurchase agreement with a bank.", None),
        ("Securities sold under repurchase agreements are collateralized borrowings.", None),
        ("Holders of our convertible preferred stock have no outstanding accrued dividends.", None),
        (
            "In August 2020, the FASB issued ASU 2020-06, which simplifies the accounting for "
            "convertible instruments; upon adoption our 0.25% Convertible Senior Notes due 2027 "
            "are one liability.",
            None,
        ),
        # Positive controls: each states its own reason.
        (
            "Preferred stock, par value $ 0.01 : 10.0 shares authorized; zero shares issued "
            "and outstanding | — | | | — |",
            "instrument_not_outstanding",
        ),
        (
            "As of May 30, 2026 and August 30, 2025, there were no shares of convertible "
            "preferred stock outstanding.",
            "instrument_not_outstanding",
        ),
        (
            "In August 2020, the FASB issued ASU 2020-06, which simplifies the accounting for "
            "convertible instruments. The guidance is effective for fiscal years beginning "
            "after December 15, 2021.",
            "accounting_standard_text",
        ),
    ],
)
def test_synthetic_claim_lines_are_held_unless_the_text_proves_the_reason(line, term):
    reasons = _reasons(COVER + line + "\n")
    assert reasons
    if term is None:
        assert {reason for _, reason in reasons} == {"ambiguous_or_material_claim_term"}
    else:
        assert {reason for _, reason in reasons} == {term}


def test_floorplan_dismissal_requires_the_dealer_section_and_its_loss_reserve(
    originals,  # noqa: F811
):
    text = _quarterly_text(scope(originals))
    held = {"ambiguous_or_material_claim_term"}
    floorplan = "dealer_floorplan_repurchase_contingency"
    assert {r for t, r in _reasons(text) if t == "purchase agreement"} == {floorplan}
    # Synthetic controls: without the accrued loss reserve, or outside the section, it holds.
    no_reserve = text.replace("an associated loss reserve is established", "a review occurs")
    assert {r for t, r in _reasons(no_reserve) if t == "purchase agreement"} == held
    moved = text.replace(
        "Generally, manufacturers in the same industries as us enter into repurchase "
        "agreements with lending institutions which have provided wholesale floorplan "
        "financing to dealers.",
        "Generally, manufacturers sell through dealers.",
    )
    assert {r for t, r in _reasons(moved) if t == "purchase agreement"} == held
    share_buyback = text.replace(
        "There was no material activity related to repurchase agreements",
        "There was no activity under the accelerated share repurchase agreement",
    )
    assert ("purchase agreement", "ambiguous_or_material_claim_term") in _reasons(share_buyback)


def _convertible(text, metrics):
    scan = scan_claim_occurrences(text, "10-Q")
    occurrences = [dict(item) for item in scan.retained]
    return convertible_debt_claim_dismissals(
        text, occurrences, accession=QUARTERLY, metrics=metrics
    )


def test_convertible_notes_outside_reported_debt_or_terms_stay_held(originals):  # noqa: F811
    data = scope(originals)
    text, metrics = _quarterly_text(data), data[1].metrics
    retained, dismissed, reconciliation = _convertible(text, metrics)
    assert reconciliation is not None and len(dismissed) == 51
    assert all(item["term"] != "convertible" for item in retained)
    # Synthetic control: a second convertible note not in the reported debt note holds its
    # own paragraph and every generic "convertible notes" reference.
    issued = text.replace(
        "Note 9. Contingent Liabilities and Commitments",
        "On March 1, 2026, we issued $ 100.0 million in aggregate principal amount of 2.00 % "
        "convertible senior notes due 2031 (the “2031 Convertible Notes”).\n"
        "Note 9. Contingent Liabilities and Commitments",
    )
    retained, dismissed, _ = _convertible(issued, metrics)
    held = [item["context_text"] for item in retained if item["term"] == "convertible"]
    assert any("2031 Convertible Notes" in context for context in held)
    assert any("Dilutive impact of convertible notes" in context for context in held)
    assert all("2031" not in item["context_text"][200:300] for item in dismissed)
    # Synthetic control: a debt-note principal that differs from the issuance holds all.
    changed = text.replace(
        "2030 Convertible Notes | 350.0 | | | 350.0 |",
        "2030 Convertible Notes | 300.0 | | | 350.0 |",
    ).replace(
        "Senior Secured Notes | 100.0 | | | 200.0 |", "Senior Secured Notes | 150.0 | | | 200.0 |"
    )
    assert _convertible(changed, metrics)[1] == []
    # Synthetic control: no confirmation that the conversion rate is unchanged holds all.
    unconfirmed = text.replace(
        "As of May 30, 2026, there have been no changes to the initial conversion rate.", ""
    )
    assert _convertible(unconfirmed, metrics)[1] == []
    # Synthetic control: an unreconciled debt total cannot prove the principal.
    unreconciled = deepcopy(metrics)
    unreconciled["debt_total"]["primary_reconciliation"]["contract"] = "unknown"
    assert _convertible(text, unreconciled)[1] == []


BALANCE_SHEET_NOTES = (
    COVER + "On March 1, 2025, we issued $ 200.0 million in aggregate principal amount of 1.00 % "
    "convertible senior notes due 2029 (the “2029 Notes”). The initial conversion rate of "
    "the 2029 Notes was 20.0000 shares of common stock per $1,000 principal amount, which is "
    "equal to an initial conversion price of approximately $ 50.00 per share. As of May 30, "
    "2026, there have been no changes to the initial conversion rate.\n"
    "Interest on the convertible notes is payable semiannually.\n"
)


def _balance_sheet_metrics(label: str) -> dict:
    return {
        "debt_total": {
            "accession": QUARTERLY,
            "end": "2026-05-30",
            "debt_basis": "principal",
            "components": {"ConvertibleNotesPayable": {"value": "200000000"}},
            "primary_reconciliation": {
                "contract": "sec-primary-financial-presentation.v1",
                "accession": QUARTERLY,
                "liability_rows": [{"label": label, "concept": "ConvertibleNotesPayable"}],
            },
        }
    }


def test_a_reconciled_balance_sheet_convertible_row_is_a_debt_component():
    # Synthetic: the only convertible note is a reconciled balance-sheet debt row.
    retained, dismissed, reconciliation = _convertible(
        BALANCE_SHEET_NOTES, _balance_sheet_metrics("Convertible senior notes, net")
    )
    assert [item["resolution_reason"] for item in dismissed] == ["already_in_reported_debt"]
    # Without a reconciled debt note listing every borrowing, a generic reference holds.
    assert [
        item["context_text"].count("Interest on the convertible notes") for item in retained
    ] == [1]
    (notes,) = reconciliation["instruments"]
    assert notes["balance_sheet_row"] == "Convertible senior notes, net"
    assert notes["conversion_price"] == "50.00"
    # Synthetic control: a debt row that is not the convertible instrument proves nothing.
    assert _convertible(BALANCE_SHEET_NOTES, _balance_sheet_metrics("Term loan"))[1] == []
    # Synthetic control: shares convertible into another class stay held beside the notes.
    shares = BALANCE_SHEET_NOTES.replace(
        "Interest on the convertible notes is payable semiannually.",
        "Class B shares are convertible into Class A shares; the 2029 Notes are unsecured.",
    )
    retained, _, _ = _convertible(shares, _balance_sheet_metrics("Convertible senior notes, net"))
    assert [item["context_text"].count("Class B") for item in retained] == [1]


def test_review_controls_keep_unproven_convertible_debt_held(originals):  # noqa: F811
    """Synthetic controls on the WGO text: each edit introduces an unproven convertible."""
    data = scope(originals)
    text, metrics = _quarterly_text(data), data[1].metrics
    anchor = "Note 9. Contingent Liabilities and Commitments"

    def held(edit: str) -> list[str]:
        retained, _, _ = _convertible(text.replace(anchor, edit + "\n" + anchor), metrics)
        return [item["context_text"] for item in retained]

    # A second defined convertible term outside reported debt, named beside the 2030 Notes.
    second = held(
        "On March 1, 2026, we issued $ 100.0 million in aggregate principal amount of 2.00 % "
        "convertible senior notes due 2031 (the “2031 Notes”).\n"
        "The 2030 Convertible Notes and the 2031 Notes are convertible at the holder's option."
    )
    assert any("2030 Convertible Notes and the 2031 Notes" in item for item in second)
    # An undescribed convertible borrowing makes every generic reference hold.
    promissory = held("We also issued convertible promissory notes to a related party.")
    assert any("Dilutive impact of convertible notes" in item for item in promissory)
    # A same-year note named without its rate may be another tranche.
    tranche = held("We privately placed additional convertible senior notes due 2030.")
    assert any("additional convertible senior notes due 2030" in item for item in tranche)
    # A supplier repurchase agreement inside the dealer section is not the floorplan claim.
    supplier = text.replace(
        "There was no material activity related to repurchase agreements",
        "There was no material activity related to supplier repurchase agreements",
    )
    assert ("purchase agreement", "ambiguous_or_material_claim_term") in _reasons(supplier)


def test_publication_boundary_holds_an_in_the_money_conversion(
    session,
    monkeypatch,
    originals,  # noqa: F811
):
    """Synthetic control: a target from any path is refused above the conversion price."""
    from quant_research.services import sec_obligation_resolution
    from quant_research.services.autonomous_assumptions import (
        lineage_aware_research_assumptions,
    )
    from quant_research.services.research_errors import ResearchReadinessError

    data = scope(originals)
    security, _, _, cutoff, store = data
    detected, workflow = candidate(session, originals, data)
    original = sec_obligation_resolution.candidate_claims_resolution
    with use_clock(SimulationClock(cutoff)):
        assumptions = lineage_aware_research_assumptions(
            session, detected, security, object_store=store
        )
        assert assumptions["valuation_role"] == "underwritten_target"

        def lowered(*args, **kwargs):
            resolution = deepcopy(original(*args, **kwargs))
            resolution["convertible_conversion_bounds"][0]["conversion_price"] = "10.00"
            return resolution

        monkeypatch.setattr(sec_obligation_resolution, "candidate_claims_resolution", lowered)
        with pytest.raises(
            ResearchReadinessError, match="^convertible_conversion_not_out_of_the_money$"
        ):
            workflow.create_research_snapshot(detected.id, assumptions)
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


DXC_SUPPLIER_REFERENCE = (
    "For our minimum purchase cash commitments in connection with our long-term purchase "
    "agreements with certain software, hardware, telecommunication, and other service "
    "providers, see Note 18 – “Commitments and Contingencies.”"
)
DXC_RPA_EXHIBIT = (
    "10.1*^ | Twentieth Amendment to the Receivables Purchase Agreement dated as of July 24, "
    "2026, among DXC Receivables LLC (f/k/a CSC Receivables LLC), as Seller, DXC Technology "
    "Company, as Servicer, PNC Bank, National Association, as Administrative Agent, and the "
    "persons from time to time party thereto as Purchasers and Group Agents"
)


@pytest.mark.parametrize(
    "line,reason",
    [
        # DXC 10-Q 0001688568-26-000069, verbatim: its only two retained claim lines.
        (DXC_SUPPLIER_REFERENCE, "supplier_purchase_commitment_cross_reference"),
        (DXC_RPA_EXHIBIT, "receivables_purchase_agreement_exhibit_title"),
        # Adverse controls: an amount, a non-supplier counterparty or a claim title holds.
        (
            "For our minimum purchase commitments under our long-term purchase agreements with "
            "certain suppliers of $ 40 million, see Note 18.",
            None,
        ),
        (
            "For our minimum purchase commitments under our purchase agreements with former "
            "owners of acquired businesses, see Note 18.",
            None,
        ),
        (
            "For our purchase obligations under our purchase agreements with certain lenders, "
            "see Note 9.",
            None,
        ),
        ("We entered into a purchase agreement with certain service providers, see Note 18.", None),
        (
            "10.1 | Stock Purchase Agreement dated as of July 24, 2026, among the Company and "
            "Acme Holdings",
            None,
        ),
        (
            "10.2 | Receivables Purchase Agreement dated as of July 24, 2026, and the related "
            "acquisition financing commitment",
            None,
        ),
        (
            "Twentieth Amendment to the Receivables Purchase Agreement dated as of July 24, 2026",
            None,
        ),
    ],
)
def test_supplier_reference_and_receivables_exhibit_are_dismissed_only_as_stated(line, reason):
    reasons = {r for t, r in _reasons(COVER + line + "\n") if t == "purchase agreement"}
    assert reasons == {reason or "ambiguous_or_material_claim_term"}
    # The rules read periodic reports only; the same line in an 8-K stays held.
    assert {r for t, r in _reasons(COVER + line + "\n", "8-K") if t == "purchase agreement"} == {
        "ambiguous_or_material_claim_term"
    }
