import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from quant_research.processing.companyfacts.normalization import normalize_companyfacts


@pytest.fixture
def registered_alias_facts() -> dict[str, Any]:
    facts: dict[str, Any] = json.loads(
        (Path(__file__).parent / "fixtures/companyfacts/FLEX-ltm-sbc-alias.json").read_text()
    )
    return facts


def test_companyfacts_uses_complete_registered_ltm_alias(
    registered_alias_facts: dict[str, Any],
) -> None:
    metrics = normalize_companyfacts(registered_alias_facts, datetime(2026, 10, 7, tzinfo=UTC))
    sbc = metrics["stock_based_compensation_ltm"]
    assert sbc["value"] == "159000000"
    assert sbc["start"] == "2025-06-28"
    assert sbc["end"] == metrics["operating_cash_flow_ltm"]["end"] == "2026-06-26"
    assert sbc["currency"] == "USD"
    assert {item["concept"] for item in sbc["components"].values()} == {
        "AllocatedShareBasedCompensationExpense"
    }
    assert sbc["components"]["annual"]["accession"] == "0000866374-26-000012"
    assert sbc["components"]["current_ytd"]["accession"] == "0000866374-26-000030"
    assert sbc["components"]["prior_ytd"]["accession"] == "0000866374-26-000030"


def test_companyfacts_prefers_complete_same_period_primary_alias(
    registered_alias_facts: dict[str, Any],
) -> None:
    facts = registered_alias_facts["facts"]["us-gaap"]
    facts["ShareBasedCompensation"]["units"]["USD"].extend(
        dict(row)
        for row in facts["AllocatedShareBasedCompensationExpense"]["units"]["USD"]
        if row["form"] == "10-Q"
    )
    sbc = normalize_companyfacts(registered_alias_facts, datetime(2026, 10, 7, tzinfo=UTC))[
        "stock_based_compensation_ltm"
    ]
    assert sbc["value"] == "159000000"
    assert {item["concept"] for item in sbc["components"].values()} == {"ShareBasedCompensation"}


@pytest.mark.parametrize("invalid", ["missing_annual", "currency", "accession", "period", "future"])
def test_companyfacts_ltm_alias_preserves_component_contract(
    registered_alias_facts: dict[str, Any], invalid: str
) -> None:
    units = registered_alias_facts["facts"]["us-gaap"]["AllocatedShareBasedCompensationExpense"][
        "units"
    ]
    rows = units["USD"]
    quarters = [row for row in rows if row["form"] == "10-Q"]
    if invalid == "missing_annual":
        units["USD"] = quarters  # Another alias's annual fact cannot fill this gap.
    elif invalid == "currency":
        units["USD"] = [row for row in rows if row["form"] != "10-Q"]
        units["EUR"] = quarters
    elif invalid == "accession":
        for row in quarters:
            if row["start"] == "2025-04-01":
                row["accn"] = "different-filing"
    elif invalid == "period":
        for row in quarters:
            if row["start"] == "2026-04-01":
                row["start"] = "2026-05-01"
    else:
        for row in quarters:
            row["filed"] = "2026-10-08"
    assert "stock_based_compensation_ltm" not in normalize_companyfacts(
        registered_alias_facts, datetime(2026, 10, 7, tzinfo=UTC)
    )


def test_companyfacts_drops_stale_complete_registered_alias(
    registered_alias_facts: dict[str, Any],
) -> None:
    for row in registered_alias_facts["facts"]["us-gaap"]["AllocatedShareBasedCompensationExpense"][
        "units"
    ]["USD"]:
        for field in ("start", "end", "filed"):
            row[field] = row[field].replace("2025", "2024").replace("2026", "2025")
    assert "stock_based_compensation_ltm" not in normalize_companyfacts(
        registered_alias_facts, datetime(2026, 10, 7, tzinfo=UTC)
    )


