"""Real SEC cash-flow statements exercise the investing-section captions and row roles."""

import gzip
import json
import re
from pathlib import Path

import pytest

from quant_research.processing.companyfacts.investing import (
    PRIMARY_INVESTING_HEADER_PATTERN,
    PRIMARY_INVESTING_SUBTOTAL_PATTERN,
    _primary_investing_section,
    primary_investing_row_classification,
)
from quant_research.processing.inline_xbrl import parse_primary, primary_duration_rows

FIXTURE = Path(__file__).parent / "fixtures" / "investing_section_captions" / "excerpts.json.gz"
EXCERPTS = json.loads(gzip.decompress(FIXTURE.read_bytes()))


def _sections(ticker, *, forecast=False):
    item = EXCERPTS[ticker]
    out = {}
    for filing in item["filings"]:
        soup = parse_primary(filing["excerpt"].encode())
        for period in filing["periods"]:
            contexts, units = primary_duration_rows(soup, period, item["cik"])
            (table,) = [
                t
                for t in soup.find_all("table")
                if t.find(
                    "ix:nonfraction",
                    attrs={"name": f"us-gaap:{period['concept']}", "contextref": set(contexts)},
                )
            ]
            out[(period["start"], period["end"])] = _primary_investing_section(
                table, soup, period, item["cik"], contexts, units, forecast=forecast
            )
    return out


def _roles(section):
    return [(row["classification"], row["source_text"]) for row in section["investing_rows"]]


@pytest.mark.parametrize("ticker", ["CCC", "EFX", "LRCX", "MEDP", "RS", "SLGN", "WDFC", "WGO"])
def test_every_selected_period_reads_its_investing_section(ticker):
    sections = _sections(ticker)
    assert sections and all(section is not None for section in sections.values())
    for section in sections.values():
        assert sum(float(r["cash_value"]) for r in section["investing_rows"]) == float(
            section["cash_subtotal"]["cash_value"]
        )


def test_standard_concepts_classify_varied_captions():
    assert ("capital_expenditure_ppe", "purchases of software, equipment, and property") in (
        _roles(_sections("CCC")[("2025-01-01", "2025-12-31")])
    )
    assert ("capital_expenditure_ppe", "property and equipment expenditures") in _roles(
        _sections("MEDP")[("2025-01-01", "2025-12-31")]
    )
    efx = _roles(_sections("EFX")[("2025-01-01", "2025-12-31")])
    assert ("asset_disposal", "cash received from divestitures") in efx
    assert ("capital_expenditure_reported_total", "capital expenditures") in efx
    assert _roles(_sections("LRCX")[("2025-06-30", "2026-06-28")])[0] == (
        "capital_expenditure_reported_total",
        "capital expenditures and intangible assets",
    )


def test_ppe_only_reserve_sections_still_exclude_unclassified_rows():
    # The PP&E-only reserve reads forecast sections; an unexplained "other" row still holds them.
    assert all(section is not None for section in _sections("CCC", forecast=True).values())
    assert all(section is None for section in _sections("MEDP", forecast=True).values())
    assert all(section is None for section in _sections("RS", forecast=True).values())


@pytest.mark.parametrize("ticker", ["COTY", "ROKU", "GM", "TXN"])
def test_unproven_rows_still_hold_the_section(ticker):
    assert all(section is None for section in _sections(ticker).values())


@pytest.mark.parametrize(
    "caption",
    [
        "net cash used in investing activities",
        "net cash provided by used in investing activities",
        "net cash used by investing activities",
        "net cash used for investing activities",
        "net cash and cash equivalents from investing activities",
        "net cash flows from investing activities",
        "net cash provided from used for investing activities",
        "net cash used for provided from investing activities",
        "net cash from investing activities",
        "cash provided used by investing activities",
        "cash used by investing activities",
        "net cash provided by/used in investing activities",
        "net cash used in provided by investing activities",
    ],
)
def test_subtotal_caption_variants(caption):
    assert re.fullmatch(PRIMARY_INVESTING_SUBTOTAL_PATTERN, caption)


@pytest.mark.parametrize(
    "caption", ["net cash used in financing activities", "net investing activities", "investing"]
)
def test_subtotal_pattern_rejects_other_sections(caption):
    assert re.fullmatch(PRIMARY_INVESTING_SUBTOTAL_PATTERN, caption) is None


@pytest.mark.parametrize(
    ("caption", "matches"),
    [
        ("investing activities", True),
        ("investing activities:", True),
        ("cash flows from investing activities:", True),
        ("cash flows used in investing activities", True),
        ("cash flows provided by (used in) investing activities:", True),
        ("cash flows - investing activities:", True),
        ("cash flows from financing activities:", False),
        ("net cash used in investing activities", False),
    ],
)
def test_header_caption_variants(caption, matches):
    assert (re.fullmatch(PRIMARY_INVESTING_HEADER_PATTERN, caption) is not None) is matches


def _row(concept, caption, cash, tagged, *, namespace="http://fasb.org/us-gaap/2025"):
    return {
        "concept": concept,
        "qname": f"us-gaap:{concept}",
        "namespace_uri": namespace,
        "source_text": caption,
        "cash_value": cash,
        "value": tagged,
    }


@pytest.mark.parametrize(
    ("row", "role"),
    [
        (
            _row("PaymentsToAcquirePropertyPlantAndEquipment", "capital investments", "-5", "5"),
            "capital_expenditure_ppe",
        ),
        (
            _row("PaymentsToAcquirePropertyPlantAndEquipment", "property additions", "-5", "5"),
            "capital_expenditure_ppe",
        ),
        (
            _row(
                "PaymentsToAcquirePropertyPlantAndEquipment", "expenditures for property", "-5", "5"
            ),
            "capital_expenditure_ppe",
        ),
        (
            _row(
                "ProceedsFromSaleOfPropertyPlantAndEquipment",
                "proceeds from the sale of assets (c)",
                "3",
                "3",
            ),
            "asset_disposal",
        ),
        (
            _row(
                "PaymentsToAcquireBusinessesNetOfCashAcquired",
                "acquisitions, net of cash received",
                "2",
                "-2",
            ),
            "business_acquisition",
        ),
        (
            _row("PaymentsToAcquireMarketableSecurities", "purchase of investments", "-9", "9"),
            "financial_investment",
        ),
        (
            _row(
                "ProceedsFromMaturitiesPrepaymentsAndCallsOfShorttermInvestments",
                "proceeds from maturity of short-term investments",
                "4",
                "4",
            ),
            "financial_investment_receipt",
        ),
        # A caption naming another role, the other direction or an issuer namespace holds.
        (
            _row(
                "PaymentsToAcquirePropertyPlantAndEquipment",
                "acquisitions of businesses",
                "-5",
                "5",
            ),
            None,
        ),
        (_row("PaymentsToAcquirePropertyPlantAndEquipment", "capital investments", "5", "5"), None),
        (
            _row(
                "PaymentsToAcquirePropertyPlantAndEquipment",
                "capital investments",
                "-5",
                "5",
                namespace="http://example.com/2025",
            ),
            None,
        ),
        (
            _row(
                "ProceedsFromSaleOfProductiveAssets",
                "proceeds from contingent consideration, license agreements, and sale of assets",
                "9",
                "9",
            ),
            None,
        ),
        (
            _row(
                "PaymentsToAcquireMarketableSecurities",
                "purchases of strategic investments",
                "-7",
                "7",
            ),
            None,
        ),
    ],
)
def test_standard_row_roles(row, role):
    assert primary_investing_row_classification(row) == role
