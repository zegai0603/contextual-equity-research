"""Authentic stale taxonomy regressions; controlled variants never splice flow aliases."""

import gzip
import json
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.adapters.sec import issuer_filing_manifest
from quant_research.db.models import Security
from quant_research.processing.companyfacts.facts import XBRL_METRICS, _latest_ltm_fact
from quant_research.processing.companyfacts.normalization import (
    normalize_companyfacts,
    primary_financial_reconciliation_accessions,
)
from quant_research.services.fundamentals import _apply_market_cap

FIXTURES = Path(__file__).parent / "fixtures" / "obsolete_financial_sources"
OLD_TER = "0001193125-14-077218"
OLD_PCTY = {"0001104659-16-139345", "0001558370-17-003657"}
OLD_CVNA = "0001690820-20-000052"


def test_current_ifrs_acquisition_excludes_legacy_us_gaap_dependencies():
    facts = json.loads(
        gzip.decompress((FIXTURES.parent / "companyfacts/PBR-mixed-framework.json.gz").read_bytes())
    )
    cutoff = datetime(2026, 10, 13, tzinfo=UTC)
    required = primary_financial_reconciliation_accessions(facts, cutoff)
    family = facts["facts"]["ifrs-full"]
    current = {
        row["accn"]
        for concept in (
            "CashAndCashEquivalents",
            "CashFlowsFromUsedInOperatingActivities",
            "ProfitLoss",
        )
        for rows in family[concept]["units"].values()
        for row in rows
        if row["end"] in {"2024-12-31", "2025-06-30"}
    }
    assert required
    assert required <= current
    assert any(
        row["accn"] in required and row.get("start") == "2024-01-01"
        for rows in family["CashFlowsFromUsedInOperatingActivities"]["units"].values()
        for row in rows
    )
    for concept in (
        "CashAndCashEquivalents",
        "CashFlowsFromUsedInOperatingActivities",
        "ProfitLoss",
    ):
        rows = family[concept]["units"]["USD"]
        future = deepcopy(max(rows, key=lambda row: row["end"]))
        future.update(end="2027-06-30", filed="2026-10-01", accn="0001292814-26-999999")
        if future.get("start"):
            future["start"] = "2027-01-01"
        rows.append(future)
    assert primary_financial_reconciliation_accessions(facts, cutoff) == required
    family.pop("ProfitLoss")
    assert primary_financial_reconciliation_accessions(facts, cutoff) == set()


def _source(ticker):
    source = json.loads((FIXTURES / f"{ticker}-source.json").read_text())
    raw = gzip.decompress((FIXTURES / f"{ticker}-companyfacts.json.gz").read_bytes())
    assert sha256(raw).hexdigest() == source["sha256"]
    return json.loads(raw), datetime.fromisoformat(source["cutoff"])


def test_authentic_visa_obsolete_shares_are_neither_required_nor_a_current_denominator():
    facts, cutoff = _source("V")
    assert primary_financial_reconciliation_accessions(facts, cutoff) == {
        "0001403161-25-000089",
        "0001403161-26-000079",
    }
    metrics = normalize_companyfacts(facts, cutoff)
    assert "current_shares" not in metrics
    assert "weighted_average_diluted_shares" not in metrics
    assert metrics["current_capital_reconciliation"]["status"] == "reconciliation_required"
    assert metrics["current_capital_reconciliation"]["anchors"]["current_shares"] == {}
    security = Security(eligibility_price=Decimal("1"), eligibility_price_as_of=cutoff)
    assert _apply_market_cap(security, metrics, cutoff) is None
    assert security.market_cap is None
    assert metrics["operating_cash_flow_ltm"]["value"] == "22756000000"


def test_authentic_visa_then_current_denominator_retains_its_historical_source():
    facts, _ = _source("V")
    cutoff = datetime(2010, 2, 4, tzinfo=UTC)
    assert "0001193125-10-020834" in primary_financial_reconciliation_accessions(facts, cutoff)
    metrics = normalize_companyfacts(facts, cutoff)
    assert metrics["current_shares"]["value"] == "469280842"
    assert metrics["current_shares"]["end"] == "2010-01-27"


def test_authentic_pcty_current_annual_supersedes_discontinued_2017_ltm():
    facts, cutoff = _source("PCTY")
    assert _latest_ltm_fact(facts, XBRL_METRICS["operating_cash_flow"], cutoff) is None
    metrics = normalize_companyfacts(facts, cutoff)
    assert "operating_cash_flow_ltm" not in metrics
    assert metrics["operating_cash_flow"]["value"] == "533252000"
    assert metrics["operating_cash_flow"]["end"] == "2026-06-30"
    required = primary_financial_reconciliation_accessions(facts, cutoff)
    assert not required & OLD_PCTY
    assert "0001591698-26-000069" in required


