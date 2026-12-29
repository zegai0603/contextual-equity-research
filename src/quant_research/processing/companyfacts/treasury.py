"""Treasury periods and treasury income."""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from bs4 import BeautifulSoup
from bs4.element import Tag

from quant_research.processing.companyfacts.facts import _parse_date
from quant_research.processing.companyfacts.liabilities import _is_primary_borrowing_row
from quant_research.processing.inline_xbrl import (
    inline_primary_number,
    primary_contexts_and_units,
    primary_duration_rows,
    primary_earnings_namespace,
    primary_hidden_element,
    primary_namespace,
    primary_signed_row,
    treasury_duration_context,
)
from quant_research.processing.normalize import _html_to_text

_TREASURY_CAPTION_SCALES = {"thousands": "1000", "millions": "1000000", "billions": "1000000000"}
_TREASURY_COLUMN_HEADING = re.compile(
    r"(?:(?:19|20)\d{2}|\(?\d{2} weeks\)?|\d{1,2}/\d{1,2}/\d{2,4}|"
    r"[a-z]{3,9}\.? \d{1,2},? (?:19|20)\d{2}|fiscal (?:year )?(?:19|20)\d{2})"
    r"(?:\s+(?:(?:19|20)\d{2}|\(?\d{2} weeks\)?))*",
    re.I,
)


def treasury_unit_caption_row(label: str, cells: list[Any], scale: str) -> bool:
    """A unit caption whose other cells hold only period headings carries no amounts."""
    caption = re.fullmatch(
        r"(\()?\s*(?:\$|dollars|amounts)?\s*(?:and shares\s+)?in (thousands|millions|billions)"
        r"(?:,[^()]*)?(?(1)\))",
        " ".join(label.replace("\u200b", "").split()),
        re.I,
    )
    return bool(
        caption
        and _TREASURY_CAPTION_SCALES[caption.group(2).casefold()] == scale
        and all(
            _TREASURY_COLUMN_HEADING.fullmatch(text)
            for cell in cells
            if re.search(r"\d", text := " ".join(cell.get_text(" ").replace("\u200b", "").split()))
        )
    )


