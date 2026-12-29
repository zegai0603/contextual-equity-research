"""Parent common earnings and the primary-statement rows it reads."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from quant_research.domain.financials import (
    CapitalClaim,
    CashStatus,
    GAAPStatus,
    LeverageStatus,
    MetricStatus,
    NormalizationPeriod,
    PeriodType,
    SBCTreatment,
    SourceReference,
    TreatmentDisposition,
)
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.facts import (
    _candidate_facts,
    _fact_payload,
    _latest_ltm_fact,
    _latest_point_in_time,
    _parse_date,
    financial_source_metric,
)
from quant_research.processing.companyfacts.tables import _primary_statement_cells
from quant_research.processing.financial_metric_payload import typed_metric_payload
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    inline_primary_number,
    parse_primary,
    primary_contexts_and_units,
    primary_duration_rows,
    primary_earnings_has_fact,
    primary_earnings_namespace,
    primary_earnings_other_income_ambiguous,
    primary_earnings_row,
    primary_hidden_element,
    primary_namespace,
    primary_proof,
    primary_signed_row,
    treasury_duration_context,
)
from quant_research.processing.normalize import _html_to_text


def primary_earnings_gain_key(row: dict[str, Any], period: dict[str, Any]) -> str:
    if period.get("common_eps_attribution") and re.fullmatch(
        r"https?://fasb\.org/us-gaap/\d{4}", str(row.get("namespace_uri", ""))
    ):
        return str(row["concept"]) + ":" + str(row["incidence"])
    return str(row["source_text"])


def primary_earnings_gain_incidence(row: dict[str, Any]) -> tuple[Decimal, str | None]:
    """Keep signed source observations separate from conservative modeled incidence."""
    displayed = Decimal(row["cash_value"])
    label = row["source_text"]
    if row["incidence"] == "cash_reconciliation":
        if re.match(r"gain on\b", label, re.I) and not re.search(r"\bloss(?:es)?\b", label, re.I):
            return abs(displayed), "conservative-caption-gain-magnitude.v1"
        return -displayed, None
    if row["incidence"] == "income_statement":
        expense_first = re.search(r"(?:\(gain\)\s*loss|loss\s*\(gain\))", label, re.I)
        return (-displayed if expense_first else displayed), None
    raise ValueError("gain earnings incidence missing")


def primary_equity_income_attribution(
    soup: Any, period: dict[str, Any], issuer: str
) -> dict[str, Any] | None:
    """Bind parent income to the displayed equity columns and their full rollforward."""
    contexts, units = primary_contexts_and_units(soup)
    nodes = {str(c.get("id")): c for c in soup.find_all("xbrli:context")}
    start, end = str(period["start"]), str(period["end"])
    opening = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
    roles: dict[str, tuple[str, str]] = {}
    for identity, context in nodes.items():
        if identity not in contexts or contexts[identity][1] != issuer:
            continue
        identifier = context.find("xbrli:identifier")
        members = context.find_all("xbrldi:explicitmember")
        bounds = treasury_duration_context(context, issuer)
        instant = context.find("xbrli:instant")
        entity, source_period = context.find("xbrli:entity"), context.find("xbrli:period")
        if (
            [n.name for n in context.find_all(recursive=False)] != ["xbrli:entity", "xbrli:period"]
            or entity is None
            or source_period is None
            or [n.name for n in entity.find_all(recursive=False)]
            not in (["xbrli:identifier"], ["xbrli:identifier", "xbrli:segment"])
            or source_period.find("xbrli:forever") is not None
            or identifier is None
            or identifier.get("scheme") != "http://www.sec.gov/CIK"
            or identifier.get_text() != issuer
            or identifier.find(recursive=False) is not None
        ):
            continue
        if bounds != (start, end) and (instant is None or instant.get_text() not in {opening, end}):
            continue
        role = "total"
        if not contexts[identity][2]:
            if (
                len(members) != 1
                or context.find("xbrli:segment") is None
                or context.find("xbrli:segment").find_all(recursive=False) != members
                or members[0].find(recursive=False) is not None
                or members[0].get("dimension") != "us-gaap:StatementEquityComponentsAxis"
                or members[0].get_text()
                not in {"us-gaap:ParentMember", "us-gaap:NoncontrollingInterestMember"}
                or primary_namespace(members[0], "xbrldi") != "http://xbrl.org/2006/xbrldi"
                or re.fullmatch(
                    r"https?://fasb\.org/us-gaap/\d{4}",
                    primary_namespace(members[0], "us-gaap") or "",
                )
                is None
            ):
                continue
            role = "parent" if members[0].get_text() == "us-gaap:ParentMember" else "nci"
        if bounds != (start, end) and [n.name for n in source_period.find_all(recursive=False)] != [
            "xbrli:instant"
        ]:
            continue
        roles[identity] = (role, "duration" if bounds == (start, end) else instant.get_text())
    parent_tags = [
        f
        for f in soup.find_all("ix:nonfraction", attrs={"name": "us-gaap:ProfitLoss"})
        if roles.get(str(f.get("contextref"))) == ("parent", "duration")
    ]
    if not parent_tags:
        return None
    if len(parent_tags) != 1:
        raise ValueError("equity income parent observation ambiguous")
    income_row = parent_tags[0].find_parent("tr")
    table = parent_tags[0].find_parent("table")
    if table is None or income_row is None:
        raise ValueError("equity income statement unavailable")

    # Continuation tables inherit only the immediately preceding equity statement header.
    header_table = table
    header = None
    for candidate in (table, table.find_previous("table")):
        if candidate is None:
            continue
        for row in candidate.find_all("tr"):
            spans = _primary_statement_cells(row)
            named = [(a, b, c.get_text(" ", strip=True)) for a, b, c in spans]
            if any(
                re.fullmatch(r"Non-?\s*Controlling Interests", text, re.I) for _, _, text in named
            ):
                header = named
                header_table = candidate
                break
        if header:
            break
    if header is None or not re.search(
        r"Consolidated Statements of Changes in Equity",
        header_table.get_text(" ", strip=True),
        re.I,
    ):
        raise ValueError("equity income column header unavailable")
    columns = {}
    for a, b, text in header:
        if re.fullmatch(r"Non-?\s*Controlling Interests", text, re.I):
            columns["nci"] = (a, b)
        elif text == "Total Equity":
            columns["total"] = (a, b)
        elif re.search(r"\S.+ Stockholders['’] Equity$", text):
            columns["parent"] = (a, b)
    if len(columns) != 3 or len(set(columns.values())) != 3:
        raise ValueError("equity income columns ambiguous")
    table_rows = table.find_all("tr")
    income_index = next(i for i, row in enumerate(table_rows) if row is income_row)
    begins = [
        i
        for i in range(income_index)
        if table_rows[i].get_text(" ", strip=True).startswith("Balance at")
    ]
    ends = [
        i
        for i in range(income_index + 1, len(table_rows))
        if table_rows[i].get_text(" ", strip=True).startswith("Balance at")
    ]
    if not begins or not ends:
        raise ValueError("equity income rollforward incomplete")
    selected = [
        row
        for row in table_rows[begins[-1] : ends[0] + 1]
        if row.get_text(strip=True) or row.find("ix:nonfraction")
    ]
    ledger = []
    fact_rows = []
    movement_lines = []
    parent_row = None
    for index, row in enumerate(selected):
        spans = _primary_statement_cells(row)
        if any(c.get("rowspan", "1") != "1" for _, _, c in spans):
            raise ValueError("equity income row spans unsupported")
        label = spans[0][2].get_text(" ", strip=True).casefold()
        if index not in {0, len(selected) - 1} and label not in {
            "net income",
            "activity related to non-controlling interests",
            "other comprehensive income (loss)",
            "dividends",
            "purchases of treasury stock",
            "share-based payments",
        }:
            raise ValueError("equity income rollforward movement unresolved")
        line = {"label": label, "source_line": _html_to_text(str(row).encode())[0], "columns": {}}
        values = {}
        for role, (left, right) in columns.items():
            region = [c for a, b, c in spans if left <= a and b <= right]
            if not region or any(a < left < b or a < right < b for a, b, _ in spans):
                raise ValueError("equity income shifted column")
            facts = [f for cell in region for f in cell.find_all("ix:nonfraction")]
            display = " ".join(c.get_text(" ", strip=True) for c in region).strip()
            if not facts:
                if re.sub(r"[\s$]", "", display) not in {"", "—", "–", "-"}:
                    raise ValueError("equity income unbound column value")
                line["columns"][role] = {"display": display, "fact": None}
                values[role] = Decimal(0)  # Rollforward arithmetic only; no reported-zero fact.
                continue
            context_id = str(facts[0].get("contextref"))
            expected_period = (
                opening if index == 0 else end if index == len(selected) - 1 else "duration"
            )
            if roles.get(context_id) != (role, expected_period):
                raise ValueError("equity income context/column differs")
            name = str(facts[0].get("name"))
            if any(f.get("contextref") != context_id or f.get("name") != name for f in facts):
                raise ValueError("equity income column facts conflict")
            if re.fullmatch(
                r"https?://fasb\.org/us-gaap/\d{4}", primary_earnings_namespace(facts[0]) or ""
            ) is None and not re.fullmatch(
                r"https?://[^/]+/\d{8}", primary_earnings_namespace(facts[0]) or ""
            ):
                raise ValueError("equity income namespace invalid")
            expected_concepts = {
                "other comprehensive income (loss)": {"OtherComprehensiveIncomeLossNetOfTax"},
                "dividends": {"DividendsCommonStockCash"},
                "purchases of treasury stock": {
                    "TreasuryStockValueAcquiredCostMethodTradeDateBasis",
                    "TreasuryStockValueAcquiredCostMethod",
                },
                "share-based payments": {
                    "AdjustmentsToAdditionalPaidInCapitalSharebasedCompensationRequisiteServicePeriodRecognitionValue"
                },
            }
            if (
                label in expected_concepts
                and name.rsplit(":", 1)[-1] not in expected_concepts[label]
            ):
                raise ValueError("equity income movement concept differs")
            if not name.startswith("us-gaap:") and primary_earnings_namespace(facts[0]) != (
                soup.find("html") or {}
            ).get("xmlns:" + name.split(":")[0]):
                raise ValueError("equity income issuer namespace rebound")
            parsed = primary_signed_row(
                row,
                name.removeprefix("us-gaap:"),
                issuer,
                {context_id: contexts[context_id]},
                units,
                "" if expected_period == "duration" else expected_period,
                require_aggregate_context=False,
            )
            if parsed is None:
                raise ValueError("equity income displayed fact invalid")
            if (
                index in {0, len(selected) - 1}
                and name
                != "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"
            ):
                raise ValueError("equity balance concept differs")
            if label == "net income" and name != "us-gaap:ProfitLoss":
                raise ValueError("equity income concept differs")
            parsed["namespace_uri"] = primary_earnings_namespace(facts[0])
            fact_rows.append(parsed)
            values[role] = Decimal(parsed["cash_value"])
            line["columns"][role] = {"display": display, "fact": parsed}
            if label == "net income" and role == "parent":
                parent_row = parsed
        if values["parent"] + values["nci"] != values["total"]:
            raise ValueError("equity income aggregate attribution differs")
        if label == "net income" and (values["nci"] != 0 or parent_row is None):
            raise ValueError("equity income nonzero or missing attribution")
        if label == "activity related to non-controlling interests":
            if values["parent"] != 0 or any(
                c["fact"]
                and c["fact"]["concept"] != "NetIncomeLossAttributableToNoncontrollingInterest"
                for c in line["columns"].values()
            ):
                raise ValueError("equity movement attribution differs")
            movement_lines.append(line["source_line"])
        line["signed_values"] = {role: str(value) for role, value in values.items()}
        ledger.append(line)
    for role in columns:
        if sum((Decimal(row["signed_values"][role]) for row in ledger[:-1]), Decimal(0)) != Decimal(
            ledger[-1]["signed_values"][role]
        ):
            raise ValueError("equity income rollforward does not reconcile")
    aggregate_contexts, _ = primary_duration_rows(soup, period, issuer)
    forbidden = {
        "ParticipatingSecuritiesDistributedAndUndistributedEarningsLossBasic",
        "PreferredStockDividendsAndOtherAdjustments",
    }
    for fact in soup.find_all(
        "ix:nonfraction",
        attrs={
            "contextref": {identity for identity, (_, kind) in roles.items() if kind == "duration"}
        },
    ):
        name = str(fact.get("name", "")).removeprefix("us-gaap:")
        if name in forbidden or (
            name == "NetIncomeLossAttributableToNoncontrollingInterest"
            and _html_to_text(str(fact.find_parent("tr")).encode())[0] not in movement_lines
        ):
            raise ValueError("equity income outside attribution unresolved")
    eps = []
    for candidate in soup.find_all("table"):
        text = candidate.get_text(" ", strip=True)
        if (
            "Numerator" not in text
            or not re.search(r"Earnings per Share", text, re.I)
            or not primary_earnings_has_fact(
                candidate, "WeightedAverageNumberOfSharesOutstandingBasic", aggregate_contexts
            )
        ):
            continue
        for row in candidate.find_all("tr"):
            parsed = primary_earnings_row(row, issuer, aggregate_contexts, units)
            if parsed and parsed["concept"] == "ProfitLoss":
                eps.append(parsed)
    if (
        len(eps) != 1
        or parent_row is None
        or Decimal(eps[0]["value"]) != Decimal(parent_row["value"])
    ):
        raise ValueError("equity income common EPS numerator unresolved")
    return {
        "contract": "primary-equity-income-attribution.v1",
        "start": start,
        "end": end,
        "parent_row": parent_row,
        "common_row": eps[0],
        "rows": fact_rows,
        "ledger": ledger,
        "movement_lines": movement_lines,
        "header": _html_to_text(str(header_table).encode())[0],
        "statement": _html_to_text(str(table).encode())[0],
        "scope": (
            "Parent common earnings only; blank/dash cells are not reported zero facts or "
            "cash-flow ownership; NCI book balances retained."
        ),
    }


def _primary_earnings_income_table(soup: Any, contexts: dict[str, Any]) -> Any | None:
    tables = [
        table
        for table in soup.find_all("table")
        if all(
            primary_earnings_has_fact(table, name, contexts)
            for name in ("OperatingIncomeLoss", "IncomeTaxExpenseBenefit")
        )
        and any(
            primary_earnings_has_fact(table, name, contexts)
            for name in ("NetIncomeLoss", "ProfitLoss")
        )
    ]
    if len(tables) > 1:
        # Segment totals repeat aggregate income, but do not present common EPS.
        tables = [
            table
            for table in tables
            if primary_earnings_has_fact(table, "EarningsPerShareBasic", contexts)
        ]
    return tables[0] if len(tables) == 1 else None


def primary_common_eps_attribution(
    soup: Any, table: Any, period: dict[str, Any], issuer: str
) -> dict[str, Any] | None:
    """Bind an issuer-captioned parent amount to an explicit common EPS numerator."""
    contexts, units = primary_duration_rows(soup, period, issuer)
    if soup.find(
        "ix:nonfraction",
        attrs={
            "name": "us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic",
            "contextref": set(contexts),
        },
    ):
        return None
    parsed = [
        row
        for tr in table.find_all("tr")
        if (row := primary_earnings_row(tr, issuer, contexts, units)) is not None
    ]
    names = [
        tag.get_text(" ", strip=True).casefold()
        for tag in soup.find_all("ix:nonnumeric", attrs={"name": "dei:EntityRegistrantName"})
        if not any(primary_hidden_element(e) for e in (tag, *tag.parents))
        and re.fullmatch(r"https?://xbrl\.sec\.gov/dei/\d{4}", primary_namespace(tag, "dei") or "")
    ]
    if len(set(names)) != 1:
        return None
    caption = "net income attributable to " + names[0]
    parents = [r for r in parsed if r["concept"] == "NetIncomeLoss" and r["source_text"] == caption]
    if len(parents) != 1:
        return None
    parent = parents[0]
    by_name = {r["concept"]: r for r in parsed}
    total = by_name.get("ProfitLoss")
    nci = by_name.get("NetIncomeLossAttributableToNoncontrollingInterest")
    if (
        total is None
        or nci is None
        or any(Decimal(r["value"]) != Decimal(r["cash_value"]) for r in (total, nci, parent))
        or Decimal(total["value"]) - Decimal(nci["value"]) != Decimal(parent["value"])
    ):
        raise ValueError("common EPS parent attribution does not reconcile")
    if any(
        soup.find("ix:nonfraction", attrs={"name": "us-gaap:" + name, "contextref": set(contexts)})
        for name in (
            "ParticipatingSecuritiesDistributedAndUndistributedEarningsLossBasic",
            "PreferredStockDividendsAndOtherAdjustments",
        )
    ):
        raise ValueError("common EPS other numerator claim unresolved")
    for identity in contexts:
        context = soup.find("xbrli:context", attrs={"id": identity})
        entity, bounds = context.find("xbrli:entity"), context.find("xbrli:period")
        identifier = entity.find("xbrli:identifier") if entity else None
        if (
            identifier is None
            or identifier.get("scheme") != "http://www.sec.gov/CIK"
            or context.find_all(recursive=False) != [entity, bounds]
            or entity.find_all(recursive=False) != [identifier]
            or [n.name for n in bounds.find_all(recursive=False)]
            != ["xbrli:startdate", "xbrli:enddate"]
        ):
            raise ValueError("common EPS context shape invalid")
    common = []
    for candidate in soup.find_all("table"):
        text = candidate.get_text(" ", strip=True).casefold()
        if "numerator for basic and diluted earnings per share" not in text:
            continue
        for tr in candidate.find_all("tr"):
            row = primary_earnings_row(tr, issuer, contexts, units)
            if row and row["source_text"] == "net income available to common shareholders":
                if row["concept"] not in {"NetIncomeLoss", "IncomeLossFromContinuingOperations"}:
                    raise ValueError("common EPS numerator concept differs")
                common.append((candidate, row))
    heading = caption + " per share of common stock:"
    headings = [
        tr
        for tr in table.find_all("tr")
        if tr.get_text(" ", strip=True).casefold() == heading
        and not any(primary_hidden_element(e) for e in (tr, *tr.parents, *tr.find_all()))
    ]
    if common:
        if len(common) != 1 or Decimal(common[0][1]["value"]) != Decimal(parent["value"]):
            raise ValueError("common EPS numerator differs from parent")
        eps_table, common_row = common[0]
    elif len(headings) == 1:
        eps_table, common_row = table, parent
    else:
        raise ValueError("common EPS caption/numerator unavailable")
    if Decimal(common_row["value"]) != Decimal(common_row["cash_value"]):
        raise ValueError("common EPS numerator displayed sign differs")

    def fact(concepts: tuple[str, ...], shares: bool) -> dict[str, Any]:
        items = eps_table.find_all(
            "ix:nonfraction",
            attrs={"name": {"us-gaap:" + c for c in concepts}, "contextref": set(contexts)},
        )
        if len(items) != 1:
            raise ValueError("common EPS fact unavailable or ambiguous")
        item = items[0]
        unit_nodes = soup.find_all("xbrli:unit", attrs={"id": str(item.get("unitref"))})
        if len(unit_nodes) != 1:
            raise ValueError("common EPS unit ambiguous")
        unit = unit_nodes[0]
        measures = unit.find_all("xbrli:measure")
        if (
            [n.name for n in unit.find_all(recursive=False)]
            != (["xbrli:measure"] if shares else ["xbrli:divide"])
            or [m.get_text(strip=True) for m in measures]
            != (["xbrli:shares"] if shares else ["iso4217:USD", "xbrli:shares"])
            or any(m.find_all(recursive=False) for m in measures)
            or any(
                primary_namespace(n, "xbrli") != "http://www.xbrl.org/2003/instance"
                for n in [unit, *unit.find_all()]
            )
            or any(
                primary_namespace(m, m.get_text(strip=True).split(":")[0])
                != (
                    "http://www.xbrl.org/2003/instance"
                    if m.get_text(strip=True) == "xbrli:shares"
                    else "http://www.xbrl.org/2003/iso4217"
                )
                for m in measures
            )
            or (
                not shares
                and [n.name for n in unit.find("xbrli:divide").find_all(recursive=False)]
                != ["xbrli:unitnumerator", "xbrli:unitdenominator"]
            )
            or (
                not shares
                and any(
                    branch.find_all(recursive=False) != [measure]
                    for branch, measure in zip(
                        unit.find("xbrli:divide").find_all(recursive=False), measures, strict=True
                    )
                )
            )
        ):
            raise ValueError("common EPS unit differs")
        cell = item.find_parent("td")
        value = inline_primary_number(item)
        if (
            cell is None
            or len(cell.find_all("ix:nonfraction")) != 1
            or any(primary_hidden_element(e) for e in (item, *item.parents))
            or value is None
            or value <= 0
            or re.sub(r"[\s,$]", "", cell.get_text()) != re.sub(r"[\s,$]", "", item.get_text())
        ):
            raise ValueError("common EPS visible fact differs")
        decimals = str(item.get("decimals", ""))
        if decimals != "INF" and (
            re.fullmatch(r"-?\d{1,2}", decimals) is None or not -6 <= int(decimals) <= 6
        ):
            raise ValueError("common EPS precision unavailable")
        display_value = Decimal(item.get_text(strip=True).replace(",", ""))
        exponent = display_value.as_tuple().exponent
        assert isinstance(exponent, int)
        quantum = Decimal(10) ** (exponent + int(item.get("scale", "0")))
        return {
            "concept": str(item["name"]),
            "context_id": str(item["contextref"]),
            "unit": "shares" if shares else "USD/shares",
            "value": str(value),
            "decimals": decimals,
            "display_quantum": str(quantum),
            "source_line": _html_to_text(str(item.find_parent("tr")).encode())[0],
        }

    basic_shares = fact(("WeightedAverageNumberOfSharesOutstandingBasic",), True)
    eps = fact(("EarningsPerShareBasic", "IncomeLossFromContinuingOperationsPerBasicShare"), False)
    shares_value, eps_value = Decimal(basic_shares["value"]), Decimal(eps["value"])
    share_half = Decimal(basic_shares["display_quantum"]) / 2
    eps_half = Decimal(eps["display_quantum"]) / 2
    numerator = Decimal(parent["value"])
    if (
        not (shares_value - share_half) * (eps_value - eps_half)
        <= numerator
        <= (shares_value + share_half) * (eps_value + eps_half)
    ):
        raise ValueError("common EPS numerator/share crossfoot differs")
    return {
        "contract": "primary-common-eps-attribution.v1",
        "start": period["start"],
        "end": period["end"],
        "parent_row": parent,
        "common_row": common_row,
        "total_row": total,
        "nci_row": nci,
        "basic_eps": eps,
        "basic_shares": basic_shares,
        "heading": heading if eps_table is table else None,
        "statement": _html_to_text(str(eps_table).encode())[0],
    }


def primary_earnings_source_rows(soup: Any, period: dict[str, Any], issuer: str) -> dict[str, Any]:
    """Select original statement roles before matching copied fact receipts."""
    contexts, units = primary_duration_rows(soup, period, issuer)
    table = _primary_earnings_income_table(soup, contexts)
    income = [table] if table is not None else []
    cash = [
        table
        for table in soup.find_all("table")
        if primary_earnings_has_fact(table, "NetCashProvidedByUsedInOperatingActivities", contexts)
    ]
    if len(income) != 1 or len(cash) != 1:
        raise ValueError("original earnings statement role differs")

    def rows(container: Any) -> list[dict[str, Any]]:
        return [
            parsed
            for row in container.find_all("tr")
            if (parsed := primary_earnings_row(row, issuer, contexts, units)) is not None
        ]

    income_rows = rows(income[0])
    equity = (
        primary_equity_income_attribution(soup, period, issuer)
        if not any(r["concept"] == "NetIncomeLoss" for r in income_rows)
        else None
    )
    return {
        "common_eps_attribution": primary_common_eps_attribution(soup, income[0], period, issuer),
        "equity_income_attribution": equity,
        "financing_forecast": primary_earnings_financing_forecast(soup, period, issuer)
        if equity
        else None,
        "nonoperating_income_forecast": primary_earnings_nonoperating_rows(
            _html_to_text(str(income[0]).encode())[0], income_rows, rows(cash[0])
        ),
        "income_rows": income_rows,
        "cash_rows": rows(cash[0]),
        "attribution_rows": rows(soup) + (equity["rows"] if equity else []),
        "tables": list(
            dict.fromkeys(_html_to_text(str(table).encode())[0] for table in (income[0], cash[0]))
        ),
    }


def primary_earnings_nonoperating_rows(
    statement: str, rows: list[dict[str, Any]], cash_rows: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Reconcile a complete nonoperating block before excluding its net contributions."""
    by_name = {row["concept"]: row for row in rows}
    needed = {
        "OperatingIncomeLoss",
        "InvestmentIncomeNet",
        "InterestExpenseNonoperating",
        "OtherNonoperatingIncomeExpense",
        "NonoperatingIncomeExpense",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeTaxExpenseBenefit",
        "ProfitLoss",
    }
    if not needed <= set(by_name):
        return None
    gain = [
        r
        for r in rows
        if r["concept"].rsplit(":", 1)[-1]
        in {
            "EquitySecuritiesFvNiGainLoss",
            "EquitySecuritiesFVNIAndWithoutReadilyDeterminableFairValueGainLoss",
        }
    ]
    if len(gain) != 1 or gain[0]["source_text"] != "gains (losses) on equity investments, net":
        return None
    chosen = [by_name[n] for n in needed] + gain
    if len({r["source_line"] for r in chosen}) != len(chosen):
        return None
    operating = by_name["OperatingIncomeLoss"]
    net = by_name["ProfitLoss"]
    start, end = statement.find(operating["source_line"]), statement.find(net["source_line"])
    if not 0 <= start < end:
        return None
    lines = {
        line
        for line in statement[start : end + len(net["source_line"])].splitlines()
        if "|" in line and re.search(r"\d", line.partition("|")[2])
    }
    if lines != {r["source_line"] for r in chosen}:
        return None
    if any(
        Decimal(row["value"]) != Decimal(row["cash_value"])
        for row in chosen
        if row["concept"] != "InterestExpenseNonoperating"
    ):
        return None
    values = {name: Decimal(row["cash_value"]) for name, row in by_name.items()}
    pretax = values[
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest"
    ]
    gain_value = Decimal(gain[0]["cash_value"])
    if (
        values["InterestExpenseNonoperating"] > 0
        or values["IncomeTaxExpenseBenefit"] < 0
        or values["OperatingIncomeLoss"] + values["NonoperatingIncomeExpense"] != pretax
        or pretax - values["IncomeTaxExpenseBenefit"] != values["ProfitLoss"]
        or values["InvestmentIncomeNet"]
        + values["OtherNonoperatingIncomeExpense"]
        + values["InterestExpenseNonoperating"]
        + gain_value
        != values["NonoperatingIncomeExpense"]
    ):
        return None
    correction = [
        r
        for r in cash_rows
        if r["concept"] == "EquitySecuritiesFvNiRealizedGainLoss"
        and r["source_text"] == "(gains) losses on equity investments, net"
    ]
    if len(correction) != 1 or -Decimal(correction[0]["cash_value"]) != gain_value:
        return None
    return {
        "contract": "parent-nonoperating-source-net-forecast.v1",
        "rows": sorted(chosen, key=lambda row: statement.index(row["source_line"])),
        "cash_gain_reconciliation": correction[0],
        "gain_lines": [gain[0]["source_line"], correction[0]["source_line"]],
        "values": {
            name: str(value)
            for name, value in {
                "investment_income_net": values["InvestmentIncomeNet"],
                "other_nonoperating_net": values["OtherNonoperatingIncomeExpense"],
                "equity_investment_gain_loss": gain_value,
            }.items()
        },
    }