def test_authentic_ter_2013_productive_tag_is_outside_all_selected_cash_periods():
    facts, cutoff = _source("TER")
    metrics = normalize_companyfacts(facts, cutoff)
    assert metrics["operating_cash_flow_ltm"]["value"] == "1064951000"
    assert metrics["capital_expenditure_ppe_ltm"]["value"] == "265019000"
    required = primary_financial_reconciliation_accessions(facts, cutoff)
    assert OLD_TER not in required
    assert {"0001193125-26-059002", "0001193125-26-327715"} <= required


def test_authentic_cpb_long_obsolete_productive_period_is_not_a_current_dependency():
    facts, cutoff = _source("CPB")
    assert primary_financial_reconciliation_accessions(facts, cutoff) == {"0000016732-26-000026"}
    metrics = normalize_companyfacts(facts, cutoff)
    assert metrics["operating_cash_flow"]["value"] == "1039000000"
    assert metrics["operating_cash_flow"]["start"] == "2025-08-04"
    assert metrics["capital_expenditure_ppe"]["value"] == "361000000"
    assert metrics["parent_common_earnings"]["status"] == "unsupported"


@pytest.mark.parametrize(
    "shape", ["touching", "overlap", "future", "missing", "backward", "unit", "naive"]
)
def test_long_productive_period_still_requires_proven_obsolescence(shape):
    facts, cutoff = _source("CPB")
    productive = facts["facts"]["us-gaap"]["PaymentsToAcquireProductiveAssets"]
    old = deepcopy(productive["units"]["USD"][-1])
    old.update(start="2011-06-27", end="2012-07-29", accn="0000016732-12-000024")
    productive["units"] = {"USD": [old]}
    if shape == "touching":
        old.update(start="2024-01-01", end="2025-08-04")
    elif shape == "overlap":
        old.update(start="2024-01-01", end="2026-08-02")
    elif shape == "future":
        old.update(start="2024-01-01", end="2030-08-02")
    elif shape == "missing":
        old.pop("start")
    elif shape == "backward":
        old["start"] = "2013-01-01"
    elif shape == "unit":
        productive["units"] = {"EUR": [old]}
    else:
        cutoff = cutoff.replace(tzinfo=None)
    assert "0000016732-12-000024" in primary_financial_reconciliation_accessions(facts, cutoff)


def test_authentic_cvna_obsolete_lease_dependency_does_not_clear_current_claim():
    facts, cutoff = _source("CVNA")
    required = primary_financial_reconciliation_accessions(facts, cutoff)
    assert required == {"0001690820-26-000009", "0001690820-26-000055"}
    # No primary body is supplied: present current claims must remain unresolved.
    coverage = normalize_companyfacts(facts, cutoff)["finance_lease_claim_coverage"]
    assert coverage["status"] == "primary_reconciliation_required"
    assert coverage["observations"]["total"]["value"] == "118000000"
    assert coverage["observations"]["total"]["end"] == "2026-06-30"


@pytest.mark.parametrize(
    ("clock", "reader_end", "retained"),
    [
        ("2026-10-13T01:00:00+08:00", "2026-10-13", True),
        ("2026-10-11T18:00:00-08:00", "2026-10-12", False),
    ],
)
def test_obsolete_lease_reader_cutoff_uses_utc_date(clock, reader_end, retained):
    point = {
        "val": 100,
        "end": reader_end,
        "filed": "2026-10-10",
        "form": "10-K",
        "accn": "0001690820-26-000009",
    }
    facts = {
        "facts": {
            "us-gaap": {
                "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [point]}},
                "NetCashProvidedByUsedInOperatingActivities": {
                    "units": {"USD": [point | {"start": "2025-10-14"}]}
                },
                "FinanceLeaseLiabilityCurrent": {
                    "units": {"USD": [point | {"end": "2019-12-31", "accn": OLD_CVNA}]}
                },
            }
        }
    }
    required = primary_financial_reconciliation_accessions(facts, datetime.fromisoformat(clock))
    assert (OLD_CVNA in required) is retained