def primary_treasury_period(
    soup: BeautifulSoup, period: dict[str, Any], issuer: str
) -> dict[str, Any]:
    """Inventory the primary statements before classifying nonoperating income."""
    contexts, units = primary_duration_rows(soup, period, issuer)
    context_nodes = {}
    for source_context in soup.find_all("xbrli:context"):
        context_id = str(source_context.get("id", ""))
        if context_id in context_nodes:
            raise ValueError("treasury original contains duplicate context identifiers")
        context_nodes[context_id] = source_context
    pretax_names = {
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic",
    }

    def tables(required: set[str], alternatives: frozenset[str] = frozenset()) -> list[Any]:
        matches = []
        for candidate in soup.find_all("table"):
            names = {
                str(item.get("name", "")).removeprefix("us-gaap:")
                for item in candidate.find_all(
                    "ix:nonfraction", attrs={"contextref": set(contexts)}
                )
            }
            if required <= names and (not alternatives or names & alternatives):
                matches.append(candidate)
        return matches

    def table(required: set[str], alternatives: frozenset[str] = frozenset()) -> Any:
        matches = tables(required, alternatives)
        if len(matches) != 1:
            raise ValueError("treasury primary statement unavailable or ambiguous")
        return matches[0]

    dimensional_rows: list[dict[str, Any]] = []
    revenue_details: list[dict[str, Any]] = []
    displayed_zeros: list[dict[str, Any]] = []
    operating_details: list[dict[str, Any]] = []
    all_contexts, _ = primary_contexts_and_units(soup)

    def shown(cell: Any) -> str:
        return str(cell.get_text(strip=True)).replace("\u200b", "").strip()

    def rows(statement: Any, start: str | None, end: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        active = start is None
        end_item = statement.find(
            "ix:nonfraction", attrs={"name": "us-gaap:" + end, "contextref": set(contexts)}
        )
        end_receipt = (
            primary_signed_row(end_item.find_parent("tr"), end, issuer, contexts, units)
            if end_item
            else None
        )
        end_row = end_item.find_parent("tr") if end_item else None
        statement_columns = {}
        if end_row:
            for fact in end_row.find_all("ix:nonfraction"):
                identity = str(fact.get("contextref", ""))
                bounds = treasury_duration_context(context_nodes.get(identity), issuer)
                if bounds is None or all_contexts.get(identity) != ("", issuer, True):
                    continue
                receipt = primary_signed_row(
                    end_row, end, issuer, {identity: all_contexts[identity]}, units
                )
                if receipt:
                    statement_columns[identity] = receipt | {"start": bounds[0], "end": bounds[1]}
        for row in statement.find_all("tr"):
            items = row.find_all("ix:nonfraction", attrs={"contextref": set(contexts)})
            if not items:
                dimensional = []
                for item in row.find_all("ix:nonfraction"):
                    context = context_nodes.get(str(item.get("contextref", "")))
                    if context is None:
                        continue
                    start_date, end_date = (
                        context.find("xbrli:startdate"),
                        context.find("xbrli:enddate"),
                    )
                    if (
                        start_date is not None
                        and end_date is not None
                        and (start_date.get_text(), end_date.get_text())
                        == (period["start"], period["end"])
                    ):
                        dimensional.append((item, context))
                if start is None and len(dimensional) == 1:
                    item, context = dimensional[0]
                    identifier = context.find("xbrli:identifier")
                    members = context.find_all("xbrldi:explicitmember")
                    label_cell = row.find(["th", "td"])
                    dimensional_label = (
                        label_cell.get_text(" ", strip=True).casefold() if label_cell else ""
                    )
                    if (
                        not result
                        and item.get("name")
                        == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
                        and len(members) == 1
                        and members[0].get("dimension") == "srt:ProductOrServiceAxis"
                        and primary_namespace(members[0], "xbrldi") == "http://xbrl.org/2006/xbrldi"
                        and re.fullmatch(
                            r"https?://fasb\.org/srt/\d{4}",
                            primary_namespace(members[0], "srt") or "",
                        )
                        and not context.find("xbrldi:typedmember")
                        and not re.search(r"interest|investment|insurance", dimensional_label)
                    ):
                        context_id = str(item["contextref"])
                        detail = primary_signed_row(
                            row,
                            "RevenueFromContractWithCustomerExcludingAssessedTax",
                            issuer,
                            {context_id: all_contexts[context_id]}
                            if context_id in all_contexts
                            else {},
                            units,
                            require_aggregate_context=False,
                        )
                        member_prefix, separator, member_name = members[0].get_text().partition(":")
                        member_namespace = primary_namespace(members[0], member_prefix)
                        if (
                            detail is None
                            or Decimal(detail["cash_value"]) <= 0
                            or detail["cash_value"] != detail["value"]
                            or not separator
                            or not member_namespace
                            or not member_name
                            or members[0].find(recursive=False) is not None
                            or treasury_duration_context(context, issuer)
                            != (period["start"], period["end"])
                            or member_namespace
                            != primary_namespace(soup.find("html"), member_prefix)
                            or not re.match(r"https?://", member_namespace)
                            or len(context.find_all(["xbrli:segment", "xbrli:scenario"])) != 1
                            or members[0].parent is None
                            or len(members[0].parent.find_all(recursive=False)) != 1
                        ):
                            raise ValueError("treasury revenue detail does not reproduce")
                        revenue_details.append(
                            detail
                            | {
                                "context": str(context),
                                "member": member_namespace + ":" + member_name,
                                "treatment": "detail_reconciled_to_aggregate_revenue",
                            }
                        )
                        continue
                    allowed_labels = {
                        "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax": {
                            "net revenue",
                            "revenue",
                        },
                        "us-gaap:IncomeTaxExpenseBenefit": {"provision for income taxes"},
                        "us-gaap:DepreciationDepletionAndAmortization": {
                            "depreciation and amortization"
                        },
                    }
                    if (
                        dimensional_label in allowed_labels.get(str(item.get("name")), set())
                        and identifier is not None
                        and identifier.get_text() == issuer
                        and len(members) == 1
                        and members[0].get("dimension") == "us-gaap:StatementBusinessSegmentsAxis"
                        and units.get(str(item.get("unitref"))) == "iso4217:USD"
                        and re.fullmatch(
                            r"https?://fasb\.org/us-gaap/\d{4}",
                            primary_earnings_namespace(item) or "",
                        )
                        and not any(primary_hidden_element(node) for node in (item, *item.parents))
                    ):
                        dimensional_rows.append(
                            {
                                "concept": str(item["name"]),
                                "context_id": str(item["contextref"]),
                                "context": str(context),
                                "source_line": _html_to_text(str(row).encode())[0],
                                "treatment": "displayed_dimension_not_aggregate_money_input",
                            }
                        )
                        continue
                    # Product/service splits of revenue or cost above the bound operating
                    # income row never enter the nonoperating crossfoot; treasury-like
                    # captions, concepts or members still fail as unbound.
                    concept_name = str(item.get("name", "")).removeprefix("us-gaap:")
                    context_id = str(item.get("contextref", ""))
                    if (
                        end in {"NetIncomeLoss", "ProfitLoss"}
                        and not any(entry["concept"] == "OperatingIncomeLoss" for entry in result)
                        and len(members) == 1
                        and members[0].get("dimension") == "srt:ProductOrServiceAxis"
                        and primary_namespace(members[0], "xbrldi") == "http://xbrl.org/2006/xbrldi"
                        and re.fullmatch(
                            r"https?://fasb\.org/srt/\d{4}",
                            primary_namespace(members[0], "srt") or "",
                        )
                        and not context.find("xbrldi:typedmember")
                        and treasury_duration_context(context, issuer)
                        == (period["start"], period["end"])
                        and len(context.find_all(["xbrli:segment", "xbrli:scenario"])) == 1
                        and members[0].parent is not None
                        and len(members[0].parent.find_all(recursive=False)) == 1
                        and units.get(str(item.get("unitref"))) == "iso4217:USD"
                        and context_id in all_contexts
                        and (
                            detail := primary_signed_row(
                                row,
                                concept_name,
                                issuer,
                                {context_id: all_contexts[context_id]},
                                units,
                                require_aggregate_context=False,
                            )
                        )
                        is not None
                        and not re.search(
                            r"interest|invest|insurance|premium|dividend|financ|yield",
                            " ".join(
                                (dimensional_label, str(item.get("name")), members[0].get_text())
                            ),
                            re.I,
                        )
                        and not any(primary_hidden_element(node) for node in (item, *item.parents))
                    ):
                        operating_details.append(
                            detail
                            | {
                                "member": members[0].get_text(),
                                "treatment": "product_or_service_detail_above_operating_income",
                            }
                        )
                        continue
                cells = row.find_all(["th", "td"], recursive=False)
                label = cells[0].get_text(" ", strip=True) if cells else ""
                other_items = row.find_all("ix:nonfraction")
                if (
                    not result
                    and not other_items
                    and end_receipt
                    and end_receipt["scale"] == "1000"
                    and label == "(In Thousands, Except Per Share Amounts)"
                ):
                    column = 0
                    header_years = {}
                    for cell in cells:
                        width = int(cell.get("colspan", "1"))
                        if end_row is None or not 1 <= width <= len(
                            end_row.find_all("td", recursive=False)
                        ):
                            raise ValueError("treasury displayed year column span is invalid")
                        for index in range(column, column + width):
                            header_years[index] = cell.get_text(strip=True)
                        column += width
                    if (
                        not statement_columns
                        or [
                            cell.get_text(strip=True)
                            for cell in cells[1:]
                            if cell.get_text(strip=True)
                        ]
                        != [item["end"][:4] for item in statement_columns.values()]
                        or any(
                            header_years.get(item["column_index"]) != item["end"][:4]
                            for item in statement_columns.values()
                        )
                    ):
                        raise ValueError(
                            "treasury displayed year columns differ from source periods"
                        )
                    continue
                if (
                    not result
                    and not other_items
                    and end_receipt
                    and treasury_unit_caption_row(label, cells[1:], end_receipt["scale"])
                ):
                    continue
                if active and end_receipt and other_items and not dimensional:
                    column = end_receipt["column_index"]
                    if (
                        len(cells) > column
                        and shown(cells[column]) in {"—", "–", "-", "0"}
                        and not primary_hidden_element(cells[column])
                        and not any(primary_hidden_element(node) for node in (row, *row.parents))
                        and not any(
                            primary_hidden_element(node)
                            for node in cells[column].descendants
                            if isinstance(node, Tag)
                        )
                        and all(str(cell.get("colspan", "1")) == "1" for cell in cells)
                        and end_row is not None
                        and len(cells) == len(end_row.find_all(["td", "th"], recursive=False))
                        and all(
                            str(item.get("contextref", "")) in statement_columns
                            and str(item.get("contextref", "")) not in contexts
                            and primary_signed_row(
                                row,
                                str(item.get("name", "")).removeprefix("us-gaap:"),
                                issuer,
                                {str(item["contextref"]): all_contexts[str(item["contextref"])]},
                                units,
                            )
                            is not None
                            for item in other_items
                        )
                        and len({str(item.get("name", "")) for item in other_items}) == 1
                        and all(
                            shown(cell) in {"", "$", "(", ")"}
                            or index
                            in {item["column_index"] for item in statement_columns.values()}
                            for index, cell in enumerate(cells[1:], start=1)
                        )
                    ):
                        displayed_zeros.append(
                            {
                                "concept": str(other_items[0].get("name", "")),
                                "source_line": _html_to_text(str(row).encode())[0],
                                "source_text": label.casefold(),
                                "column_index": column,
                                "value": "0",
                                "treatment": "displayed_zero_without_selected_inline_fact",
                            }
                        )
                        continue
                if (
                    active
                    and (result or re.search(r"[a-zA-Z]", label))
                    and any(
                        re.search(r"\d|^[—–-]$", shown(cell))
                        for cell in (cells[1:] if re.search(r"[a-zA-Z]", label) else cells)
                    )
                ):
                    raise ValueError("treasury primary statement has an unbound numeric row")
                continue
            names = [str(item.get("name", "")) for item in items]
            # A co-tagged subtotal row is the end line; primary_signed_row bounds the pairing.
            name = "us-gaap:" + end if "us-gaap:" + end in names else names[0]
            concept = name.removeprefix("us-gaap:")
            active = active or concept == start
            if not active:
                continue
            receipt = primary_signed_row(row, concept, issuer, contexts, units)
            if receipt is None:
                raise ValueError("treasury primary statement row does not reproduce")
            receipt["signed_display_value"] = receipt.pop("cash_value")
            result.append(receipt)
            if concept == end:
                return result
        raise ValueError("treasury primary statement subtotal unavailable")

    # Consolidated cash statements with noncontrolling interests start from ProfitLoss; the
    # income statement is then read to that same line and must still crossfoot to it.
    earnings = "NetIncomeLoss"
    cash_tables = tables({earnings, "NetCashProvidedByUsedInOperatingActivities"})
    if not cash_tables:
        earnings = "ProfitLoss"
        cash_tables = tables({earnings, "NetCashProvidedByUsedInOperatingActivities"})
    income_table = table({"OperatingIncomeLoss", earnings}, frozenset(pretax_names))
    income = rows(income_table, None, earnings)
    if len(cash_tables) != 1:
        raise ValueError("treasury primary statement unavailable or ambiguous")
    cash = rows(cash_tables[0], earnings, "NetCashProvidedByUsedInOperatingActivities")
    by_concept = {row["concept"]: row for row in income}
    pretax = [row for row in income if row["concept"] in pretax_names]
    if revenue_details and (
        len({row["member"] for row in revenue_details}) != len(revenue_details)
        or sum(Decimal(row["value"]) for row in revenue_details)
        != Decimal(
            by_concept.get("RevenueFromContractWithCustomerExcludingAssessedTax", {}).get(
                "value", "NaN"
            )
        )
    ):
        raise ValueError("treasury product revenue details differ from aggregate")
    if any(
        str(item.get("name", "")).endswith(
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesForeign"
        )
        and inline_primary_number(item) != 0
        for item in soup.find_all("ix:nonfraction", attrs={"contextref": set(contexts)})
    ) and any(row["concept"].endswith("BeforeIncomeTaxesDomestic") for row in pretax):
        raise ValueError("treasury domestic pretax omits foreign scope")
    if (
        len(pretax) != 1
        or len(by_concept) != len(income)
        or (
            "IncomeTaxExpenseBenefit" not in by_concept
            and not any(
                row["concept"] == "us-gaap:IncomeTaxExpenseBenefit" for row in dimensional_rows
            )
        )
        or (
            "IncomeTaxExpenseBenefit" in by_concept
            and (
                Decimal(pretax[0]["signed_display_value"])
                - Decimal(by_concept["IncomeTaxExpenseBenefit"]["signed_display_value"])
                != Decimal(income[-1]["signed_display_value"])
            )
        )
        or cash[0]["signed_display_value"] != income[-1]["signed_display_value"]
        or sum(Decimal(row["signed_display_value"]) for row in cash[:-1])
        != Decimal(cash[-1]["signed_display_value"])
        or Decimal(cash[-1]["signed_display_value"]) != Decimal(str(period["value"]))
    ):
        raise ValueError("treasury primary income or operating-cash crossfoot differs")
    operating_index = next(
        i for i, row in enumerate(income) if row["concept"] == "OperatingIncomeLoss"
    )
    if any(
        re.search(
            r"interest|investment.*(?:income|return)|income.*investment", row["source_text"], re.I
        )
        or re.search(r"InterestIncome|InvestmentIncome", row["concept"])
        for row in income[:operating_index]
    ) or any(
        re.search(
            r"InterestIncomeOperating|InterestAndDividendIncomeOperating|PremiumsEarned|"
            r"InsuranceRevenue|NetInvestmentIncome",
            row["concept"],
        )
        for row in income
    ):
        raise ValueError("treasury operating investment-income scope unresolved")
    pretax_index = income.index(pretax[0])
    nonoperating = income[operating_index + 1 : pretax_index]
    if pretax_index <= operating_index:
        raise ValueError("treasury nonoperating primary statement scope differs")
    if any(
        re.search(r"interest|investment income", row["source_text"], re.I) for row in cash[1:-1]
    ):
        raise ValueError("treasury operating-cash incidence requires reconciliation")
    note_rows = []
    note_statement = None
    if len(nonoperating) > 1 and nonoperating[-1]["concept"] == "NonoperatingIncomeExpense":
        note_rows = nonoperating
        if sum(Decimal(row["signed_display_value"]) for row in note_rows[:-1]) != Decimal(
            note_rows[-1]["signed_display_value"]
        ):
            raise ValueError("treasury primary nonoperating detail crossfoot differs")
        nonoperating = [note_rows[-1]]
        note_statement = _html_to_text(str(income_table).encode())[0]
    if Decimal(income[operating_index]["signed_display_value"]) + sum(
        (
            -1
            if row["source_text"] == "interest expense" and Decimal(row["signed_display_value"]) > 0
            else 1
        )
        * Decimal(row["signed_display_value"])
        for row in nonoperating
    ) != Decimal(pretax[0]["signed_display_value"]):
        raise ValueError("treasury nonoperating income crossfoot differs")
    primary_totals = [row for row in nonoperating if row["concept"] == "NonoperatingIncomeExpense"]
    if primary_totals and not note_rows:
        note = table(
            {"OtherNonoperatingIncomeExpense", "NonoperatingIncomeExpense"},
            frozenset({"InterestIncomeExpenseNonoperatingNet", "InvestmentIncomeInterest"}),
        )
        note_rows = rows(note, None, "NonoperatingIncomeExpense")
        note_statement = _html_to_text(str(note).encode())[0]
        if len(primary_totals) != 1 or (
            sum(Decimal(row["signed_display_value"]) for row in note_rows[:-1])
            != Decimal(note_rows[-1]["signed_display_value"])
            or note_rows[-1]["value"] != primary_totals[0]["value"]
        ):
            raise ValueError("treasury nonoperating note-to-primary crossfoot differs")
    reported_interest = []
    for item in soup.find_all(
        "ix:nonfraction",
        attrs={
            "name": {"us-gaap:InterestPaid", "us-gaap:InterestPaidNet"},
            "contextref": set(contexts),
        },
    ):
        row = item.find_parent("tr")
        receipt = (
            primary_signed_row(
                row, str(item["name"]).removeprefix("us-gaap:"), issuer, contexts, units
            )
            if row
            else None
        )
        if receipt is None or not re.search(r"interest", receipt["source_text"]):
            raise ValueError("treasury paid-interest source differs")
        receipt["signed_display_value"] = receipt.pop("cash_value")
        reported_interest.append(receipt)
    conflicts = []
    income_signals = []
    for item in soup.find_all("ix:nonfraction"):
        concept = str(item.get("name", "")).partition(":")[2]
        context_id = str(item.get("contextref", ""))
        context = context_nodes.get(context_id)
        instant = context.find("xbrli:instant") if context else None
        relevant = context_id in contexts or (
            instant is not None and instant.get_text() == period["end"]
        )
        if context_id in contexts and re.search(
            r"InterestIncome|InvestmentIncome|NonoperatingIncome|OtherIncome", concept
        ):
            income_signals.append(
                {
                    "concept": concept,
                    "context_id": context_id,
                    "source_value": str(inline_primary_number(item)),
                }
            )
        if (
            relevant
            and re.fullmatch(
                r"InterestExpense(?:NonOperating|Debt|Other)?|InterestAndDebtExpense|"
                r"LongTermDebt\w*|ShortTermBorrowings|DebtCurrent|NotesPayable\w*",
                concept,
            )
            and inline_primary_number(item) != 0
        ):
            conflicts.append({"concept": concept, "context_id": context_id})
        if relevant and _is_primary_borrowing_row("", concept) and inline_primary_number(item) != 0:
            conflict = {"concept": concept, "context_id": context_id}
            if conflict not in conflicts:
                conflicts.append(conflict)
    lines = _html_to_text(str(soup).encode())[0].splitlines()
    conflicts.extend(
        {"source_line": line}
        for line in lines
        if re.search(
            r"interest income.{0,100}net of.{0,100}interest expense|"
            r"interest expense (?:was|of|totaled|amounted to)\s*\$?\s*[1-9]",
            line,
            re.I,
        )
    )
    attribution = sorted(
        {
            line
            for line in lines
            if re.search(
                r"\binterest income was primarily attributable to yields on "
                r"money market fund investments\b",
                line,
                re.I,
            )
        }
    )
    treasury_assets = []
    if any(row["concept"] == "InvestmentIncomeInterest" for row in note_rows):
        asset_contexts = {
            identity: context
            for identity, context in all_contexts.items()
            if context == (period["end"], issuer, True)
        }
        for item in soup.find_all(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:AvailableForSaleSecuritiesDebtSecuritiesCurrent",
                "contextref": set(asset_contexts),
            },
        ):
            row = item.find_parent("tr")
            asset = (
                primary_signed_row(
                    row,
                    "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
                    issuer,
                    asset_contexts,
                    units,
                    period_end=period["end"],
                )
                if row
                else None
            )
            if asset is None or Decimal(asset["cash_value"]) != Decimal(asset["value"]):
                raise ValueError("treasury debt-security asset source differs")
            treasury_assets.append(asset)
    return {
        "start": period["start"],
        "end": period["end"],
        "income_rows": income,
        "operating_cash_rows": cash,
        "dimensional_income_rows": dimensional_rows,
        "primary_income_statement": _html_to_text(str(income_table).encode())[0],
        "nonoperating_note_rows": note_rows,
        "nonoperating_note_statement": note_statement,
        "other_income_signals": income_signals,
        "nonoperating_rows": nonoperating,
        "reported_interest_paid": reported_interest,
        "financing_conflicts": conflicts,
        "yield_attribution": attribution,
        **({"revenue_detail_rows": revenue_details} if revenue_details else {}),
        **({"displayed_zero_rows": displayed_zeros} if displayed_zeros else {}),
        **({"operating_detail_rows": operating_details} if operating_details else {}),
        **({"treasury_asset_rows": treasury_assets} if treasury_assets else {}),
    }


