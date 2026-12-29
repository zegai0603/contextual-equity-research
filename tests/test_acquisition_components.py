"""Disclosed acquisition components enrich a refusal without becoming a cash bound."""

from datetime import date
from functools import lru_cache
from types import SimpleNamespace

import pytest

from quant_research.processing.normalize import normalize_document
from quant_research.services.sec_obligation_resolution import resolve_cash_obligations
from tests.test_ma_parent_earnings import originals


@lru_cache
def original_line():
    return next(
        line
        for line in normalize_document(originals()[1]).text.splitlines()
        if line.startswith("In March 2026, Mastercard entered")
    )


def resolution(line):
    raw = originals()[1]
    document = SimpleNamespace(
        normalized_text=line,
        sha256="original-source-metadata-unit-test",
        canonical_url=str(raw.canonical_url),
    )
    return resolve_cash_obligations(
        {
            "coverage_status": "complete",
            "issuer_cik": "0001141391",
            "matching_claim_documents": [
                {
                    "document_id": "primary",
                    "form": "10-Q",
                    "accession": raw.provider_id,
                    "evidence_start": 0,
                    "evidence_end": len(line),
                }
            ],
        },
        {"primary": document},
        date(2026, 6, 30),
        currency="USD",
    )


def test_authentic_disclosed_components_preserve_unpriced_closing_and_settlement_hold():
    result = resolution(original_line())
    assert result["status"] == "blocked"
    assert result["obligations"] == []
    assert "reserve_amount" not in result
    (terms,) = result["quantified_claims"]
    assert terms["named_acquirer"] == "Mastercard"
    assert terms["named_target"] == "BVNK Holdings Limited"
    assert terms["disclosed_fixed_consideration"] == "1500000000.0"
    assert terms["disclosed_contingent_maximum"] == "300000000"
    assert terms["issuer_attribution"] == "unresolved"
    assert terms["closing_adjustments"] == "unquantified"
    assert terms["settled_cash"] is None and terms["remaining_claim_bound"] is None
    assert terms["evidence_text"] == original_line()
    assert any(
        b["code"] == "acquisition_closing_adjustment_and_incidence_unresolved"
        for b in result["blockers"]
    )


def test_other_named_acquirer_never_becomes_issuer_liability_or_deduction():
    result = resolution(original_line().replace("Mastercard entered", "Other Corporation entered"))
    assert result["status"] == "blocked" and result["obligations"] == []
    (terms,) = result["quantified_claims"]
    assert terms["named_acquirer"] == "Other Corporation"
    assert terms["issuer_attribution"] == "unresolved" and terms["remaining_claim_bound"] is None
    assert "reserve_amount" not in result


@pytest.mark.parametrize(
    "before,after",
    [
        ("March 2026", "December 2026"),
        ("March 2026", "Bogus 2026"),
        ("100 % equity", "50 % equity"),
        ("entered into", "did not enter into"),
        ("sellers of BVNK", "sellers of OtherCompany"),
        ("excluding customary closing adjustments", "including all closing adjustments"),
        ("$ 1.5 billion", "EUR 1.5 billion"),
        ("$ 1.5 billion", "$ -1.5 billion"),
        ("up to $ 300 million", "$ 300 million"),
        ("if certain performance targets are met", "regardless of performance"),
        (
            "digital assets ecosystem.",
            "digital assets ecosystem. Additional consideration is $ 50 million.",
        ),
    ],
)
def test_unsupported_or_conflicting_terms_take_the_untagged_haircut_without_a_ledger(before, after):
    assert before in original_line()
    line = original_line().replace(before, after)
    result = resolution(line)
    assert result["status"] == "bounded" and result["obligations"] == []
    assert result["untagged_claim_haircut"] == "0.10"
    assert [item["evidence_text"] for item in result["untagged_claim_lines"]] == [line]
    assert "quantified_claims" not in result and "reserve_amount" not in result
