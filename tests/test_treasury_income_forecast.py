"""Source-backed forecast normalization keeps accrual income distinct from cash receipts."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import select

from quant_research.db.models import Document
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.companyfacts.treasury import (
    primary_treasury_income_forecast,
    primary_treasury_income_scope,
)
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.sec_evidence_resolution import authenticated_treasury_income_forecast
from quant_research.storage import MemoryObjectStore
from tests.test_capital_balance_sheet_reconciliation import documents, packet
from tests.test_period_repurchase_corroboration import FIXTURE, _setup

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
PERIOD = {"start": "2025-01-01", "end": "2025-12-31"}


@pytest.fixture(scope="module")
def treasury_metrics():
    return normalize_companyfacts(
        packet("YELP")["facts"],
        datetime.fromisoformat(FIXTURE["as_of"]),
        primary_documents=documents("YELP"),
    )


def test_original_annual_observations_select_harsher_forecast_not_cash_fact():
    raw = next(item for item in documents("YELP") if item.provider_metadata["form"] == "10-K")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        receipt = primary_treasury_income_forecast(soup, PERIOD, "0001345016")
    finally:
        soup.decompose()
    assert receipt["status"] == "assumed"
    assert receipt["value"] == "20921000"
    assert receipt["latest_annual_value"] == "13796000"
    assert [item["value"] for item in receipt["observations"]] == [
        "19571000",
        "20921000",
        "13796000",
    ]
    assert {item["concept"] for item in receipt["observations"]} == {
        "InterestIncomeExpenseNonoperatingNet"
    }
    assert "not measured cash" in receipt["assumption_label"]
    assert all("cash_value" not in item for item in receipt["observations"])


@pytest.mark.parametrize(
    "defect",
    ["currency", "issuer", "duration", "dimension", "namespace", "duplicate", "caption", "sign"],
)
def test_changed_primary_income_row_cannot_become_an_authenticated_forecast(defect):
    raw = next(item for item in documents("YELP") if item.provider_metadata["form"] == "10-K")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        item = soup.find(
            "ix:nonfraction",
            attrs={"name": "us-gaap:InterestIncomeExpenseNonoperatingNet", "contextref": "c-1"},
        )
        context = soup.find("xbrli:context", attrs={"id": "c-1"})
        if defect == "currency":
            item["unitref"] = "shares"
        elif defect == "issuer":
            context.find("xbrli:identifier").string = "0000000001"
        elif defect == "duration":
            context.find("xbrli:startdate").string = "2025-04-01"
        elif defect == "dimension":
            segment = soup.new_tag("xbrli:segment")
            context.find("xbrli:entity").append(segment)
            member = soup.new_tag(
                "xbrldi:explicitmember",
                attrs={"dimension": "us-gaap:StatementBusinessSegmentsAxis"},
            )
            member.string = "yelp:OtherMember"
            segment.append(member)
        elif defect == "namespace":
            item["xmlns:us-gaap"] = "urn:forged"
        elif defect == "duplicate":
            from copy import deepcopy

            item.insert_after(deepcopy(item))
        elif defect == "caption":
            item.find_parent("tr").find("td").string = "Interest expense"
        elif defect == "sign":
            item["sign"] = "-"
        with pytest.raises(ValueError, match="treasury income"):
            primary_treasury_income_forecast(soup, PERIOD, "0001345016")
    finally:
        soup.decompose()


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "body_hash",
        "current_body_hash",
        "unavailable",
        "current_unavailable",
        "future",
        "current_future",
        "wrong_issuer",
        "manifest",
        "malformed_inventory",
    ],
)
def test_full_manifest_and_actual_original_authenticate_before_forecast(
    session, defect, treasury_metrics
):
    security, fund, *_ = _setup(session)
    fund.calculation_version = COMPANYFACTS_CALCULATION_VERSION
    fund.metrics = treasury_metrics | {
        "sec_filing_evidence_manifest": fund.metrics["sec_filing_evidence_manifest"]
    }
    rows = {str(item.id): item for item in session.scalars(select(Document))}
    originals = {item.provider_id: item.raw_bytes for item in documents("YELP")}
    annual = next(item for item in rows.values() if item.provider_id == "0001345016-26-000019")
    current = next(item for item in rows.values() if item.provider_id == "0001345016-26-000066")
    store = MemoryObjectStore()
    for document in rows.values():
        if document.provider_id in originals:
            store.objects[document.object_key] = originals[document.provider_id]
    cutoff = datetime.fromisoformat(FIXTURE["as_of"])
    issuer = security.cik
    if defect == "body_hash":
        store.objects[annual.object_key] += b" altered"
    elif defect == "current_body_hash":
        store.objects[current.object_key] += b" altered"
    elif defect == "unavailable":
        store.objects.clear()
    elif defect == "current_unavailable":
        del store.objects[current.object_key]
    elif defect == "future":
        annual.retrieved_at = cutoff + timedelta(seconds=1)
    elif defect == "current_future":
        current.retrieved_at = cutoff + timedelta(seconds=1)
    elif defect == "wrong_issuer":
        issuer = "0000000001"
    elif defect == "manifest":
        fund.metrics["sec_filing_evidence_manifest"]["manifest_hash"] = "0" * 64
    elif defect == "malformed_inventory":
        fund.metrics["sec_filing_evidence_manifest"]["documents"] = [None]
    if defect:
        with pytest.raises((ValueError, ResearchReadinessError), match="treasury"):
            authenticated_treasury_income_forecast(fund, rows, issuer, cutoff, object_store=store)
    else:
        receipt = authenticated_treasury_income_forecast(
            fund, rows, issuer, cutoff, object_store=store
        )
        assert Decimal(receipt["value"]) == Decimal("25467000")
        assert receipt["forecast_components"]["other_nonoperating"]["signed_ltm"] == "4546000"
        assert receipt["source"]["raw_sha256"] == annual.sha256
        assert receipt["document_id"] == str(annual.id)
        assert receipt["current_scope"]["income_observations"]["current_ytd"]["value"] == "2677000"


@pytest.mark.parametrize(
    "defect",
    [None, "rising", "annualized", "net", "currency", "sign", "missing_scope", "assets"],
)
def test_current_income_and_depleted_assets_limit_forecast_scope(defect, treasury_metrics):
    raw = next(item for item in documents("YELP") if item.provider_metadata["form"] == "10-Q")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        item = soup.find(
            "ix:nonfraction",
            attrs={"name": "us-gaap:InvestmentIncomeInterest", "contextref": "c-1"},
        )
        haircut = Decimal("20921000")
        if defect == "rising":
            item.string = "8,000"
        elif defect == "annualized":
            haircut = Decimal("1000000")
        elif defect == "net":
            item["name"] = "us-gaap:InterestIncomeExpenseNonoperatingNet"
        elif defect == "currency":
            item["unitref"] = "shares"
        elif defect == "sign":
            item["sign"] = "-"
        elif defect == "missing_scope":
            line = soup.find(string=lambda text: text and text.strip() == "There were")
            line.replace_with(str(line).replace("There were", "There may be"))
        elif defect == "assets":
            item = soup.find(
                "ix:nonfraction",
                attrs={"name": "us-gaap:MarketableSecuritiesCurrent", "contextref": "c-3"},
            )
            item["format"] = "ixt:num-dot-decimal"
            item.string = "100"
        periods = treasury_metrics["operating_cash_flow_ltm"]["components"]
        if defect:
            with pytest.raises(ValueError, match="treasury"):
                primary_treasury_income_scope(soup, periods, "0001345016", haircut)
        else:
            receipt = primary_treasury_income_scope(soup, periods, "0001345016", haircut)
            assert receipt["income_observations"]["prior_ytd"]["value"] == "7207000"
            assert "June 30, 2026" in receipt["investment_scope"]
            assert {fact["value"] for fact in receipt["facts"]} == {"0"}
    finally:
        soup.decompose()


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "residual_crossfoot",
        "selected_tax_release",
        "unknown_note_line",
        "untagged_residual",
        "operating_interest",
        "cash_removal",
        "dimensional_operating_interest",
    ],
)
def test_other_nonoperating_residual_has_explicit_source_forecast_treatment(
    defect, treasury_metrics
):
    from quant_research.processing.companyfacts.treasury import (
        depleted_treasury_residual_forecast,
        primary_treasury_period,
    )
    from quant_research.processing.inline_xbrl import primary_duration_rows

    periods = treasury_metrics["operating_cash_flow_ltm"]["components"]
    soups = {d.provider_id: BeautifulSoup(d.raw_bytes, "lxml") for d in documents("YELP")}
    inventory = {}
    try:
        annual = soups[periods["annual"]["accession"]]
        contexts, _ = primary_duration_rows(annual, periods["annual"], "0001345016")
        residual = annual.find(
            "ix:nonfraction",
            attrs={"name": "us-gaap:OtherNonoperatingIncomeExpense", "contextref": set(contexts)},
        )
        if defect == "residual_crossfoot":
            residual.string = "5,713"
        elif defect == "selected_tax_release":
            item = annual.find(
                "ix:nonfraction",
                attrs={"name": "yelp:ReleaseOfNonrecurringTaxReserve", "contextref": set(contexts)},
            )
            item["format"] = "ixt:num-dot-decimal"
            item.string = "5"
        elif defect == "unknown_note_line":
            residual["name"] = "yelp:UnknownIncome"
        elif defect == "untagged_residual":
            residual.unwrap()
        elif defect == "operating_interest":
            item = annual.find(
                "ix:nonfraction",
                attrs={"name": "us-gaap:SellingAndMarketingExpense", "contextref": set(contexts)},
            )
            item["name"] = "us-gaap:InvestmentIncomeInterest"
            item.find_parent("tr").find("td").string = "Investment income"
        elif defect == "cash_removal":
            item = annual.find(
                "ix:nonfraction",
                attrs={
                    "name": "us-gaap:OtherOperatingActivitiesCashFlowStatement",
                    "contextref": set(contexts),
                },
            )
            item.find_parent("tr").find("td").string = "Removal of interest income"
        elif defect == "dimensional_operating_interest":
            item = annual.find(
                "ix:nonfraction",
                attrs={"name": "us-gaap:DepreciationDepletionAndAmortization", "contextref": "c-9"},
            )
            item.find_parent("tr").find("td").string = "Investment income"

        def assess():
            for name, period in periods.items():
                inventory[name] = primary_treasury_period(
                    soups[period["accession"]], period, "0001345016"
                )
            forecast = primary_treasury_income_forecast(annual, periods["annual"], "0001345016")
            scope = primary_treasury_income_scope(
                soups[periods["current_ytd"]["accession"]],
                periods,
                "0001345016",
                Decimal(forecast["value"]),
            )
            return depleted_treasury_residual_forecast(forecast, scope, inventory)

        if defect:
            with pytest.raises(ValueError, match="treasury"):
                assess()
        else:
            result = assess()
            assert result["value"] == "25467000"
            assert result["method"] == "depleted_investments_interest_and_residual_forecast"
            assert result["forecast_components"]["interest"]["value"] == "20921000"
            assert result["forecast_components"]["other_nonoperating"] == {
                "method": "positive_matched_period_net_accruals_no_negative_credit",
                "observations": {
                    "annual": "5712000",
                    "current_ytd": "3337000",
                    "prior_ytd": "4503000",
                },
                "signed_ltm": "4546000",
                "value": "4546000",
            }
            assert "3,102" in inventory["annual"]["nonoperating_note_statement"]
            assert len(inventory["annual"]["dimensional_income_rows"]) == 3
            # A separately labeled arithmetic control: negative residual gives no favorable credit.
            inventory["current_ytd"]["nonoperating_note_rows"][2]["signed_display_value"] = (
                "-3337000"
            )
            inventory["current_ytd"]["nonoperating_note_rows"][2]["value"] = "-3337000"
            negative = depleted_treasury_residual_forecast(
                primary_treasury_income_forecast(annual, periods["annual"], "0001345016"),
                scope=primary_treasury_income_scope(
                    soups[periods["current_ytd"]["accession"]],
                    periods,
                    "0001345016",
                    Decimal("20921000"),
                ),
                inventory=inventory,
            )
            assert negative["forecast_components"]["other_nonoperating"]["signed_ltm"] == "-2128000"
            assert negative["forecast_components"]["other_nonoperating"]["value"] == "0"
            assert negative["value"] == "20921000"
    finally:
        for soup in soups.values():
            soup.decompose()