def depleted_treasury_residual_forecast(
    forecast: dict[str, Any], scope: dict[str, Any], inventory: dict[str, Any]
) -> dict[str, Any]:
    """Exclude the source-matched residual in the same explicitly assumed forecast."""
    residual = {}
    for name, period in inventory.items():
        notes = period["nonoperating_note_rows"]
        other = [row for row in notes if row["concept"] == "OtherNonoperatingIncomeExpense"]
        interest = [
            row
            for row in notes
            if row["concept"]
            in {
                "InterestIncomeExpenseNonoperatingNet",
                "InvestmentIncomeInterest",
            }
        ]
        expected = (
            forecast["latest_annual_value"]
            if name == "annual"
            else scope["income_observations"][name]["value"]
        )
        if (
            len(other) != 1
            or len(interest) != 1
            or interest[0]["value"] != expected
            or other[0]["source_text"] != "other non-operating income, net"
            or Decimal(other[0]["value"]) != Decimal(other[0]["signed_display_value"])
        ):
            raise ValueError("treasury residual interest-period tieout differs")
        for row in notes:
            concept = row["concept"]
            if concept == "InterestExpenseNonoperating" and (
                row["source_text"] != "interest expense" or Decimal(row["signed_display_value"]) > 0
            ):
                raise ValueError("treasury residual financing incidence differs")
            if concept in {
                "InterestIncomeExpenseNonoperatingNet",
                "InvestmentIncomeInterest",
                "InterestExpenseNonoperating",
                "OtherNonoperatingIncomeExpense",
                "NonoperatingIncomeExpense",
            }:
                continue
            if not (
                concept.endswith(":ReleaseOfNonrecurringTaxReserve")
                and row["source_text"] == "release of nonrecurring tax reserve (1)"
                and Decimal(row["value"]) == 0
            ):
                raise ValueError("treasury residual note component requires reconciliation")
        residual[name] = Decimal(other[0]["signed_display_value"])
    if set(residual) != {"annual", "current_ytd", "prior_ytd"}:
        raise ValueError("treasury residual selected periods differ")
    signed_ltm = residual["annual"] + residual["current_ytd"] - residual["prior_ytd"]
    reserve = max(signed_ltm, Decimal(0))
    return forecast | {
        "method": "depleted_investments_interest_and_residual_forecast",
        "interest_treatment": "retain_paid_interest",
        "value": str(Decimal(forecast["value"]) + reserve),
        "forecast_components": {
            "interest": {"method": "highest_three_annual_net_accruals", "value": forecast["value"]},
            "other_nonoperating": {
                "method": "positive_matched_period_net_accruals_no_negative_credit",
                "observations": {name: str(value) for name, value in residual.items()},
                "signed_ltm": str(signed_ltm),
                "value": str(reserve),
            },
        },
        "assumption_label": (
            "Assumed recurring-cash forecast deduction: historical-peak annual net interest "
            "plus positive matched-period other nonoperating net accruals; no credit for a "
            "negative residual. Retain interest, fees and taxes. Cash/accrual timing and "
            "aggregate CFO adjustments remain uncertain; not measured cash receipts or a bound."
        ),
    }


