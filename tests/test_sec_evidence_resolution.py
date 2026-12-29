from __future__ import annotations

import json
from copy import deepcopy
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from quant_research.services.sec_evidence_resolution import (
    ISSUER_REPORTED_TOTAL_CAPEX_CONTRACT,
    resolve_issuer_reported_total_capex,
    scan_claim_occurrences,
)


def test_authentic_cars_explicit_unissued_preferred_clause_is_dismissed() -> None:
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/sec_evidence/CARS-unissued-preferred.json").read_text()
    )
    line = fixture["preferred_line"]
    assert sha256(line.encode()).hexdigest() == fixture["preferred_line_sha256"]
    assert fixture["preferred_line_start"] == 5107

    result = scan_claim_occurrences(line, "10-Q")

    assert result.retained == ()
    assert len(result.dismissed) == 1
    assert result.dismissed[0]["resolution_reason"] == "authorized_preferred_stock_none_issued"
    assert line[result.dismissed[0]["evidence_start"] : result.dismissed[0]["evidence_end"]] == (
        "Preferred Stock"
    )


def test_cars_unissued_clause_does_not_clear_earnout_disclosures() -> None:
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/sec_evidence/CARS-unissued-preferred.json").read_text()
    )
    disclosure = fixture["earnout_disclosure"]
    assert sha256(disclosure.encode()).hexdigest() == fixture["earnout_disclosure_sha256"]
    assert "up to $88.0 million" in disclosure
    assert "cash, or stock if mutually agreed upon" in disclosure
    assert "December 31, 2028" in disclosure
    result = scan_claim_occurrences(fixture["preferred_line"] + "\n" + disclosure, "10-Q")
    assert len(result.dismissed) == 1
    assert result.retained
    assert {item["term"] for item in result.retained} == {
        "earnout",
        "performance-based consideration",
    }
    # The open DealerClub claim never says "earnout", so it must be caught on its own wording.
    dealerclub = next(
        item for item in result.retained if item["term"] == "performance-based consideration"
    )
    assert "DealerClub" in str(dealerclub["context_text"])


@pytest.mark.parametrize("zero_phrase", ["none issued", "no shares issued and outstanding"])
def test_unissued_preferred_rule_cannot_borrow_a_different_class_clause(zero_phrase: str) -> None:
    text = (
        "Preferred Stock Class A has 100 shares issued and outstanding; "
        f"Preferred Shares Class B has 5000 authorized; {zero_phrase}."
    )
    result = scan_claim_occurrences(text, "10-Q")
    assert len(result.retained) == len(result.dismissed) == 1
    assert result.retained[0]["evidence_start"] == 0
    assert result.dismissed[0]["evidence_start"] == text.index("Preferred Shares")


@pytest.mark.parametrize(
    "text",
    [
        "Preferred Stock has 5000 authorized; 100 shares issued and outstanding.",
        "Preferred Stock has 5000 shares authorized; issuance is unknown.",
        "Preferred Stock has 5000 shares authorized.",
        "Preferred Stock: no shares issued and outstanding.",
        "Preferred Stock has 5000 authorized; no shares outstanding but shares have been issued.",
    ],
)
def test_authorized_preferred_rule_requires_explicit_issued_status(text: str) -> None:
    result = scan_claim_occurrences(text, "10-Q")
    assert len(result.retained) == 1
    assert result.dismissed == ()


@pytest.mark.parametrize("form", ["5", "5/A"])
def test_authentic_wgo_form5_header_is_only_boilerplate(form: str) -> None:
    fixture = json.loads(
        (
            Path(__file__).parent / "fixtures/sec_evidence/WGO-form5-derivative-header.json"
        ).read_text()
    )
    text = fixture["normalized_text"]
    receipt = fixture["source_receipt"]
    assert sha256(text.encode()).hexdigest() == receipt["normalized_text_sha256"]
    assert receipt["provider_metadata"]["form"] == "5"

    result = scan_claim_occurrences(text, form)

    assert result.retained == ()
    assert len(result.dismissed) == result.observed_count == 1
    occurrence = result.dismissed[0]
    assert occurrence["resolution_reason"] == "standard_form_3_4_derivative_table_boilerplate"
    assert (occurrence["evidence_start"], occurrence["evidence_end"]) == (2343, 2354)
    assert text[2343:2354] == occurrence["evidence_text"] == "convertible"