def primary_earnings_financing_forecast(
    soup: Any, period: dict[str, Any], issuer: str
) -> dict[str, Any] | None:
    """Reserve full new-note/CP annual cost; the floating-rate proxy remains an assumption."""
    contexts, units = primary_contexts_and_units(soup)
    nodes = {str(c.get("id")): c for c in soup.find_all("xbrli:context")}
    end = str(period["end"])
    # This receipt compares an interim balance with the prior year end. Historical
    # annual earnings do not establish the current forward financing burden.
    if end.endswith("-12-31"):
        return None
    if re.search(
        r"capitaliz\w*.{0,80}interest|interest.{0,80}capitaliz",
        soup.get_text(" ", strip=True),
        re.I,
    ):
        raise ValueError("capitalized interest requires separate forward expense reconciliation")
    prior = f"{date.fromisoformat(end).year - 1}-12-31"
    tables = [
        t
        for t in soup.find_all("table")
        if "Effective Interest Rate" in t.get_text(" ", strip=True)
        and t.find(
            "ix:nonfraction", attrs={"name": "us-gaap:DebtLongtermAndShorttermCombinedAmount"}
        )
    ]
    if len(tables) != 1:
        return None
    table = tables[0]
    totals_scope = table.find_all(
        "ix:nonfraction", attrs={"name": "us-gaap:DebtLongtermAndShorttermCombinedAmount"}
    )
    if not any(contexts.get(str(f.get("contextref"))) == (end, issuer, True) for f in totals_scope):
        return None
    labels = {
        date.fromisoformat(d).strftime("%B %d, %Y").replace(" 0", " "): d for d in (end, prior)
    }
    headers = [
        spans
        for row in table.find_all("tr")
        if (spans := _primary_statement_cells(row))
        and any(c.get_text(" ", strip=True) == "Effective Interest Rate" for _, _, c in spans)
    ]
    if len(headers) != 1:
        raise ValueError("financing displayed period header unavailable")
    columns = {
        d: (a, b)
        for a, b, c in headers[0]
        if (d := labels.get(c.get_text(" ", strip=True))) is not None
    }
    if set(columns) != {end, prior} or columns[end][0] >= columns[prior][0]:
        raise ValueError("financing displayed period columns differ")
    for row in table.find_all("tr"):
        for _, _, cell in _primary_statement_cells(row):
            if re.fullmatch(
                r"[($\s]*[0-9][0-9,.]*[%\s)]*", cell.get_text(" ", strip=True)
            ) and not cell.find("ix:nonfraction"):
                raise ValueError("financing unbound numeric table cell")

    def identity(fact: Any, instant: str | None = None) -> list[list[str]]:
        key = str(fact.get("contextref"))
        context = nodes.get(key)
        if context is None or key not in contexts or contexts[key][1] != issuer:
            raise ValueError("financing source context invalid")
        identifier = context.find("xbrli:identifier")
        if (
            identifier is None
            or identifier.get("scheme") != "http://www.sec.gov/CIK"
            or identifier.get_text() != issuer
        ):
            raise ValueError("financing source issuer invalid")
        children = context.find_all(recursive=False)
        entity = context.find("xbrli:entity")
        bounds = context.find("xbrli:period")
        if (
            [c.name for c in children] != ["xbrli:entity", "xbrli:period"]
            or [c.name for c in entity.find_all(recursive=False)]
            != ["xbrli:identifier", "xbrli:segment"]
            or identifier.find(recursive=False) is not None
            or (
                instant is not None
                and (
                    [c.name for c in bounds.find_all(recursive=False)] != ["xbrli:instant"]
                    or bounds.find("xbrli:instant").find(recursive=False) is not None
                )
            )
        ):
            raise ValueError("financing context shape invalid")
        if instant is not None and contexts[key][0] != instant:
            raise ValueError("financing source date invalid")
        members = context.find_all("xbrldi:explicitmember")
        pairs = {str(m.get("dimension")): m.get_text() for m in members}
        kinds = {
            "us-gaap:LongtermDebtTypeAxis": "us-gaap:SeniorNotesMember",
            "us-gaap:ShortTermDebtTypeAxis": "us-gaap:CommercialPaperMember",
        }
        instrument = pairs.pop("us-gaap:DebtInstrumentAxis", "")
        if (
            len(members) != 2
            or len(pairs) != 1
            or any(kinds.get(axis) != member for axis, member in pairs.items())
            or instrument.count(":") != 1
            or instrument.startswith("us-gaap:")
            or not (soup.find("html") or {}).get("xmlns:" + instrument.split(":")[0])
            or any(primary_namespace(m, "xbrldi") != "http://xbrl.org/2006/xbrldi" for m in members)
            or any(
                re.fullmatch(
                    r"https?://fasb\.org/us-gaap/\d{4}", primary_namespace(m, "us-gaap") or ""
                )
                is None
                for m in members
            )
            or any(
                primary_namespace(m, instrument.split(":")[0])
                != (soup.find("html") or {}).get("xmlns:" + instrument.split(":")[0])
                for m in members
            )
            or context.find("xbrli:scenario") is not None
            or context.find("xbrli:segment").find_all(recursive=False) != members
            or (
                instant is None
                and treasury_duration_context(context, issuer) != (str(period["start"]), end)
            )
        ):
            raise ValueError("financing instrument scope invalid")
        return [[str(m.get("dimension")), m.get_text()] for m in members]

    def number(fact: Any, *, rate: bool = False) -> Decimal:
        if any(primary_hidden_element(e) for e in (fact, *fact.parents)):
            raise ValueError("financing hidden source value")
        value = inline_primary_number(fact)
        unit = soup.find("xbrli:unit", id=fact.get("unitref"))
        if (
            value is None
            or unit is None
            or len(soup.find_all("xbrli:unit", id=unit.get("id"))) != 1
        ):
            raise ValueError("financing numeric source unavailable")
        if rate:
            measure = unit.find("xbrli:measure")
            if (
                measure is None
                or unit.find_all(recursive=False) != [measure]
                or measure.find(recursive=False) is not None
                or measure.get_text() != "xbrli:pure"
                or any(
                    primary_namespace(n, "xbrli") != "http://www.xbrl.org/2003/instance"
                    for n in (unit, measure)
                )
                or not 0 < value < 1
            ):
                raise ValueError("financing rate source invalid")
        elif units.get(str(fact.get("unitref"))) != "iso4217:USD" or value < 0:
            raise ValueError("financing principal source invalid")
        if not rate and fact.find_parent("table") is table:
            actual = contexts.get(str(fact.get("contextref")))
            cell = fact.find_parent(["td", "th"])
            positions = [
                (a, b) for a, b, c in _primary_statement_cells(fact.find_parent("tr")) if c is cell
            ]
            expected = columns.get(actual[0] if actual else "")
            if (
                expected is None
                or len(positions) != 1
                or not (expected[0] <= positions[0][0] < positions[0][1] <= expected[1])
            ):
                raise ValueError("financing displayed amount column differs")
        return value

    inventory: list[dict[str, Any]] = []
    new: list[tuple[Any, dict[str, Any]]] = []
    cp: tuple[Any, dict[str, Any]] | None = None
    totals = None
    for row in table.find_all("tr"):
        facts = row.find_all(
            "ix:nonfraction",
            attrs={"name": ["us-gaap:DebtInstrumentCarryingAmount", "us-gaap:CommercialPaper"]},
        )
        if not facts:
            continue
        if len(facts) != 2:
            raise ValueError("financing debt inventory ambiguous")
        current, previous = facts
        if contexts.get(str(current.get("contextref"))) == (end, issuer, True):
            if totals is not None or contexts.get(str(previous.get("contextref"))) != (
                prior,
                issuer,
                True,
            ):
                raise ValueError("financing total scope invalid")
            totals = (number(current), number(previous))
            continue
        if identity(current, end) != identity(previous, prior):
            raise ValueError("financing instrument period differs")
        amount, old = number(current), number(previous)
        receipt: dict[str, Any] = {
            "source_line": _html_to_text(str(row).encode())[0],
            "current": str(amount),
            "prior": str(old),
            "instrument": identity(current, end),
            "facts": [str(f) for f in facts],
        }
        inventory.append(receipt)
        if old > 0:
            if amount > old:
                raise ValueError("additional current borrowing unresolved")
            continue
        if amount <= 0:
            continue
        if current.get("name") == "us-gaap:CommercialPaper":
            if cp is not None:
                raise ValueError("commercial paper inventory ambiguous")
            cp = (current, receipt)
            continue
        effective = row.find_all(
            "ix:nonfraction",
            attrs={"name": "us-gaap:DebtInstrumentInterestRateEffectivePercentage"},
        )
        stated = row.find_all(
            "ix:nonfraction", attrs={"name": "us-gaap:DebtInstrumentInterestRateStatedPercentage"}
        )
        if "Floating Rate" in row.get_text(" ", strip=True):
            if effective or stated:
                raise ValueError("floating rate source conflicts")
            receipt["rate_kind"] = "floating"
        elif len(effective) == len(stated) == 1 and identity(effective[0], end) == identity(
            current, end
        ) == identity(stated[0], end):
            rate, coupon = number(effective[0], rate=True), number(stated[0], rate=True)
            if rate < coupon:
                raise ValueError("effective financing cost below coupon")
            receipt.update(
                rate_kind="fixed",
                effective_rate=str(rate),
                coupon=str(coupon),
                rate_facts=[str(effective[0]), str(stated[0])],
            )
        else:
            raise ValueError("new financing annual cost unresolved")
        new.append((current, receipt))
    if totals != tuple(
        sum((Decimal(r[key]) for r in inventory), Decimal(0)) for key in ("current", "prior")
    ):
        raise ValueError("financing debt inventory total differs")
    fixed = [r for _, r in new if r["rate_kind"] == "fixed"]
    floating = [(f, r) for f, r in new if r["rate_kind"] == "floating"]
    if not fixed or len(floating) != 1 or cp is None:
        return None
    # The debt table is independently reconciled by current capital; this receipt adds expense only.
    paragraphs = [d for d in soup.find_all("div") if not d.find(["div", "table"])]
    new_principal = sum((Decimal(r["current"]) for _, r in new), Decimal(0))
    issuance = [
        d
        for d in paragraphs
        if re.search(
            r"In \w+ " + str(date.fromisoformat(end).year) + r", the Company issued",
            d.get_text(" ", strip=True),
        )
        and "principal amount of notes" in d.get_text(" ", strip=True)
    ]
    if len(issuance) != 1:
        raise ValueError("new financing issuance scope unavailable")
    issued = re.match(
        r"In (\w+) (\d{4}), the Company issued", issuance[0].get_text(" ", strip=True)
    )
    if issued is None:
        raise ValueError("new financing issuance date unavailable")
    issued_month = datetime.strptime(" ".join(issued.groups()), "%B %Y").date()
    if not date.fromisoformat(str(period["start"])) <= issued_month <= date.fromisoformat(end):
        raise ValueError("new financing issuance date outside selected period")
    principal = issuance[0].find_all(
        "ix:nonfraction", attrs={"name": "us-gaap:DebtInstrumentCarryingAmount"}
    )
    if len(principal) != 1 or number(principal[0]) != new_principal:
        raise ValueError("new financing principal tieout differs")
    identity(principal[0], end)
    float_fact, float_row = floating[0]
    instrument = identity(float_fact, end)
    spread_spans = [
        d
        for d in paragraphs
        if "Compounded Secured Overnight Financing Rate" in d.get_text(" ", strip=True)
    ]
    if len(spread_spans) != 1:
        raise ValueError("floating financing formula unresolved")
    spreads = [
        f
        for f in spread_spans[0].find_all(
            "ix:nonfraction", attrs={"name": "us-gaap:DebtInstrumentBasisSpreadOnVariableRate1"}
        )
        if identity(f) == instrument
    ]
    if len(spreads) != 1:
        raise ValueError("floating financing spread unresolved")
    spread = number(spreads[0], rate=True)
    cp_fact, cp_row = cp
    cp_spans = [
        d
        for d in paragraphs
        if d.find("ix:nonfraction", attrs={"name": "us-gaap:DebtWeightedAverageInterestRate"})
        and "commercial paper outstanding" in d.get_text(" ", strip=True)
    ]
    if len(cp_spans) != 1:
        raise ValueError("commercial paper rate unresolved")
    cp_rates = cp_spans[0].find_all(
        "ix:nonfraction", attrs={"name": "us-gaap:DebtWeightedAverageInterestRate"}
    )
    if len(cp_rates) != 1 or identity(cp_rates[0], end) != identity(cp_fact, end):
        raise ValueError("commercial paper rate scope differs")
    cp_rate = number(cp_rates[0], rate=True)
    fixed_cost = sum(
        (Decimal(r["current"]) * Decimal(r["effective_rate"]) for r in fixed), Decimal(0)
    )
    proxy = max(Decimal(r["effective_rate"]) for r in fixed) + spread
    floating_cost = Decimal(float_row["current"]) * proxy
    cp_cost = Decimal(cp_row["current"]) * cp_rate
    return {
        "contract": "source-new-financing-forecast.v1",
        "period_end": end,
        "inventory": inventory,
        "new_notes": [r for _, r in new],
        "commercial_paper": cp_row,
        "source_spans": [
            _html_to_text(str(d).encode())[0] for d in (issuance[0], spread_spans[0], cp_spans[0])
        ],
        "fixed_annual_effective_cost": str(fixed_cost),
        "floating_assumed_rate": str(proxy),
        "floating_contract_spread": str(spread),
        "floating_annual_cost": str(floating_cost),
        "commercial_paper_rate": str(cp_rate),
        "commercial_paper_annual_cost": str(cp_cost),
        "value": str(fixed_cost + floating_cost + cp_cost),
        "variable_plus_200bp_sensitivity": str(
            (Decimal(float_row["current"]) + Decimal(cp_row["current"])) * Decimal(".02")
        ),
        "assumption_label": (
            "Reserve full annual cost of newly issued fixed notes at disclosed effective rates "
            "and current new commercial paper at its disclosed rate, without partial-year or "
            "tax credit. New floating notes use an ASSUMED proxy equal to the highest new fixed "
            "effective rate plus contractual spread; this is not observed SOFR or a rate bound. "
            "Existing reported interest remains deducted; fees in effective rates are not "
            "deducted again. Variable-rate plus 200bp sensitivity is additional adverse cost."
        ),
    }


