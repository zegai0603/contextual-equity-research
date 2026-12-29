"""Original source roles are model-specific; changed or incomplete claims stay held."""

import json
from copy import deepcopy
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.orm.attributes import set_committed_value

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import EvidenceItem
from quant_research.services.autonomous_assumptions import (
    automatic_underwritten_research_assumptions,
)
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.fundamentals import capital_bridge_at_price
from quant_research.services.research_valuation import prepare_valuation_contract
from quant_research.services.sec_evidence_resolution import (
    authenticated_parent_earnings_model,
    receivables_earnings_incidence,
    scan_claim_occurrences,
)
from quant_research.services.sec_obligation_resolution import (
    candidate_claims_resolution,
    verified_claims_adjustment,
)
from tests.test_parent_earnings_pipeline import original_case
from tests.test_parent_earnings_source import original_source_store, source_scope


def current_text():
    _, fundamental, documents, _ = source_scope()
    accession = fundamental.metrics["sec_filing_evidence_manifest"]["latest_periodic_accession"]
    return next(d.normalized_text for d in documents.values() if d.provider_id == accession)


def test_original_recognized_expense_keeps_source_inventory_and_qualified_risks():
    security, fundamental, documents, cutoff = source_scope()
    model = authenticated_parent_earnings_model(
        fundamental, documents, security.cik, cutoff, object_store=original_source_store(documents)
    )
    cash, cash_hold = claims_coverage_screen(security, fundamental, cutoff, documents)
    earnings, earnings_hold = claims_coverage_screen(
        security, fundamental, cutoff, documents, parent_earnings=model
    )
    # The cash path cannot size the receivables-program text: it keeps the untagged haircut.
    assert cash_hold and cash["obligation_resolution"]["status"] == "bounded"
    assert cash["obligation_resolution"]["untagged_claim_haircut"] == "0.10"
    assert not earnings_hold and earnings["obligation_resolution"]["status"] == "clear"
    assert earnings["matching_claim_documents"] == cash["matching_claim_documents"]
    assert earnings["claim_occurrence_count"] == cash["claim_occurrence_count"] == 5
    receipt = earnings["obligation_resolution"]
    assert receipt["cash_bound_scope"] == "remaining_unclassified_claims_only"
    assert len(receipt["recognized_expense_claim_documents"]) == 2
    risk = json.dumps(receipt["recognized_expense_claim_documents"])
    for phrase in (
        "collateral",
        "matures",
        "SOFR",
        "insolvency",
        "likely not be available",
        "limited to the assets",
    ):
        assert phrase in risk


@pytest.mark.parametrize(
    "old,new",
    [
        ("3. Accounts Receivable", "3. Other Accounts"),
        (
            "For the quarterly period ended July 5, 2026",
            "For the quarterly period ended July 5, 2025",
        ),
        ("the Company continuously sells", "the Company purchases"),
        ("the Company continuously sells", "the Company may continuously sell"),
        (
            '("unaffiliated financial institutions") on a monthly basis.',
            "unless the Company instead buys the receivables.",
        ),
        ("to unaffiliated financial institutions", "to affiliated financial institutions"),
        ("EnerSys Finance is included", "EnerSys Finance is not included"),
        ("EnerSys Finance is included", "EnerSys Finance may be included"),
        ("are recorded to other (income) expense", "are capitalized as an asset"),
        ("are recorded to other (income) expense", "are not recorded to other (income) expense"),
        ("are recorded to other (income) expense", "may be recorded to other (income) expense"),
        ("there is no recourse to the Company", "there is recourse to the Company"),
        ("serve as collateral", "do not serve as collateral"),
        (
            "Amended Receivables Purchase Agreement (Amended RPA)",
            "Other Receivables Purchase Agreement (Other RPA)",
        ),
        ("receivables securitized from the Amended", "receivables purchased under the Amended"),
        ("higher amounts of receivables securitized", "lower amounts of receivables securitized"),
    ],
)
def test_changed_or_missing_roles_do_not_borrow_earnings_scope(old, new):
    text = current_text()
    assert old in text
    assert receivables_earnings_incidence(text.replace(old, new), date(2026, 7, 5)) is None


@pytest.mark.parametrize(
    "clause",
    [
        "The Company guarantees balances owed under the RPA.",
        "The Company must repurchase all receivables sold under the RPA.",
        "The Company has a principal obligation under the RPA.",
        "The RPA is convertible into common stock.",
        "The RPA requires redemption payments.",
        "The Company has additional recourse under the RPA.",
        "Additional RPA fees are excluded from net income.",
        "The Company entered a second Receivables Purchase Agreement.",
        "RPA fees are not recognized in earnings.",
        "EnerSys Finance is not consolidated.",
        "Under this program, the Company must pay an additional $10 million upon termination.",
        "The Company is jointly liable for all amounts owed to purchasers "
        "when the program terminates.",
        "The Company also assumes all payment obligations of the special purpose entity "
        "on termination.",
    ],
)
def test_additional_program_or_parent_claims_prevent_classification(clause):
    text = current_text().replace("4. Inventories", clause + "\n4. Inventories", 1)
    assert receivables_earnings_incidence(text, date(2026, 7, 5)) is None


def test_unlinked_program_reference_and_duplicate_note_are_unknown():
    text = current_text()
    assert (
        receivables_earnings_incidence(text + "\nThe RPA has other terms.", date(2026, 7, 5))
        is None
    )
    assert (
        receivables_earnings_incidence(text + "\n4. Accounts Receivable\n", date(2026, 7, 5))
        is None
    )
    assert receivables_earnings_incidence(text, date(2026, 6, 30)) is None


