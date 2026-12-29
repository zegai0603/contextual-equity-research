"""Latest 10-Q investing sections of the capex-blocked names, rebuilt from their tagged facts.

The fixtures hold every investing row's caption and inline XBRL facts as filed. Each statement is
re-rendered as a minimal inline document so the primary reader classifies the real captions.
"""

import json
from decimal import Decimal
from html import escape
from pathlib import Path

import pytest

from quant_research.processing.companyfacts.investing import _primary_investing_section
from quant_research.processing.inline_xbrl import parse_primary, primary_duration_rows

FIXTURES = Path(__file__).parent / "fixtures" / "claim_capex_fix"
CIKS = {"APOG": "0000006845", "MGM": "0000789570", "SWBI": "0001092796", "TPC": "0000077543"}


def _cash(concept, value):
    # Payments display as the negated tag; receipts and net subtotals as the tag.
    return value if concept.startswith(("Proceeds", "NetCash")) else -value


def _cell(fact, context_id):
    local = fact["concept"].split(":")[-1]
    value = Decimal(fact["value"])
    sign = ' sign="-"' if value < 0 else ""
    if value == 0 and not any(ch.isdigit() for ch in fact["text"]):
        sign = ' format="ixt:fixed-zero"'  # A dash cell is tagged as an explicit zero.
    item = (
        f'<ix:nonfraction contextref="{context_id}" name="{fact["concept"]}" unitref="usd"'
        f' scale="{fact["scale"]}" decimals="{fact["decimals"]}"{sign}>{fact["text"]}'
        "</ix:nonfraction>"
    )
    return f"<td>({item})</td>" if _cash(local, value) < 0 else f"<td>{item}</td>"


def _statement(ticker):
    payload = json.loads((FIXTURES / f"{ticker}.json").read_text())
    (section,) = payload["ttm_10q_investing_sections"]
    operating = payload["metrics"]["operating_cash_flow_ltm"]["components"]
    periods = {name: operating[name] for name in ("current_ytd", "prior_ytd")}
    ids = {(p["start"], p["end"]): f"c-{name}" for name, p in periods.items()}
    contexts = "".join(
        f'<xbrli:context id="{ids[(p["start"], p["end"])]}"><xbrli:entity>'
        f'<xbrli:identifier scheme="http://www.sec.gov/CIK">{CIKS[ticker]}</xbrli:identifier>'
        f"</xbrli:entity><xbrli:period><xbrli:startdate>{p['start']}</xbrli:startdate>"
        f"<xbrli:enddate>{p['end']}</xbrli:enddate></xbrli:period></xbrli:context>"
        for p in periods.values()
    )
    rows = ["<tr><td>Net cash provided by operating activities</td>"]
    for name, period in periods.items():
        value = Decimal(period["value"])
        fact = {
            "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
            "value": str(value),
            "scale": "3",
            "decimals": "-3",
            "text": f"{abs(value) / 1000:,.0f}",
        }
        rows[0] += _cell(fact, f"c-{name}")
    rows[0] += "</tr>"
    for row in section["rows"]:
        cells = "".join(
            _cell(fact, ids[(fact["period"]["start"], fact["period"]["end"])])
            for fact in row["facts"]
        )
        rows.append(f"<tr><td>{escape(row['label'])}</td>{cells}</tr>")
    html = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"'
        ' xmlns:us-gaap="http://fasb.org/us-gaap/2025" xmlns:xbrli="http://www.xbrl.org/2003/instance"'
        ' xmlns:iso4217="http://www.xbrl.org/2003/iso4217"'
        ' xmlns:ixt="http://www.xbrl.org/inlineXBRL/transformation/2020-02-12">'
        f'<body><div style="display:none"><ix:header><ix:resources>{contexts}'
        '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
        f"</ix:resources></ix:header></div><table>{''.join(rows)}</table></body></html>"
    )
    soup = parse_primary(html.encode())
    sections = {}
    for name, period in periods.items():
        period = period | {"concept": "NetCashProvidedByUsedInOperatingActivities"}
        duration, units = primary_duration_rows(soup, period, CIKS[ticker])
        sections[name] = _primary_investing_section(
            soup.find("table"), soup, period, CIKS[ticker], duration, units
        )
    return sections


def _roles(section):
    return {row["source_text"]: row["classification"] for row in section["investing_rows"]}


def test_swbi_patents_and_software_line_is_its_intangible_capex():
    for section in _statement("SWBI").values():
        assert section is not None
        assert _roles(section) == {
            "purchases of marketable securities": "financial_investment",
            "proceeds from sale of marketable securities": "financial_investment_receipt",
            "payments to acquire patents and software": "capital_expenditure_intangibles",
            "proceeds from sale of property and equipment": "asset_disposal",
            "payments to acquire property and equipment": "capital_expenditure_ppe",
        }


def test_tpc_acquisition_of_property_and_equipment_is_ppe_capex():
    for section in _statement("TPC").values():
        assert section is not None
        assert _roles(section)["acquisition of property and equipment"] == (
            "capital_expenditure_ppe"
        )
        assert "unclassified" not in _roles(section).values()


def test_apog_other_net_row_still_holds_its_quarterly_proof():
    for section in _statement("APOG").values():
        assert section is not None
        assert _roles(section)["other, net"] == "unclassified"


def test_mgm_material_unknown_rows_still_hold_the_current_half():
    # This half's $92.6M "investments and other" and $506.7M resort-sale proceeds are unknown
    # rows far above 5% of its $396.0M capex; last year's half stays under that share.
    sections = _statement("MGM")
    assert sections["current_ytd"] is None
    assert _roles(sections["prior_ytd"])["investments and other"] == "immaterial_unclassified"


@pytest.mark.parametrize(
    "caption",
    [
        "property and equipment acquired in acquisitions",
        "acquisitions, net of cash acquired",
        "acquisition of business property",
    ],
)
def test_other_acquisitions_never_read_as_ppe_capex(caption):
    from quant_research.processing.companyfacts.investing import (
        primary_investing_row_classification,
    )

    row = {
        "concept": "PaymentsToAcquirePropertyPlantAndEquipment",
        "qname": "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
        "namespace_uri": "http://fasb.org/us-gaap/2025",
        "source_text": caption,
        "cash_value": "-5",
        "value": "5",
    }
    assert primary_investing_row_classification(row) is None
