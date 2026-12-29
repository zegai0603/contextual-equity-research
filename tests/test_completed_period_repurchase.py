"""Real issuer disclosures retain period totals without inventing execution dates."""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from quant_research.domain.enums import DetectorType, EventArchetype
from quant_research.domain.source_schemas import EventUnderwritingTerms, ExtractedEvent
from quant_research.processing.classify import classify_event
from quant_research.processing.extract import (
    DETERMINISTIC_MODEL_VERSION,
    DeterministicModelProvider,
)
from quant_research.services.sec_event_terms import underwriting_term_evidence
from tests.event_candidate_support import underwriting_missing

FIXTURES = Path(__file__).parent / "fixtures" / "completed_period_repurchase"


def _source(ticker: str) -> dict:
    return json.loads((FIXTURES / f"{ticker}.json").read_text())


@pytest.mark.parametrize(
    ("ticker", "cash", "shares", "unit", "period_end"),
    [
        ("XRAY", "12", "1.3", "shares_million", date(2026, 6, 30)),
        ("KFY", "116.1", "1790225", "shares", date(2026, 4, 30)),
    ],
)
def test_authentic_completed_totals_keep_period_and_primary_spans(
    ticker: str, cash: str, shares: str, unit: str, period_end: date
) -> None:
    source = _source(ticker)
    text = source["text"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash.value == Decimal(cash)
    assert terms.repurchase_cash.unit == "USD_million"
    assert terms.repurchased_shares.value == Decimal(shares)
    assert terms.repurchased_shares.unit == unit
    assert terms.repurchase_period_end == period_end
    assert terms.repurchase_period_basis == "completed_reported_period"
    assert terms.effective_date is None
    assert terms.effective_date_evidence is None
    assert ("approximate" in terms.repurchase_cash.conditions) == (ticker == "XRAY")
    for span in (
        terms.repurchase_cash.evidence,
        terms.repurchased_shares.evidence,
        terms.repurchase_period_end_evidence,
    ):
        assert text[span.start : span.end] == span.text
    event = ExtractedEvent(
        archetype=EventArchetype.CAPITAL_ALLOCATION,
        subtype="completed_repurchase",
        headline="Issuer filing",
        summary="Completed repurchase period",
        entities=(),
        claims=(),
        underwriting_terms=terms,
        confidence=0.82,
        model_provider="deterministic",
        model_name=DETERMINISTIC_MODEL_VERSION,
        schema_version="event.v1",
    )
    findings = underwriting_term_evidence(event, source["url"])
    assert {item.provenance["underwriting_term"] for item in findings} == {
        "repurchase_cash",
        "repurchased_shares",
        "repurchase_period_end",
    }
    assert underwriting_missing(DetectorType.CAPITAL_ALLOCATION, event) == ()
    assert EventUnderwritingTerms.model_validate(terms.model_dump(mode="json")) == terms


@pytest.mark.parametrize(
    ("ticker", "old", "new"),
    [
        ("XRAY", "The Company repurchased", "The Company plans to repurchase"),
        ("XRAY", "The Company repurchased", "The Company did not repurchase"),
        ("XRAY", "The Company repurchased", "If the Company repurchased"),
        ("XRAY", "The Company repurchased", "The subsidiary repurchased"),
        ("XRAY", "The Company repurchased", "The Company authorized repurchases of"),
        ("XRAY", "its common stock", "restricted stock to pay employee taxes"),
        ("XRAY", "its common stock", "preferred stock"),
        ("XRAY", "second quarter of 2026", "first quarter of 2026"),
        ("XRAY", "June 30, 2026", "June 30, 2025"),
        ("XRAY", "June 30, 2026", "June 31, 2026"),
        ("XRAY", "DENTSPLY SIRONA Inc.", "Other Company Inc."),
        ("KFY", "2026, 2025 and 2024", "2025, 2026 and 2024"),
        ("KFY", "1,276,500 shares for $ 88.9 million and ", ""),
        ("KFY", "respectively", "in total"),
        ("KFY", "April 30, 2026", "April 30, 2025"),
        ("KFY", "common stock", "preferred stock"),
        ("KFY", "KORN FERRY\nIndex", "Other Issuer\nIndex"),
    ],
)
def test_no_completed_terms_from_missing_or_different_economics(
    ticker: str, old: str, new: str
) -> None:
    source = _source(ticker)
    assert old in source["text"]
    terms = DeterministicModelProvider()._underwriting_terms(
        source["text"].replace(old, new), issuer=source["issuer"]
    )
    assert terms.repurchase_period_end is None
    assert terms.repurchase_cash is None
    assert terms.repurchased_shares is None


@pytest.mark.parametrize("ticker", ["XRAY", "KFY"])
@pytest.mark.parametrize("damage", ["ambiguous_period", "other_company", "overlapping_totals"])
def test_no_completed_terms_from_ambiguous_period_or_party(ticker: str, damage: str) -> None:
    source = _source(ticker)
    text = source["text"]
    if damage == "other_company":
        text += "\nOther Issuer (the “Company”) disclosed different financial results."
    elif damage == "overlapping_totals":
        text += "\n" + source["spans"][-1]["text"]
    else:
        anchor = source["spans"][-2]["text"].replace("30, 2026", "29, 2026")
        text += "\n" + anchor
    assert (
        DeterministicModelProvider()
        ._underwriting_terms(text, issuer=source["issuer"])
        .repurchase_period_end
        is None
    )


def test_period_basis_cannot_claim_point_in_time_precision() -> None:
    with pytest.raises(ValidationError):
        EventUnderwritingTerms(repurchase_period_basis="exact_execution_date")


@pytest.mark.parametrize("ticker", ["XRAY", "KFY"])
def test_source_bound_terms_route_completed_repurchase_to_its_consumer(ticker: str) -> None:
    source = _source(ticker)
    terms = DeterministicModelProvider()._underwriting_terms(
        source["text"], issuer=source["issuer"]
    )
    classification = classify_event(source["text"], underwriting_terms=terms)
    assert classification.archetype == EventArchetype.CAPITAL_ALLOCATION
    assert classification.subtype == "share_repurchase"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("The Company repurchased", "The Company plans to repurchase"),
        ("The Company repurchased", "The Company did not repurchase"),
        ("The Company repurchased", "If the Company repurchased"),
        ("DENTSPLY SIRONA Inc.", "Other Issuer Inc."),
    ],
)
def test_classification_does_not_promote_unproven_repurchase(old: str, new: str) -> None:
    source = _source("XRAY")
    text = source["text"].replace(old, new)
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert (
        classify_event(text, underwriting_terms=terms).archetype
        != EventArchetype.CAPITAL_ALLOCATION
    )


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        ("FORM 10-Q\n", "periodic_filing_no_current_event"),
        (
            "The Company signed a merger agreement and will acquire the target. "
            "A debt commitment will fund the acquisition.\n",
            "acquisition_financing",
        ),
        ("The Company announced cash tender offers for debt securities.\n", "debt_tender"),
    ],
)
def test_completed_repurchase_preserves_container_and_compound_event_guards(
    prefix: str, expected: str
) -> None:
    source = _source("XRAY")
    text = prefix + source["text"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_period_end is not None
    assert classify_event(text, underwriting_terms=terms).subtype == expected


def test_authentic_h1_cash_and_shares_remain_separate_source_assertions() -> None:
    from hashlib import sha256

    source = _source("RDVT")
    text = source["text"]
    assert sha256(text.encode()).hexdigest() == source["document"]["normalized_text_sha256"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash.value == Decimal("3122000")
    assert terms.repurchase_cash.unit == "USD_absolute"
    assert terms.repurchased_shares.value == Decimal("74500")
    assert terms.repurchased_shares.unit == "shares"
    assert terms.repurchase_period_end == date(2026, 6, 30)
    assert terms.effective_date is terms.effective_date_evidence is None
    assert terms.repurchase_period_basis == "completed_reported_period"
    assert terms.repurchase_cash.value - terms.repurchased_shares.value * Decimal("41.87") == 2685
    assert "not used or reconciled" in terms.repurchase_cash.conditions
    spans = (
        terms.repurchase_cash.evidence,
        terms.repurchased_shares.evidence,
        terms.repurchase_period_end_evidence,
    )
    assert len({(span.start, span.end) for span in spans}) == 3
    for span in spans:
        assert text[span.start : span.end] == span.text
    assert "(Amounts in thousands)" in spans[0].text
    assert "| | 2026 | | | 2025 |" in spans[0].text
    assert "(3,122 | )" in spans[0].text
    assert classify_event(text, underwriting_terms=terms).subtype == "share_repurchase"
    assert EventUnderwritingTerms.model_validate(terms.model_dump(mode="json")) == terms


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Red Violet, Inc., a Delaware", "Other Issuer, a Delaware"),
        (
            "RED VIOLET, INC.\nCONDENSED CONSOLIDATED S TATEMENTS",
            "Other Issuer\nCONDENSED CONSOLIDATED S TATEMENTS",
        ),
        ("shares of the Company’s common stock", "shares of the subsidiary’s common stock"),
        ("Purchased 74,500", "Did not purchase 74,500"),
        ("Purchased 74,500", "Plans to purchase 74,500"),
        ("Purchased 74,500", "If we purchased 74,500"),
        ("Purchased 74,500", "Authorized purchases of 74,500"),
        ("shares of the Company’s common stock", "shares of the Company’s preferred stock"),
        ("shares of the Company’s common stock", "shares withheld for employee tax settlement"),
        ("year to date through June 30, 2026", "fiscal year to date through June 30, 2026"),
        ("Purchased 74,500", "Purchased 75,500"),
        ("year to date through June 30, 2026", "year to date through June 29, 2026"),
        ("year to date through June 30, 2026", "year to date through June 31, 2026"),
        ("year to date through June 30, 2026", "year to date through June 30, 2025"),
        ("Six Months Ended June 30,", "Three Months Ended June 30,"),
        ("Six Months Ended June 30,", "Six Months Ended March 31,"),
        ("| | 2026 | | | 2025 |\nCASH FLOWS", "| | 2025 | | | 2026 |\nCASH FLOWS"),
        ("| | 2026 | | | 2025 |\nCASH FLOWS", "| | 2026 | |\nCASH FLOWS"),
        ("(Amounts in thousands)", "(Amounts in millions)"),
        ("(Amounts in thousands)", "(Amounts)"),
        ("CASH FLOWS FROM FINANCING ACTIVITIES:", "CASH FLOWS FROM OTHER ACTIVITIES:"),
        ("(3,122 | )", "3,122 |"),
        ("(3,122 | )", "(3,122 |"),
        ("(3,122 | )", "- |"),
        ("(3,122 | )", "(0 | )"),
        ("(3,122 | )", "(3,122 | ) | 10"),
        ("Repurchases of common stock", "Repurchases of preferred stock"),
        ("Repurchases of common stock", "Repurchases of common stock and employee withholding"),
        (
            "Stock Repurchase Program. As of",
            "Stock Repurchase Program. The Company paid $4 million for repurchases. As of",
        ),
        (
            "Stock Repurchase Program. As of",
            "Stock Repurchase Program. Those purchases did not occur. As of",
        ),
    ],
)
def test_h1_rejects_unproven_identity_period_columns_and_cash(old: str, new: str) -> None:
    source = _source("RDVT")
    assert old in source["text"]
    text = source["text"].replace(old, new)
    assert text != source["text"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash is terms.repurchased_shares is terms.repurchase_period_end is None


@pytest.mark.parametrize(
    "extra",
    [
        "Six Months Ended June 30, 2025",
        "(Amounts in millions)",
        "Repurchases of common stock | (4,000) | - |",
        "C$ amounts",
        "Amounts are in Canadian dollars",
        "Amounts are in EUR",
        "Amounts are in GBP",
        "Amounts are in JPY",
        "€ amounts",
    ],
)
def test_h1_rejects_competing_statement_headers_rows_and_currency(extra: str) -> None:
    source = _source("RDVT")
    old = "Net income | | $ | 9,348"
    assert old in source["text"]
    text = source["text"].replace(old, extra + "\n" + old)
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash is terms.repurchase_period_end is None


@pytest.mark.parametrize(
    "extra",
    [
        "Other Issuer (the “Company”) announced financial results.",
        "Repurchases of common stock | (4,000) | - |",
        "RED VIOLET, INC.\nCONDENSED CONSOLIDATED STATEMENTS OF CASH FLOWS",
        "The Company purchased 1,000 common shares for $42,000.",
    ],
)
def test_h1_rejects_competing_document_assertions(extra: str) -> None:
    source = _source("RDVT")
    terms = DeterministicModelProvider()._underwriting_terms(
        source["text"] + "\n" + extra, issuer=source["issuer"]
    )
    assert terms.repurchase_cash is terms.repurchase_period_end is None


@pytest.mark.parametrize(
    "change", ["average_price", "unrelated_currency", "prior_amount", "repeat"]
)
def test_h1_does_not_infer_execution_cash_or_add_unrelated_currency_gate(change: str) -> None:
    source = _source("RDVT")
    text = source["text"]
    if change == "average_price":
        assert "$41.87" in text
        text = text.replace("$41.87", "$42.00")
    elif change == "unrelated_currency":
        text += "\nThe Company has no foreign currency exposure."
    elif change == "prior_amount":
        old = "Repurchases of common stock | | | (3,122 | ) | | | - |"
        assert old in text
        text = text.replace(old, old.replace("- |", "(2,000 | )"))
    else:
        text += "\n" + next(line for line in text.splitlines() if line.startswith("Purchased "))
    assert text != source["text"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash.value == Decimal("3122000")
    assert terms.repurchased_shares.value == Decimal("74500")
    assert terms.effective_date is None


@pytest.mark.parametrize(
    "declaration",
    [
        "Amounts are in NZD",
        "Amounts are in SGD",
        "Amounts are in XYZ",
        "All dollar values are denominated in HKD.",
        "Currency: RON",
        "Currency:NZD",
        "Currency=SGD",
        "Currency is THB",
        "Cash flows are denominated in pesos.",
        "NZD amounts",
        "HK$ amounts",
        "Values presented in SGD",
        "Dollar amounts: SGD",
        "NZD amounts | | |",
        "HK$ amounts | | |",
        "Values presented in SGD | | |",
        "Dollar amounts: SGD | | |",
        "Amounts in NZD | 2026 | 2025",
        "NZD amounts | 2026 | 2025",
        "Dollar amounts: SGD | 2026 | 2025",
        "Values presented in SGD | 2026 | 2025",
        "Currency:NZD | 2026 | 2025",
    ],
)
def test_h1_never_labels_an_explicit_non_usd_statement_as_usd(declaration: str) -> None:
    source = _source("RDVT")
    row = "Net income | | $ | 9,348"
    assert row in source["text"]
    text = source["text"].replace(row, declaration + "\n" + row)
    assert text != source["text"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash is terms.repurchased_shares is terms.repurchase_period_end is None


@pytest.mark.parametrize(
    "declaration", ["Amounts are in USD", "Currency: U.S. dollars", "Currency:USD"]
)
def test_h1_explicit_usd_declaration_preserves_reported_cash(declaration: str) -> None:
    source = _source("RDVT")
    row = "Net income | | $ | 9,348"
    assert row in source["text"]
    text = source["text"].replace(row, declaration + "\n" + row)
    assert text != source["text"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash.value == Decimal("3122000")
    assert terms.repurchase_cash.unit == "USD_absolute"


@pytest.mark.parametrize("transcript_first", [False, True])
def test_h1_share_class_requires_explicit_common_stock_assertion(transcript_first: bool) -> None:
    source = _source("RDVT")
    text = source["text"]
    explicit = next(line for line in text.splitlines() if line.startswith("Purchased "))
    generic = next(line for line in text.splitlines() if "we purchased 74,500 shares" in line)
    assert "common stock" in explicit and "common stock" not in generic
    if transcript_first:
        text = generic + "\n" + text.replace(generic + "\n", "")
        terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
        assert terms.repurchased_shares.evidence.text == explicit
        assert terms.repurchased_shares.value == Decimal("74500")
    else:
        text = text.replace(explicit + "\n", "")
        assert generic in text and explicit not in text
        terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
        assert (
            terms.repurchase_cash is terms.repurchased_shares is terms.repurchase_period_end is None
        )


@pytest.mark.parametrize("symbol", ["HK$", "NZ$", "SGD", "XYZ", "€", "£"])
def test_h1_rejects_unknown_currency_in_value_cells(symbol: str) -> None:
    source = _source("RDVT")
    old = "Net income | | $ | 9,348"
    assert old in source["text"]
    text = source["text"].replace(old, old.replace("$", symbol))
    assert text != source["text"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash is terms.repurchase_period_end is None


def test_h1_ordinary_forex_cash_flow_row_is_not_a_denomination_header() -> None:
    source = _source("RDVT")
    old = "Net income | | $ | 9,348"
    assert old in source["text"]
    text = source["text"].replace(
        old, "Foreign currency translation adjustments | 10 | (15) |\n" + old
    )
    assert text != source["text"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash.value == Decimal("3122000")
    assert terms.repurchased_shares.value == Decimal("74500")


def test_yelp_completed_shares_keep_settlement_cash_and_period_separate() -> None:
    from hashlib import sha256

    source = _source("YELP")
    text = source["text"]
    assert sha256(text.encode()).hexdigest() == source["document"]["normalized_text_sha256"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash.value == Decimal("174000000")
    assert terms.repurchase_cash.unit == "USD_absolute"
    assert terms.repurchased_shares.value == Decimal("7097439")
    assert terms.repurchase_period_end == date(2026, 6, 30)
    assert terms.repurchase_period_basis == "completed_reported_period"
    assert terms.effective_date is None
    assert "175.1 million" in text and "1,134" in text  # Consideration includes unsettled costs.
    assert "25.0 million" in text  # Subsequent repurchases are not added to the H1 cash total.
    for span in (
        terms.repurchase_cash.evidence,
        terms.repurchased_shares.evidence,
        terms.repurchase_period_end_evidence,
    ):
        assert text[span.start : span.end] == span.text
    # Authentic periodic disclosures remain evidence; this change invents no current event.
    assert (
        classify_event(text, underwriting_terms=terms).subtype == "periodic_filing_no_current_event"
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("refers to Yelp Inc. and its subsidiaries", "refers to Other Inc. and its subsidiaries"),
        (
            "YELP INC.\nCONDENSED CONSOLIDATED STATEMENTS OF CASH FLOWS",
            "OTHER INC.\nCONDENSED CONSOLIDATED STATEMENTS OF CASH FLOWS",
        ),
        ("of its outstanding common stock,", "of its outstanding preferred stock,"),
        ("the Company repurchased 7,097,439", "the Company plans to repurchase 7,097,439"),
        ("the Company repurchased 7,097,439", "the Company did not repurchase 7,097,439"),
        ("the Company repurchased 7,097,439", "the Company authorized repurchases of 7,097,439"),
        ("the Company repurchased 7,097,439", "the subsidiary repurchased 7,097,439"),
        ("7,097,439 shares on the open market", "7,097,439 shares withheld for employee taxes"),
        ("we repurchased 7,097,439", "we repurchased 7,197,439"),
        ("During the six months ended June 30, 2026", "During the six months ended June 29, 2026"),
        ("During the six months ended June 30, 2026", "During the six months ended June 31, 2026"),
        ("Six Months Ended June 30,", "Three Months Ended June 30,"),
        ("| 2026 | | 2025\nOperating Activities", "| 2025 | | 2026\nOperating Activities"),
        ("(In thousands)", "(In millions)"),
        ("Financing Activities |", "Other Activities |"),
        ("( 174,000 )", "174,000"),
        ("( 174,000 )", "( 0 )"),
        ("( 174,000 )", "( 174,000 ) | ( 100 )"),
        ("Repurchases of common stock |", "Repurchases of common stock and employee withholding |"),
    ],
)
def test_yelp_repurchase_rejects_different_party_period_or_economics(old: str, new: str) -> None:
    source = _source("YELP")
    assert old in source["text"]
    text = source["text"].replace(old, new)
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash is terms.repurchased_shares is terms.repurchase_period_end is None


@pytest.mark.parametrize(
    "extra",
    [
        "Amounts are in SGD",
        "Currency: EUR",
        "NZD amounts | 2026 | 2025",
        "Repurchases of common stock | ( 200,000 ) | ( 128,450 ) |",
        "Six Months Ended June 30, 2025",
    ],
)
def test_yelp_cash_statement_rejects_competing_currency_or_period(extra: str) -> None:
    source = _source("YELP")
    text = source["text"].replace("Net income | $ | 49,387", extra + "\nNet income | $ | 49,387")
    assert text != source["text"]
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash is terms.repurchase_period_end is None


def test_yelp_competing_company_definition_is_not_ignored() -> None:
    source = _source("YELP")
    text = source["text"] + "\nOther Inc. (the “Company”) announced results."
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash is None
    definition = next(line for line in source["text"].splitlines() if "refers to Yelp Inc." in line)
    text = source["text"] + "\n" + definition.replace("refers to Yelp Inc.", "refers to Other Inc.")
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash is None


def test_yelp_domestic_dollar_basis_requires_domestic_issuer_definition() -> None:
    source = _source("YELP")
    text = source["text"].replace("was incorporated in Delaware", "was incorporated in Canada")
    terms = DeterministicModelProvider()._underwriting_terms(text, issuer=source["issuer"])
    assert terms.repurchase_cash is None