def gross_treasury_income_forecast(
    forecast: dict[str, Any], inventory: dict[str, Any]
) -> dict[str, Any]:
    """Deduct separately disclosed income while retaining financing costs and taxes."""
    if set(inventory) != {"annual", "current_ytd", "prior_ytd"} or any(
        item["concept"] != "InvestmentIncomeInterest" for item in forecast["observations"]
    ):
        raise ValueError("treasury gross forecast requires comparable gross-income sources")
    observations = {}
    expected = {
        "InvestmentIncomeInterest": "interest income",
        "InterestExpenseNonoperating": "interest expense",
        "OtherNonoperatingIncomeExpense": "miscellaneous income (expense)",
        "NonoperatingIncomeExpense": "total other income",
    }
    for name, period in inventory.items():
        rows = period["nonoperating_note_rows"]
        by_concept = {row["concept"]: row for row in rows}
        if (
            len(rows) != len(expected)
            or set(by_concept) != set(expected)
            or period["dimensional_income_rows"]
            or (
                name != "prior_ytd"
                and (
                    len(period.get("treasury_asset_rows", [])) != 1
                    or Decimal(period["treasury_asset_rows"][0]["value"]) <= 0
                )
            )
            or any(row["source_text"] != expected[row["concept"]] for row in rows)
            or any(
                Decimal(row["value"]) != Decimal(row["signed_display_value"])
                for row in rows
                if row["concept"] != "InterestExpenseNonoperating"
            )
            or Decimal(by_concept["InvestmentIncomeInterest"]["value"]) <= 0
            or Decimal(by_concept["InterestExpenseNonoperating"]["value"]) < 0
            or Decimal(by_concept["InterestExpenseNonoperating"]["signed_display_value"])
            != -Decimal(by_concept["InterestExpenseNonoperating"]["value"])
            or sum(Decimal(row["signed_display_value"]) for row in rows[:-1])
            != Decimal(rows[-1]["signed_display_value"])
            or rows[-1]["concept"] != "NonoperatingIncomeExpense"
            or len(period["other_income_signals"]) != 3
            or any(
                signal["concept"] not in expected
                or signal["source_value"] != by_concept[signal["concept"]]["value"]
                for signal in period["other_income_signals"]
            )
        ):
            raise ValueError("treasury gross-income incidence unresolved")
        observations[name] = {
            "interest": by_concept["InvestmentIncomeInterest"]["value"],
            "other_nonoperating": by_concept["OtherNonoperatingIncomeExpense"]["value"],
        }
    if observations["annual"]["interest"] != forecast["latest_annual_value"]:
        raise ValueError("treasury gross annual sources differ")
    ltm = {
        key: Decimal(observations["annual"][key])
        + Decimal(observations["current_ytd"][key])
        - Decimal(observations["prior_ytd"][key])
        for key in ("interest", "other_nonoperating")
    }
    if ltm["interest"] <= 0:
        raise ValueError("treasury gross income periods are not comparable")
    interest = max(ltm["interest"], Decimal(forecast["value"]))
    residual = max(ltm["other_nonoperating"], Decimal(0))
    return forecast | {
        "method": "gross_interest_and_residual_forecast",
        "interest_treatment": "retain_paid_interest",
        "value": str(interest + residual),
        "forecast_components": {
            "interest": {
                "method": "greater_of_three_annual_peak_and_ltm_gross",
                "value": str(interest),
            },
            "other_nonoperating": {
                "method": "positive_ltm_no_negative_credit",
                "value": str(residual),
            },
        },
        "matched_period_observations": observations,
        "assumption_label": (
            "Assumed recurring-cash forecast deduction: greater of historical-peak annual "
            "and matched-period gross interest accruals, plus positive matched-period other "
            "nonoperating accruals. Retain financing expense and taxes, with no negative "
            "residual credit. Cash/accrual timing remains uncertain; not measured cash "
            "receipts or an absolute bound."
        ),
    }