@pytest.mark.parametrize(
    "shape",
    [
        "annual_period",
        "current_period",
        "older_debt_period",
        "no_annual",
        "bad_annual",
        "future_annual",
        "no_cash",
        "bad_cash",
        "future_cash",
        "bad_lease",
        "future_lease",
        "duration_lease",
        "foreign_lease",
        "bad_debt",
        "future_debt",
    ],
)
def test_lease_source_stays_required_without_proven_obsolete_reader_scope(shape):
    facts, cutoff = _source("CVNA")
    gaap = facts["facts"]["us-gaap"]
    lease = deepcopy(gaap["FinanceLeaseLiabilityCurrent"]["units"]["USD"][-1])
    lease.update(accn=OLD_CVNA, end="2019-12-31", form="10-K", filed="2020-02-26")
    lease.pop("start", None)
    gaap["FinanceLeaseLiabilityCurrent"]["units"] = {"USD": [lease]}
    if shape == "annual_period":
        lease["end"] = "2025-12-31"
    elif shape == "current_period":
        lease["end"] = "2026-06-30"
    elif shape in {"older_debt_period", "bad_debt", "future_debt"}:
        gaap["LongTermDebt"] = {
            "units": {
                "USD": [
                    lease
                    | {
                        "end": {
                            "older_debt_period": "2018-12-31",
                            "bad_debt": "bad",
                            "future_debt": "2030-12-31",
                        }[shape],
                    }
                ]
            }
        }
    elif shape in {"no_annual", "bad_annual", "future_annual"}:
        for concept in XBRL_METRICS["operating_cash_flow"]:
            source = gaap.get(concept, {}).get("units", {}).get("USD", [])
            if shape == "no_annual":
                gaap.pop(concept, None)
            else:
                for row in source:
                    row.update(
                        start="2030-01-01", end="2030-12-31"
                    ) if shape == "future_annual" else row.update(start="bad")
    elif shape in {"no_cash", "bad_cash", "future_cash"}:
        for concept in (*XBRL_METRICS["cash"], "Cash"):
            if shape == "no_cash":
                gaap.pop(concept, None)
            else:
                for row in gaap.get(concept, {}).get("units", {}).get("USD", []):
                    row["end"] = "bad" if shape == "bad_cash" else "2030-12-31"
    elif shape == "bad_lease":
        lease["end"] = "bad"
    elif shape == "future_lease":
        lease["end"] = "2030-12-31"
    elif shape == "duration_lease":
        lease["start"] = "2019-01-01"
    elif shape == "foreign_lease":
        gaap["FinanceLeaseLiabilityCurrent"]["units"] = {"EUR": [lease]}
    try:
        required = primary_financial_reconciliation_accessions(facts, cutoff)
    except ValueError:
        assert shape in {"bad_annual", "bad_cash", "bad_lease", "bad_debt"}
        return  # Invalid source dates may fail closed before dependency selection.
    if shape in {"no_cash", "bad_cash"}:
        # No usable cash period cannot create a fabricated current lease resolution.
        assert "cash" not in normalize_companyfacts(facts, cutoff)
    elif shape == "current_period":
        assert "0001690820-26-000055" in required
    else:
        assert OLD_CVNA in required


def _alias_facts(value=100, annual_end="2026-06-30", filed="2026-08-01"):
    annual = {
        "val": value,
        "start": "2025-07-01",
        "end": annual_end,
        "filed": filed,
        "form": "10-K",
        "fp": "FY",
        "accn": "new-annual",
    }
    old = {
        "val": 10,
        "start": "2025-01-01",
        "end": "2025-12-31",
        "filed": "2026-02-01",
        "form": "10-K",
        "fp": "FY",
        "accn": "old-annual",
    }
    prior = old | {
        "val": 4,
        "end": "2025-06-30",
        "filed": "2026-07-01",
        "form": "10-Q",
        "fp": "Q2",
        "accn": "old-series-quarter",
    }
    current = prior | {"val": 6, "start": "2026-01-01", "end": "2026-06-30"}
    return {
        "facts": {
            "us-gaap": {
                "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [annual]}},
                "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations": {
                    "units": {"USD": [old, prior, current]}
                },
            }
        }
    }


@pytest.mark.parametrize("value", [1, 1000000])
@pytest.mark.parametrize("same_end", [False, True])
def test_annual_floor_uses_period_not_value_or_alias_preference(value, same_end):
    facts = _alias_facts(value)
    if not same_end:
        annual = facts["facts"]["us-gaap"]["NetCashProvidedByUsedInOperatingActivities"]["units"][
            "USD"
        ][0]
        annual.update(start="2025-08-01", end="2026-07-31")
    assert (
        _latest_ltm_fact(
            facts, XBRL_METRICS["operating_cash_flow"], datetime(2026, 10, 12, tzinfo=UTC)
        )
        is None
    )


