"""Common primary-statement shapes the treasury reader binds, and the ones it still rejects."""

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.companyfacts.treasury import (
    primary_treasury_assessment,
    primary_treasury_period,
)

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
ISSUER = "0000000123"
PERIOD = {"start": "2025-01-01", "end": "2025-12-31", "value": "50000"}
GAP = "<td>\u200b</td>"
PRETAX = (
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest"
)


def _context(identity, start, end, member=None):
    segment = (
        '<xbrli:segment><xbrldi:explicitmember dimension="{}">{}</xbrldi:explicitmember>'
        "</xbrli:segment>".format(*member)
        if member
        else ""
    )
    period = (
        f"<xbrli:instant>{end}</xbrli:instant>"
        if start is None
        else f"<xbrli:startdate>{start}</xbrli:startdate><xbrli:enddate>{end}</xbrli:enddate>"
    )
    return (
        f'<xbrli:context id="{identity}"><xbrli:entity>'
        f'<xbrli:identifier scheme="http://www.sec.gov/CIK">{ISSUER}</xbrli:identifier>'
        f"{segment}</xbrli:entity><xbrli:period>{period}</xbrli:period></xbrli:context>"
    )


CONTEXTS = "".join(
    [
        _context("annual", "2025-01-01", "2025-12-31"),
        _context("prior", "2024-01-01", "2024-12-31"),
        _context("begin", None, "2024-12-31"),
        _context(
            "product",
            "2025-01-01",
            "2025-12-31",
            ("srt:ProductOrServiceAxis", "us-gaap:ProductMember"),
        ),
        _context(
            "service",
            "2025-01-01",
            "2025-12-31",
            ("srt:ProductOrServiceAxis", "us-gaap:ServiceMember"),
        ),
        _context(
            "region",
            "2025-01-01",
            "2025-12-31",
            ("srt:StatementGeographicalAxis", "country:US"),
        ),
    ]
)


def _fact(concept, context, value):
    name = concept if ":" in concept else f"us-gaap:{concept}"
    return (
        f'<ix:nonfraction name="{name}" contextref="{context}" unitref="usd" decimals="-3" '
        f'scale="3">{value}</ix:nonfraction>'
    )


def _row(label, concept, current, prior=None, *, context="annual", gap=""):
    """One displayed line: label, current-year cell, comparative cell."""
    cells = [
        f"<td>{_fact(concept, context, current) if concept and current is not None else ''}</td>",
        f"<td>{_fact(concept, 'prior', prior) if concept and prior is not None else ''}</td>",
    ]
    if concept and current is None:
        cells[0] = "<td>—</td>"
    return f"<tr><td>{label}</td>{gap}{cells[0]}{gap}{cells[1]}</tr>"


def _income(gap="", earnings=(("NetIncomeLoss", "Net income", 40),)):
    lines = [
        ("Revenue", "RevenueFromContractWithCustomerExcludingAssessedTax", 100),
        ("Costs and expenses", "CostsAndExpenses", 50),
        ("Operating income", "OperatingIncomeLoss", 50),
        ("Income before income taxes", PRETAX, 50),
        ("Income taxes", "IncomeTaxExpenseBenefit", 10),
        *((label, concept, value) for concept, label, value in earnings),
    ]
    return [_row(label, concept, value, value, gap=gap) for label, concept, value in lines]


def _cash(gap="", earnings="NetIncomeLoss", net_income=40):
    return [
        _row("Net income", earnings, net_income, net_income, gap=gap),
        _row("Depreciation", "DepreciationDepletionAndAmortization", 10, 10, gap=gap),
        _row(
            "Net cash provided by operating activities",
            "NetCashProvidedByUsedInOperatingActivities",
            50,
            50,
            gap=gap,
        ),
    ]


def _soup(*tables):
    body = "".join(f"<table>{''.join(rows)}</table>" for rows in tables)
    return BeautifulSoup(
        '<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" '
        'xmlns:us-gaap="http://fasb.org/us-gaap/2026" xmlns:abc="http://abc.example/2026" '
        'xmlns:srt="http://fasb.org/srt/2026" '
        'xmlns:xbrli="http://www.xbrl.org/2003/instance" '
        'xmlns:xbrldi="http://xbrl.org/2006/xbrldi" '
        'xmlns:iso4217="http://www.xbrl.org/2003/iso4217"><body>'
        f"{CONTEXTS}"
        '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
        f"{body}</body></html>",
        "lxml",
    )


