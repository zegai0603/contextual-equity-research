"""Current retained SEC presentations close source gaps without weakening monetary proofs."""

import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.normalize import normalize_document
from quant_research.processing.reverse_cash_flows import nonrecurring_operating_receipt_metric
from quant_research.services.sec_evidence_resolution import (
    ISSUER_REPORTED_TOTAL_CAPEX_CONTRACT,
    resolve_issuer_reported_total_capex,
)
from tests.test_current_economic_components import _changed

FIXTURES = Path(__file__).parent / "fixtures" / "current_financial_source_normalization"


def _packet(ticker):
    packet = json.loads((FIXTURES / f"{ticker}.json").read_text())
    documents = []
    for payload in packet["documents"]:
        payload.pop("fixture_source_sha256")
        payload["raw_bytes"] = payload.pop("raw_text").encode()
        documents.append(RawDocument.model_validate(payload))
    return packet["companyfacts"], tuple(documents), datetime.fromisoformat(packet["as_of"])


@pytest.mark.parametrize(
    ("ticker", "debt"),
    [("HL", "12734000"), ("WEC", "22979700000.0"), ("HNI", "1387300000.0"), ("WMS", "1765658000")],
)
def test_source_balance_sheet_closes_finance_leases_once(ticker, debt):
    facts, documents, cutoff = _packet(ticker)
    before = deepcopy(facts)
    result = normalize_companyfacts(facts, cutoff, primary_documents=documents + documents)
    assert result["debt_total"]["value"] == debt
    assert result["finance_lease_claim_coverage"]["status"] == "included_in_debt"
    assert facts == before


