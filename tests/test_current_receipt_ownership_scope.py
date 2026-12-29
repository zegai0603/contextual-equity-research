"""Known refund cash and current outside income retain their distinct source limits."""

from copy import deepcopy
from decimal import Decimal

import pytest
from bs4 import BeautifulSoup

from quant_research.db.models import FundamentalSnapshot
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.reverse_cash_flows import nonrecurring_operating_receipt_metric
from quant_research.services.fundamentals import has_reported_noncontrolling_interests
from tests.test_current_financial_source_normalization import _packet
from tests.test_current_parent_equity_reconciliation import CUTOFF, _source

INCOME_CONCEPTS = (
    "NetIncomeLossAttributableToNoncontrollingInterest",
    "ComprehensiveIncomeNetOfTaxAttributableToNoncontrollingInterest",
)


def _current_packet():
    return _packet("XRAY-cash-ownership")


def _normalize(facts, documents, cutoff):
    return normalize_companyfacts(facts, cutoff, primary_documents=documents)


def test_actual_refund_cash_is_known_but_associated_income_is_not_assumed_received():
    facts, documents, cutoff = _current_packet()
    before = deepcopy(facts)
    result = _normalize(facts, documents + documents, cutoff)
    assert facts == before
    receipt = result["nonrecurring_operating_cash_receipts_ltm"]
    coverage = result["nonrecurring_operating_cash_receipts_coverage"]
    assert Decimal(receipt["value"]) == 44_000_000
    assert len(receipt["components"]) == 1
    assert coverage["status"] == "partial"
    assert coverage["reason"] == "associated_refund_interest_cash_incidence_unresolved"
    assert len(coverage["associated_interest_disclosures"]) == 1
    interest = coverage["associated_interest_disclosures"][0]
    assert interest["recognized_income_value"] == "2000000"
    assert interest["cash_incidence"] == interest["overlap_with_refund_cash"] == "unresolved"
    proof = receipt["primary_reconciliation"]
    assert proof["interest_cash_incidence"] == "unresolved"
    assert proof["amount_precision"] == "disclosed_approximate"
    assert proof["period_start"] == "2026-01-01"
    assert proof["period_end"] == "2026-06-30"
    assert receipt["tax_treatment"] == "reported_cash_taxes_retained_no_assumed_reversal"
    assert Decimal(result["operating_cash_flow_ltm"]["value"]) == 319_000_000
    with pytest.raises(ValueError, match="complete source reconciliation"):
        nonrecurring_operating_receipt_metric(result, cutoff)


@pytest.mark.parametrize(
    "damage",
    [
        "not_received",
        "future_receipt",
        "receipt_year",
        "receipt_quarter",
        "received_amount",
        "cash_amount",
        "cash_end",
        "cash_duration",
        "invalid_date",
        "currency",
        "issuer",
        "ocf",
        "authentication",
        "source_clock",
    ],
)
def test_known_cash_refund_requires_actual_receipt_and_exact_current_cash_proof(damage):
    facts, documents, cutoff = _current_packet()
    current = documents[0]
    soup = BeautifulSoup(current.raw_bytes, "lxml")
    for paragraph in soup.find_all(["p", "div"]):
        text = " ".join(paragraph.get_text(" ", strip=True).split())
        if "of refunds for its prior payment of U.S. tariffs" in text:
            if damage == "not_received":
                paragraph.string = text.replace(
                    "received approximately", "had not received approximately"
                )
            elif damage == "future_receipt":
                paragraph.string = text.replace(
                    "received approximately", "will have received approximately"
                )
            elif damage == "receipt_year":
                paragraph.string = text.replace("quarter of 2026", "quarter of 2025")
            elif damage == "receipt_quarter":
                paragraph.string = text.replace("second quarter", "fourth quarter")
            elif damage == "received_amount":
                paragraph.string = text.replace("$44 million", "$43 million")
        if "related to tariff refunds received from" in text:
            if damage == "cash_amount":
                paragraph.string = text.replace("$44 million", "$45 million")
            elif damage == "cash_end":
                paragraph.string = text.replace("June 30, 2026", "March 31, 2026")
            elif damage == "cash_duration":
                paragraph.string = text.replace("six months", "three months")
            elif damage == "invalid_date":
                paragraph.string = text.replace("June 30, 2026", "June 31, 2026")
    if damage == "currency":
        for node in soup.find_all("xbrli:measure"):
            node.string = "iso4217:EUR"
    elif damage == "issuer":
        for node in soup.find_all("xbrli:identifier"):
            node.string = "0000000001"
    elif damage == "ocf":
        for node in soup.find_all(
            attrs={"name": "us-gaap:NetCashProvidedByUsedInOperatingActivities"}
        ):
            node.string = "1"
    changes = {"raw_bytes": str(soup).encode()}
    if damage == "authentication":
        changes["provider_metadata"] = current.provider_metadata | {"authenticated_origin": ""}
    elif damage == "source_clock":
        changes["published_at"] = cutoff.replace(year=2027)
    result = _normalize(facts, (current.model_copy(update=changes), *documents[1:]), cutoff)
    assert "nonrecurring_operating_cash_receipts_ltm" not in result


