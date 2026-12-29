"""Completed acquisition value supports an assumed reserve, never invented cash settlement."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

# The imported fixture is deliberately reused against the same authenticated original.
from bs4 import BeautifulSoup

from quant_research.processing.companyfacts.capital import (
    primary_capital_transactions,
    reconcile_current_capital,
)
from tests.test_historical_debt_offering import inventory
from tests.test_historical_debt_offering import original as ma_original

original = ma_original

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


def detail_row(soup):
    return next(
        row
        for row in soup.find_all("tr")
        if "Dollar-value of shares repurchased July" in row.get_text()
    )


def replace_text(node, old, new):
    text = next(text for text in node.strings if old in text)
    text.replace_with(str(text).replace(old, new))


def test_original_corroborated_acquisition_reserves_full_rounded_value(original):
    result = inventory(original)
    assert not result["unresolved"]
    (event,) = [
        event for event in result["events"] if event["type"] == "completed_common_repurchase"
    ]
    assert event["period_start"] == "2026-07-01"
    assert event["effective_date"] == "2026-07-27"
    assert Decimal(event["purchase_consideration"]) == 700_000_000
    assert Decimal(event["assumed_excise_reserve"]) == 7_000_000
    assert Decimal(event["acquisition_value_observation"]["value"]) == 697_000_000
    assert "not_settled_cash" in event["consideration_basis"]
    assert event["repurchased_shares"] is None
    assert event["cash_receipt"]["dates"] == ["2026-07-01", "2026-07-27"]
    assert 'decimals="INF"' in event["cash_receipt"]["fact"]
    assert event["tax_source_text"] == []


def test_existing_capital_bridge_deducts_once_without_extra_share_benefit(original):
    result = inventory(original)
    source = original[1]
    result["accession"] = source["provider_id"]
    metrics = {
        key: {"value": value, "end": end, "unit": unit, "accession": source["provider_id"]}
        for key, value, end, unit in (
            ("cash", "11291000000", "2026-06-30", "USD"),
            ("debt_total", "24643000000", "2026-06-30", "USD"),
            ("current_shares", "876009940", "2026-07-27", "shares"),
        )
    }
    # The known buyback and declared dividend each reduce available cash once.
    ledger = reconcile_current_capital(metrics, [result, result], "0001141391")
    assert ledger["status"] == "supported"
    assert len(ledger["events"]) == 2
    assert Decimal(ledger["deltas"]["cash"]) == -1_470_000_000
    assert ledger["deltas"]["current_shares"] == ledger["deltas"]["debt_total"] == "0"
    assert Decimal(metrics["cash"]["value"]) + Decimal(ledger["deltas"]["cash"]) == 9_821_000_000


@pytest.mark.parametrize(
    "defect",
    [
        "amount",
        "above_reserve",
        "rounding_mismatch",
        "negative_table",
        "table_currency",
        "table_period",
        "table_units",
        "table_missing",
        "table_duplicate",
        "table_hidden",
        "table_units_hidden",
        "table_comma",
        "scope_hidden",
        "adjacent_assertion",
        "table_extra_fact",
        "note_class",
        "table_class",
        "table_other_actor",
        "extra_assertion",
        "other_actor",
        "authorization",
        "employee",
        "negative",
        "scale",
        "nil",
        "hidden",
        "namespace",
        "inline_namespace",
        "currency",
        "issuer",
        "scheme",
        "period",
        "future",
        "axis",
        "member",
        "duplicate_context",
        "duplicate_unit",
        "extra_fact",
        "duplicate_note",
    ],
)
def test_contradictory_or_incomplete_source_cannot_supply_capital_reserve(original, defect):
    def change(soup):
        item = soup.find(id="f-918")
        block = item.find_parent("div")
        context = soup.find(id=item["contextref"])
        row = detail_row(soup)
        if defect == "amount":
            item.string = "0.8"
        elif defect in {"above_reserve", "rounding_mismatch", "negative_table"}:
            replace_text(
                row,
                "697",
                {"above_reserve": "701", "rounding_mismatch": "640", "negative_table": "(697)"}[
                    defect
                ],
            )
        elif defect == "table_currency":
            replace_text(row, "$", "€")
        elif defect == "table_period":
            replace_text(row, "July 1", "July 2")
        elif defect == "table_units":
            replace_text(row.find_parent("table"), "in millions", "in thousands")
        elif defect == "table_missing":
            row.decompose()
        elif defect == "table_duplicate":
            row.find_parent("table").insert_after(deepcopy(row.find_parent("table")))
        elif defect == "table_hidden":
            row["style"] = "display:none"
        elif defect == "table_units_hidden":
            header = next(
                t for t in row.find_parent("table").find_all("tr") if "in millions" in t.get_text()
            )
            header["style"] = "display:none"
        elif defect == "table_comma":
            replace_text(row, "697", "6,,97")
        elif defect == "scope_hidden":
            block.find_previous_sibling()["style"] = "display:none"
        elif defect == "adjacent_assertion":
            block.insert_after(
                BeautifulSoup(
                    "<p>Through July 28, 2026, the Company repurchased additional shares.</p>",
                    "lxml",
                ).p
            )
        elif defect == "table_extra_fact":
            row.append(deepcopy(item))
        elif defect == "note_class":
            replace_text(
                block.find_previous_sibling(),
                "its Class A common stock:",
                "another issuer’s stock:",
            )
        elif defect in {"table_class", "table_other_actor"}:
            intro = row.find_parent("table").parent.find_previous_sibling()
            if defect == "table_class":
                replace_text(intro, "our Class A common stock:", "our preferred stock:")
            else:
                replace_text(
                    intro, "Repurchased shares of our", "Repurchased shares of another issuer’s"
                )
        elif defect == "extra_assertion":
            block.append(" The Company repurchased additional common shares for $50 million.")
        elif defect in {"other_actor", "authorization", "employee"}:
            replace_text(
                block,
                "the Company repurchased",
                {
                    "other_actor": "Another Company repurchased",
                    "authorization": "the Company authorized repurchases of",
                    "employee": "the Company repurchased employee withholding shares for",
                }[defect],
            )
        elif defect == "negative":
            item["sign"] = "-"
        elif defect == "scale":
            item["scale"] = "6"
        elif defect == "nil":
            item["xsi:nil"] = "true"
        elif defect == "hidden":
            item["style"] = "display:none"
        elif defect == "namespace":
            item["xmlns:us-gaap"] = "https://example.com/fake"
        elif defect == "inline_namespace":
            item["xmlns:ix"] = "https://example.com/fake"
        elif defect == "currency":
            item["unitref"] = "shares"
        elif defect == "issuer":
            context.find("xbrli:identifier").string = "0000000001"
        elif defect == "scheme":
            context.find("xbrli:identifier")["scheme"] = "https://example.com/fake"
        elif defect == "period":
            context.find("xbrli:startdate").string = "2026-06-01"
        elif defect == "future":
            context.find("xbrli:enddate").string = "2027-07-27"
        elif defect == "axis":
            context.find("xbrldi:explicitmember")["dimension"] = "us-gaap:StatementScenarioAxis"
        elif defect == "member":
            context.find("xbrldi:explicitmember").string = "us-gaap:OtherMember"
        elif defect == "duplicate_context":
            context.insert_after(deepcopy(context))
        elif defect == "duplicate_unit":
            soup.find("xbrli:unit", id="usd").insert_after(
                deepcopy(soup.find("xbrli:unit", id="usd"))
            )
        elif defect == "extra_fact":
            item.insert_after(deepcopy(item))
        elif defect == "duplicate_note":
            duplicate = deepcopy(block)
            duplicate.find(
                "ix:nonfraction", attrs={"name": "us-gaap:TreasuryStockValueAcquiredCostMethod"}
            ).string = "0.8"
            block.insert_after(duplicate)

    result = inventory(original, change)
    assert result["unresolved"]
    assert result["unsupported_components"] == ["cash", "current_shares", "debt_total"]


def test_effective_date_cannot_be_later_than_decision_cutoff(original):
    raw, source = original
    soup = BeautifulSoup(raw, "lxml")
    try:
        result = primary_capital_transactions(
            soup, "0001141391", {"raw_sha256": source["sha256"]}, datetime(2026, 7, 26, tzinfo=UTC)
        )
        assert result["unresolved"]
        assert not any(event["type"] == "completed_common_repurchase" for event in result["events"])
    finally:
        soup.decompose()


def test_equivalent_utc_cutoff_keeps_future_interval_unavailable(original):
    raw, source = original
    soup = BeautifulSoup(raw, "lxml")
    try:
        cutoff = datetime(2026, 7, 27, 1, tzinfo=timezone(timedelta(hours=8)))
        for instant in (cutoff, cutoff.astimezone(UTC)):
            result = primary_capital_transactions(
                soup, "0001141391", {"raw_sha256": source["sha256"]}, instant
            )
            assert result["unresolved"]
            assert not any(
                event["type"] == "completed_common_repurchase" for event in result["events"]
            )
    finally:
        soup.decompose()
