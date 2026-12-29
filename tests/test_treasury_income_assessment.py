"""Authentic net-accrual observations and complete-source absence controls."""

import gzip
import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.treasury import (
    primary_treasury_assessment,
    primary_treasury_period,
)
from quant_research.processing.inline_xbrl import primary_duration_rows
from quant_research.processing.normalize import normalize_document
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.sec_evidence_resolution import authenticated_treasury_income_forecast
from quant_research.storage import MemoryObjectStore

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
FIXTURE = json.loads(
    gzip.decompress((Path(__file__).parent / "fixtures/treasury_income/RDVT.json.gz").read_bytes())
)
PERIODS = FIXTURE["fundamentals"]["metrics"]["operating_cash_flow_ltm"]["components"]


def originals():
    return {
        item["document"]["provider_id"]: item["raw_text"].encode() for item in FIXTURE["documents"]
    }


def source_scope():
    fund = deepcopy(FIXTURE["fundamentals"])
    fund["as_of"] = datetime.fromisoformat(fund["as_of"])
    fund["calculation_version"] = COMPANYFACTS_CALCULATION_VERSION
    docs = {}
    store = MemoryObjectStore()
    for source in FIXTURE["documents"]:
        data = deepcopy(source["document"])
        for key in ("published_at", "first_seen_at", "retrieved_at", "effective_at"):
            if data[key]:
                data[key] = datetime.fromisoformat(data[key])
        raw = source["raw_text"].encode()
        assert sha256(raw).hexdigest() == data["sha256"]
        parsed = RawDocument(
            source_name="sec_edgar",
            source_type="sec",
            evidence_tier="tier_1_primary",
            raw_bytes=raw,
            **{
                key: data[key]
                for key in (
                    "provider_id",
                    "canonical_url",
                    "title",
                    "content_type",
                    "published_at",
                    "first_seen_at",
                    "retrieved_at",
                    "effective_at",
                    "provider_metadata",
                )
            },
        )
        data["normalized_text"] = normalize_document(parsed).text
        assert (
            sha256(data["normalized_text"].encode()).hexdigest() == data["normalized_text_sha256"]
        )
        data["source"] = SimpleNamespace(
            name="sec_edgar", source_type="sec", evidence_tier="tier_1_primary"
        )
        docs[str(data["id"])] = SimpleNamespace(**data)
        store.objects[data["object_key"]] = raw
    return SimpleNamespace(**fund), docs, store


def test_actual_net_income_periods_exclude_1511000_without_claiming_cash_or_gross():
    fund, docs, store = source_scope()
    receipt = authenticated_treasury_income_forecast(
        fund, docs, FIXTURE["issuer"], datetime.fromisoformat(FIXTURE["as_of"]), object_store=store
    )
    assert receipt["contract"] == "sec-treasury-income-assessment.v1"
    assert receipt["status"] == "assumed"
    assert receipt["method"] == "matched_period_nonoperating_net_accrual"
    assert receipt["interest_treatment"] == "retain_paid_interest"
    assert Decimal(receipt["value"]) == Decimal("1511000")
    assert len(receipt["document_ids"]) == 2
    assert set(receipt["period_inventory"]) == set(PERIODS)
    assert [
        receipt["period_inventory"][name]["nonoperating_rows"][0]["value"] for name in PERIODS
    ] == ["1420000", "738000", "647000"]
    assert "not gross income, cash receipts or a bound" in receipt["assumption_label"]
    assert json.loads(json.dumps(receipt)) == receipt


@pytest.mark.parametrize(
    "defect", ["raw_hash", "unavailable", "future", "manifest", "wrong_issuer"]
)
def test_generic_assessment_authenticates_exact_original_authority(defect):
    fund, docs, store = source_scope()
    document = next(iter(docs.values()))
    cutoff = datetime.fromisoformat(FIXTURE["as_of"])
    issuer = FIXTURE["issuer"]
    if defect == "raw_hash":
        store.objects[document.object_key] += b" changed"
    elif defect == "unavailable":
        store.objects.clear()
    elif defect == "future":
        document.retrieved_at = cutoff + timedelta(seconds=1)
    elif defect == "manifest":
        fund.metrics["sec_filing_evidence_manifest"]["manifest_hash"] = "0" * 64
    else:
        issuer = "0000000001"
    with pytest.raises((ValueError, ResearchReadinessError), match="treasury"):
        authenticated_treasury_income_forecast(fund, docs, issuer, cutoff, object_store=store)