@pytest.mark.parametrize("form", ["5", "5/A"])
def test_form5_header_does_not_dismiss_a_separate_real_claim(form: str) -> None:
    text = (
        "Table II - Derivative Securities Acquired, Disposed of, or Beneficially Owned "
        "(e.g., puts, calls, warrants, options, convertible securities)\n"
        "The issuer has outstanding convertible notes."
    )
    result = scan_claim_occurrences(text, form)
    assert len(result.dismissed) == len(result.retained) == 1
    assert result.retained[0]["evidence_start"] == text.rindex("convertible")


@pytest.mark.parametrize(
    ("form", "header"),
    [
        (
            "10-Q",
            "Derivative Securities (e.g., puts, calls, warrants, options, convertible securities)",
        ),
        (
            "unknown",
            "Derivative Securities (e.g., puts, calls, warrants, options, convertible securities)",
        ),
        (
            "5",
            "Derivative Securities (including puts, calls, warrants, options, "
            "convertible securities)",
        ),
    ],
)
def test_form5_header_rule_requires_exact_form_and_header(form: str, header: str) -> None:
    result = scan_claim_occurrences(header, form)
    assert len(result.retained) == 1
    assert result.dismissed == ()


@pytest.mark.parametrize(
    ("form", "text", "reason"),
    [
        (
            "4",
            "Table II - Derivative Securities Acquired, Disposed of, or Beneficially Owned "
            "(e.g., puts, calls, warrants, options, convertible securities)",
            "standard_form_3_4_derivative_table_boilerplate",
        ),
        (
            "10-Q",
            "Preferred Stock - $1 par value; 10 shares authorized; none issued | —",
            "authorized_preferred_stock_none_issued",
        ),
        (
            "10-Q",
            "Series A Preferred Stock Purchase Rights | New York Stock Exchange",
            "series_a_preferred_stock_purchase_right_title",
        ),
        (
            "10-Q",
            "The debt covenants limit our ability to incur debt or issue certain preferred stock.",
            "future_preferred_stock_issuance_covenant",
        ),
        (
            "10-Q",
            "Lease Purchase Agreements\nRental merchandise is leased to customers under "
            "lease-to-own agreements.",
            "customer_lease_purchase_terminology",
        ),
        (
            "10-Q",
            "The action was brought on behalf of individuals who entered into a rental "
            "purchase agreement with the Company's former Acceptance Now business.",
            "customer_lease_purchase_terminology",
        ),
    ],
)
def test_exact_non_claim_contexts_are_dismissed_with_source_spans(
    form: str, text: str, reason: str
) -> None:
    result = scan_claim_occurrences(text, form)

    assert result.retained == ()
    assert len(result.dismissed) == 1
    occurrence = result.dismissed[0]
    assert occurrence["resolution_reason"] == reason
    evidence_start = occurrence["evidence_start"]
    evidence_end = occurrence["evidence_end"]
    assert isinstance(evidence_start, int)
    assert isinstance(evidence_end, int)
    assert text[evidence_start:evidence_end] == occurrence["evidence_text"]


def test_all_occurrences_are_scanned_and_real_claim_after_boilerplate_is_retained() -> None:
    text = (
        "Table II - Derivative Securities Acquired, Disposed of, or Beneficially Owned "
        "(e.g., puts, calls, warrants, options, convertible securities).\n"
        "The issuer separately entered a convertible note that remains outstanding."
    )

    result = scan_claim_occurrences(text, "4")

    assert result.observed_count == 2
    assert len(result.dismissed) == 1
    assert len(result.retained) == 1
    assert result.retained[0]["evidence_text"] == "convertible"
    assert result.retained[0]["resolution_reason"] == "ambiguous_or_material_claim_term"


@pytest.mark.parametrize(
    "text",
    [
        "The acquisition includes contingent consideration tied to revenue targets.",
        "Securityholders may receive an earnout of up to $60 million.",
        "The issuer entered a Merger Agreement with the buyer.",
        "Closing depends on a debt commitment letter.",
        "The issuer owes payments on its lease purchase agreement to serve customers.",
    ],
)
def test_real_or_ambiguous_transaction_claims_remain_review_required(text: str) -> None:
    result = scan_claim_occurrences(text, "10-Q")

    assert len(result.retained) == 1
    assert result.dismissed == ()