def parent_nonoperating_forecast(periods: list[dict[str, Any]]) -> dict[str, Any] | None:
    sources = [
        period["nonoperating_income_forecast"]
        for period in periods
        if period.get("nonoperating_income_forecast")
    ]
    if not any(sources):
        return None
    if len(sources) != len(periods) or len(sources) not in {1, 3}:
        raise ValueError("nonoperating earnings forecast periods incomplete")
    components = {
        name: sum(
            (
                Decimal(source["values"][name]) * (-1 if index == 2 else 1)
                for index, source in enumerate(sources)
            ),
            Decimal(0),
        )
        for name in sources[0]["values"]
    }
    return {
        "contract": "parent-nonoperating-source-net-forecast.v1",
        "components": {
            name: {"signed_ltm": str(value), "deduction": str(max(value, Decimal(0)))}
            for name, value in components.items()
        },
        "value": str(sum((max(value, Decimal(0)) for value in components.values()), Decimal(0))),
        "assumption_label": (
            "Exclude positive source-matched LTM net investment and other nonoperating "
            "contributions from forecast earnings. Mixed net components are set to zero; "
            "embedded gross costs or minority allocations are not separately quantified. "
            "Separately displayed investment losses, interest and tax remain; no tax benefit, "
            "cash-receipt or valuation-bound claim."
        ),
        "periods": [
            {
                key: p[key]
                for key in ("start", "end", "primary_proof", "nonoperating_income_forecast")
            }
            for p in periods
        ],
    }


