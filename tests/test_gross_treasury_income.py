"""Authentic consolidated SEC statements and synthetic hostile treasury variants."""

from copy import deepcopy
from decimal import Decimal
from functools import lru_cache

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.companyfacts.treasury import primary_treasury_period
from tests.test_capital_balance_sheet_reconciliation import documents, packet

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
ISSUER = "0001046568"
PERIODS = packet("PRDO")["old_metrics"]["operating_cash_flow_ltm"]["components"]


@lru_cache
def originals():
    return {raw.provider_id: raw for raw in documents("PRDO")}


def inventory():
    output = {}
    for name, period in PERIODS.items():
        soup = BeautifulSoup(originals()[period["accession"]].raw_bytes, "lxml")
        try:
            output[name] = primary_treasury_period(soup, period, ISSUER)
        finally:
            soup.decompose()
    return output


def test_actual_primary_subtotals_and_revenue_details_reconcile_without_double_count():
    result = inventory()
    expected = {"annual": "20836000", "current_ytd": "10333000", "prior_ytd": "9617000"}
    for name, period in result.items():
        assert period["dimensional_income_rows"] == []
        assert len(period["revenue_detail_rows"]) == 2
        assert len(period["nonoperating_rows"]) == 1
        assert period["nonoperating_rows"][0]["signed_display_value"] == expected[name]
        detail = period["nonoperating_note_rows"]
        assert sum(Decimal(row["signed_display_value"]) for row in detail[:-1]) == Decimal(
            detail[-1]["signed_display_value"]
        )
        assert detail[1]["concept"] == "InterestExpenseNonoperating"
        assert Decimal(detail[1]["signed_display_value"]) < 0


def forecast():
    from quant_research.processing.companyfacts.treasury import primary_treasury_income_forecast

    period = PERIODS["annual"]
    soup = BeautifulSoup(originals()[period["accession"]].raw_bytes, "lxml")
    try:
        return primary_treasury_income_forecast(soup, period, ISSUER)
    finally:
        soup.decompose()


def test_actual_gross_income_forecast_keeps_expenses_and_uses_one_conservative_burden():
    from quant_research.processing.companyfacts.treasury import gross_treasury_income_forecast

    result = gross_treasury_income_forecast(forecast(), inventory())
    assert result["status"] == "assumed"
    assert result["method"] == "gross_interest_and_residual_forecast"
    assert result["interest_treatment"] == "retain_paid_interest"
    assert result["value"] == "30106000"
    assert result["forecast_components"]["interest"]["value"] == "28993000"
    assert result["forecast_components"]["other_nonoperating"]["value"] == "1113000"
    assert "not measured cash" in result["assumption_label"]


@pytest.mark.parametrize(
    "defect",
    [
        "dimension_currency",
        "dimension_issuer",
        "dimension_namespace",
        "dimension_axis",
        "dimension_duplicate",
        "dimension_typed",
        "dimension_negative",
        "dimension_crossfoot",
        "income_namespace",
        "income_hidden",
        "income_nil",
        "income_duplicate",
        "subtotal",
        "foreign_pretax",
        "income_before_operating",
        "unbound_nonzero",
        "unbound_blank",
        "unbound_hidden",
        "unbound_span",
        "unbound_unknown_context",
        "extra_income",
    ],
)
def test_original_treasury_shape_rejects_incomplete_or_conflicting_sources(defect):
    from quant_research.processing.inline_xbrl import primary_duration_rows

    period = PERIODS["annual"]
    soup = BeautifulSoup(originals()[period["accession"]].raw_bytes, "lxml")
    contexts, _ = primary_duration_rows(soup, period, ISSUER)
    income = soup.find(
        "ix:nonfraction",
        attrs={
            "name": "us-gaap:InvestmentIncomeInterest",
            "contextref": set(contexts),
        },
    )
    income_table = income.find_parent("table")
    detail = next(
        tag
        for tag in income_table.find_all("ix:nonfraction")
        if tag.get("name") == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
        and tag.get_text() == "841,402"
    )
    context = soup.find("xbrli:context", id=detail["contextref"])
    member = context.find("xbrldi:explicitmember")
    if defect == "dimension_currency":
        detail["unitref"] = "shares"
    elif defect == "dimension_issuer":
        context.find("xbrli:identifier").string = "0000000001"
    elif defect == "dimension_namespace":
        member["xmlns:srt"] = "urn:untrusted"
    elif defect == "dimension_axis":
        member["dimension"] = "srt:OtherAxis"
    elif defect == "dimension_duplicate":
        detail.find_parent("tr").insert_after(deepcopy(detail.find_parent("tr")))
    elif defect == "dimension_typed":
        context.find("xbrli:segment").append(soup.new_tag("xbrldi:typedmember"))
    elif defect == "dimension_negative":
        detail["sign"] = "-"
    elif defect == "dimension_crossfoot":
        detail.string = "841,401"
    elif defect == "income_namespace":
        income["xmlns:us-gaap"] = "urn:untrusted"
    elif defect == "income_hidden":
        income["style"] = "display:none"
    elif defect == "income_nil":
        income["xsi:nil"] = "true"
    elif defect == "income_duplicate":
        income.insert_after(deepcopy(income))
    elif defect == "subtotal":
        income_table.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:NonoperatingIncomeExpense",
                "contextref": set(contexts),
            },
        ).string = "20,835"
    elif defect == "foreign_pretax":
        extra = deepcopy(income)
        extra["name"] = "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxesForeign"
        soup.body.append(extra)
    elif defect == "income_before_operating":
        income_table.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:OperatingIncomeLoss",
                "contextref": set(contexts),
            },
        ).find_parent("tr").insert_before(income.find_parent("tr").extract())
    elif defect == "extra_income":
        extra = deepcopy(income.find_parent("tr"))
        income.find_parent("tr").insert_after(extra)
    else:
        zero = soup.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:GainLossOnDispositionOfIntangibleAssets",
            },
        ).find_parent("tr")
        cell = zero.find_all("td", recursive=False)[3]
        if defect == "unbound_nonzero":
            cell.string = "100"
        elif defect == "unbound_blank":
            cell.string = ""
        elif defect == "unbound_hidden":
            cell["style"] = "display:none"
        elif defect == "unbound_span":
            cell["colspan"] = "2"
        else:
            zero.find("ix:nonfraction")["contextref"] = "unknown"
    with pytest.raises(ValueError, match="treasury"):
        primary_treasury_period(soup, period, ISSUER)
    soup.decompose()


