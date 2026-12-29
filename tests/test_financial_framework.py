import gzip
import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest

from quant_research.processing.companyfacts.facts import financial_reporting_framework
from quant_research.processing.companyfacts.normalization import normalize_companyfacts

CUTOFF = datetime(2026, 10, 13, 8, tzinfo=UTC)


def authentic_facts():
    return json.loads(
        gzip.decompress(
            (
                Path(__file__).parent / "fixtures/companyfacts/PBR-mixed-framework.json.gz"
            ).read_bytes()
        )
    )


def test_actual_framework_follows_current_period_not_legacy_namespace():
    facts = authentic_facts()
    result = financial_reporting_framework(facts, CUTOFF)
    assert result["framework"] == "ifrs-full"
    assert result["status"] == "selected"
    assert {r["end"] for rows in result["anchors"]["ifrs-full"].values() for r in rows} == {
        "2025-06-30"
    }
    normalized = normalize_companyfacts(facts, CUTOFF)
    assert normalized["financial_reporting_framework"] == result
    assert normalized["cash"]["value"] == "6996000000"
    assert normalized["cash"]["concept"] == "ifrs-full:CashAndCashEquivalents"
    assert not any(
        isinstance(row, dict) and str(row.get("accession", "")).startswith("0001292814-11-")
        for row in normalized.values()
    )


@pytest.mark.parametrize("defect", ["tie", "cross", "missing", "unit", "future", "malformed"])
def test_mixed_framework_without_coherent_authority_holds(defect):
    facts = deepcopy(authentic_facts())
    family = facts["facts"]["ifrs-full"]
    names = ("CashAndCashEquivalents", "CashFlowsFromUsedInOperatingActivities", "ProfitLoss")
    if defect == "missing":
        family.pop("ProfitLoss")
    else:
        for name in names if defect in {"tie", "future", "malformed"} else names[:1]:
            for unit, rows in list(family[name]["units"].items()):
                if defect == "unit":
                    family[name]["units"]["EUR"] = family[name]["units"].pop(unit)
                for row in rows:
                    if defect in {"tie", "cross"}:
                        row["end"] = "2011-09-30" if defect == "tie" else "2010-09-30"
                        if row.get("start"):
                            row["start"] = row["end"][:4] + "-01-01"
                    elif defect == "future":
                        row["filed"] = "2027-01-01"
                    elif defect == "malformed":
                        row["val"] = "NaN"
    receipt = financial_reporting_framework(facts, CUTOFF)
    assert receipt["status"] == "unresolved"
    assert receipt["framework"] is None
    assert set(normalize_companyfacts(facts, CUTOFF)) == {"financial_reporting_framework"}


def test_single_family_keeps_existing_selection_without_cross_family_fallback():
    facts = authentic_facts()
    facts["facts"].pop("us-gaap")
    assert financial_reporting_framework(facts, CUTOFF)["framework"] == "ifrs-full"
    assert (
        financial_reporting_framework({"facts": {"us-gaap": {"x": {}}}}, CUTOFF)["framework"]
        == "us-gaap"
    )


@pytest.mark.parametrize("defect", ["bad_date", "units_none", "unknown_currency", "rows_none"])
def test_malformed_anchor_shape_and_unknown_currency_hold(defect):
    facts = authentic_facts()
    family = facts["facts"]["ifrs-full"]
    for name in ("CashAndCashEquivalents", "CashFlowsFromUsedInOperatingActivities", "ProfitLoss"):
        if defect == "units_none":
            family[name]["units"] = None
        elif defect == "unknown_currency":
            family[name]["units"] = {"ZZZ": family[name]["units"]["USD"]}
        elif defect == "rows_none":
            family[name]["units"] = {"USD": None}
        else:
            for rows in family[name]["units"].values():
                for row in rows:
                    row["end"] = "2025-99-31"
    assert financial_reporting_framework(facts, CUTOFF)["status"] == "unresolved"
    assert set(normalize_companyfacts(facts, CUTOFF)) == {"financial_reporting_framework"}