def _primary_parent_common_earnings(
    companyfacts: dict[str, Any], as_of: datetime, documents: Iterable[RawDocument]
) -> dict[str, Any]:
    """Keep primary common earnings and signed normalization separate from cash flow."""

    from quant_research.domain.financials import (
        CashFlowAdjustment,
        CashFlowBridge,
        ParentEarningsCapitalization,
    )

    row: Any
    issuer = str(companyfacts.get("cik") or "").zfill(10)
    observations: list[dict[str, Any]] = []
    receipts: dict[tuple[str, str, str], dict[str, Any]] = {}
    for raw in documents:
        form = str(raw.provider_metadata.get("form") or "").upper()
        if form not in {"10-K", "10-Q", "10-K/A", "10-Q/A"} or raw.published_at > as_of:
            continue
        if not authenticated_primary_document(
            raw, companyfacts, accession=raw.provider_id, form=form
        ):
            continue
        soup = parse_primary(raw.raw_bytes)
        contexts, units = primary_contexts_and_units(soup)
        html = soup.find("html")
        if html is None or not re.fullmatch(
            r"https?://fasb\.org/us-gaap/\d{4}", str(html.get("xmlns:us-gaap") or "")
        ):
            continue
        periods: dict[tuple[str, str], dict[str, tuple[str, str, bool]]] = {}
        for context in soup.find_all("xbrli:context"):
            identity = str(context.get("id") or "")
            start_element, end_element = (
                context.find("xbrli:startdate"),
                context.find("xbrli:enddate"),
            )
            if (
                contexts.get(identity) != ("", issuer, True)
                or start_element is None
                or end_element is None
            ):
                continue
            bounds = (start_element.get_text(), end_element.get_text())
            periods.setdefault(bounds, {})[identity] = contexts[identity]
        for (start, end), selected_contexts in periods.items():
            days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
            if not 28 <= days <= 400 or date.fromisoformat(end) > as_of.date():
                continue
            table = _primary_earnings_income_table(soup, selected_contexts)
            if table is None:
                continue
            try:
                common_eps = primary_common_eps_attribution(
                    soup, table, {"start": start, "end": end}, issuer
                )
            except ValueError:
                continue
            cash_tables = [
                item
                for item in soup.find_all("table")
                if primary_earnings_has_fact(
                    item, "NetCashProvidedByUsedInOperatingActivities", selected_contexts
                )
            ]
            cash_boundaries = []
            if len(cash_tables) == 1:
                cash_income = (
                    "ProfitLoss"
                    if cash_tables[0].find(
                        "ix:nonfraction",
                        attrs={"name": "us-gaap:ProfitLoss", "contextref": set(selected_contexts)},
                    )
                    else "NetIncomeLoss"
                )
                for name in (cash_income, "NetCashProvidedByUsedInOperatingActivities"):
                    tag = cash_tables[0].find(
                        "ix:nonfraction",
                        attrs={"name": f"us-gaap:{name}", "contextref": set(selected_contexts)},
                    )
                    if tag is not None and (boundary := tag.find_parent("tr")) is not None:
                        parsed_boundary = primary_earnings_row(
                            boundary, issuer, selected_contexts, units
                        )
                        if parsed_boundary is not None:
                            cash_boundaries.append(parsed_boundary)
            rows = []
            for row in table.find_all("tr"):
                tags = row.find_all("ix:nonfraction", attrs={"contextref": set(selected_contexts)})
                if len(tags) != 1:
                    continue
                concept = str(tags[0].get("name") or "")
                parsed = primary_earnings_row(row, issuer, selected_contexts, units)
                if parsed is not None:
                    rows.append(parsed)
            by_name = {row["concept"]: row for row in rows}
            parent = by_name.get("NetIncomeLoss")
            equity_attribution = None
            if parent is None:
                try:
                    equity_attribution = primary_equity_income_attribution(
                        soup, {"start": start, "end": end}, issuer
                    )
                except ValueError:
                    continue
                if equity_attribution is None:
                    continue
                parent = equity_attribution["parent_row"]
                if Decimal(by_name.get("ProfitLoss", {}).get("value", "NaN")) != Decimal(
                    parent["value"]
                ):
                    continue
            common_tags = soup.find_all(
                "ix:nonfraction",
                attrs={
                    "name": "us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic",
                    "contextref": set(selected_contexts),
                },
            )
            common_rows = [
                parsed
                for tag in common_tags
                if (row := tag.find_parent("tr")) is not None
                and (parsed := primary_earnings_row(row, issuer, selected_contexts, units))
                is not None
            ]
            common_values = {Decimal(row["value"]) for row in common_rows}
            common_values.discard(None)
            if equity_attribution is not None:
                common_row = equity_attribution["common_row"]
                common, concept = Decimal(common_row["value"]), "ProfitLoss"
                if common_tags and common_values != {common}:
                    continue
            elif len(common_values) == 1:
                common = next(iter(common_values))
                concept = "NetIncomeLossAvailableToCommonStockholdersBasic"
                common_row = common_rows[0]
            elif not common_tags and common_eps is not None:
                common, concept = Decimal(parent["value"]), "NetIncomeLoss"
                common_row = common_eps["common_row"]
            elif not common_tags and re.search(
                r"attributable to .{0,100}(?:stockholders|shareholders)",
                parent["source_text"],
                re.I,
            ):
                # An explicit common EPS numerator/parent caption needs no invented NCI zero.
                eps_tables = [
                    item
                    for item in soup.find_all("table")
                    if re.search(
                        r"(?:earnings|income).{0,60}(?:per common share|per share)",
                        item.get_text(" ", strip=True),
                        re.I,
                    )
                    and primary_earnings_has_fact(
                        item, "WeightedAverageNumberOfSharesOutstandingBasic", selected_contexts
                    )
                    and primary_earnings_has_fact(item, "NetIncomeLoss", selected_contexts)
                ]
                if not eps_tables or any(
                    soup.find(
                        "ix:nonfraction",
                        attrs={"name": f"us-gaap:{name}", "contextref": set(selected_contexts)},
                    )
                    for name in (
                        "ParticipatingSecuritiesDistributedAndUndistributedEarningsLossBasic",
                        "PreferredStockDividendsAndOtherAdjustments",
                    )
                ):
                    continue
                common, concept = Decimal(parent["value"]), "NetIncomeLoss"
                common_row = parent
            else:
                continue
            attribution_rows = []
            for tag in soup.find_all(
                "ix:nonfraction", attrs={"contextref": set(selected_contexts)}
            ):
                name = str(tag.get("name") or "")
                if name.removeprefix("us-gaap:") not in {
                    "ProfitLoss",
                    "NetIncomeLossAttributableToNoncontrollingInterest",
                    "ParticipatingSecuritiesDistributedAndUndistributedEarningsLossBasic",
                    "PreferredStockDividendsAndOtherAdjustments",
                }:
                    continue
                candidate_row = tag.find_parent("tr")
                if (
                    candidate_row is not None
                    and (
                        parsed_attribution := primary_earnings_row(
                            candidate_row, issuer, selected_contexts, units
                        )
                    )
                    is not None
                    and (
                        equity_attribution is None
                        or parsed_attribution["source_line"]
                        not in equity_attribution["movement_lines"]
                    )
                ):
                    attribution_rows.append(parsed_attribution)
            attributed = {r["concept"]: Decimal(r["value"]) for r in attribution_rows}
            if Decimal(parent["value"]) - common != sum(
                (
                    attributed.get(name, Decimal(0))
                    for name in (
                        "ParticipatingSecuritiesDistributedAndUndistributedEarningsLossBasic",
                        "PreferredStockDividendsAndOtherAdjustments",
                    )
                ),
                Decimal(0),
            ):
                continue
            if (
                "ProfitLoss" in attributed
                and "NetIncomeLossAttributableToNoncontrollingInterest" in attributed
                and attributed["ProfitLoss"]
                - attributed["NetIncomeLossAttributableToNoncontrollingInterest"]
                != Decimal(parent["value"])
            ):
                continue
            # Cash reconciliation identifies noncash gains already contained in earnings.
            gain_rows = []
            sbc_rows = []
            for item in soup.find_all(
                "ix:nonfraction", attrs={"contextref": set(selected_contexts)}
            ):
                name = str(item.get("name") or "")
                if not name.startswith("us-gaap:") and not any(r["concept"] == name for r in rows):
                    continue
                row = item.find_parent("tr")
                if row is None:
                    continue
                parsed = primary_earnings_row(row, issuer, selected_contexts, units)
                if parsed is None:
                    continue
                if re.search(
                    r"(?:share|stock).{0,15}(?:based|compensation)", parsed["source_text"], re.I
                ) and (
                    "expense" in parsed["source_text"] or name == "us-gaap:ShareBasedCompensation"
                ):
                    sbc_rows.append(parsed)
                if "GainLoss" in name or re.search(r"\bgains?\b", parsed["source_text"], re.I):
                    container = row.find_parent("table")
                    in_cash = (
                        container is not None
                        and container.find(
                            "ix:nonfraction",
                            attrs={
                                "name": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                                "contextref": set(selected_contexts),
                            },
                        )
                        is not None
                    )
                    if in_cash or row in table.find_all("tr"):
                        gain_row = parsed | {
                            "incidence": "cash_reconciliation" if in_cash else "income_statement"
                        }
                        gain, assumption = primary_earnings_gain_incidence(gain_row)
                        gain_rows.append(
                            gain_row
                            | {"earnings_gain": str(gain), "incidence_assumption": assumption}
                        )
            gains: dict[str, dict[str, Any]] = {}
            ambiguous = len(cash_boundaries) != 2
            if common_eps and len(
                {
                    primary_earnings_gain_key(r, {"common_eps_attribution": common_eps})
                    for r in gain_rows
                }
            ) != len(gain_rows):
                ambiguous = True
            for row in gain_rows:
                key = row["source_text"]
                if key in gains and gains[key]["earnings_gain"] != row["earnings_gain"]:
                    ambiguous = True
                gains[key] = row
            normalization_tables = list(
                dict.fromkeys(
                    _html_to_text(str(item).encode())[0] for item in [table, *cash_tables]
                )
            )
            gain_lines = {
                line
                for statement in normalization_tables
                for line in statement.splitlines()
                if "|" in line
                and re.search(r"\bgains?\b", line.partition("|")[0], re.I)
                and re.search(r"\d", line.partition("|")[2])
            }
            if gain_lines != {row["source_line"] for row in gains.values()}:
                ambiguous = True
            source_cash_rows = (
                [
                    parsed
                    for row in cash_tables[0].find_all("tr")
                    if (parsed := primary_earnings_row(row, issuer, selected_contexts, units))
                    is not None
                ]
                if len(cash_tables) == 1
                else []
            )
            nonoperating = primary_earnings_nonoperating_rows(
                normalization_tables[0], rows, source_cash_rows
            )
            if (
                primary_earnings_other_income_ambiguous(normalization_tables[0], rows)
                and nonoperating is None
            ):
                ambiguous = True
            if not sbc_rows and re.search(
                r"(?:stock|share)[ -]based compensation", soup.get_text(" ", strip=True), re.I
            ):
                ambiguous = True
            financing = None
            if equity_attribution:
                try:
                    financing = primary_earnings_financing_forecast(
                        soup, {"start": start, "end": end}, issuer
                    )
                except ValueError:
                    ambiguous = True
            fact = {
                "val": str(common),
                "unit": "USD",
                "concept": concept,
                "start": start,
                "end": end,
                "filed": raw.published_at.date().isoformat(),
                "accn": raw.provider_id,
                "form": form,
                "fp": "FY" if days >= 330 else "Q",
            }
            observations.append(fact)
            receipts[(raw.provider_id, start, end)] = {
                "primary_proof": primary_proof(raw),
                "start": start,
                "end": end,
                "common_concept": concept,
                "common_value": str(common),
                "income_rows": rows,
                "normalization_tables": normalization_tables,
                "cash_reconciliation_boundaries": cash_boundaries,
                "common_row": common_row,
                "parent_row": parent,
                **({"common_eps_attribution": common_eps} if common_eps else {}),
                **({"financing_forecast": financing} if financing else {}),
                **({"equity_income_attribution": equity_attribution} if equity_attribution else {}),
                "attribution_rows": attribution_rows,
                "gain_rows": list(gains.values()),
                "sbc_expense_rows": sbc_rows,
                "normalization_ambiguous": ambiguous,
                **({"nonoperating_income_forecast": nonoperating} if nonoperating else {}),
                "accounting_signals": [
                    line
                    for line in _html_to_text(raw.raw_bytes)[0].splitlines()
                    if re.search(
                        r"capitaliz\w*.*interest|interest.*capitaliz|capitaliz\w*.*(?:stock|share).{0,15}compensation",
                        line,
                        re.I,
                    )
                ],
            }
    source = {
        "facts": {
            "us-gaap": {
                name: {"units": {"USD": [row for row in observations if row["concept"] == name]}}
                for name in (
                    "NetIncomeLossAvailableToCommonStockholdersBasic",
                    "NetIncomeLoss",
                    "ProfitLoss",
                )
            }
        }
    }
    selected = _latest_ltm_fact(
        source,
        ("NetIncomeLossAvailableToCommonStockholdersBasic", "NetIncomeLoss", "ProfitLoss"),
        as_of,
    )
    if selected is None:
        annual = _latest_point_in_time(
            source,
            ("NetIncomeLossAvailableToCommonStockholdersBasic", "NetIncomeLoss", "ProfitLoss"),
            as_of,
            annual=True,
        )
        selected = _fact_payload(annual) if annual is not None else None
    if selected is None:
        return {
            "status": "unsupported",
            "reason": "missing_source_attributed_common_earnings_periods",
        }
    latest_income_end = max(
        (
            str(item["end"])
            for item in _candidate_facts(
                companyfacts,
                ("NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss"),
            )
            if str(item.get("form", "")).removesuffix("/A") in {"10-K", "10-Q"}
            and (_parse_date(item.get("filed")) or date.max) <= as_of.date()
            and item.get("unit") == "USD"
            and item.get("end")
        ),
        default=str(selected["end"]),
    )
    if str(selected["end"]) < latest_income_end:
        return {
            "status": "unsupported",
            "reason": "missing_current_source_common_earnings_periods",
        }
    components = selected.get("components") or {"annual": selected}
    selected_receipts = [
        receipts[(str(component["accession"]), str(component["start"]), str(component["end"]))]
        for component in components.values()
    ]
    current_receipt = selected_receipts[1 if len(selected_receipts) == 3 else 0]
    financing_forecast = current_receipt.get("financing_forecast")
    if current_receipt.get("equity_income_attribution") and financing_forecast is None:
        return {
            "status": "unsupported",
            "reason": "source_forward_financing_forecast_unresolved",
            "periods": selected_receipts,
        }
    if any(item["normalization_ambiguous"] for item in selected_receipts):
        return {
            "status": "unsupported",
            "reason": "source_earnings_normalization_requires_incidence_reconciliation",
            "periods": selected_receipts,
        }
    period_metrics = []
    for label, component in components.items():
        typed = typed_metric_payload(f"parent_common_earnings.{label}", component, as_of)
        period_metrics.append(
            financial_source_metric(typed).model_copy(
                update={
                    "capital_claim": CapitalClaim.EQUITY,
                    "leverage": LeverageStatus.LEVERED,
                    "cash_status": CashStatus.NON_CASH,
                    "sbc_treatment": SBCTreatment.INCLUDED,
                }
            )
        )
    starting = financial_source_metric(
        typed_metric_payload("parent_common_earnings_ltm", selected, as_of)
    ).model_copy(
        update={
            "capital_claim": CapitalClaim.EQUITY,
            "leverage": LeverageStatus.LEVERED,
            "cash_status": CashStatus.NON_CASH,
            "sbc_treatment": SBCTreatment.INCLUDED,
            "source_metric_ids": tuple(metric.metric_id for metric in period_metrics),
        }
    )
    nonoperating_forecast = parent_nonoperating_forecast(selected_receipts)
    deductions: dict[str, Decimal] = {}
    for label, receipt in zip(components, selected_receipts, strict=True):
        for row in receipt["gain_rows"]:
            if (
                nonoperating_forecast
                and row["source_line"] in receipt["nonoperating_income_forecast"]["gain_lines"]
            ):
                continue
            key = primary_earnings_gain_key(row, receipt)
            deductions[key] = deductions.get(key, Decimal(0)) + (
                -1 if label == "prior_ytd" else 1
            ) * Decimal(row["earnings_gain"])
    if any(p.get("common_eps_attribution") for p in selected_receipts) and all(
        any(amount > 0 and key.endswith(":" + incidence) for key, amount in deductions.items())
        for incidence in ("income_statement", "cash_reconciliation")
    ):
        return {
            "status": "unsupported",
            "reason": "source_earnings_positive_gain_overlap_unresolved",
            "periods": selected_receipts,
        }
    sources = list(period_metrics)
    adjustments = []
    modeled_incidence = {
        primary_earnings_gain_key(row, receipt)
        for receipt in selected_receipts
        for row in receipt["gain_rows"]
        if row.get("incidence_assumption") == "conservative-caption-gain-magnitude.v1"
    }
    for concept, amount in sorted(deductions.items()):
        if amount <= 0:
            continue
        metric = starting.model_copy(
            update={
                "metric_id": f"{starting.metric_id}:gain:{concept}",
                "metric_name": (
                    "modeled_caption_gain_deduction"
                    if concept in modeled_incidence
                    else "source_earnings_gain"
                ),
                "status": (
                    MetricStatus.ASSUMED if concept in modeled_incidence else MetricStatus.DERIVED
                ),
                "gaap_status": (
                    GAAPStatus.NON_GAAP if concept in modeled_incidence else GAAPStatus.GAAP
                ),
                "assumption_label": (
                    "Conservative caption-based gain magnitude; earnings incidence is modeled"
                    if concept in modeled_incidence
                    else None
                ),
                "value": amount,
                "source": SourceReference(
                    document=starting.source.document,
                    location=(
                        f"earnings normalization ledger: {concept}; annual + current - comparative"
                        + (
                            "; conservative-caption-gain-magnitude.v1"
                            if concept in modeled_incidence
                            else ""
                        )
                    ),
                ),
                "source_metric_ids": tuple(item.metric_id for item in period_metrics),
            }
        )
        sources.append(metric)
        adjustments.append(
            CashFlowAdjustment(
                adjustment_id=concept,
                label=(
                    "Conservative caption-based modeled magnitude deduction; no tax addback"
                    if concept in modeled_incidence
                    else (
                        "Full pretax source gain deduction; modeled common allocation, "
                        "no tax addback"
                    )
                ),
                amount=-amount,
                source_metric_ids=(metric.metric_id,),
                source_value_factors={metric.metric_id: Decimal(-1)},
                recurring=False,
                disposition=TreatmentDisposition.DEDUCTED,
            )
        )
    forecasts = {"nonoperating": nonoperating_forecast, "financing": financing_forecast}
    for kind, forecast in forecasts.items():
        if forecast is None or Decimal(forecast["value"]) <= 0:
            continue
        amount = Decimal(forecast["value"])
        forecast_metric = starting.model_copy(
            update={
                "metric_id": f"{starting.metric_id}:{kind}-forecast",
                "metric_name": f"assumed_{kind}_earnings_deduction",
                "value": amount,
                "status": MetricStatus.ASSUMED,
                "period_type": PeriodType.FORECAST,
                "gaap_status": GAAPStatus.NON_GAAP,
                "assumption_label": forecast["assumption_label"],
                "source_metric_ids": tuple(metric.metric_id for metric in period_metrics),
                "source": SourceReference(
                    document=starting.source.document, location=json.dumps(forecast, sort_keys=True)
                ),
            }
        )
        sources.append(forecast_metric)
        adjustments.append(
            CashFlowAdjustment(
                adjustment_id=f"deduct-assumed-{kind}-earnings",
                label=forecast["assumption_label"],
                amount=-amount,
                source_metric_ids=(forecast_metric.metric_id,),
                source_value_factors={forecast_metric.metric_id: Decimal(-1)},
                recurring=True,
                disposition=TreatmentDisposition.DEDUCTED,
            )
        )
    output = starting.model_copy(
        update={
            "metric_id": f"{starting.metric_id}:normalized",
            "metric_name": "normalized_ordinary_common_earnings",
            "value": starting.value + sum((item.amount for item in adjustments), Decimal(0)),
            "status": MetricStatus.ASSUMED if any(forecasts.values()) else MetricStatus.DERIVED,
            "assumption_label": " ".join(f["assumption_label"] for f in forecasts.values() if f)
            or None,
            "gaap_status": GAAPStatus.NON_GAAP,
            "normalization_period": NormalizationPeriod.NORMALIZED,
            "source_metric_ids": (starting.metric_id, *(metric.metric_id for metric in sources)),
        }
    )
    if output.value <= 0:
        return {
            "status": "unsupported",
            "reason": "nonpositive_normalized_common_earnings",
            "periods": selected_receipts,
        }
    proof = {
        "contract": "ordinary-common-earnings.v1",
        "calculation_version": COMPANYFACTS_CALCULATION_VERSION,
        "issuer_cik": issuer,
        "periods": selected_receipts,
        **(
            {"nonoperating_income_forecast": nonoperating_forecast} if nonoperating_forecast else {}
        ),
        **({"financing_forecast": financing_forecast} if financing_forecast else {}),
        "normalization": (
            "Signed source gains and explicitly modeled caption magnitudes deducted once; "
            "losses and "
            "recognized interest/tax/SBC retained; no cash-flow claim"
        ),
    }
    model = ParentEarningsCapitalization(
        earnings_bridge=CashFlowBridge(
            bridge_id=f"{starting.metric_id}:normalization",
            starting_metric=starting,
            source_metrics=tuple(sources),
            adjustments=tuple(adjustments),
            output_metric=output,
        ),
        source_proof=SourceReference(
            document=starting.source.document, location=json.dumps(proof, sort_keys=True)
        ),
    )
    return {"status": "supported", "model": model.model_dump(mode="json")}
