"""Old common-income acquisition never substitutes consolidated income for parent earnings."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest

from quant_research.processing.companyfacts.cash_presentation import _PRIMARY_CASH_CONCEPTS
from quant_research.processing.companyfacts.facts import XBRL_METRICS
from quant_research.processing.companyfacts.normalization import (
    normalize_companyfacts,
    primary_financial_reconciliation_accessions,
)
from tests.test_obsolete_financial_sources import _source

OLD = {"0001141391-14-000003", "0001141391-14-000017"}
CURRENT = {"0001141391-26-000013", "0001141391-26-000083"}


def test_authentic_ma_old_common_income_sources_cannot_clear_current_ownership():
    facts, cutoff = _source("MA")
    assert primary_financial_reconciliation_accessions(facts, cutoff) == CURRENT
    metrics = normalize_companyfacts(facts, cutoff)
    ownership = metrics["noncontrolling_ownership"]
    assert ownership["status"] == "reported_interests"
    assert ownership["observations"]["noncontrolling_interest_book_equity"]["value"] == "-5000000"
    assert ownership["income_attribution_observations"][0]["value"] == "14000000"
    assert ownership["current_period_reconciled"] is False
    assert metrics["parent_common_earnings"]["status"] == "unsupported"


@pytest.mark.parametrize(
    "damage",
    [
        "missing_ocf",
        "missing_income",
        "continuing_ocf",
        "income_wrong_form",
        "income_future",
        "ocf_future",
        "income_wrong_unit",
        "missing_cash",
        "cash_future",
        "naive_cutoff",
    ],
)
def test_unknown_current_reader_scope_retains_common_income_dependency(damage):
    facts, cutoff = _source("MA")
    facts = deepcopy(facts)
    concepts = facts["facts"]["us-gaap"]
    if damage == "missing_ocf":
        for name in XBRL_METRICS["operating_cash_flow"]:
            concepts.pop(name, None)
    elif damage == "missing_income":
        concepts.pop("ProfitLoss")
    elif damage == "continuing_ocf":
        concepts["NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"] = concepts.pop(
            "NetCashProvidedByUsedInOperatingActivities"
        )
    elif damage == "income_wrong_form":
        for row in concepts["ProfitLoss"]["units"]["USD"]:
            row["form"] = "8-K"
    elif damage in {"income_future", "ocf_future"}:
        selected = (
            "ProfitLoss"
            if damage == "income_future"
            else "NetCashProvidedByUsedInOperatingActivities"
        )
        for row in concepts[selected]["units"]["USD"]:
            for key in ("start", "end"):
                row[key] = str(int(row[key][:4]) + 20) + row[key][4:]
    elif damage == "income_wrong_unit":
        concepts["ProfitLoss"]["units"] = {"EUR": concepts["ProfitLoss"]["units"]["USD"]}
    elif damage == "missing_cash":
        for name in (*XBRL_METRICS["cash"], *_PRIMARY_CASH_CONCEPTS):
            concepts.pop(name, None)
    elif damage == "cash_future":
        for row in concepts["CashAndCashEquivalentsAtCarryingValue"]["units"]["USD"]:
            row["end"] = "2046-06-30"
    else:
        cutoff = cutoff.replace(tzinfo=None)
    assert primary_financial_reconciliation_accessions(facts, cutoff) >= OLD


@pytest.mark.parametrize("end", ["2025-01-01", "2025-06-30", "2025-12-31"])
def test_touching_or_actual_annual_common_income_operand_stays_required(end):
    facts, cutoff = _source("MA")
    facts = deepcopy(facts)
    facts["facts"]["us-gaap"]["NetIncomeLoss"] = {
        "units": {
            "USD": [
                {
                    "val": 10,
                    "start": "2024-01-02",
                    "end": end,
                    "filed": "2026-02-01",
                    "form": "10-K",
                    "fp": "FY",
                    "accn": "required-common-annual",
                }
            ]
        }
    }
    # Use a valid <=380-day annual duration for every source boundary.
    row = facts["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"][0]
    if end != "2025-01-01":
        row["start"] = "2025-01-01" if end == "2025-12-31" else "2024-07-01"
    assert "required-common-annual" in primary_financial_reconciliation_accessions(facts, cutoff)


def test_current_common_numerator_source_is_not_replaced_by_consolidated_income():
    facts, cutoff = _source("MA")
    facts = deepcopy(facts)
    rows = deepcopy(facts["facts"]["us-gaap"]["ProfitLoss"]["units"]["USD"])
    for row in rows:
        row["accn"] = "current-common-original"
    facts["facts"]["us-gaap"]["NetIncomeLossAvailableToCommonStockholdersBasic"] = {
        "units": {"USD": rows}
    }
    assert "current-common-original" in primary_financial_reconciliation_accessions(facts, cutoff)


def test_older_annual_common_income_remains_required_inside_actual_current_ltm():
    facts, cutoff = _source("MA")
    facts = deepcopy(facts)
    rows = [
        {
            "val": 10,
            "start": "2025-01-01",
            "end": "2025-12-31",
            "filed": "2026-02-11",
            "form": "10-K",
            "fp": "FY",
            "accn": "common-annual-operand",
        },
        {
            "val": 6,
            "start": "2026-01-01",
            "end": "2026-06-30",
            "filed": "2026-07-30",
            "form": "10-Q",
            "fp": "Q2",
            "accn": "common-current-operand",
        },
        {
            "val": 4,
            "start": "2025-01-01",
            "end": "2025-06-30",
            "filed": "2026-07-30",
            "form": "10-Q",
            "fp": "Q2",
            "accn": "common-current-operand",
        },
    ]
    facts["facts"]["us-gaap"]["NetIncomeLossAvailableToCommonStockholdersBasic"] = {
        "units": {"USD": rows}
    }
    assert {row["accn"] for row in rows} <= primary_financial_reconciliation_accessions(
        facts, cutoff
    )


def test_non_utc_cutoff_cannot_hide_a_future_current_period():
    facts, _ = _source("MA")
    facts = deepcopy(facts)
    for row in facts["facts"]["us-gaap"]["CashAndCashEquivalentsAtCarryingValue"]["units"]["USD"]:
        row["end"] = "2026-10-13"
    assert (
        primary_financial_reconciliation_accessions(
            facts,
            datetime(2026, 10, 12, 17, tzinfo=UTC).astimezone(
                datetime.fromisoformat("2026-10-13T01:00:00+08:00").tzinfo
            ),
        )
        >= OLD
    )


def test_authentic_vrsn_proxy_period_removes_only_obsolete_acquisition():
    facts, cutoff = _source("VRSN")
    assert primary_financial_reconciliation_accessions(facts, cutoff) == {
        "0001014473-26-000006",
        "0001014473-26-000028",
    }
    metrics = normalize_companyfacts(facts, cutoff)
    assert metrics["parent_common_earnings"]["status"] == "unsupported"
    assert metrics["noncontrolling_ownership"]["current_period_reconciled"] is False
    assert metrics["operating_cash_flow_ltm"]["value"] == "1101300000"


@pytest.mark.parametrize("damage", ["old", "overlap", "missing_start", "future", "wrong_unit"])
def test_proxy_period_cannot_hide_common_income_without_obsolescence_proof(damage):
    facts, cutoff = _source("VRSN")
    gaap = facts["facts"]["us-gaap"]
    row = {
        "val": 825700000,
        "start": "2025-01-01",
        "end": "2025-12-31",
        "filed": "2026-04-10",
        "form": "DEF 14A",
        "accn": "selected-proxy",
    }
    if damage == "old":
        row.update(start="2011-01-01", end="2011-12-31")
    elif damage == "overlap":
        row.update(start="2012-01-01", end="2012-12-31")
    elif damage == "missing_start":
        row.pop("start")
    elif damage == "future":
        row.update(start="2030-01-01", end="2030-12-31")
    for name in XBRL_METRICS["net_income"]:
        gaap.pop(name, None)
    gaap["ProfitLoss"] = {"units": {"EUR" if damage == "wrong_unit" else "USD": [row]}}
    gaap["NetIncomeLoss"] = {
        "units": {
            "USD": [
                {
                    "val": 1,
                    "start": "2012-01-01",
                    "end": "2012-12-31",
                    "filed": "2013-02-15",
                    "form": "10-K",
                    "fp": "FY",
                    "accn": "0001014473-13-000006",
                }
            ]
        }
    }
    assert "0001014473-13-000006" in primary_financial_reconciliation_accessions(facts, cutoff)