def test_no_associated_interest_disclosure_does_not_invent_an_interest_requirement():
    facts, documents, cutoff = _current_packet()
    current = documents[0]
    soup = BeautifulSoup(current.raw_bytes, "lxml")
    for paragraph in soup.find_all(["p", "div"]):
        if "interest associated with tariff refunds" in paragraph.get_text(" ", strip=True):
            paragraph.decompose()
    result = _normalize(
        facts,
        (current.model_copy(update={"raw_bytes": str(soup).encode()}), *documents[1:]),
        cutoff,
    )
    coverage = result["nonrecurring_operating_cash_receipts_coverage"]
    assert coverage["status"] == "supported"
    assert coverage["associated_interest_disclosures"] == []
    assert nonrecurring_operating_receipt_metric(result, cutoff).value == 44_000_000


@pytest.mark.parametrize("damage", ["currency", "period", "recognized_amount"])
def test_unproven_associated_interest_never_becomes_extra_cash(damage):
    facts, documents, cutoff = _current_packet()
    current = documents[0]
    soup = BeautifulSoup(current.raw_bytes, "lxml")
    for node in soup.find_all(attrs={"name": "us-gaap:InterestIncomeExpenseNonoperatingNet"}):
        context = soup.find("xbrli:context", attrs={"id": node.get("contextref")})
        if (
            not context
            or not context.find("xbrli:enddate")
            or context.find("xbrli:enddate").get_text() != "2026-06-30"
        ):
            continue
        if damage == "currency":
            node["unitref"] = "unavailable-EUR"
        elif damage == "period":
            context.find("xbrli:enddate").string = "2025-06-30"
        else:
            node.string = "3"
    result = _normalize(
        facts,
        (current.model_copy(update={"raw_bytes": str(soup).encode()}), *documents[1:]),
        cutoff,
    )
    assert result["nonrecurring_operating_cash_receipts_ltm"]["value"] == "44000000"
    coverage = result["nonrecurring_operating_cash_receipts_coverage"]
    assert coverage["status"] == "partial"
    assert coverage["associated_interest_disclosures"][0]["recognized_income_value"] is None


@pytest.mark.parametrize("same_paragraph", [False, True])
def test_known_refund_cannot_hide_a_distinct_equal_amount_cash_receipt(same_paragraph):
    facts, documents, cutoff = _current_packet()
    current = documents[0]
    soup = BeautifulSoup(current.raw_bytes, "lxml")
    text = "The Company received $44 million cash from a separate litigation settlement."
    if same_paragraph:
        paragraph = next(
            node
            for node in soup.find_all(["p", "div"])
            if "related to tariff refunds received from" in node.get_text(" ", strip=True)
        )
        paragraph.append(text)
    else:
        paragraph = soup.new_tag("p")
        paragraph.string = text
        soup.body.append(paragraph)
    result = _normalize(
        facts,
        (current.model_copy(update={"raw_bytes": str(soup).encode()}), *documents[1:]),
        cutoff,
    )
    coverage = result["nonrecurring_operating_cash_receipts_coverage"]
    assert coverage["status"] == "partial"
    assert any(
        item.get("cash_flow_classification") == "unreconciled" for item in coverage["observations"]
    )
    assert result["nonrecurring_operating_cash_receipts_ltm"]["value"] == "44000000"