def primary_treasury_assessment(inventory: dict[str, Any]) -> dict[str, Any]:
    """Classify a matched-period forecast assumption without declaring cash receipts."""
    if set(inventory) not in ({"annual"}, {"annual", "current_ytd", "prior_ytd"}):
        raise ValueError("treasury selected period inventory differs")
    values: dict[str, Decimal | None] = {}
    for name, period in inventory.items():
        income = period["income_rows"]
        nonoperating = period["nonoperating_rows"]
        cash = period["operating_cash_rows"]
        if period["dimensional_income_rows"]:
            raise ValueError("treasury aggregate income statement coverage unresolved")
        operating_index = next(
            i for i, row in enumerate(income) if row["concept"] == "OperatingIncomeLoss"
        )
        if not any(
            row["concept"]
            in {
                "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax",
                "SalesRevenueNet",
                "Revenues",
            }
            for row in income
        ) or any(
            re.search(
                r"InterestIncomeOperating|InterestAndDividendIncomeOperating|PremiumsEarned|InsuranceRevenue|NetInvestmentIncome",
                row["concept"],
            )
            for row in income
        ):
            raise ValueError("treasury nonfinancial income scope unresolved")
        if any(
            re.search(r"interest|investment income", row["source_text"], re.I) for row in cash[1:-1]
        ):
            raise ValueError("treasury operating-cash incidence requires reconciliation")
        target = [
            row for row in nonoperating if row["concept"] == "InterestIncomeExpenseNonoperatingNet"
        ]
        if not target:
            if period["other_income_signals"]:
                raise ValueError("treasury additional income disclosure unresolved")
            if any(
                re.search(r"income|investment|gain|other|net", row["source_text"], re.I)
                for row in nonoperating
            ):
                raise ValueError("treasury nonoperating income aggregate unresolved")
            if any(
                not re.fullmatch(r"interest expense|interest expense, net", row["source_text"])
                or row["concept"]
                not in {"InterestExpense", "InterestExpenseNonOperating", "InterestAndDebtExpense"}
                or Decimal(row["signed_display_value"]) < 0
                for row in nonoperating
            ):
                raise ValueError("treasury nonoperating statement incidence unresolved")
            op = income[operating_index]
            pretax = income[operating_index + 1 + len(nonoperating)]
            if Decimal(op["signed_display_value"]) - sum(
                Decimal(row["signed_display_value"]) for row in nonoperating
            ) != Decimal(pretax["signed_display_value"]):
                raise ValueError("treasury absent-income crossfoot differs")
            values[name] = None
            continue
        if (
            len(nonoperating) != 1
            or len(target) != 1
            or target[0]["source_text"] != "interest income"
            or Decimal(target[0]["value"]) != Decimal(target[0]["signed_display_value"])
            or Decimal(target[0]["value"]) <= 0
            or not period["yield_attribution"]
            or period["financing_conflicts"]
            or len(period["reported_interest_paid"]) != 1
            or Decimal(period["reported_interest_paid"][0]["value"]) != 0
        ):
            raise ValueError("treasury net-income forecast incidence unresolved")
        op = next(row for row in income if row["concept"] == "OperatingIncomeLoss")
        pretax = income[income.index(nonoperating[-1]) + 1]
        if Decimal(op["signed_display_value"]) + Decimal(target[0]["value"]) != Decimal(
            pretax["signed_display_value"]
        ):
            raise ValueError("treasury nonoperating income crossfoot differs")
        values[name] = Decimal(target[0]["value"])
    if all(value is None for value in values.values()):
        return {
            "status": "not_identified",
            "limitation": (
                "No separately identified treasury income in the authenticated primary "
                "inventories; not a reported zero."
            ),
        }
    if any(value is None for value in values.values()):
        raise ValueError("treasury income periods are not comparable")
    amounts = {name: value for name, value in values.items() if value is not None}
    value = amounts["annual"]
    if "current_ytd" in amounts:
        value += amounts["current_ytd"] - amounts["prior_ytd"]
    if value <= 0:
        raise ValueError("treasury matched-period forecast is nonpositive")
    return {
        "status": "assumed",
        "method": "matched_period_nonoperating_net_accrual",
        "interest_treatment": "retain_paid_interest",
        "currency": "USD",
        "value": str(value),
        "assumption_label": (
            "Exclude matched-period net nonoperating interest accruals attributed to money-market "
            "yields from recurring forecasts; retain paid interest and give no tax benefit. "
            "Aggregate working-capital timing and possible accrual netting remain uncertain; "
            "not gross income, cash receipts or a bound."
        ),
    }