def test_companyfacts_uses_latest_annual_flow_and_latest_instant_fact() -> None:
    payload = {
        "facts": {
            "us-gaap": {
                "NetCashProvidedByUsedInOperatingActivities": {
                    "label": "Operating cash flow",
                    "units": {
                        "USD": [
                            {
                                "val": 100,
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "filed": "2026-02-15",
                                "form": "10-K",
                                "fp": "FY",
                                "accn": "annual",
                            },
                            {
                                "val": 80,
                                "start": "2026-01-01",
                                "end": "2026-06-30",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarterly-ytd",
                            },
                        ]
                    },
                },
                "CashAndCashEquivalentsAtCarryingValue": {
                    "label": "Cash",
                    "units": {
                        "USD": [
                            {
                                "val": 50,
                                "end": "2025-12-31",
                                "filed": "2026-02-15",
                                "form": "10-K",
                                "fp": "FY",
                                "accn": "annual",
                            },
                            {
                                "val": 70,
                                "end": "2026-06-30",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarterly",
                            },
                        ]
                    },
                },
            }
        }
    }
    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))
    assert metrics["operating_cash_flow"]["value"] == "100"
    assert metrics["operating_cash_flow"]["accession"] == "annual"
    expected_contract = {
        "metric_name": "operating_cash_flow",
        "unit": "currency",
        "currency": "USD",
        "period_type": "annual",
        "status": "reported",
        "gaap_status": "gaap",
        "capital_claim": "equity_level",
        "leverage": "levered",
        "cash_status": "cash",
        "sbc_treatment": "non_cash_addback",
    }
    assert expected_contract.items() <= metrics["operating_cash_flow"].items()
    assert metrics["cash"]["value"] == "70"
    assert metrics["cash"]["accession"] == "quarterly"


def test_companyfacts_does_not_promote_late_filed_old_comparative() -> None:
    payload = {
        "facts": {
            "us-gaap": {
                "PaymentsForRestructuring": {
                    "units": {
                        "USD": [
                            {
                                "val": 7,
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "filed": "2025-02-15",
                                "fp": "FY",
                            },
                            {
                                "val": 5,
                                "start": "2020-01-01",
                                "end": "2020-12-31",
                                "filed": "2026-02-15",
                                "fp": "FY",
                            },
                        ]
                    }
                },
                "NetCashProvidedByUsedInOperatingActivities": {
                    "units": {
                        "USD": [
                            {
                                "val": 100,
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "filed": "2025-02-15",
                                "fp": "FY",
                            }
                        ]
                    }
                },
            }
        }
    }
    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))
    assert metrics["restructuring_cash"]["value"] == "7"


def test_companyfacts_calculates_ltm_cash_flow_from_same_filing_comparatives() -> None:
    payload = {
        "facts": {
            "us-gaap": {
                "NetCashProvidedByUsedInOperatingActivities": {
                    "units": {
                        "USD": [
                            {
                                "val": 100,
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "filed": "2026-02-15",
                                "form": "10-K",
                                "fp": "FY",
                                "accn": "annual",
                            },
                            {
                                "val": 40,
                                "start": "2025-01-01",
                                "end": "2025-06-30",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "latest-quarter",
                            },
                            {
                                "val": 60,
                                "start": "2026-01-01",
                                "end": "2026-06-30",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "latest-quarter",
                            },
                        ]
                    }
                }
            }
        }
    }
    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))
    ltm = metrics["operating_cash_flow_ltm"]
    assert ltm["value"] == "120"
    assert ltm["calculation"] == "annual_plus_current_ytd_minus_prior_ytd"
    assert ltm["components"]["current_ytd"]["accession"] == "latest-quarter"
    assert ltm["status"] == "derived"
    assert ltm["source_metric_ids"]