def test_zero_ending_book_equity_does_not_erase_actual_current_outside_income():
    facts, documents, cutoff = _current_packet()
    before = normalize_companyfacts(facts, cutoff)
    result = _normalize(facts, documents, cutoff)
    ownership = result["noncontrolling_ownership"]
    assert ownership["observations"]["noncontrolling_interest_book_equity"]["value"] == "0"
    assert ownership["status"] == "reported_interests"
    assert ownership["current_period_reconciled"] is False
    assert len(ownership["income_attribution_observations"]) == 4
    assert {item["value"] for item in ownership["income_attribution_observations"]} == {"-1000000"}
    assert {item["start"] for item in ownership["income_attribution_observations"]} == {
        "2026-01-01",
        "2026-04-01",
    }
    assert has_reported_noncontrolling_interests(FundamentalSnapshot(metrics=result))
    for key in ("cash", "debt_total", "operating_cash_flow_ltm"):
        assert result[key]["value"] == before[key]["value"]


@pytest.mark.parametrize("concept", INCOME_CONCEPTS)
@pytest.mark.parametrize("value", [-1_000_000, 1_000_000])
@pytest.mark.parametrize("start", ["2026-01-01", "2026-04-01"])
def test_current_signed_outside_income_blocks_zero_ending_book_equity(concept, value, start):
    facts, documents, cutoff = _current_packet()
    namespaces = facts["facts"]["us-gaap"]
    observation = deepcopy(
        next(item for item in namespaces[concept]["units"]["USD"] if item["end"] == "2026-06-30")
    )
    for name in INCOME_CONCEPTS:
        namespaces.pop(name)
    observation.update(val=value, start=start)
    namespaces[concept] = {"units": {"USD": [observation]}}
    ownership = _normalize(facts, documents, cutoff)["noncontrolling_ownership"]
    assert ownership["status"] == "reported_interests"
    assert ownership["income_attribution_observations"][0]["value"] == str(value)


@pytest.mark.parametrize(
    "damage",
    [
        "zero",
        "prior_period",
        "early_start",
        "future_start",
        "accession",
        "unit",
        "filed",
        "no_start",
    ],
)
def test_unrelated_or_zero_outside_income_does_not_create_current_ownership_claim(damage):
    facts, documents, cutoff = _current_packet()
    namespaces = facts["facts"]["us-gaap"]
    observation = deepcopy(
        next(
            item
            for item in namespaces[INCOME_CONCEPTS[0]]["units"]["USD"]
            if item["end"] == "2026-06-30"
        )
    )
    for name in INCOME_CONCEPTS:
        namespaces.pop(name)
    unit = "USD"
    if damage == "zero":
        observation["val"] = 0
    elif damage == "prior_period":
        observation.update(start="2025-01-01", end="2025-06-30")
    elif damage == "early_start":
        observation["start"] = "2025-12-31"
    elif damage == "future_start":
        observation["start"] = "2026-07-01"
    elif damage == "accession":
        observation["accn"] = documents[1].provider_id
    elif damage == "unit":
        unit = "EUR"
    elif damage == "filed":
        observation["filed"] = "2027-01-01"
    else:
        observation.pop("start")
    namespaces[INCOME_CONCEPTS[0]] = {"units": {unit: [observation]}}
    ownership = _normalize(facts, documents, cutoff)["noncontrolling_ownership"]
    assert ownership["status"] == "explicit_zero_observations"
    assert ownership["income_attribution_observations"] == []


def test_current_outside_income_keeps_historical_book_observations_unreconciled():
    facts, documents, cutoff = _current_packet()
    facts["facts"]["us-gaap"]["MinorityInterest"]["units"]["USD"] = [
        item
        for item in facts["facts"]["us-gaap"]["MinorityInterest"]["units"]["USD"]
        if item["end"] != "2026-06-30"
    ]
    ownership = _normalize(facts, documents, cutoff)["noncontrolling_ownership"]
    assert ownership["status"] == "reported_interests"
    assert ownership["observations"]["noncontrolling_interest_book_equity"]["value"] == "1000000"
    assert (
        ownership["reason"]
        == "current_nonzero_noncontrolling_income_requires_ownership_attribution_reconciliation"
    )


def test_authentic_parent_identity_still_clears_without_current_outside_income():
    facts, document = _source("LW")
    ownership = _normalize(facts, (document,), CUTOFF)["noncontrolling_ownership"]
    assert ownership["status"] == "current_parent_equity_reconciled"