def primary_treasury_income_forecast(
    soup: BeautifulSoup, period: dict[str, Any], issuer: str
) -> dict[str, Any]:
    """Source a conservative forecast haircut, never infer cash receipts from accrual income."""
    contexts, _ = primary_duration_rows(soup, period, issuer)
    concepts = {"InterestIncomeExpenseNonoperatingNet", "InvestmentIncomeInterest"}
    items = soup.find_all(
        "ix:nonfraction",
        attrs={"name": {"us-gaap:" + name for name in concepts}, "contextref": set(contexts)},
    )
    if len(items) != 1 or (row := items[0].find_parent("tr")) is None:
        raise ValueError("annual treasury income row unavailable or ambiguous")
    concept = str(items[0]["name"]).removeprefix("us-gaap:")
    observations: dict[str, dict[str, Any]] = {}
    for item in row.find_all("ix:nonfraction"):
        context = soup.find("xbrli:context", attrs={"id": str(item.get("contextref", ""))})
        start = context.find("xbrli:startdate") if context else None
        end = context.find("xbrli:enddate") if context else None
        if start is None or end is None:
            raise ValueError("treasury income requires annual duration contexts")
        dates = {"start": start.get_text(), "end": end.get_text()}
        if (
            _parse_date(dates["start"]) is None
            or _parse_date(dates["end"]) is None
            or not 350
            <= (date.fromisoformat(dates["end"]) - date.fromisoformat(dates["start"])).days
            <= 380
            or dates["end"] > period["end"]
            or date.fromisoformat(period["end"]).year - date.fromisoformat(dates["end"]).year
            not in range(3)
        ):
            raise ValueError("treasury income annual period differs")
        selected, units = primary_duration_rows(soup, dates, issuer)
        receipt = primary_signed_row(row, concept, issuer, selected, units)
        if (
            receipt is None
            or receipt["source_text"] not in {"interest income", "interest income, net"}
            or Decimal(receipt["value"]) != Decimal(receipt["cash_value"])
        ):
            raise ValueError("treasury income fact does not reproduce")
        receipt["signed_display_value"] = receipt.pop("cash_value")
        receipt |= dates
        if dates["end"] in observations and observations[dates["end"]] != receipt:
            raise ValueError("conflicting treasury income periods")
        observations[dates["end"]] = receipt
    if period["end"] not in observations or len(observations) != 3:
        raise ValueError("treasury income requires three disclosed annual observations")
    chronological = sorted(observations.values(), key=lambda item: item["end"])
    if chronological[-1]["start"] != period["start"] or any(
        date.fromisoformat(right["start"]) != date.fromisoformat(left["end"]) + timedelta(days=1)
        for left, right in zip(chronological, chronological[1:], strict=False)
    ):
        raise ValueError("treasury income annual periods must be consecutive")
    value = max(Decimal(item["value"]) for item in observations.values())
    if value <= 0:
        raise ValueError("treasury income forecast haircut requires positive disclosed income")
    return {
        "contract": "sec-treasury-income-forecast.v1",
        "status": "assumed",
        "currency": "USD",
        "value": str(value),
        "latest_annual_value": observations[period["end"]]["value"],
        "observations": chronological,
        "assumption_label": (
            "Deduct the highest of three disclosed annual accrual interest-income observations "
            "from recurring cash forecasts; net income where reported, not measured cash "
            "receipts or an absolute income bound. Retain paid interest; no tax-benefit credit."
        ),
    }