def test_claim_occurrence_overflow_fails_closed() -> None:
    result = scan_claim_occurrences("earnout " * 101, "10-Q", max_occurrences=100)

    assert result.overflow is True
    assert result.observed_count == 101
    assert len(result.retained) == 100


def _capex_payload(
    *,
    accession: str,
    annual: str,
    current: str,
    prior: str,
    selected: str,
) -> dict[str, Any]:
    return {
        "value": selected,
        "unit": "currency",
        "currency": "USD",
        "components": {
            "capital_expenditure_ppe": {
                "value": selected,
                "components": {
                    "annual": {
                        "value": annual,
                        "unit": "USD",
                        "form": "10-K",
                        "accession": "0000123456-26-000001",
                        "start": "2025-01-01",
                        "end": "2025-12-31",
                    },
                    "current_ytd": {
                        "value": current,
                        "unit": "USD",
                        "form": "10-Q",
                        "accession": accession,
                        "start": "2026-01-01",
                        "end": "2026-06-30",
                    },
                    "prior_ytd": {
                        "value": prior,
                        "unit": "USD",
                        "form": "10-Q",
                        "accession": accession,
                        "start": "2025-01-01",
                        "end": "2025-06-30",
                    },
                },
            }
        },
    }


@pytest.mark.parametrize(
    ("line", "annual", "current", "prior", "selected", "scale"),
    [
        (
            "Capital Expenditures | ( 49 ) | ( 37 )",
            "237000000",
            "49000000",
            "37000000",
            "249000000",
            "1000000",
        ),
        (
            "Capital expenditures | $ | ( 12,795 ) | $ | ( 26,546 )",
            "53704000",
            "12795000",
            "26546000",
            "39953000",
            "1000",
        ),
        (
            "Total capital expenditures | $ | 15,498 | $ | 18,247 | $ | 31,462 | $ | 28,823",
            "66863000",
            "31462000",
            "28823000",
            "69502000",
            "1000",
        ),
    ],
)
def test_broad_capex_row_resolves_only_when_common_scale_reproduces_ltm(
    line: str,
    annual: str,
    current: str,
    prior: str,
    selected: str,
    scale: str,
) -> None:
    accession = "0000123456-26-000002"
    result = resolve_issuer_reported_total_capex(
        text=(
            f"Cash flows from investing activities:\n{line}\nNet cash used in investing activities"
        ),
        document_id="document-id",
        accession=accession,
        form="10-Q",
        issuer_cik="0000123456",
        expected_issuer_cik="0000123456",
        cutoff=date(2026, 12, 31),
        capex_payload=_capex_payload(
            accession=accession,
            annual=annual,
            current=current,
            prior=prior,
            selected=selected,
        ),
    )

    assert result is not None
    assert result["contract"] == ISSUER_REPORTED_TOTAL_CAPEX_CONTRACT
    assert result["source_scale"] == scale
    assert result["selected_ltm_value"] == selected
    assert result["reproduced_ltm"] is True
    periods = result["periods"]
    assert isinstance(periods, dict)
    assert periods["current_ytd"][0]["duration_days"] > 0


@pytest.mark.parametrize(
    ("text", "accession", "selected"),
    [
        ("Payments to acquire property, plant and equipment | 10 | 5", "same", "45000000"),
        ("Capital expenditures | 10 | 5", "different", "45000000"),
        ("Capital expenditures | 10 | 5", "same", "46000000"),
        ("Capital expenditures | 10 | 5\nCapital expenditures | 10 | 5", "same", "45000000"),
    ],
)
def test_specific_ambiguous_or_unreconciled_capex_stays_unresolved(
    text: str, accession: str, selected: str
) -> None:
    expected_accession = "0000123456-26-000002"
    component_accession = expected_accession if accession == "same" else "0000123456-26-000003"
    result = resolve_issuer_reported_total_capex(
        text=text,
        document_id="document-id",
        accession=expected_accession,
        form="10-Q",
        issuer_cik="0000123456",
        expected_issuer_cik="0000123456",
        cutoff=date(2026, 12, 31),
        capex_payload=_capex_payload(
            accession=component_accession,
            annual="40000000",
            current="10000000",
            prior="5000000",
            selected=selected,
        ),
    )

    assert result is None