@pytest.mark.parametrize("ticker", ["HL", "WEC", "HNI", "WMS"])
@pytest.mark.parametrize("damage", ["amount", "currency", "issuer", "period", "authentication"])
def test_finance_leases_require_complete_current_primary_proof(ticker, damage):
    facts, documents, cutoff = _packet(ticker)
    current = normalize_companyfacts(facts, cutoff)["cash"]
    changed = []
    for document in documents:
        if document.provider_id != current["accession"]:
            changed.append(document)
            continue
        if damage == "authentication":
            changed.append(
                document.model_copy(
                    update={
                        "provider_metadata": document.provider_metadata
                        | {"authenticated_origin": ""}
                    }
                )
            )
            continue
        soup = BeautifulSoup(document.raw_bytes, "lxml")
        if damage == "amount":
            for item in soup.find_all("ix:nonfraction"):
                if item.get("name") in {
                    "us-gaap:FinanceLeaseLiability",
                    "us-gaap:FinanceLeaseLiabilityCurrent",
                    "us-gaap:FinanceLeaseLiabilityNoncurrent",
                }:
                    item.string = "1"
        elif damage == "currency":
            for item in soup.find_all("xbrli:measure"):
                item.string = "iso4217:EUR"
        elif damage == "issuer":
            for item in soup.find_all("xbrli:identifier"):
                item.string = "0000000001"
        else:
            for item in soup.find_all("xbrli:instant"):
                if item.get_text() == current["end"]:
                    item.string = "2025-01-01"
        changed.append(_changed(document, soup))
    result = normalize_companyfacts(facts, cutoff, primary_documents=changed)
    assert result["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


def test_split_balance_sheet_rejects_ambiguous_continuations():
    facts, documents, cutoff = _packet("HNI")
    document = documents[-1]
    soup = BeautifulSoup(document.raw_bytes, "lxml")
    liability = next(
        table
        for table in soup.find_all("table")
        if table.find(attrs={"name": "us-gaap:Liabilities"})
    )
    liability.insert_after(deepcopy(liability))
    result = normalize_companyfacts(
        facts,
        cutoff,
        primary_documents=(_changed(document, soup),),
    )
    assert result["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


def test_noncurrent_lease_proof_cannot_cover_an_unmatched_current_claim():
    facts, documents, cutoff = _packet("WEC")
    observation = deepcopy(facts["facts"]["us-gaap"]["FinanceLeaseLiabilityNoncurrent"])
    for item in observation["units"]["USD"]:
        item["val"] = 1000000
    facts["facts"]["us-gaap"]["FinanceLeaseLiabilityCurrent"] = observation
    result = normalize_companyfacts(facts, cutoff, primary_documents=documents)
    assert result["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


def test_actual_tariff_cash_refund_is_excluded_once_with_reported_taxes_retained():
    facts, documents, cutoff = _packet("CRI")
    result = normalize_companyfacts(facts, cutoff, primary_documents=documents + documents)
    receipt = result["nonrecurring_operating_cash_receipts_ltm"]
    assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "supported"
    assert receipt["value"] == "132000000"
    assert len(receipt["components"]) == 1
    assert receipt["tax_treatment"] == "reported_cash_taxes_retained_no_assumed_reversal"
    assert "future_receipt_related_taxes" in receipt["primary_reconciliation"]["tax_limitation"]
    assert nonrecurring_operating_receipt_metric(result, cutoff).value == 132000000


@pytest.mark.parametrize(
    "damage", ["period", "received_amount", "cash_amount", "currency", "ocf", "not_received"]
)
def test_refund_requires_current_ocf_and_matching_cash_receipt(damage):
    facts, documents, cutoff = _packet("CRI")
    changed = []
    for document in documents:
        soup = BeautifulSoup(document.raw_bytes, "lxml")
        for item in soup.find_all(["p", "div"]):
            if item.find(["p", "div", "table"]) is not None:
                continue
            text = item.get_text(" ", strip=True)
            if damage == "period" and "received refund payments" in text:
                item.string = text.replace("fiscal 2026", "fiscal 2025")
            elif damage == "not_received" and "received refund payments" in text:
                item.string = text.replace(
                    "received refund payments", "had not received refund payments"
                )
            elif (
                damage == "received_amount"
                and "received refund payments" in text
                or damage == "cash_amount"
                and "increase in operating cash flow" in text
            ):
                item.string = text.replace("132", "128")
        if damage == "currency":
            for item in soup.find_all("xbrli:measure"):
                item.string = "iso4217:EUR"
        elif damage == "ocf":
            for item in soup.find_all(
                attrs={"name": "us-gaap:NetCashProvidedByUsedInOperatingActivities"}
            ):
                item.string = "1"
        changed.append(_changed(document, soup))
    result = normalize_companyfacts(facts, cutoff, primary_documents=changed)
    assert "nonrecurring_operating_cash_receipts_ltm" not in result
    assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "partial"


def test_supported_refund_cannot_hide_a_distinct_unreconciled_cash_receipt():
    facts, documents, cutoff = _packet("CRI")
    current = documents[-1]
    body = current.raw_bytes.replace(
        b"</body>",
        b"<p>The Company received $5 million "
        b"cash from a separate litigation settlement.</p></body>",
    )
    result = normalize_companyfacts(
        facts,
        cutoff,
        primary_documents=documents[:-1] + (_changed(current, BeautifulSoup(body, "lxml")),),
    )
    assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "partial"
    assert "nonrecurring_operating_cash_receipts_ltm" not in result


def test_primary_capital_expenditure_total_has_its_own_meaning_and_ltm_lineage():
    facts, documents, cutoff = _packet("GIII")
    assert "capital_expenditure_ltm" not in normalize_companyfacts(facts, cutoff)
    result = normalize_companyfacts(facts, cutoff, primary_documents=documents + documents)
    total = result["capital_expenditure_ltm"]
    assert total["value"] == "34375000"  # 35.221m annual +17.573m current -18.419m prior.
    assert total["end"] == result["operating_cash_flow_ltm"]["end"]
    assert total["coverage"]["included"] == ["capital_expenditure_reported_total"]
    assert "capital_expenditure_ppe_ltm" not in result
    assert (
        total["components"]["capital_expenditure_reported_total"]["components"]["annual"]["value"]
        == "35221000"
    )


@pytest.mark.parametrize("ticker", ["GIII", "XRAY"])
def test_source_total_capex_reaches_existing_issuer_resolution(ticker):
    facts, documents, cutoff = _packet(ticker)
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=documents)
    total = metrics["capital_expenditure_ltm"]
    current = next(document for document in documents if document.provider_id == total["accession"])
    text = normalize_document(current).text
    proof = resolve_issuer_reported_total_capex(
        text=text,
        document_id=current.provider_id,
        accession=current.provider_id,
        form=current.provider_metadata["form"],
        issuer_cik=str(facts["cik"]),
        expected_issuer_cik=str(facts["cik"]),
        cutoff=cutoff.date(),
        capex_payload=total,
    )
    if ticker == "XRAY":
        # Genuine unresolved Other investing cash cannot be hidden by extraction.
        assert "Other investing activities | 7" in text
        assert total["value"] == "176000000"
        assert proof is None
    else:
        assert proof is not None
        assert proof["contract"] == ISSUER_REPORTED_TOTAL_CAPEX_CONTRACT
        assert proof["status"] == "issuer_reported_total"
        assert proof["reproduced_ltm"] is True
        assert proof["component_keys"] == ["capital_expenditure_reported_total"]
        assert proof["selected_ltm_value"] == total["value"] == "34375000"
        assert proof["annual_value"] == "35221000"
        assert proof["source_current_ytd_value"] == "17573000"
        assert proof["source_prior_ytd_value"] == "18419000"
        assert text[proof["evidence_start"] : proof["evidence_end"]] == proof["evidence_text"]


@pytest.mark.parametrize(
    "damage", ["caption", "period", "unit", "issuer", "dimension", "separate_spend"]
)
@pytest.mark.parametrize("ticker", ["GIII", "XRAY"])
def test_productive_asset_tag_requires_current_capex_caption_and_source_scope(damage, ticker):
    facts, documents, cutoff = _packet(ticker)
    changed = []
    for document in documents:
        soup = BeautifulSoup(document.raw_bytes, "lxml")
        if damage == "caption":
            for text in soup.find_all(
                string=lambda value: value and "Capital expenditures" in value
            ):
                text.replace_with(
                    text.replace("Capital expenditures", "Payments for an acquisition")
                )
        elif damage == "period":
            for date in soup.find_all("xbrli:startdate"):
                date.string = "2020-01-01"
        elif damage == "unit":
            for measure in soup.find_all("xbrli:measure"):
                measure.string = "iso4217:EUR"
        elif damage == "issuer":
            for identifier in soup.find_all("xbrli:identifier"):
                identifier.string = "0000000001"
        elif damage == "dimension":
            for context in soup.find_all("xbrli:context"):
                segment = soup.new_tag("xbrli:segment")
                member = soup.new_tag("xbrldi:explicitmember")
                member.string = "issuer:SegmentMember"
                segment.append(member)
                context.append(segment)
        else:
            row = next(
                row
                for row in soup.find_all("tr")
                if row.find(attrs={"name": "us-gaap:PaymentsToAcquireProductiveAssets"})
            )
            sibling = deepcopy(row)
            for text in sibling.find_all(
                string=lambda value: value and "Capital expenditures" in value
            ):
                text.replace_with(
                    text.replace("Capital expenditures", "Capitalized software costs")
                )
            row.insert_after(sibling)
        changed.append(_changed(document, soup))
    result = normalize_companyfacts(facts, cutoff, primary_documents=changed)
    assert "capital_expenditure_ltm" not in result


def test_reported_capex_total_does_not_silently_add_unreconciled_component():
    from quant_research.processing.companyfacts.cash_flow import _aggregate_capital_expenditure

    facts, documents, cutoff = _packet("GIII")
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=documents)
    total = metrics["capital_expenditure_reported_total_ltm"]
    metrics["capital_expenditure_software_ltm"] = total | {"value": "1000000"}
    assert _aggregate_capital_expenditure(metrics, suffix="_ltm") is None
    assert metrics["capital_expenditure_total_coverage"]["status"] == "partial"
    metrics.pop("capital_expenditure_reported_total_ltm")
    assert _aggregate_capital_expenditure(metrics, suffix="_ltm") is None
    metrics["capital_expenditure_reported_total_ltm"] = total
    metrics.pop("capital_expenditure_total_coverage")
    metrics["capital_expenditure_software_ltm"] = total
    assert _aggregate_capital_expenditure(metrics, suffix="_ltm")["value"] == "34375000"


def test_supplemental_noncash_capex_payable_is_not_another_investing_cash_outflow():
    facts, documents, cutoff = _packet("XRAY")
    assert any(
        b"Change in accounts payable related to capital expenditures" in d.raw_bytes
        for d in documents
    )
    result = normalize_companyfacts(facts, cutoff, primary_documents=documents)
    assert result["capital_expenditure"]["value"] == "131000000"
    assert result["capital_expenditure_ltm"]["value"] == "176000000"  # 131+96-51.
    assert result["operating_cash_flow_ltm"]["value"] == "319000000"
    assert result["capital_expenditure_ltm"]["end"] == result["operating_cash_flow_ltm"]["end"]


@pytest.mark.parametrize("ticker", ["GIII", "XRAY"])
def test_total_capex_requires_a_unique_investing_cash_section(ticker):
    facts, documents, cutoff = _packet(ticker)
    changed = []
    for document in documents:
        soup = BeautifulSoup(document.raw_bytes, "lxml")
        header = next(
            row
            for row in soup.find_all("tr")
            if row.get_text(" ", strip=True).startswith("Cash flows from investing activities")
        )
        header.insert_after(deepcopy(header))
        changed.append(_changed(document, soup))
    result = normalize_companyfacts(facts, cutoff, primary_documents=changed)
    assert "capital_expenditure_ltm" not in result
    assert result["capital_expenditure_total_coverage"]["status"] == "partial"


@pytest.mark.parametrize("ticker", ["CRI", "GIII", "XRAY", "HNI"])
def test_clean_source_roundtrip_preserves_the_semantic_mutation_premise(ticker):
    facts, documents, cutoff = _packet(ticker)
    before = normalize_companyfacts(facts, cutoff, primary_documents=documents)
    changed = tuple(
        _changed(document, BeautifulSoup(document.raw_bytes, "lxml")) for document in documents
    )
    after = normalize_companyfacts(facts, cutoff, primary_documents=changed)
    for name in (
        "debt_total",
        "capital_expenditure_ltm",
        "nonrecurring_operating_cash_receipts_ltm",
    ):
        if name in before:
            assert after[name]["value"] == before[name]["value"]
    for name in ("finance_lease_claim_coverage", "nonrecurring_operating_cash_receipts_coverage"):
        if name in before:
            assert after[name]["status"] == before[name]["status"]