def _read(soup):
    return primary_treasury_period(soup, dict(PERIOD), ISSUER)


def _assert_absent(period):
    """The statement is fully bound and carries no treasury income: no fallback needed."""
    assert primary_treasury_assessment({"annual": period})["status"] == "not_identified"


@pytest.mark.parametrize(
    ("caption", "headings", "gap"),
    [
        ("(In thousands, except per share data)", ("2025", "2024"), ""),
        ("($ and shares in thousands, except per share data)", ("2025", "2024"), ""),
        ("(Dollars in thousands)", ("2025", "2024"), GAP),
        ("In thousands, except per-share data", ("December 31, 2025", "December 31, 2024"), ""),
        ("(In thousands, except per share amounts)", ("(52\u00a0weeks)", "(53 weeks)"), GAP),
        ("(In thousands)", ("12/31/2025", "12/31/2024"), ""),
    ],
)
def test_unit_caption_with_period_headings_is_not_an_amount_row(caption, headings, gap):
    header = f"<tr><td>{caption}</td>{gap}<td>{headings[0]}</td>{gap}<td>{headings[1]}</td></tr>"
    period = _read(_soup([header, *_income(gap)], _cash(gap)))
    assert [row["concept"] for row in period["income_rows"]][-1] == "NetIncomeLoss"
    _assert_absent(period)


@pytest.mark.parametrize(
    ("caption", "cells", "after_first_row"),
    [
        ("(In millions, except per share data)", ("2025", "2024"), False),  # scale differs
        ("(In thousands, except per share data)", ("1,234", "2024"), False),  # an amount
        ("(In thousands, except per share data)", ("(1,234)", "2024"), False),
        ("(In thousands, except per share data)", ("2025", "2024"), True),  # not a header
        ("Other income (in thousands)", ("2025", "2024"), False),  # not a unit caption
    ],
)
def test_unit_caption_rows_holding_amounts_or_misplaced_still_fail(caption, cells, after_first_row):
    income = _income()
    header = f"<tr><td>{caption}</td><td>{cells[0]}</td><td>{cells[1]}</td></tr>"
    income.insert(1 if after_first_row else 0, header)
    with pytest.raises(ValueError, match="unbound numeric row"):
        _read(_soup(income, _cash()))


def _product_rows(
    label="Product sales", concept="RevenueFromContractWithCustomerIncludingAssessedTax"
):
    return [
        _row(label, concept, 60, context="product"),
        _row("Service sales", concept, 40, context="service"),
    ]


def test_product_and_service_splits_above_operating_income_are_recorded_not_summed():
    income = _income()
    income[0:0] = _product_rows()
    income[2:2] = [
        _row("Cost of products", "CostOfGoodsAndServicesSold", 30, context="product"),
        _row("Cost of services", "abc:CostOfSupportServices", 20, context="service"),
    ]
    period = _read(_soup(income, _cash()))
    details = period["operating_detail_rows"]
    assert [row["member"] for row in details] == [
        "us-gaap:ProductMember",
        "us-gaap:ServiceMember",
        "us-gaap:ProductMember",
        "us-gaap:ServiceMember",
    ]
    assert {row["treatment"] for row in details} == {
        "product_or_service_detail_above_operating_income"
    }
    assert period["dimensional_income_rows"] == []
    _assert_absent(period)


@pytest.mark.parametrize(
    "defect",
    ["interest_label", "interest_concept", "below_operating", "other_axis", "display_differs"],
)
def test_treasury_like_or_misplaced_dimensional_rows_still_fail(defect):
    income = _income()
    if defect == "interest_label":
        income[0:0] = _product_rows(label="Interest income on customer funds")
    elif defect == "interest_concept":
        income[0:0] = _product_rows(concept="InterestIncomeOperating")
    elif defect == "below_operating":
        income.insert(3, _product_rows()[0])
    elif defect == "display_differs":
        # The cell shows 600 while the fact says 60: the detail does not reproduce.
        product = _product_rows()[0].replace(
            "60</ix:nonfraction></td>", "60</ix:nonfraction>0</td>"
        )
        income.insert(0, product)
    else:
        income.insert(0, _row("United States", "Revenues", 60, context="region"))
    with pytest.raises(ValueError, match="unbound numeric row"):
        _read(_soup(income, _cash()))