def _income_table(soup, contexts):
    return next(
        table
        for table in soup.find_all("table")
        if {"us-gaap:OperatingIncomeLoss", "us-gaap:NetIncomeLoss"}
        <= {
            item.get("name")
            for item in table.find_all("ix:nonfraction", attrs={"contextref": set(contexts)})
        }
    )


@pytest.mark.parametrize(
    "defect",
    [
        "untagged_interest",
        "untagged_other",
        "offsetting_untagged",
        "operating_interest",
        "opaque_other",
        "paid_interest",
        "revolver",
        "expense_note",
        "missing_attribution",
        "cash_interest_removal",
        "crossfoot",
        "namespace",
        "currency",
        "missing_cfo",
        "duplicate_statement",
        "duplicate_context",
    ],
)
def test_source_ambiguity_cannot_become_an_absence_or_supported_net_forecast(defect):
    inventory = {}
    for name, period in PERIODS.items():
        soup = BeautifulSoup(originals()[period["accession"]], "lxml")
        contexts, _ = primary_duration_rows(soup, period, FIXTURE["issuer"])
        table = _income_table(soup, contexts)
        item = table.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:InterestIncomeExpenseNonoperatingNet",
                "contextref": set(contexts),
            },
        )
        row = item.find_parent("tr")
        if defect in {"untagged_interest", "untagged_other"}:
            if defect == "untagged_other":
                row.find("td").string = "Other income"
            for fact in row.find_all("ix:nonfraction"):
                fact.unwrap()
        elif defect == "offsetting_untagged":
            added = deepcopy(row)
            added.find("td").string = "Interest expense"
            for fact in added.find_all("ix:nonfraction"):
                fact.unwrap()
            row.insert_after(added)
            added2 = deepcopy(added)
            added2.find("td").string = "Other income"
            added.insert_after(added2)
        elif defect == "operating_interest":
            table.find(
                "ix:nonfraction",
                attrs={"name": "us-gaap:OperatingIncomeLoss", "contextref": set(contexts)},
            ).find_parent("tr").insert_before(row.extract())
        elif defect == "opaque_other":
            item["name"] = "us-gaap:OtherNonoperatingIncomeExpense"
            row.find("td").string = "Other income, net"
        elif defect == "paid_interest":
            paid = soup.find(
                "ix:nonfraction",
                attrs={"name": "us-gaap:InterestPaid", "contextref": set(contexts)},
            )
            paid["format"] = "ixt:num-dot-decimal"
            paid.string = "1"
        elif defect == "revolver":
            borrowed = deepcopy(item)
            borrowed["name"] = "us-gaap:LongTermLineOfCredit"
            table.append(borrowed)
        elif defect == "expense_note":
            soup.body.append(
                BeautifulSoup("<p>Interest expense was $5 million.</p>", "html.parser")
            )
        elif defect == "missing_attribution":
            for text in soup.find_all(
                string=lambda text: (
                    text
                    and "primarily attributable to yields on money market fund investments" in text
                )
            ):
                text.replace_with(
                    str(text).replace(
                        "primarily attributable to yields on money market fund investments",
                        "attributable to an unidentified source",
                    )
                )
        elif defect == "cash_interest_removal":
            cf = soup.find(
                "ix:nonfraction",
                attrs={
                    "name": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                    "contextref": set(contexts),
                },
            ).find_parent("table")
            cf.find(
                "ix:nonfraction",
                attrs={
                    "name": "us-gaap:DepreciationDepletionAndAmortization",
                    "contextref": set(contexts),
                },
            ).find_parent("tr").find("td").string = "Interest income removed from operating cash"
        elif defect == "crossfoot":
            item.string = "1"
        elif defect == "namespace":
            item["xmlns:us-gaap"] = "urn:forged"
        elif defect == "currency":
            item["unitref"] = "shares"
        elif defect == "missing_cfo":
            soup.find(
                "ix:nonfraction",
                attrs={
                    "name": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                    "contextref": set(contexts),
                },
            ).find_parent("table").decompose()
        elif defect == "duplicate_context":
            context = soup.find("xbrli:context", attrs={"id": str(item["contextref"])})
            context.insert_after(deepcopy(context))
        else:
            table.insert_after(deepcopy(table))
        try:
            inventory[name] = primary_treasury_period(soup, period, FIXTURE["issuer"])
        except ValueError:
            return
        finally:
            soup.decompose()
    with pytest.raises(ValueError, match="treasury"):
        primary_treasury_assessment(inventory)