def source_scope():
    from datetime import datetime
    from hashlib import sha256
    from types import SimpleNamespace
    from uuid import UUID

    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.processing.companyfacts.normalization import normalize_companyfacts
    from quant_research.processing.normalize import normalize_document
    from quant_research.storage import MemoryObjectStore

    cutoff = datetime.fromisoformat(packet("PRDO")["cutoff"])
    metrics = normalize_companyfacts(
        packet("PRDO")["facts"], cutoff, primary_documents=documents("PRDO")
    )
    metrics["sec_filing_evidence_manifest"] = deepcopy(
        packet("PRDO")["old_metrics"]["sec_filing_evidence_manifest"]
    )
    fund = SimpleNamespace(
        metrics=metrics,
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        as_of=cutoff,
        security_id=UUID(metrics["sec_filing_evidence_manifest"]["issuer_security_id"]),
    )
    docs, store = {}, MemoryObjectStore()
    for entry in metrics["sec_filing_evidence_manifest"]["documents"]:
        if entry["accession"] not in originals():
            continue
        raw = originals()[entry["accession"]]
        normalized = normalize_document(raw)
        assert normalized.sha256 == entry["sha256"]
        data = raw.model_dump(exclude={"raw_bytes", "source_name", "source_type", "evidence_tier"})
        data["canonical_url"] = str(raw.canonical_url)
        docs[entry["document_id"]] = SimpleNamespace(
            **data,
            id=entry["document_id"],
            sha256=normalized.sha256,
            normalized_text=normalized.text,
            normalized_text_sha256=sha256(normalized.text.encode()).hexdigest(),
            object_key=entry["object_key"],
            source=SimpleNamespace(
                name=raw.source_name,
                source_type=raw.source_type,
                evidence_tier=raw.evidence_tier,
            ),
        )
        store.objects[entry["object_key"]] = raw.raw_bytes
    return fund, docs, store, cutoff


def test_gross_forecast_authenticates_actual_originals_and_source_clocks():
    from quant_research.services.sec_evidence_resolution import (
        authenticated_treasury_income_forecast,
    )

    fund, docs, store, cutoff = source_scope()
    receipt = authenticated_treasury_income_forecast(fund, docs, ISSUER, cutoff, object_store=store)
    assert receipt["status"] == "assumed"
    assert receipt["value"] == "30106000"
    assert len(receipt["document_ids"]) == 2
    assert set(receipt["period_inventory"]) == set(PERIODS)
    for name, period in receipt["period_inventory"].items():
        raw = originals()[PERIODS[name]["accession"]]
        assert period["source_clocks"]["retrieved_at"] == raw.retrieved_at.isoformat()