def primary_treasury_income_scope(
    soup: BeautifulSoup, periods: dict[str, Any], issuer: str, haircut: Decimal
) -> dict[str, Any]:
    """Limit the forecast assumption to depleted investments and declining current income."""
    observations = {}
    for name in ("current_ytd", "prior_ytd"):
        period = periods.get(name)
        if not isinstance(period, dict):
            raise ValueError("treasury forecast requires comparable current income periods")
        contexts, units = primary_duration_rows(soup, period, issuer)
        items = soup.find_all(
            "ix:nonfraction",
            attrs={"name": "us-gaap:InvestmentIncomeInterest", "contextref": set(contexts)},
        )
        if len(items) != 1 or (row := items[0].find_parent("tr")) is None:
            raise ValueError("treasury forecast current income row unavailable or ambiguous")
        receipt = primary_signed_row(row, "InvestmentIncomeInterest", issuer, contexts, units)
        if (
            receipt is None
            or receipt["source_text"] != "interest income"
            or Decimal(receipt["value"]) != Decimal(receipt["cash_value"])
        ):
            raise ValueError("treasury forecast current income does not reproduce")
        receipt["signed_display_value"] = receipt.pop("cash_value")
        observations[name] = receipt | {key: period[key] for key in ("start", "end")}
    current, prior = (observations[name] for name in ("current_ytd", "prior_ytd"))
    durations = [
        (date.fromisoformat(item["end"]) - date.fromisoformat(item["start"])).days + 1
        for item in (current, prior)
    ]
    if (
        not 1 <= durations[0] < 350
        or abs(durations[0] - durations[1]) > 1
        or current["start"][5:] != prior["start"][5:]
        or current["end"][5:] != prior["end"][5:]
        or int(current["end"][:4]) != int(prior["end"][:4]) + 1
        or not 0 <= Decimal(current["value"]) <= Decimal(prior["value"])
        or Decimal(current["value"]) * 366 / durations[0] > haircut
    ):
        raise ValueError("treasury forecast current income exceeds supported scope")
    end = date.fromisoformat(current["end"])
    statement = (
        "There were no cash equivalents, short-term marketable securities, or other "
        f"investments as of {end.strftime('%B')} {end.day}, {end.year}."
    )
    lines = _html_to_text(str(soup).encode())[0].splitlines()
    if sum(" ".join(line.split()) == statement for line in lines) != 1:
        raise ValueError("treasury forecast depleted investment scope unavailable")
    contexts, units = primary_contexts_and_units(soup)
    inventory = []
    for item in soup.find_all("ix:nonfraction"):
        concept = str(item.get("name", "")).partition(":")[2]
        if not re.fullmatch(
            r"CashEquivalentsAtCarryingValue|"
            r"MarketableSecurities\w*|(?:Short|Long)TermInvestments|OtherInvestments\w*|"
            r"MoneyMarket\w*|CommercialPaper\w*|AvailableForSaleSecurities\w*|TradingSecurities\w*",
            concept,
        ):
            continue
        context = soup.find("xbrli:context", attrs={"id": str(item.get("contextref", ""))})
        instant = context.find("xbrli:instant") if context else None
        if instant is None or instant.get_text() != current["end"]:
            continue
        if (
            contexts.get(str(item.get("contextref")), (None, None))[1] != issuer
            or units.get(str(item.get("unitref"))) != "iso4217:USD"
            or not str(item.get("name", "")).startswith("us-gaap:")
            or inline_primary_number(item) != 0
            or any(primary_hidden_element(element) for element in (item, *item.parents))
        ):
            raise ValueError("treasury forecast contradictory current investment fact")
        inventory.append({"concept": concept, "context_id": item["contextref"], "value": "0"})
    if not inventory:
        raise ValueError("treasury forecast current investment facts unavailable")
    return {"income_observations": observations, "investment_scope": statement, "facts": inventory}