def test_product_dimension_inside_the_nonoperating_note_still_fails():
    income = _income()
    income[3:4] = [
        _row("Other income, net", "NonoperatingIncomeExpense", 5, 5),
        _row("Income before income taxes", PRETAX, 55, 55),
    ]
    income[-1] = _row("Net income", "NetIncomeLoss", 45, 45)
    cash = _cash(net_income=45)
    cash[-1] = _row(
        "Net cash provided by operating activities",
        "NetCashProvidedByUsedInOperatingActivities",
        55,
        55,
    )
    note = [
        _row("Interest income", "InterestIncomeExpenseNonoperatingNet", 3, 3),
        _row("Royalty income", "OtherNonoperatingIncomeExpense", 1, context="product"),
        _row("Other", "OtherNonoperatingIncomeExpense", 2, 2),
        _row("Total other income, net", "NonoperatingIncomeExpense", 5, 5),
    ]
    with pytest.raises(ValueError, match="unbound numeric row"):
        primary_treasury_period(_soup(income, cash, note), PERIOD | {"value": "55000"}, ISSUER)


def test_zero_width_separator_cells_do_not_hide_a_displayed_zero():
    income = _income(GAP)
    income.insert(
        3, _row("Gain on sale of business", "GainLossOnDispositionOfAssets", None, 79, gap=GAP)
    )
    period = _read(_soup(income, _cash(GAP)))
    assert [row["source_text"] for row in period["displayed_zero_rows"]] == [
        "gain on sale of business"
    ]
    _assert_absent(period)


@pytest.mark.parametrize("current", ["5", "\u200b—"])
def test_zero_width_separator_cells_cannot_hide_an_untagged_current_amount(current):
    income = _income(GAP)
    row = f"<tr><td>Other income, net</td>{GAP}<td>{current}</td>{GAP}<td></td></tr>"
    income.insert(3, row)
    with pytest.raises(ValueError, match="unbound numeric row"):
        _read(_soup(income, _cash(GAP)))


NCI_EARNINGS = (
    ("ProfitLoss", "Net income including noncontrolling interests", 40),
    ("NetIncomeLossAttributableToNoncontrollingInterest", "Noncontrolling interests", 2),
    ("NetIncomeLoss", "Net income attributable to the company", 38),
)


def test_cash_statement_starting_from_profit_loss_reads_income_to_the_same_line():
    period = _read(_soup(_income(earnings=NCI_EARNINGS), _cash(earnings="ProfitLoss")))
    assert period["income_rows"][-1]["concept"] == "ProfitLoss"
    assert period["operating_cash_rows"][0]["concept"] == "ProfitLoss"
    _assert_absent(period)


@pytest.mark.parametrize(
    "shape", ["duplicate_profit_loss", "duplicate_net_income", "no_profit_loss"]
)
def test_profit_loss_anchor_never_resolves_an_ambiguous_statement(shape):
    income = _income(earnings=NCI_EARNINGS)
    if shape == "duplicate_profit_loss":
        tables = (income, _cash(earnings="ProfitLoss"), _cash(earnings="ProfitLoss"))
    elif shape == "duplicate_net_income":
        # Two NetIncomeLoss cash statements stay ambiguous; ProfitLoss is not a fallback.
        tables = (income, _cash(net_income=38), _cash(net_income=38), _cash(earnings="ProfitLoss"))
    else:
        tables = (_income(), _cash(earnings="ProfitLoss"))
    with pytest.raises(ValueError, match="unavailable or ambiguous"):
        _read(_soup(*tables))


def test_cotagged_continuing_operating_cash_row_ends_the_statement():
    cash = _cash()
    combined = (
        '<ix:nonfraction name="us-gaap:NetCashProvidedByUsedInOperatingActivities'
        'ContinuingOperations" contextref="{0}" unitref="usd" decimals="-3" scale="3">'
        '<ix:nonfraction name="us-gaap:NetCashProvidedByUsedInOperatingActivities" '
        'contextref="{0}" unitref="usd" decimals="-3" scale="3">50</ix:nonfraction>'
        "</ix:nonfraction>"
    )
    cash[-1] = (
        "<tr><td>Net cash provided by operating activities</td>"
        f"<td>{combined.format('annual')}</td><td>{combined.format('prior')}</td></tr>"
    )
    cash.append(
        "<tr><td>Cash and cash equivalents, beginning of period</td>"
        f"<td>{_fact('CashAndCashEquivalentsAtCarryingValue', 'begin', 118)}</td><td></td></tr>"
    )
    period = _read(_soup(_income(), cash))
    assert (
        period["operating_cash_rows"][-1]["concept"] == "NetCashProvidedByUsedInOperatingActivities"
    )
    _assert_absent(period)