@pytest.mark.parametrize(
    "defect",
    [
        "duplicate_identifier",
        "extra_context_child",
        "rebound_member_namespace",
        "identifier_child",
        "start_child",
        "member_child",
        "zero_current_instant",
        "zero_wrong_issuer",
        "zero_namespace",
        "zero_nil",
        "zero_extra_cell",
    ],
)
def test_detail_and_displayed_zero_contexts_have_no_hidden_alternative_scope(defect):
    from quant_research.processing.inline_xbrl import primary_duration_rows

    period = PERIODS["annual"]
    soup = BeautifulSoup(originals()[period["accession"]].raw_bytes, "lxml")
    contexts, _ = primary_duration_rows(soup, period, ISSUER)
    table = soup.find(
        "ix:nonfraction",
        attrs={
            "name": "us-gaap:InvestmentIncomeInterest",
            "contextref": set(contexts),
        },
    ).find_parent("table")
    detail = next(
        tag
        for tag in table.find_all("ix:nonfraction")
        if tag.get("name") == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
        and tag.get_text() == "841,402"
    )
    context = soup.find("xbrli:context", id=detail["contextref"])
    member = context.find("xbrldi:explicitmember")
    zero = soup.find(
        "ix:nonfraction",
        attrs={
            "name": "us-gaap:GainLossOnDispositionOfIntangibleAssets",
        },
    )
    if defect == "duplicate_identifier":
        context.find("xbrli:entity").append(deepcopy(context.find("xbrli:identifier")))
    elif defect == "extra_context_child":
        context.append(soup.new_tag("prdo:UnknownScope"))
    elif defect == "rebound_member_namespace":
        member["xmlns:" + member.get_text().split(":")[0]] = "urn:untrusted"
    elif defect.endswith("_child"):
        target = {
            "identifier_child": context.find("xbrli:identifier"),
            "start_child": context.find("xbrli:startdate"),
            "member_child": member,
        }[defect]
        extra = soup.new_tag("prdo:UnknownScope")
        extra.string = target.get_text()
        target.clear()
        target.append(extra)
    elif defect == "zero_current_instant":
        zero["contextref"] = next(
            c["id"]
            for c in soup.find_all("xbrli:context")
            if c.find("xbrli:instant") is not None
            and c.find("xbrli:instant").get_text() == period["end"]
        )
    elif defect == "zero_wrong_issuer":
        soup.find("xbrli:context", id=zero["contextref"]).find(
            "xbrli:identifier"
        ).string = "0000000001"
    elif defect == "zero_namespace":
        zero["xmlns:us-gaap"] = "urn:untrusted"
    elif defect == "zero_nil":
        zero["xsi:nil"] = "true"
    else:
        extra = soup.new_tag("td")
        extra.string = "5000"
        zero.find_parent("tr").find_all("td", recursive=False)[3].insert_after(extra)
    with pytest.raises(ValueError, match="treasury"):
        primary_treasury_period(soup, period, ISSUER)
    soup.decompose()


@pytest.mark.parametrize("defect", ["future", "duplicate", "reorder", "span"])
def test_displayed_year_headers_match_the_actual_tagged_columns(defect):
    period = PERIODS["current_ytd"]
    soup = BeautifulSoup(originals()[period["accession"]].raw_bytes, "lxml")
    header = next(
        row
        for row in soup.find_all("tr")
        if row.find("td")
        and row.find("td").get_text(strip=True) == "(In Thousands, Except Per Share Amounts)"
    )
    years = [
        cell
        for cell in header.find_all("td", recursive=False)
        if cell.get_text(strip=True) in {"2025", "2026"}
    ]
    if defect == "future":
        years[0].string = "2027"
    elif defect == "duplicate":
        years[1].string = "2026"
    elif defect == "reorder":
        years[0].string, years[1].string = "2025", "2026"
    else:
        years[0]["colspan"] = "1000000000"
    with pytest.raises(ValueError, match="treasury"):
        primary_treasury_period(soup, period, ISSUER)
    soup.decompose()


@pytest.fixture(scope="module")
def gross_scope():
    return forecast(), inventory()


@pytest.mark.parametrize(
    "defect",
    [
        "missing_period",
        "net_income",
        "missing_assets",
        "extra_income",
        "expense_addback",
        "negative_interest",
        "wrong_caption",
        "changed_annual",
    ],
)
def test_gross_method_cannot_generalize_ambiguous_or_unproven_income(gross_scope, defect):
    from quant_research.processing.companyfacts.treasury import gross_treasury_income_forecast

    peak, periods = deepcopy(gross_scope)
    annual = periods["annual"]
    if defect == "missing_period":
        del periods["prior_ytd"]
    elif defect == "net_income":
        peak["observations"][0]["concept"] = "InterestIncomeExpenseNonoperatingNet"
    elif defect == "missing_assets":
        annual.pop("treasury_asset_rows")
    elif defect == "extra_income":
        annual["other_income_signals"].append({"concept": "UnknownIncome", "source_value": "1000"})
    elif defect == "expense_addback":
        annual["nonoperating_note_rows"][1]["signed_display_value"] = "6465000"
    elif defect == "negative_interest":
        annual["nonoperating_note_rows"][0]["value"] = "-26310000"
    elif defect == "wrong_caption":
        annual["nonoperating_note_rows"][0]["source_text"] = "interest income, net"
    else:
        peak["latest_annual_value"] = "1"
    with pytest.raises(ValueError, match="treasury"):
        gross_treasury_income_forecast(peak, periods)