@pytest.mark.parametrize("inside_note", [False, True])
def test_separate_acquisition_claim_is_outside_the_classified_expense_spans(inside_note):
    clause = "\nThe Company owes cash under an acquisition purchase agreement.\n"
    text = current_text()
    text = (
        text.replace("4. Inventories", clause + "4. Inventories") if inside_note else text + clause
    )
    incidence = receivables_earnings_incidence(text, date(2026, 7, 5))
    if inside_note:
        assert incidence is None  # Additional obligations make the complete note unresolved.
        assert len(scan_claim_occurrences(text, "10-Q").retained) == 3
        return
    assert incidence is not None
    retained = scan_claim_occurrences(text, "10-Q").retained
    remaining = [
        item
        for item in retained
        if not any(
            (span["start"], span["end"]) == (item["evidence_start"], item["evidence_end"])
            for span in incidence["claim_spans"]
        )
    ]
    assert len(retained) == 3 and len(remaining) == 1
    assert "acquisition purchase agreement" in remaining[0]["context_text"]


@pytest.mark.parametrize("damage", ["basis", "model_hash", "span", "incidence", "inventory"])
def test_candidate_replays_expense_scope_instead_of_trusting_stored_flags(session, damage):
    _, _, _, candidate, _ = original_case(session)
    evidence = session.scalar(
        select(EvidenceItem).where(
            EvidenceItem.candidate_id == candidate.id,
            EvidenceItem.evidence_type == "common_equity_bridge",
        )
    )
    payload = deepcopy(evidence.provenance)
    receipt = payload["common_equity_claims_screen"]["obligation_resolution"]
    if damage == "basis":
        receipt.pop("valuation_basis")
    elif damage == "model_hash":
        receipt["earnings_model_source_hash"] = "0" * 64
    elif damage == "span":
        receipt["recognized_expense_claim_documents"][0]["evidence_start"] += 1
    elif damage == "incidence":
        receipt["recognized_expense_claim_documents"][0]["source_incidence"]["incidence"] = (
            "zero claims"
        )
    else:
        receipt["recognized_expense_claim_documents"] = []
    # Simulate a corrupt read receipt; append-only production writes remain prohibited.
    set_committed_value(evidence, "provenance", payload)
    with pytest.raises(ValueError):
        candidate_claims_resolution(
            session, candidate, object_store=session.info.get("original_source_store")
        )


@pytest.mark.parametrize("damage", ["missing", "hash", "risk", "model"])
def test_publication_reauthenticates_scope_without_numeric_claim_override(session, damage):
    security, fundamental, capital, candidate, cutoff = original_case(session)
    with use_clock(SimulationClock(cutoff)):
        packet = automatic_underwritten_research_assumptions(candidate, security)
        assert "common_equity_claims_resolution" not in packet
        scenario = packet["valuation_contract"]["scenario"]
        if damage == "missing":
            scenario["source_assumption_snapshot"].pop("receivables_program_incidence")
        elif damage == "model":
            scenario["parent_earnings_capitalization"] = None
            with pytest.raises(ValueError):
                verified_claims_adjustment(session, candidate, packet, capital)
        else:
            receipt = json.loads(
                scenario["source_assumption_snapshot"]["receivables_program_incidence"]
            )
            if damage == "hash":
                receipt["earnings_model_source_hash"] = "0" * 64
            else:
                receipt["recognized_expense_claim_documents"][0]["source_incidence"]["risks"] = []
            scenario["source_assumption_snapshot"]["receivables_program_incidence"] = json.dumps(
                receipt, sort_keys=True
            )
        with pytest.raises(ValueError):
            prepare_valuation_contract(
                packet,
                current_price=security.last_price,
                capital_structure=capital,
                current_capital=capital_bridge_at_price(capital, security.last_price),
                readiness=[],
                fundamental_snapshot=fundamental,
                session=session,
                object_store=session.info.get("original_source_store"),
            )


@pytest.mark.parametrize("supply_override", [False, True])
def test_valid_cash_contract_cannot_borrow_candidate_earnings_scope(session, supply_override):
    from quant_research.domain.financials import TargetPriceContract
    from tests.trade_ready_support import _valuation_assumptions

    security, fundamental, capital, candidate, cutoff = original_case(session)
    packet = _valuation_assumptions(security)
    assert (
        TargetPriceContract.model_validate(
            packet["valuation_contract"]
        ).scenario.parent_earnings_capitalization
        is None
    )
    if supply_override:
        packet["common_equity_claims_resolution"] = candidate_claims_resolution(
            session, candidate, object_store=session.info.get("original_source_store")
        )
    with pytest.raises(ValueError, match="requires its authenticated model"):
        verified_claims_adjustment(session, candidate, packet, capital)
    with use_clock(SimulationClock(cutoff)):
        original = automatic_underwritten_research_assumptions(candidate, security)
    packet["valuation_contract"]["scenario"]["source_assumption_snapshot"][
        "receivables_program_incidence"
    ] = original["valuation_contract"]["scenario"]["source_assumption_snapshot"][
        "receivables_program_incidence"
    ]
    with pytest.raises(ValueError, match="cannot support a cash valuation"):
        prepare_valuation_contract(
            packet,
            current_price=security.last_price,
            capital_structure=capital,
            current_capital=capital_bridge_at_price(capital, security.last_price),
            readiness=[],
            fundamental_snapshot=fundamental,
            session=session,
            object_store=session.info.get("original_source_store"),
        )
