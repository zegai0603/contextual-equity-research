"""Actual separately received tariff principal/interest requires complete current incidence."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.companyfacts.operating_receipts import (
    _classified_current_cash_statement,
)
from quant_research.processing.reverse_cash_flows import nonrecurring_operating_receipt_metric
from tests.test_current_financial_source_normalization import _packet


def _normalize(facts, documents, cutoff):
    return normalize_companyfacts(facts, cutoff, primary_documents=documents)


def _changed(document, soup):
    """Synthetic adverse bodies bind their own hash so source semantics get tested."""
    raw = str(soup).encode()
    metadata = deepcopy(document.provider_metadata)
    metadata["_contextual_normalization_proof"]["raw_sha256"] = sha256(raw).hexdigest()
    return document.model_copy(update={"raw_bytes": raw, "provider_metadata": metadata})


def _paragraphs(soup):
    return [(p, " ".join(p.get_text(" ", strip=True).split())) for p in soup.find_all("p")]


def _cash_table(soup):
    return next(
        table
        for table in soup.find_all("table")
        if table.find(attrs={"name": "us-gaap:NetCashProvidedByUsedInOperatingActivities"})
        and "Cash flows from financing activities" in table.get_text(" ", strip=True)
    )


def _row(table, label):
    return next(
        row
        for row in table.find_all("tr")
        if (cells := row.find_all("td", recursive=False))
        and " ".join(cells[0].get_text(" ", strip=True).split()) == label
    )


def test_authentic_received_pair_is_excluded_once_with_fiscal_and_cash_provenance():
    facts, documents, cutoff = _packet("GIII-cash-receipt")
    original = deepcopy(facts)
    result = _normalize(facts, documents + documents, cutoff)
    assert facts == original
    assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "supported"
    receipt = result["nonrecurring_operating_cash_receipts_ltm"]
    assert Decimal(receipt["value"]) == 133_900_000
    assert len(receipt["components"]) == 1
    proof = receipt["primary_reconciliation"]
    assert Decimal(proof["received_principal"]) == 129_700_000
    assert Decimal(proof["received_interest"]) == 4_200_000
    assert proof["interest_cash_incidence"] == "separately_received_and_added_once"
    assert proof["amount_precision"] == "disclosed_approximate"
    assert proof["fiscal_year_end"] == "2027-01-31"
    assert (proof["receipt_quarter_start"], proof["receipt_quarter_end"]) == (
        "2026-05-01",
        "2026-07-31",
    )
    assert proof["raw_sha256"] == sha256(documents[0].raw_bytes).hexdigest()
    cash = proof["cash_statement_reconciliation"]
    assert len(cash["rows"]) == 31
    assert cash["cash_flow_identity"] == {
        "operating_total": "178728000",
        "investing_total": "-17573000",
        "financing_total": "-36359000",
        "fx": "-2268000",
        "increase": "122528000",
        "beginning": "406662000",
        "ending": "529190000",
    }
    assert Decimal(result["operating_cash_flow_ltm"]["value"]) == 308_995_000
    assert Decimal(result["capital_expenditure_ltm"]["value"]) == 34_375_000
    assert Decimal(result["interest_paid_ltm"]["value"]) == 3_155_000
    assert result["cash_flow_quality"]["reasons"] == [
        "lower_cash_tax_payments_materially_support_ocf_improvement"
    ]
    assert receipt["tax_treatment"] == "reported_cash_taxes_retained_no_assumed_reversal"
    assert nonrecurring_operating_receipt_metric(result, cutoff).value == 133_900_000


@pytest.mark.parametrize("roundtrip", ["serializer", "unchanged_narratives", "omit_known_zero"])
def test_roundtrip_and_omitted_known_zero_do_not_break_valid_source_proof(roundtrip):
    facts, documents, cutoff = _packet("GIII-cash-receipt")
    soup = BeautifulSoup(documents[0].raw_bytes, "lxml")
    if roundtrip == "unchanged_narratives":
        for paragraph, text in _paragraphs(soup):
            if "During the second quarter of fiscal 2027" in text:
                paragraph.string = text
    elif roundtrip == "omit_known_zero":
        _row(_cash_table(soup), "Operating lease assets initial direct costs").decompose()
    result = _normalize(facts, (_changed(documents[0], soup), *documents[1:]), cutoff)
    assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "supported"
    assert Decimal(result["nonrecurring_operating_cash_receipts_ltm"]["value"]) == 133_900_000


@pytest.mark.parametrize(
    "damage",
    [
        "negated",
        "future",
        "other_actor",
        "interest_unreceived",
        "inclusive_overlap",
        "conflicting_principal",
        "conflicting_interest",
        "missing_fiscal_definition",
        "conflicting_fiscal_definition",
        "missing_fiscal_example",
        "fiscal_example_date",
        "conflicting_fiscal_example",
        "fiscal_year",
        "fiscal_quarter",
        "principal_not_operating_asset",
        "principal_not_collected",
        "interest_not_in_income",
        "cash_end",
        "cash_duration",
        "cash_interest",
        "additional_same_paragraph_receipt",
        "additional_other_receipt",
    ],
)
def test_receipt_requires_actual_cash_fiscal_scope_and_explicit_operating_incidence(damage):
    facts, documents, cutoff = _packet("GIII-cash-receipt")
    soup = BeautifulSoup(documents[0].raw_bytes, "lxml")
    for paragraph, text in _paragraphs(soup):
        original_text = text
        if "During the second quarter of fiscal 2027" in text:
            if damage == "negated":
                text = text.replace("received approximately", "had not received approximately")
            elif damage == "future":
                text = text.replace("received approximately", "will have received approximately")
            elif damage == "other_actor":
                text = text.replace("the Company received", "another company received").replace(
                    "we received", "another company received"
                )
            elif damage == "interest_unreceived":
                text = text.replace(
                    "and $ 4.2 million in statutory interest",
                    "and recognized $ 4.2 million in statutory interest",
                )
            elif damage == "inclusive_overlap":
                text = text.replace("refunds and", "refunds including").replace(
                    "claim and approximately", "claim including approximately"
                )
            elif damage == "conflicting_principal":
                text = text.replace("$ 129.7 million", "$ 130.7 million")
            elif damage == "conflicting_interest":
                text = text.replace("$ 4.2 million", "$ 5.2 million")
            elif damage == "principal_not_collected":
                text = text.replace(
                    "The receipt of the principal reduced",
                    "The expected receipt of the principal will reduce",
                )
            elif damage == "interest_not_in_income":
                text = text.replace(
                    "The interest was recognized within", "The interest was not recognized within"
                )
            elif damage == "additional_same_paragraph_receipt":
                text += " The Company received $10 million in another tariff refund."
        if "References to fiscal years" in text:
            if damage == "missing_fiscal_definition":
                text = text.replace(
                    "References to fiscal years refer", "Historical fiscal years refer"
                )
            elif damage == "conflicting_fiscal_definition":
                text += (
                    " References to fiscal years refer to the year ended or ending "
                    "on February 28 of that year."
                )
            elif damage == "missing_fiscal_example":
                text = text.replace("is referred to as", "was described as")
            elif damage == "fiscal_example_date":
                text = text.replace("January 31, 2027", "February 28, 2027")
            elif damage == "conflicting_fiscal_example":
                text += " Our fiscal year ending February 28, 2027 is referred to as “fiscal 2027.”"
        if damage == "fiscal_year":
            text = text.replace("fiscal 2027", "fiscal 2028")
        elif damage == "fiscal_quarter":
            text = text.replace("second quarter of fiscal", "third quarter of fiscal")
        if "included within prepaid expenses" in text and damage == "principal_not_operating_asset":
            text = text.replace(
                "prepaid expenses and other current assets", "nonoperating investments"
            )
        if "We generated" in text:
            if damage == "cash_end":
                text = text.replace("July 31, 2026", "April 30, 2026")
            elif damage == "cash_duration":
                text = text.replace(
                    "six months ended July 31, 2026", "three months ended July 31, 2026"
                )
            elif damage == "cash_interest":
                text = text.replace("$4.2 million of interest", "$4.3 million of interest")
        if text != original_text:
            paragraph.string = text
    if damage == "additional_other_receipt":
        node = soup.new_tag("p")
        node.string = "The Company received $10 million in another tariff refund."
        soup.append(node)
    period = _normalize(facts, documents, cutoff)["operating_cash_flow_ltm"]["components"][
        "current_ytd"
    ]
    assert _classified_current_cash_statement(soup, period, "0000821002", facts) is not None
    result = _normalize(facts, (_changed(documents[0], soup), *documents[1:]), cutoff)
    assert (
        result.get("nonrecurring_operating_cash_receipts_coverage", {}).get("status") != "supported"
    )
    assert "nonrecurring_operating_cash_receipts_ltm" not in result


def test_missing_nonzero_row_stays_blocked_even_when_cash_identities_are_recomputed():
    facts, documents, cutoff = _packet("GIII-cash-receipt")
    soup = BeautifulSoup(documents[0].raw_bytes, "lxml")
    table = _cash_table(soup)
    _row(table, "Capital expenditures").decompose()
    for label, amount in [
        ("Net cash used in investing activities", "0"),
        ("Net increase in cash and cash equivalents", "140,101"),
        ("Cash and cash equivalents at end of period", "546,763"),
    ]:
        _row(table, label).find_all("td", recursive=False)[3].find("ix:nonfraction").string = amount
    result = _normalize(facts, (_changed(documents[0], soup), *documents[1:]), cutoff)
    assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "partial"
    assert "nonrecurring_operating_cash_receipts_ltm" not in result


@pytest.mark.parametrize(
    "damage",
    [
        "missing_cash_row",
        "unknown_zero_row",
        "unknown_cash_row",
        "refund_reclassification",
        "operating_reversal",
        "duplicate_row",
        "cash_sign",
        "cash_ending",
        "current_period",
        "current_entity",
        "currency",
        "segment",
        "scale",
        "invalid_tag_sign",
        "contradictory_income_sign",
    ],
)
def test_crossfoot_does_not_replace_complete_signed_current_cash_classification(damage):
    facts, documents, cutoff = _packet("GIII-cash-receipt")
    soup = BeautifulSoup(documents[0].raw_bytes, "lxml")
    table = _cash_table(soup)
    zero_row = _row(table, "Operating lease assets initial direct costs")
    if damage == "missing_cash_row":
        _row(table, "Capital expenditures").decompose()
    elif damage in {"unknown_zero_row", "unknown_cash_row", "operating_reversal"}:
        extra = deepcopy(zero_row)
        extra.find_all("td", recursive=False)[0].string = (
            "Reversal of tariff refund gain" if damage == "operating_reversal" else "Other"
        )
        if damage == "unknown_cash_row":
            extra.find_all("td", recursive=False)[3].string = "1"
        target = _row(table, "Net income") if damage == "operating_reversal" else zero_row
        target.insert_after(extra)
    elif damage == "refund_reclassification":
        _row(table, "Proceeds from borrowings - foreign facilities").find_all(
            "td", recursive=False
        )[0].string = "Proceeds from tariff refunds"
    elif damage == "duplicate_row":
        zero_row.insert_after(deepcopy(zero_row))
    elif damage == "cash_sign":
        cell = _row(table, "Capital expenditures").find_all("td", recursive=False)[3]
        # Preserve the tagged current amount but make its visible statement cell positive.
        item = cell.find("ix:nonfraction").extract()
        cell.clear()
        cell.append(item)
    elif damage == "cash_ending":
        _row(table, "Cash and cash equivalents at end of period").find_all("td", recursive=False)[
            3
        ].find("ix:nonfraction").string = "529,191"
    elif damage == "currency":
        for unit in soup.find_all("xbrli:measure"):
            unit.string = "iso4217:EUR"
    elif damage in {"scale", "invalid_tag_sign", "contradictory_income_sign"}:
        item = _row(table, "Net income").find_all("td", recursive=False)[3].find("ix:nonfraction")
        item["scale" if damage == "scale" else "sign"] = {
            "scale": "2",
            "invalid_tag_sign": "invalid",
            "contradictory_income_sign": "-",
        }[damage]
    else:
        item = _row(table, "Net income").find_all("td", recursive=False)[3].find("ix:nonfraction")
        context = soup.find("xbrli:context", attrs={"id": item["contextref"]})
        if damage == "current_period":
            context.find("xbrli:startdate").string = "2026-03-01"
        elif damage == "current_entity":
            context.find("xbrli:identifier").string = "0000000001"
        else:
            context.append(soup.new_tag("xbrli:segment"))
    result = _normalize(facts, (_changed(documents[0], soup), *documents[1:]), cutoff)
    assert (
        result.get("nonrecurring_operating_cash_receipts_coverage", {}).get("status") != "supported"
    )
    assert "nonrecurring_operating_cash_receipts_ltm" not in result


@pytest.mark.parametrize(
    "damage",
    [
        "raw_hash",
        "published_clock",
        "accepted_clock",
        "public_clock",
        "future_effective",
        "issuer",
        "url",
    ],
)
def test_receipt_cannot_use_unbound_source_hash_clock_or_origin(damage):
    facts, documents, cutoff = _packet("GIII-cash-receipt")
    current = documents[0]
    metadata = deepcopy(current.provider_metadata)
    updates = {}
    if damage == "raw_hash":
        metadata["_contextual_normalization_proof"]["raw_sha256"] = "0" * 64
    elif damage == "published_clock":
        updates["published_at"] = current.published_at - timedelta(days=1)
    elif damage == "accepted_clock":
        metadata["header_accepted_at"] = "2026-09-07T21:10:16+00:00"
    elif damage == "public_clock":
        metadata["public_available_at"] = "2026-09-07T21:10:16+00:00"
    elif damage == "future_effective":
        updates["effective_at"] = cutoff + timedelta(days=1)
    elif damage == "issuer":
        metadata["issuer_cik"] = "0000000001"
    else:
        updates["canonical_url"] = "https://example.com/filing.htm"
    result = _normalize(
        facts,
        (current.model_copy(update=updates | {"provider_metadata": metadata}), *documents[1:]),
        cutoff,
    )
    assert (
        result.get("nonrecurring_operating_cash_receipts_coverage", {}).get("status") != "supported"
    )
    assert "nonrecurring_operating_cash_receipts_ltm" not in result


def test_conflicting_same_accession_body_cannot_overwrite_the_receipt_proof():
    facts, documents, cutoff = _packet("GIII-cash-receipt")
    soup = BeautifulSoup(documents[0].raw_bytes, "lxml")
    for paragraph, text in _paragraphs(soup):
        changed = text.replace("129.7 million", "129.8 million")
        if changed != text:
            paragraph.string = changed
    conflicting = _changed(documents[0], soup)
    for order in [(documents[0], conflicting), (conflicting, documents[0])]:
        result = _normalize(facts, (*order, *documents[1:]), cutoff)
        assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "partial"
        assert "nonrecurring_operating_cash_receipts_ltm" not in result


def test_existing_inclusive_and_unresolved_interest_receipts_retain_their_contracts():
    for ticker, amount, status in [
        ("CRI", 132_000_000, "supported"),
        ("XRAY-cash-ownership", 44_000_000, "partial"),
    ]:
        facts, documents, cutoff = _packet(ticker)
        result = _normalize(facts, documents + documents, cutoff)
        assert Decimal(result["nonrecurring_operating_cash_receipts_ltm"]["value"]) == amount
        assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == status
        if ticker.startswith("XRAY"):
            assert result["noncontrolling_ownership"]["status"] == "reported_interests"


def test_cash_rollforward_balance_requires_an_instant_not_the_current_duration():
    facts, documents, cutoff = _packet("GIII-cash-receipt")
    soup = BeautifulSoup(documents[0].raw_bytes, "lxml")
    table = _cash_table(soup)
    income = _row(table, "Net income").find_all("td", recursive=False)[3].find("ix:nonfraction")
    ending = (
        _row(table, "Cash and cash equivalents at end of period")
        .find_all("td", recursive=False)[3]
        .find("ix:nonfraction")
    )
    ending["contextref"] = income["contextref"]
    result = _normalize(facts, (_changed(documents[0], soup), *documents[1:]), cutoff)
    assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "partial"
    assert "nonrecurring_operating_cash_receipts_ltm" not in result