@pytest.mark.parametrize("kind", ["older_annual", "future_filed"])
def test_valid_later_single_alias_ltm_survives_new_annual_floor(kind):
    facts = _alias_facts()
    annual = facts["facts"]["us-gaap"]["NetCashProvidedByUsedInOperatingActivities"]["units"][
        "USD"
    ][0]
    if kind == "older_annual":
        annual.update(start="2025-01-01", end="2025-12-31")
    else:
        annual["filed"] = "2026-10-13"
    value = _latest_ltm_fact(
        facts, XBRL_METRICS["operating_cash_flow"], datetime(2026, 10, 12, tzinfo=UTC)
    )
    assert value["value"] == "12"
    assert len({x["concept"] for x in value["components"].values()}) == 1


@pytest.mark.parametrize(
    "shape",
    [
        "touching",
        "overlap",
        "unknown_ocf",
        "missing_start",
        "backward",
        "foreign_unit",
        "future_period",
        "bad_ocf",
        "future_ocf",
    ],
)
def test_productive_dependency_is_retained_unless_period_is_proven_obsolete(shape):
    facts, cutoff = _source("TER")
    facts = deepcopy(facts)
    productive = facts["facts"]["us-gaap"]["PaymentsToAcquireProductiveAssets"]
    old = deepcopy(productive["units"]["USD"][-1])
    old.update(start="2013-01-01", end="2013-12-31", accn=OLD_TER)
    productive["units"] = {"USD": [old]}
    if shape == "touching":
        old.update(start="2024-01-01", end="2025-01-01")
    elif shape == "overlap":
        old.update(start="2025-01-01", end="2025-12-31")
    elif shape == "unknown_ocf":
        for concept in XBRL_METRICS["operating_cash_flow"]:
            facts["facts"]["us-gaap"].pop(concept, None)
    elif shape == "missing_start":
        old.pop("start")
    elif shape == "backward":
        old["start"] = "2014-01-01"
    elif shape == "foreign_unit":
        productive["units"] = {"EUR": [old]}
    elif shape == "future_period":
        old.update(start="2026-01-01", end="2026-12-31")
    else:
        for concept in XBRL_METRICS["operating_cash_flow"]:
            for row in facts["facts"]["us-gaap"].get(concept, {}).get("units", {}).get("USD", []):
                if shape == "future_ocf":
                    for key in ("start", "end"):
                        row[key] = row[key].replace(row[key][:4], str(int(row[key][:4]) + 5), 1)
                else:
                    row["start"] = row["end"]  # No selected annual or complete LTM authority.
    required = primary_financial_reconciliation_accessions(facts, cutoff)
    assert OLD_TER in required
    manifest = issuer_filing_manifest(
        {
            "cik": 97210,
            "filings": {
                "recent": {
                    "accessionNumber": ["0001193125-26-327715"],
                    "form": ["10-Q"],
                    "acceptanceDateTime": ["2026-07-31T12:00:00Z"],
                    "primaryDocument": ["quarter.htm"],
                }
            },
        },
        "97210",
        cutoff,
        required_accessions=frozenset({OLD_TER}),
    )
    assert not manifest.metadata_complete
    assert OLD_TER in manifest.incomplete_reason


def test_authentic_unh_old_8k_capex_is_not_a_current_source_dependency():
    facts, cutoff = _source("UNH")
    assert primary_financial_reconciliation_accessions(facts, cutoff) == {
        "0000731766-26-000062",
        "0000731766-26-000197",
    }
    metrics = normalize_companyfacts(facts, cutoff)
    assert metrics["operating_cash_flow_ltm"]["value"] == "27017000000"
    assert metrics["capital_expenditure_ppe_ltm"]["value"] == "3400000000"
    assert metrics["parent_common_earnings"]["status"] == "unsupported"
    assert metrics["noncontrolling_ownership"]["current_period_reconciled"] is False


@pytest.mark.parametrize("end", ["2025-01-01", "2025-06-30", "2030-12-31"])
def test_8k_capex_touching_current_period_or_future_remains_required(end):
    facts, cutoff = _source("UNH")
    source = facts["facts"]["us-gaap"]["PaymentsToAcquireProductiveAssets"]
    old = deepcopy(source["units"]["USD"][-1])
    old.update(
        start=str(int(end[:4]) - 1) + end[4:], end=end, accn="0001193125-11-147792", form="8-K"
    )
    source["units"] = {"USD": [old]}
    assert "0001193125-11-147792" in primary_financial_reconciliation_accessions(facts, cutoff)