def test_companyfacts_drops_stale_ltm_metric_from_an_old_reporting_period() -> None:
    payload = {
        "facts": {
            "us-gaap": {
                "NetCashProvidedByUsedInOperatingActivities": {
                    "units": {
                        "USD": [
                            {
                                "val": 100,
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "filed": "2026-02-15",
                                "form": "10-K",
                                "fp": "FY",
                                "accn": "annual-2025",
                            },
                            {
                                "val": 40,
                                "start": "2025-01-01",
                                "end": "2025-06-30",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarter-2026",
                            },
                            {
                                "val": 60,
                                "start": "2026-01-01",
                                "end": "2026-06-30",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarter-2026",
                            },
                        ]
                    }
                },
                "ShareBasedCompensation": {
                    "units": {
                        "USD": [
                            {
                                "val": 10,
                                "start": "2014-01-01",
                                "end": "2014-12-31",
                                "filed": "2015-02-15",
                                "form": "10-K",
                                "fp": "FY",
                                "accn": "annual-2014",
                            },
                            {
                                "val": 4,
                                "start": "2014-01-01",
                                "end": "2014-06-30",
                                "filed": "2015-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarter-2015",
                            },
                            {
                                "val": 6,
                                "start": "2015-01-01",
                                "end": "2015-06-30",
                                "filed": "2015-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarter-2015",
                            },
                        ]
                    }
                },
            }
        }
    }
    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))
    assert metrics["operating_cash_flow_ltm"]["end"] == "2026-06-30"
    assert "stock_based_compensation_ltm" not in metrics


def test_companyfacts_ltm_falls_back_to_latest_complete_accession_group() -> None:
    payload = {
        "facts": {
            "us-gaap": {
                "NetCashProvidedByUsedInOperatingActivities": {
                    "units": {
                        "USD": [
                            {
                                "val": 100,
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "filed": "2026-02-15",
                                "form": "10-K",
                                "fp": "FY",
                                "accn": "annual-2025",
                            },
                            {
                                "val": 20,
                                "start": "2025-01-01",
                                "end": "2025-03-31",
                                "filed": "2026-04-30",
                                "form": "10-Q",
                                "fp": "Q1",
                                "accn": "complete-q1",
                            },
                            {
                                "val": 30,
                                "start": "2026-01-01",
                                "end": "2026-03-31",
                                "filed": "2026-04-30",
                                "form": "10-Q",
                                "fp": "Q1",
                                "accn": "complete-q1",
                            },
                            {
                                "val": 65,
                                "start": "2026-01-01",
                                "end": "2026-06-30",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "incomplete-q2",
                            },
                        ]
                    }
                }
            }
        }
    }

    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))

    ltm = metrics["operating_cash_flow_ltm"]
    assert ltm["value"] == "110"
    assert ltm["accession"] == "complete-q1"
    assert ltm["components"]["prior_ytd"]["accession"] == "complete-q1"


def test_companyfacts_rejects_quarter_context_labeled_fy_and_preserves_ltm_window() -> None:
    from tests.companyfacts_support import _ltm_flow_observations

    observations = _ltm_flow_observations("100", "60", "40")
    # Every context in a 10-K can carry fp=FY; it is not the duration of the fact.
    quarter = observations[0] | {"start": "2025-10-01", "val": "25"}
    observations.insert(0, quarter)
    payload = {
        "facts": {
            "us-gaap": {
                "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": observations}}
            }
        }
    }
    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))
    assert metrics["operating_cash_flow"]["value"] == "100"
    assert metrics["operating_cash_flow_ltm"]["value"] == "120"
    assert metrics["operating_cash_flow_ltm"]["start"] == "2025-07-01"
    assert metrics["operating_cash_flow_ltm"]["end"] == "2026-06-30"

    # Q2-only comparatives cannot be spliced onto a full annual cash denominator.
    for observation in observations[2:]:
        observation["start"] = str(observation["start"]).replace("01-01", "04-01")
    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))
    assert "operating_cash_flow_ltm" not in metrics