def _no_income_soup():
    def row(concept, label, value):
        return (
            f'<tr><td>{label}</td><td><ix:nonfraction name="us-gaap:{concept}" '
            f'contextref="annual" unitref="usd" decimals="0">{value}'
            "</ix:nonfraction></td></tr>"
        )

    income = "".join(
        row(*args)
        for args in [
            ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenue", 100),
            ("CostsAndExpenses", "Costs and expenses", 50),
            ("OperatingIncomeLoss", "Operating income", 50),
            (
                "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                "Income before income taxes",
                50,
            ),
            ("IncomeTaxExpenseBenefit", "Income taxes", 10),
            ("NetIncomeLoss", "Net income", 40),
        ]
    )
    cash = "".join(
        row(*args)
        for args in [
            ("NetIncomeLoss", "Net income", 40),
            ("DepreciationDepletionAndAmortization", "Depreciation", 10),
            (
                "NetCashProvidedByUsedInOperatingActivities",
                "Net cash provided by operating activities",
                50,
            ),
        ]
    )
    return BeautifulSoup(
        '<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" '
        'xmlns:us-gaap="http://fasb.org/us-gaap/2026" '
        'xmlns:xbrli="http://www.xbrl.org/2003/instance" '
        'xmlns:iso4217="http://www.xbrl.org/2003/iso4217"><body>'
        '<xbrli:context id="annual"><xbrli:entity>'
        '<xbrli:identifier scheme="http://www.sec.gov/CIK">0001720116</xbrli:identifier>'
        "</xbrli:entity><xbrli:period><xbrli:startdate>2025-01-01</xbrli:startdate>"
        "<xbrli:enddate>2025-12-31</xbrli:enddate></xbrli:period></xbrli:context>"
        '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
        f"<table>{income}</table><table>{cash}</table></body></html>",
        "lxml",
    )


def test_complete_control_absence_is_not_a_reported_financial_zero():
    soup = _no_income_soup()
    period = primary_treasury_period(
        soup, {"start": "2025-01-01", "end": "2025-12-31", "value": "50"}, FIXTURE["issuer"]
    )
    result = primary_treasury_assessment({"annual": period})
    assert result["status"] == "not_identified" and "value" not in result
    assert "not a reported zero" in result["limitation"]


@pytest.mark.parametrize("shape", ["header_label", "single_numeric_cell", "blank_label", "signed"])
def test_offsetting_unbound_money_rows_cannot_hide_behind_header_cells(shape):
    soup = _no_income_soup()
    pretax = soup.find(
        "ix:nonfraction",
        attrs={
            "name": "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxes"
            "ExtraordinaryItemsNoncontrollingInterest"
        },
    ).find_parent("tr")
    for label in ("Other income", "Interest expense"):
        cells = (
            f"<th>{label}</th><td>100</td>"
            if shape == "header_label"
            else "<td>100</td>"
            if shape == "single_numeric_cell"
            else "<th></th><td>100</td>"
        )
        if shape == "signed":
            cells = f"<th>{label}</th><td>−100</td>"
        pretax.insert_before(BeautifulSoup(f"<tr>{cells}</tr>", "html.parser").tr)
    with pytest.raises(ValueError, match="unbound numeric"):
        primary_treasury_period(
            soup, {"start": "2025-01-01", "end": "2025-12-31", "value": "50"}, FIXTURE["issuer"]
        )
