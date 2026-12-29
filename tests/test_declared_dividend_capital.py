"""A declared distribution is a once-only capital reserve, not a second expense."""

from copy import deepcopy
from datetime import date
from decimal import Decimal

import pytest

from quant_research.processing.companyfacts.capital import reconcile_current_capital
from quant_research.processing.valuation import parent_earnings_equity_values
from quant_research.services.sec_obligation_resolution import resolve_cash_obligations
from tests.test_historical_debt_offering import inventory
from tests.test_historical_debt_offering import original as ma_original
from tests.test_parent_earnings_valuation import earnings_scenario
from tests.test_through_date_repurchase import replace_text

original = ma_original
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


def dividend_scope(soup):
    return next(
        p
        for p in soup.find_all("div")
        if not p.find("div")
        and p.get_text().startswith(
            "The following table summarizes the dividends declared by our Board"
        )
    )


def test_original_period_incidence_and_canonical_claim_identity(original):
    result = inventory(original)
    (event,) = [event for event in result["events"] if event["type"] == "declared_common_dividend"]
    assert event["reserve_amount"] == "763000000"
    assert event["declaration_date"] == "2026-06-16"
    assert event["record_date"] == "2026-07-09"
    assert event["effective_date"] == "2026-08-07"
    assert Decimal(event["paid_period_receipt"]["cash_value"]) == -1_548_000_000
    assert Decimal(event["declared_period_receipt"]["cash_value"]) == 1_534_000_000
    assert "not_confirmed_settlement" in event["date_basis"]
    metrics = {"current_capital_reconciliation": {"events": result["events"]}}
    screen = {"coverage_status": "complete", "matching_claim_documents": [], "documents": []}
    resolution = resolve_cash_obligations(
        screen, {}, date(2026, 6, 30), currency="USD", capital_metrics=metrics
    )
    assert resolution["capital_reserved_dividends"] == [
        {
            "event_id": event["event_id"],
            "reserve_amount": "763000000",
            "declaration_date": "2026-06-16",
            "effective_date": "2026-08-07",
        }
    ]
    assert resolution["obligations"] == []
    assert "no separate dividend add-on" in resolution["dividend_incidence"].lower()
    # Parent common earnings supplies no capital metrics and receives no extra cash claim.
    parent = resolve_cash_obligations(screen, {}, date(2026, 6, 30), currency="USD")
    assert "capital_reserved_dividends" not in parent
    assert parent["obligations"] == []


@pytest.mark.parametrize(
    "defect",
    [
        "paid_amount",
        "paid_unit",
        "paid_namespace",
        "paid_hidden",
        "paid_context",
        "declared_amount",
        "declared_namespace",
        "table_amount",
        "table_currency",
        "table_scale",
        "table_date",
        "table_date_order",
        "table_other_class",
        "table_hidden",
        "duplicate_table_row",
        "missing_table",
        "additional_assertion",
        "future_declaration",
        "unmodeled_table_assertion",
    ],
)
def test_unauthenticated_or_conflicting_declaration_and_cash_incidence_hold(original, defect):
    def change(soup):
        scope = dividend_scope(soup)
        table = scope.find_next_sibling()
        if defect == "paid_amount":
            soup.find(id="f-478").string = "1,500"
        elif defect == "paid_unit":
            soup.find(id="f-478")["unitref"] = "shares"
        elif defect == "paid_namespace":
            soup.find(id="f-478")["xmlns:us-gaap"] = "urn:false"
        elif defect == "paid_hidden":
            soup.find(id="f-478")["style"] = "display:none"
        elif defect == "paid_context":
            soup.find(id="f-478")["contextref"] = "c-10"
        elif defect == "declared_amount":
            soup.find(id="f-865").string = "1,500"
        elif defect == "declared_namespace":
            soup.find(id="f-865")["xmlns:us-gaap"] = "urn:false"
        elif defect == "table_amount":
            replace_text(table, "763", "760")
        elif defect == "table_currency":
            replace_text(table, "$", "€")
        elif defect == "table_scale":
            replace_text(table, "in millions", "in thousands")
        elif defect == "table_date":
            replace_text(table, "August 7, 2026", "August 7, 2027")
        elif defect == "table_date_order":
            replace_text(table, "July 9, 2026", "August 9, 2026")
        elif defect == "table_other_class":
            replace_text(scope, "Class A common stock", "preferred stock")
        elif defect == "table_hidden":
            table["style"] = "display:none"
        elif defect == "duplicate_table_row":
            row = next(row for row in table.find_all("tr") if "June 16" in row.get_text())
            row.insert_after(deepcopy(row))
        elif defect == "missing_table":
            table.decompose()
        elif defect == "additional_assertion":
            scope.append(" The Company declared another $500 million dividend.")
        elif defect == "unmodeled_table_assertion":
            table.append(" We declared an additional $100 million dividend.")
        elif defect == "future_declaration":
            replace_text(table, "June 16, 2026", "December 16, 2026")

    result = inventory(original, change)
    assert result["unresolved"]
    assert "cash" in result["unsupported_components"]


def test_dividend_reserve_never_silently_drops_on_an_incompatible_new_cash_anchor(original):
    result = inventory(original)
    result["accession"] = original[1]["provider_id"]
    metrics = {
        key: {"value": value, "end": end, "accession": original[1]["provider_id"]}
        for key, value, end in [
            ("cash", "11291000000", "2026-09-30"),
            ("current_shares", "876009940", "2026-07-27"),
            ("debt_total", "24643000000", "2026-06-30"),
        ]
    }
    result = reconcile_current_capital(metrics, [result], "0001141391")
    assert result["component_status"]["cash"] == "reconciliation_required"


def test_capital_dividend_reserve_is_not_another_parent_earnings_charge():
    scenario = earnings_scenario()
    before = scenario.model_copy(
        update={
            "capital_structure": scenario.capital_structure.model_copy(
                update={
                    "cash": scenario.capital_structure.cash.model_copy(
                        update={"value": Decimal("11291000000")}
                    )
                }
            )
        }
    )
    after = before.model_copy(
        update={
            "capital_structure": before.capital_structure.model_copy(
                update={
                    "cash": before.capital_structure.cash.model_copy(
                        update={"value": Decimal("9821000000")}
                    )
                }
            )
        }
    )
    assert parent_earnings_equity_values(before) == parent_earnings_equity_values(after)


def test_possible_liability_overlap_never_grants_an_unsupported_credit(original, monkeypatch):
    from quant_research.services import sec_obligation_resolution as claims

    result = inventory(original)
    metrics = {"current_capital_reconciliation": {"events": result["events"]}}
    # Controlled future envelope branch: its financial authenticity is not claimed here.
    monkeypatch.setattr(
        claims,
        "_liability_reserve",
        lambda *args: {"status": "assumed_reserve", "reserve_amount": "1000000000"},
    )
    resolution = claims.resolve_cash_obligations(
        {"coverage_status": "complete", "matching_claim_documents": []},
        {},
        date(2026, 6, 30),
        currency="USD",
        capital_metrics=metrics,
    )
    assert resolution["reserve_amount"] == "1000000000"
    assert len(resolution["capital_reserved_dividends"]) == 1
    assert "may overlap" in resolution["dividend_incidence"]