def _resolve_capex_payload(
    payload: dict[str, Any], *, cutoff: date = date(2026, 12, 31)
) -> dict[str, object] | None:
    return resolve_issuer_reported_total_capex(
        text="Capital expenditures | 10 | 5",
        document_id="document-id",
        accession="0000123456-26-000002",
        form="10-Q",
        issuer_cik="0000123456",
        expected_issuer_cik="0000123456",
        cutoff=cutoff,
        capex_payload=payload,
    )


@pytest.mark.parametrize(
    ("period_name", "field", "value"),
    [
        ("annual", "end", "2027-12-31"),
        ("current_ytd", "start", "2024-01-01"),
        ("prior_ytd", "end", "2025-01-01"),
    ],
)
def test_capex_bridge_rejects_impossible_or_misaligned_periods(
    period_name: str, field: str, value: str
) -> None:
    payload = _capex_payload(
        accession="0000123456-26-000002",
        annual="40000000",
        current="10000000",
        prior="5000000",
        selected="45000000",
    )
    payload["components"]["capital_expenditure_ppe"]["components"][period_name][field] = value

    assert _resolve_capex_payload(payload) is None


def test_capex_bridge_requires_identical_periods_across_aggregated_components() -> None:
    payload = _capex_payload(
        accession="0000123456-26-000002",
        annual="40000000",
        current="10000000",
        prior="5000000",
        selected="45000000",
    )
    second_component = deepcopy(payload["components"]["capital_expenditure_ppe"])
    for period in second_component["components"].values():
        period["value"] = "0"
    second_component["components"]["current_ytd"]["start"] = "2026-01-02"
    payload["components"]["capital_expenditure_software"] = second_component

    assert _resolve_capex_payload(payload) is None


@pytest.mark.parametrize(
    ("annual_period", "current_period", "prior_period", "cutoff"),
    [
        (
            ("2025-01-05", "2026-01-03"),
            ("2026-01-04", "2026-07-04"),
            ("2025-01-05", "2025-07-05"),
            date(2026, 7, 4),
        ),
        (
            ("2024-12-29", "2026-01-03"),
            ("2026-01-04", "2026-07-04"),
            ("2024-12-29", "2025-06-28"),
            date(2026, 7, 4),
        ),
        (
            ("2024-01-01", "2024-12-31"),
            ("2025-01-01", "2025-06-30"),
            ("2024-01-01", "2024-06-30"),
            date(2025, 6, 30),
        ),
    ],
)
def test_capex_bridge_accepts_52_53_week_and_leap_year_periods(
    annual_period: tuple[str, str],
    current_period: tuple[str, str],
    prior_period: tuple[str, str],
    cutoff: date,
) -> None:
    payload = _capex_payload(
        accession="0000123456-26-000002",
        annual="40000000",
        current="10000000",
        prior="5000000",
        selected="45000000",
    )
    periods = payload["components"]["capital_expenditure_ppe"]["components"]
    for period_name, period_bounds in (
        ("annual", annual_period),
        ("current_ytd", current_period),
        ("prior_ytd", prior_period),
    ):
        periods[period_name]["start"], periods[period_name]["end"] = period_bounds

    assert _resolve_capex_payload(payload, cutoff=cutoff) is not None


@pytest.mark.parametrize(
    ("annual_start", "annual_end", "cutoff"),
    [
        ("2025-01-01", "2025-12-31", date(2026, 6, 1)),
        ("2025-01-01", "2026-01-31", date(2026, 1, 15)),
        ("2024-01-01", "2025-12-31", date(2026, 12, 31)),
    ],
)
def test_capex_bridge_rejects_future_period_ends_and_two_year_annuals(
    annual_start: str,
    annual_end: str,
    cutoff: date,
) -> None:
    payload = _capex_payload(
        accession="0000123456-26-000002",
        annual="40000000",
        current="10000000",
        prior="5000000",
        selected="45000000",
    )
    annual = payload["components"]["capital_expenditure_ppe"]["components"]["annual"]
    annual["start"] = annual_start
    annual["end"] = annual_end

    assert _resolve_capex_payload(payload, cutoff=cutoff) is None
