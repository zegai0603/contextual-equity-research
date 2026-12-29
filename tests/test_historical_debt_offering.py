"""A reported debt financing is not a second post-balance-sheet capital event."""

import gzip
import json
from copy import deepcopy
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.companyfacts.capital import primary_capital_transactions

FIXTURES = Path(__file__).parent / "fixtures/current_capital_reconciliation"
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
ASSERTION = "We completed a debt offering in June 2026"


@pytest.fixture(scope="module")
def original():
    source = json.loads((FIXTURES / "MA-current-source.json").read_text())
    raw = gzip.decompress((FIXTURES / "MA-current.html.gz").read_bytes())
    assert sha256(raw).hexdigest() == source["sha256"]
    return raw, source


def inventory(original, change=None, anchor=date(2026, 6, 30)):
    raw, source = original
    soup = BeautifulSoup(raw, "lxml")
    if change:
        change(soup)
    try:
        return primary_capital_transactions(
            soup,
            "0001141391",
            {"raw_sha256": source["sha256"]},
            datetime(2026, 10, 13, tzinfo=UTC),
            anchor,
        )
    finally:
        soup.decompose()


def test_reported_financing_excluded_without_capital_delta(original):
    result = inventory(original)
    assert any(ASSERTION in row for row in result["excluded"])
    assert not any(ASSERTION in row for row in result["unresolved"])
    assert {event["type"] for event in result["events"]} == {
        "completed_common_repurchase",
        "declared_common_dividend",
    }
    assert len(result["events"]) == 2


@pytest.mark.parametrize("anchor", [None, date(2026, 6, 1), date(2026, 6, 29)])
def test_financing_must_precede_every_anchor(original, anchor):
    assert any(ASSERTION in row for row in inventory(original, anchor=anchor)["unresolved"])


@pytest.mark.parametrize(
    "defect",
    [
        "principal",
        "proceeds",
        "unit",
        "issuer",
        "date",
        "namespace",
        "instrument",
        "dimension",
        "note_month",
        "discount_disclosure",
        "missing_note",
        "duplicate_note",
        "conflicting_fact",
        "aggregate_cash",
        "aggregate_debt",
        "adjacent_assertion",
        "note_extra_assertion",
        "negative",
        "scale",
        "nil",
        "hidden",
        "transform",
        "duplicate_context",
        "duplicate_unit",
        "identifier_scheme",
        "instrument_namespace",
        "aggregate_conflict",
    ],
)
def test_historical_classification_requires_exact_source_corroboration(original, defect):
    def change(soup):
        principal = soup.find(id="f-843")
        proceeds = soup.find(id="f-844")
        paragraph = principal.find_parent("div")
        if defect == "principal":
            principal.string = "6.000"
        elif defect == "proceeds":
            proceeds.string = "5.100"
        elif defect == "unit":
            principal["unitref"] = "shares"
        elif defect == "issuer":
            soup.find(id="c-221").find("xbrli:identifier").string = "0000000001"
        elif defect == "date":
            soup.find(id="c-222").find("xbrli:enddate").string = "2026-07-31"
        elif defect == "namespace":
            principal["xmlns:us-gaap"] = "https://example.com/fake"
        elif defect == "negative":
            principal["sign"] = "-"
        elif defect == "scale":
            principal["scale"] = "8"
        elif defect == "nil":
            principal["xsi:nil"] = "true"
        elif defect == "hidden":
            principal["style"] = "display:none"
        elif defect == "transform":
            principal["format"] = "ixt:unsupported"
        elif defect == "duplicate_context":
            context = soup.find(id="c-221")
            context.insert_after(deepcopy(context))
        elif defect == "duplicate_unit":
            unit = soup.find("xbrli:unit", id="usd")
            unit.insert_after(deepcopy(unit))
        elif defect == "identifier_scheme":
            soup.find(id="c-221").find("xbrli:identifier")["scheme"] = "https://example.com"
        elif defect == "instrument_namespace":
            soup.find(id="c-221")["xmlns:ma"] = "https://example.com/other-issuer"
        elif defect in {"instrument", "dimension"}:
            member = soup.find(id="c-221").find_all("xbrldi:explicitmember")[-1]
            if defect == "instrument":
                member.string = "ma:A2025USDNotesMember"
            else:
                member["dimension"] = "us-gaap:StatementClassOfStockAxis"
        elif defect in {"note_month", "discount_disclosure"}:
            text = next(
                n
                for n in paragraph.find_all(string=True)
                if ("In June" in str(n) if defect == "note_month" else "after deducting" in str(n))
            )
            text.replace_with(
                str(text).replace("June", "July")
                if defect == "note_month"
                else str(text).replace("after deducting", "before deducting")
            )
        elif defect == "missing_note":
            paragraph.decompose()
        elif defect == "duplicate_note":
            paragraph.insert_after(deepcopy(paragraph))
        elif defect == "conflicting_fact":
            duplicate = deepcopy(principal)
            duplicate.string = "6.000"
            paragraph.insert_after(duplicate)
        elif defect == "note_extra_assertion":
            paragraph.append(" In July 2026, we received another $1 billion of debt proceeds.")
        elif defect == "aggregate_conflict":
            tag = next(
                tag
                for tag in soup.find_all(
                    "ix:nonfraction",
                    attrs={"name": "us-gaap:DebtLongtermAndShorttermCombinedAmount"},
                )
                if tag.find_parent("tr") is not None
                and soup.find(id=tag.get("contextref")).find("xbrli:instant").get_text()
                == "2026-06-30"
            )
            duplicate = deepcopy(tag)
            duplicate.string = "1"
            tag.insert_after(duplicate)
        elif defect in {"aggregate_cash", "aggregate_debt"}:
            name = (
                "us-gaap:ProceedsFromIssuanceOfDebt"
                if defect == "aggregate_cash"
                else "us-gaap:DebtLongtermAndShorttermCombinedAmount"
            )
            for tag in soup.find_all("ix:nonfraction", attrs={"name": name}):
                context = soup.find(id=tag.get("contextref"))
                if not context.find("xbrli:segment"):
                    tag.string = "1"
        else:
            paragraph = next(
                p for p in soup.find_all("div") if not p.find("div") and ASSERTION in p.get_text()
            )
            paragraph.append(" We repurchased shares for $20 million.")

    result = inventory(original, change)
    assert any(ASSERTION in row for row in result["unresolved"])


def test_announcement_cannot_be_historical_before_its_source_month(original):
    raw, source = original
    soup = BeautifulSoup(raw, "lxml")
    try:
        result = primary_capital_transactions(
            soup,
            "0001141391",
            {"raw_sha256": source["sha256"]},
            datetime(2026, 6, 29, tzinfo=UTC),
            date(2026, 6, 30),
        )
        assert any(ASSERTION in row for row in result["unresolved"])
    finally:
        soup.decompose()
