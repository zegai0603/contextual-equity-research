"""Current capital: share transactions after the period and their reconciliation."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any

from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.facts import _parse_date
from quant_research.processing.companyfacts.tables import _primary_table_row
from quant_research.processing.financial_metric_payload import typed_metric_payload
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    inline_primary_number,
    parse_primary,
    primary_contexts_and_units,
    primary_duration_rows,
    primary_hidden_element,
    primary_namespace,
    primary_proof,
    primary_signed_row,
)
from quant_research.processing.normalize import _html_to_text

CURRENT_CAPITAL_CONTRACT = "sec-known-transaction-capital.v2"


def selected_capital_metric(metrics: dict[str, Any], name: str) -> dict[str, Any]:
    """Keep reported anchors visible; select separately labeled transaction pro forma inputs."""
    ledger = metrics.get("current_capital_reconciliation")
    if (
        isinstance(ledger, dict)
        and isinstance(ledger.get("component_status"), dict)
        and ledger["component_status"].get(name) == "supported"
    ):
        selected = metrics.get("proforma_" + name)
        if isinstance(selected, dict):
            return selected
    value = metrics.get(name)
    return value if isinstance(value, dict) else {}


def primary_capital_transactions(
    soup: BeautifulSoup,
    issuer: str,
    proof: dict[str, Any],
    cutoff: datetime,
    anchor_start: date | None = None,
) -> dict[str, Any]:
    """Read completed issuer common-stock settlements, preserving exact source roles."""
    contexts, units = primary_contexts_and_units(soup)
    events: dict[str, dict[str, Any]] = {}
    excluded: list[str] = []
    unresolved: list[str] = []
    corroborating: list[str] = []
    repurchase_corroborating: list[tuple[str, date | None, Decimal | None]] = []
    unsupported_components: set[str] = set()
    cash_names = {
        "ProceedsFromStockOptionsExercised",
        "ProceedsFromIssuanceOfCommonStock",
        "ProceedsFromIssuanceInitialPublicOffering",
        "ProceedsFromStockIssuance",
    }

    def fact(
        item: Any, shares: bool = False, repurchase: bool = False, debt: bool = False
    ) -> dict[str, Any] | None:
        context_id = str(item.get("contextref") or "")
        context = soup.find("xbrli:context", attrs={"id": context_id})
        unit = soup.find("xbrli:unit", attrs={"id": str(item.get("unitref"))})
        context_info = contexts.get(context_id)
        if context is None or unit is None or context_info is None or context_info[1] != issuer:
            return None
        measures = unit.find_all(recursive=False)
        if shares and (
            len(measures) != 1
            or measures[0].name != "xbrli:measure"
            or measures[0].get_text(strip=True) != "xbrli:shares"
            or any(
                primary_namespace(node, "xbrli") != "http://www.xbrl.org/2003/instance"
                for node in (unit, measures[0])
            )
        ):
            return None
        if not shares and units.get(str(item.get("unitref"))) != "iso4217:USD":
            return None
        value = inline_primary_number(item)
        dates = context.find_all(["xbrli:instant", "xbrli:startdate", "xbrli:enddate"])
        members = context.find_all("xbrldi:explicitmember")
        segment = context.find("xbrli:segment")
        entity = context.find("xbrli:entity", recursive=False)
        period = context.find("xbrli:period", recursive=False)
        identifier = entity.find("xbrli:identifier", recursive=False) if entity else None
        if (
            entity is None
            or period is None
            or identifier is None
            or (
                (debt or repurchase)
                and (
                    identifier.get("scheme") != "http://www.sec.gov/CIK"
                    or primary_namespace(item, "ix") != "http://www.xbrl.org/2013/inlineXBRL"
                    or re.fullmatch(
                        r"https?://fasb\.org/us-gaap/\d{4}",
                        primary_namespace(item, "us-gaap") or "",
                    )
                    is None
                    or any(primary_hidden_element(node) for node in (item, *item.parents))
                )
            )
            or context.find_all(recursive=False) != [entity, period]
            or entity.find_all(recursive=False)
            != ([identifier, segment] if segment is not None else [identifier])
            or identifier.find(True) is not None
            or period.find_all(recursive=False) != dates
            or any(node.find(True) is not None for node in dates)
            or (segment is not None and segment.find_all(recursive=False) != members)
            or any(member.find(True) is not None for member in members)
            or value is None
            or value <= 0
            or [node.name for node in dates]
            not in (["xbrli:instant"], ["xbrli:startdate", "xbrli:enddate"])
            or any(not _parse_date(node.get_text()) for node in dates)
            or (len(dates) == 2 and dates[0].get_text() > dates[1].get_text())
            or any(
                primary_namespace(node, "xbrldi") != "http://xbrl.org/2006/xbrldi"
                or not node.get("dimension")
                or str(node.get("dimension")).split(":")[-1]
                not in (
                    {"LongtermDebtTypeAxis", "DebtInstrumentAxis"}
                    if debt
                    else {"SubsequentEventTypeAxis", "ShareRepurchaseProgramAxis"}
                    if repurchase
                    else {
                        "SubsequentEventTypeAxis",
                        "SubsidiarySaleOfStockAxis",
                        "StatementClassOfStockAxis",
                    }
                )
                or (
                    str(node.get("dimension")).split(":")[-1] == "StatementClassOfStockAxis"
                    and node.get_text(strip=True).split(":")[-1] != "CommonStockMember"
                )
                or any(
                    (
                        re.fullmatch(
                            r"https?://fasb\.org/us-gaap/\d{4}",
                            primary_namespace(node, prefix) or "",
                        )
                        is None
                        if prefix == "us-gaap"
                        else re.fullmatch(
                            r"https?://fasb\.org/srt/\d{4}",
                            primary_namespace(node, prefix) or "",
                        )
                        is None
                        if prefix == "srt"
                        else not primary_namespace(node, prefix)
                        or primary_namespace(node, prefix) != primary_namespace(soup.html, prefix)
                    )
                    for prefix in (
                        str(node.get("dimension")).split(":")[0],
                        node.get_text(strip=True).split(":")[0],
                    )
                )
                for node in members
            )
            or len({str(node.get("dimension")) for node in members}) != len(members)
        ):
            return None
        return {
            "qname": str(item.get("name")),
            "value": str(value),
            "context_id": context_id,
            "context": str(context),
            "unit": str(unit),
            "fact": str(item),
            "dates": [node.get_text() for node in dates],
            "members": sorted(
                [str(node.get("dimension")), node.get_text(strip=True)] for node in members
            ),
        }

    paragraphs = [
        (p, _html_to_text(str(p).encode())[0].strip())
        for p in soup.find_all(["p", "div"])
        if p.find(["p", "div"]) is None
    ]

    def historical_debt_offering(text: str) -> bool:
        assertion = re.fullmatch(
            r"(?:•\s*)?(?:We|The Company) completed a debt offering in "
            r"([A-Z][a-z]+ \d{4}) for an aggregate principal amount of "
            r"\$([\d.]+) (million|billion)\.",
            text,
        )
        if assertion is None or anchor_start is None:
            return False
        try:
            month = datetime.strptime(assertion[1], "%B %Y").date()
            month_end = (month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(
                days=1
            )
            amount = Decimal(assertion[2]) * (10**6 if assertion[3] == "million" else 10**9)
        except (ValueError, InvalidOperation):
            return False
        if month_end > min(anchor_start, cutoff.date()):
            return False
        matches = []
        for paragraph, note in paragraphs:
            named = re.fullmatch(
                r"In " + re.escape(assertion[1]) + r", the Company issued \$ ([\d.]+) "
                r"(million|billion) principal amount of notes, as described in more detail in "
                r"the preceding table \(the [“\"]([^”\"]+)[”\"]\)\. The net proceeds from the "
                r"issuance of the \3 \(after deducting the original issue discount, "
                r"underwriting discount and offering expenses\) were \$ "
                r"([\d.]+) (million|billion)\.",
                note,
            )
            if named is None:
                continue
            tags = paragraph.find_all("ix:nonfraction")
            if [tag.get("name") for tag in tags] != [
                "us-gaap:DebtInstrumentCarryingAmount",
                "us-gaap:ProceedsFromDebtNetOfIssuanceCosts",
            ]:
                return False
            principal, proceeds = (fact(tag, debt=True) for tag in tags)
            if principal is None or proceeds is None:
                return False
            members = dict(principal["members"])
            instrument = members.get("us-gaap:DebtInstrumentAxis", "").partition(":")[2]
            label = re.sub(r"\W", "", named[3]) + "Member"
            if (
                set(members) != {"us-gaap:LongtermDebtTypeAxis", "us-gaap:DebtInstrumentAxis"}
                or members["us-gaap:LongtermDebtTypeAxis"] != "us-gaap:SeniorNotesMember"
                or instrument not in {label, "A" + label}
                or principal["members"] != proceeds["members"]
                or principal["dates"] != [month_end.isoformat()]
                or len(proceeds["dates"]) != 2
                or not proceeds["dates"][0] <= month.isoformat()
                or proceeds["dates"][-1] != month_end.isoformat()
                or Decimal(principal["value"]) != amount
                or Decimal(named[1]) * (10**6 if named[2] == "million" else 10**9) != amount
                or Decimal(named[4]) * (10**6 if named[5] == "million" else 10**9)
                != Decimal(proceeds["value"])
                or not 0 < Decimal(proceeds["value"]) <= amount
            ):
                return False
            # Repeated same-instrument facts must agree; no cash/debt delta is created here.
            for receipt in (principal, proceeds):
                for tag in soup.find_all("ix:nonfraction", attrs={"name": receipt["qname"]}):
                    other = fact(tag, debt=True)
                    if str(tag.get("contextref")) == receipt["context_id"] and other is None:
                        return False
                    if (
                        other
                        and other["members"] == receipt["members"]
                        and other["dates"] == receipt["dates"]
                        and Decimal(other["value"]) != Decimal(receipt["value"])
                    ):
                        return False
            for name, caption, dates, minimum in (
                (
                    "us-gaap:ProceedsFromIssuanceOfDebt",
                    "Proceeds from debt, net of discounts",
                    proceeds["dates"],
                    Decimal(proceeds["value"]),
                ),
                (
                    "us-gaap:DebtLongtermAndShorttermCombinedAmount",
                    "Total debt outstanding",
                    principal["dates"],
                    amount,
                ),
            ):
                selected_contexts = (
                    primary_duration_rows(soup, {"start": dates[0], "end": dates[1]}, issuer)[0]
                    if len(dates) == 2
                    else {
                        key: value
                        for key, value in contexts.items()
                        if value == (dates[0], issuer, True)
                    }
                )
                rows = [
                    row
                    for table in soup.find_all("table")
                    if (row := _primary_table_row(table, caption)) is not None
                ]
                signed = (
                    primary_signed_row(
                        rows[0],
                        name.removeprefix("us-gaap:"),
                        issuer,
                        selected_contexts,
                        units,
                        period_end=dates[0] if len(dates) == 1 else "",
                    )
                    if len(rows) == 1
                    else None
                )
                if signed is None or Decimal(signed["cash_value"]) < minimum:
                    return False
                aggregate = rows[0].find(
                    "ix:nonfraction", attrs={"name": name, "contextref": signed["context_id"]}
                )
                if fact(aggregate, debt=True) is None:
                    return False
            matches.append(principal)
        return len(matches) == 1

    def declared_dividends(paragraph: Any, text: str) -> bool:
        """Keep declared post-anchor common distributions out of available capital once."""
        scope = re.fullmatch(
            r"The following table summarizes the dividends declared by our Board of Directors "
            r"on our outstanding (Class [A-Z]+ common stock and Class [A-Z]+ common stock), "
            r"payable in (\d{4}):",
            text,
        )
        table = paragraph.find_next_sibling()
        if scope is None or anchor_start is None or table is None:
            return False
        tables = table.find_all("table")
        if (
            len(tables) != 1
            or table.get_text(" ", strip=True) != tables[0].get_text(" ", strip=True)
            or any(
                primary_hidden_element(node)
                for node in (paragraph, *paragraph.parents, table, *table.find_all(True))
            )
        ):
            return False
        rows = [" ".join(row.get_text(" ", strip=True).split()) for row in tables[0].find_all("tr")]
        header = "Date of Declaration Amount Payable per Share Record Date Date Payable "
        if header + "Aggregate Amount (in millions)" not in rows:
            return False
        dates = r"([A-Z][a-z]+ \d{1,2}, \d{4})"
        pattern = (
            dates + r" \$ ([\d.]+) " + dates + " " + dates + r" \$ ((?:\d{1,3}(?:,\d{3})+|\d+))"
        )
        records: list[dict[str, Any]] = []
        for line in rows:
            if not line or line.startswith("Date of Declaration"):
                continue
            matched = re.fullmatch(pattern, line)
            if matched is None:
                return False
            try:
                declared, record, payable = (
                    datetime.strptime(matched[index], "%B %d, %Y").date() for index in (1, 3, 4)
                )
                amount = Decimal(matched[5].replace(",", "")) * 10**6
                per_share = Decimal(matched[2])
            except (ValueError, InvalidOperation):
                return False
            if (
                not declared <= record <= payable
                or declared > cutoff.astimezone(UTC).date()
                or payable.year != int(scope[2])
                or not amount > 0
                or not per_share > 0
                or any(item["declared"] == declared for item in records)
            ):
                return False
            records.append(
                {
                    "declared": declared,
                    "record": record,
                    "payable": payable,
                    "amount": amount,
                    "source_text": line,
                }
            )
        year_start = date(anchor_start.year, 1, 1)
        selected, selected_units = primary_duration_rows(
            soup, {"start": year_start.isoformat(), "end": anchor_start.isoformat()}, issuer
        )
        paid_tags = soup.find_all(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:PaymentsOfDividends",
                "contextref": set(selected),
            },
        )
        declared_rows = [
            row
            for t in soup.find_all("table")
            if (row := _primary_table_row(t, "Total dividends declared")) is not None
        ]
        if len(paid_tags) != 1 or len(declared_rows) != 1:
            return False
        paid_row = paid_tags[0].find_parent("tr")
        paid = (
            primary_signed_row(paid_row, "PaymentsOfDividends", issuer, selected, selected_units)
            if paid_row
            else None
        )
        declared_receipt = primary_signed_row(
            declared_rows[0], "DividendsCommonStockCash", issuer, selected, selected_units
        )
        declared_tag = declared_rows[0].find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:DividendsCommonStockCash",
                "contextref": set(selected),
            },
        )
        if (
            paid is None
            or declared_receipt is None
            or declared_tag is None
            or fact(paid_tags[0], debt=True) is None
            or fact(declared_tag, debt=True) is None
            or -Decimal(paid["cash_value"])
            != sum(
                (
                    item["amount"]
                    for item in records
                    if year_start <= item["payable"] <= anchor_start
                ),
                Decimal(0),
            )
            or Decimal(declared_receipt["cash_value"])
            != sum(
                (
                    item["amount"]
                    for item in records
                    if year_start <= item["declared"] <= anchor_start
                ),
                Decimal(0),
            )
        ):
            return False
        for item in records:
            if item["payable"] <= anchor_start:
                continue
            event_id = sha256(
                json.dumps(
                    [
                        issuer,
                        "declared_common_dividend",
                        item["declared"].isoformat(),
                        item["payable"].isoformat(),
                        scope[1],
                    ],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            event = {
                "event_id": event_id,
                "type": "declared_common_dividend",
                "issuer_cik": issuer,
                "class": "common",
                "effective_date": item["payable"].isoformat(),
                "declaration_date": item["declared"].isoformat(),
                "record_date": item["record"].isoformat(),
                "reserve_amount": str(item["amount"]),
                "date_basis": "declared_scheduled_payment_not_confirmed_settlement",
                "consideration_basis": "assumed_full_declared_common_distribution_reserve",
                "source_text": item["source_text"],
                "source": proof,
                "source_scope": text,
                "source_table": str(tables[0]),
                "paid_period_receipt": paid,
                "declared_period_receipt": declared_receipt,
                "claim_policy": (
                    "reserved_once_in_capital_no_separate_dividend_claim_or_liability_credit"
                ),
            }
            if event_id in events and events[event_id] != event:
                return False
            events[event_id] = event
        return True

    for paragraph, text in paragraphs:
        if text.startswith(
            "The following table summarizes the dividends declared by our Board"
        ) and not declared_dividends(paragraph, " ".join(text.split())):
            unresolved.append(text)
            unsupported_components.update(("cash", "debt_total"))

    repurchase_pattern = re.compile(
        r"\bSubsequent to ([A-Z][a-z]+\s+\d{1,2},\s+\d{4}),\s+"
        r"(?:the Company|we) repurchased shares on the open market for an "
        r"aggregate purchase price of\s*\$",
        re.I,
    )
    tax_pattern = re.compile(
        r"(?:^|[.;]\s+)All purchase prices (include|exclude) the "
        r"(\d+(?:\.\d+)?)\s*% excise tax on stock repurchases\b",
        re.I,
    )
    tax_sources = [text for _, text in paragraphs if tax_pattern.search(text)]
    tax_terms = [match for text in tax_sources for match in tax_pattern.findall(text)]

    def record_repurchase(
        receipt: dict[str, Any], program: str, text: str, **additional: Any
    ) -> None:
        event_id = sha256(
            json.dumps(
                [issuer, "completed_common_repurchase", receipt["dates"], program],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        event = {
            "event_id": event_id,
            "type": "completed_common_repurchase",
            "effective_date": receipt["dates"][-1],
            "date_basis": "disclosed_interval_end_not_settlement_date",
            "period_start": receipt["dates"][0],
            "issuer_cik": issuer,
            "class": "common",
            "purchase_consideration": receipt["value"],
            "consideration_basis": "completed_open_market_purchase_price_excluding_excise_tax",
            "repurchased_shares": None,
            "share_policy": "no_unknown_repurchase_share_reduction_credit",
            "assumed_excise_reserve": str(Decimal(receipt["value"]) * Decimal("0.01")),
            "tax_basis": "assumed_1_percent_of_consideration_no_offsets_not_exact_tax",
            "tax_source_text": sorted(set(tax_sources)),
            "cash_receipt": receipt,
            "source_text": text,
            "source": proof,
            "approximate": True,
            **additional,
        }
        if event_id in events and any(
            events[event_id][key] != event[key]
            for key in ("purchase_consideration", "assumed_excise_reserve", "share_policy")
        ):
            unresolved.append(text)
            unsupported_components.update(("cash", "current_shares", "debt_total"))
        else:
            events[event_id] = event

    def through_date_repurchase(paragraph: Any, text: str) -> bool:
        """Reserve a rounded completed cost only when its detailed table corroborates scope."""
        stated = re.fullmatch(
            r"As of ([A-Z][a-z]+ \d{1,2}, \d{4}), the remaining authorization under share "
            r"repurchase programs approved by the Company’s Board of Directors was \$ "
            r"[\d.]+ billion\. Through ([A-Z][a-z]+ \d{1,2}, \d{4}), the Company "
            r"repurchased \$ ([\d.]+) billion dollar-value of shares\. As of \2, the remaining "
            r"authorization under share repurchase programs approved by the Company’s Board "
            r"of Directors was \$ [\d.]+ billion\.",
            " ".join(text.split()),
        )
        tags = paragraph.find_all("ix:nonfraction")
        if stated is None or [tag.get("name") for tag in tags] != [
            "us-gaap:StockRepurchaseProgramRemainingAuthorizedRepurchaseAmount1",
            "us-gaap:TreasuryStockValueAcquiredCostMethod",
            "us-gaap:StockRepurchaseProgramRemainingAuthorizedRepurchaseAmount1",
        ]:
            return False
        receipts = [fact(tag, repurchase=True) for tag in tags]
        if any(receipt is None for receipt in receipts):
            return False
        before, receipt, after = receipts
        assert before is not None and receipt is not None and after is not None
        try:
            start = datetime.strptime(stated[1], "%B %d, %Y").date() + timedelta(days=1)
            end = datetime.strptime(stated[2], "%B %d, %Y").date()
            nominal = Decimal(stated[3]) * 10**9
            visible_step = Decimal(10) ** (int(Decimal(stated[3]).as_tuple().exponent) + 9)
        except (ValueError, InvalidOperation):
            return False
        subsequent = [["us-gaap:SubsequentEventTypeAxis", "us-gaap:SubsequentEventMember"]]
        if (
            start > end
            or end > cutoff.astimezone(UTC).date()
            or before["dates"] != [(start - timedelta(days=1)).isoformat()]
            or before["members"]
            or after["dates"] != [end.isoformat()]
            or after["members"] != subsequent
            or receipt["dates"] != [start.isoformat(), end.isoformat()]
            or receipt["members"] != subsequent
            or Decimal(receipt["value"]) != nominal
            or any(
                primary_namespace(tag, "ix") != "http://www.xbrl.org/2013/inlineXBRL"
                or re.fullmatch(
                    r"https?://fasb\.org/us-gaap/\d{4}", primary_namespace(tag, "us-gaap") or ""
                )
                is None
                or any(primary_hidden_element(node) for node in (tag, *tag.parents))
                for tag in tags
            )
        ):
            return False
        scope = paragraph.find_previous_sibling()
        scope_text = " ".join(scope.get_text(" ", strip=True).split()) if scope else ""
        ownership = re.search(
            r"The following table summarizes the Company’s share repurchases of its "
            r"(Class [A-Z]+ common stock):",
            scope_text,
        )
        if ownership is None or any(
            primary_hidden_element(node) for node in (scope, *scope.parents, *scope.find_all(True))
        ):
            return False
        caption = (
            f"Dollar-value of shares repurchased {start.strftime('%B')} {start.day}, "
            f"{start.year} through {end.strftime('%B')} {end.day}, {end.year}"
        )
        rows = [
            row
            for table in soup.find_all("table")
            if (row := _primary_table_row(table, caption)) is not None
        ]
        if len(rows) != 1:
            return False
        row = rows[0]
        table = row.find_parent("table")
        intro = table.parent.find_previous_sibling() if table is not None else None
        intro_text = " ".join(intro.get_text(" ", strip=True).split()) if intro else ""
        detailed = re.fullmatch(
            re.escape(caption) + r" \$ ((?:\d{1,3}(?:,\d{3})+|\d+))",
            " ".join(row.get_text(" ", strip=True).split()),
        )
        if (
            detailed is None
            or row.find("ix:nonfraction") is not None
            or table is None
            or intro is None
            or "(in millions, except per share data)" not in table.get_text(" ", strip=True)
            or not intro_text.startswith(
                "Repurchased shares of our common stock are considered treasury stock."
            )
            or not intro_text.endswith(
                "The following table summarizes our share repurchase authorizations and "
                f"repurchase activity of our {ownership[1]}:"
            )
            or any(
                primary_hidden_element(node)
                for node in (
                    table,
                    *table.parents,
                    *table.find_all(True),
                    intro,
                    *intro.parents,
                    *intro.find_all(True),
                )
            )
        ):
            return False
        reported = Decimal(detailed[1].replace(",", "")) * 10**6
        if not 0 < reported <= nominal or nominal - reported >= visible_step / 2:
            return False
        record_repurchase(
            receipt,
            ownership[1],
            text,
            consideration_basis="assumed_full_disclosed_rounded_acquisition_value_not_settled_cash",
            tax_source_text=[],
            tax_basis="assumed_1_percent_no_offsets_or_tax_inclusion_credit_not_exact_tax",
            acquisition_value_observation={
                "value": str(reported),
                "unit": "USD",
                "period_start": start.isoformat(),
                "period_end": end.isoformat(),
                "source_text": row.get_text(" ", strip=True),
                "source_html": str(row),
                "class_scope": ownership[0],
                "table_scope": intro_text,
                "precision_basis": (
                    "Detailed million-unit acquisition value corroborates visible rounded "
                    "billion-unit disclosure; inline precision is not a settlement-cash claim"
                ),
            },
        )
        return True

    for paragraph, text in paragraphs:
        if re.search(r"\bThrough [A-Z][a-z]+\s+\d{1,2},\s+\d{4}\b.{0,100}\brepurchas", text):
            if not through_date_repurchase(paragraph, text):
                unresolved.append(text)
                unsupported_components.update(("cash", "current_shares", "debt_total"))
            continue
        if not re.search(r"\bSubsequent to\b.{0,100}\brepurchas", text, re.I):
            continue
        # A Board limit authorizes future activity; it is not completed issuer spending.
        if (
            re.search(
                r"\bBoard(?: of Directors)? approved (?:a |the )?new stock repurchase "
                r"program authorizing up to\b",
                text,
                re.I,
            )
            and not re.search(
                r"\b(?:repurchased|purchased|paid|settled|spent|used|executed|completed|"
                r"acquired|retired|redeemed|totaled|amounted|occurred|cash|payments)\b",
                text,
                re.I,
            )
            and all(
                str(item.get("name")) == "srt:StockRepurchaseProgramAuthorizedAmount1"
                for item in paragraph.find_all("ix:nonfraction")
            )
        ):
            excluded.append(text)
            continue
        matched = repurchase_pattern.search(text)
        candidates = [
            item
            for item in paragraph.find_all("ix:nonfraction")
            if str(item.get("name")) == "us-gaap:PaymentsForRepurchaseOfCommonStock"
        ]
        try:
            prior = datetime.strptime(matched[1], "%B %d, %Y").date() if matched else None
        except ValueError:
            prior = None
        # An untagged MDA repetition is corroboration, never a second cash deduction.
        if not candidates:
            amount = (
                re.match(
                    r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s+million\b", text[matched.end() :]
                )
                if matched
                else None
            )
            repurchase_corroborating.append(
                (text, prior, Decimal(amount[1].replace(",", "")) * 1000000 if amount else None)
            )
            continue
        receipt = fact(candidates[0], repurchase=True)
        members = dict(receipt["members"]) if receipt else {}
        program = members.get("srt:ShareRepurchaseProgramAxis", "")
        other_receipts = [fact(item, repurchase=True) for item in candidates[1:]]
        if (
            not matched
            or prior is None
            or receipt is None
            or len(receipt["dates"]) != 2
            or date.fromisoformat(receipt["dates"][0]) != prior + timedelta(days=1)
            or date.fromisoformat(receipt["dates"][1]) > cutoff.date()
            or set(members) != {"us-gaap:SubsequentEventTypeAxis", "srt:ShareRepurchaseProgramAxis"}
            or members.get("us-gaap:SubsequentEventTypeAxis") != "us-gaap:SubsequentEventMember"
            or not program.endswith("ShareRepurchaseProgramMember")
            or program.split(":")[0] in {"us-gaap", "srt"}
            or re.fullmatch(
                r"https?://fasb\.org/us-gaap/\d{4}",
                primary_namespace(candidates[0], "us-gaap") or "",
            )
            is None
            or primary_namespace(candidates[0], "ix") != "http://www.xbrl.org/2013/inlineXBRL"
            or not tax_terms
            or any(basis.casefold() != "exclude" or Decimal(rate) != 1 for basis, rate in tax_terms)
            or any(
                other is None
                or other["members"] != receipt["members"]
                or other["dates"][-1] != receipt["dates"][-1]
                or not (
                    other["dates"] == receipt["dates"]
                    and other["value"] == receipt["value"]
                    or len(other["dates"]) == 2
                    and other["dates"][0] < receipt["dates"][0]
                    and Decimal(other["value"]) >= Decimal(receipt["value"])
                )
                for other in other_receipts
            )
            or re.search(
                r"\b(?:not|if|unless|subject to|employee|withholding|preferred)\b",
                text[: matched.end()] if matched else text,
                re.I,
            )
        ):
            unresolved.append(text)
            unsupported_components.update(("cash", "current_shares", "debt_total"))
            continue
        record_repurchase(receipt, program, text)
    for text, prior, corroborated_amount in repurchase_corroborating:
        if not any(
            event["type"] == "completed_common_repurchase"
            and prior is not None
            and event["period_start"] == (prior + timedelta(days=1)).isoformat()
            and corroborated_amount == Decimal(event["purchase_consideration"])
            for event in events.values()
        ):
            unresolved.append(text)
            unsupported_components.update(("cash", "current_shares", "debt_total"))
    for paragraph, text in paragraphs:
        completed = re.search(
            r"\b(?:the company|we)\s+(?:closed|completed)\s+(?:the\s+|an?\s+)?"
            r"(?:[\w-]+\s+){0,3}(?:offering|issuance)\b",
            text,
            re.I,
        )
        actual_issue = re.search(
            r"\b(?:the company|we)\s+(?:issued|sold|received)\b.{0,200}"
            r"(?:common (?:stock|shares)|offering proceeds)",
            text,
            re.I,
        )
        if not completed and not actual_issue:
            continue
        # Receiving another issuer's shares as assets does not issue our common equity.
        if (
            completed is None
            and re.fullmatch(
                r"In exchange for our interest in the divested assets of [^.;]+, "
                r"(?:we|the company) received common shares of "
                r"(?!(?:our|us|the company)\b)[^,.]+, which are recorded at fair value "
                r"on a recurring basis and included in other assets in the "
                r"consolidated balance sheet\.",
                text,
                re.I,
            )
            and not paragraph.find("ix:nonfraction")
            and not re.search(
                r"\b(?:we|the company) (?:(?:have|had|has) )?(?:issued|sold)\b|offering proceeds|"
                r"\b(?:our|Company.s) common (?:stock|shares)\b",
                text,
                re.I,
            )
        ):
            excluded.append(text)
            continue
        assertion = completed or actual_issue
        assert assertion is not None
        # Qualify the actual issuer assertion, not another leg's future/secondary terms.
        clause = (
            re.split(r"[.;]", text[: assertion.start()])[-1]
            + re.split(r"[.;]", text[assertion.start() :], maxsplit=1)[0]
        )
        if re.search(r"\b(?:if|unless|subject to)\b", clause, re.I):
            continue
        closing = re.search(r"\bOn\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})\b", text)
        try:
            effective = datetime.strptime(closing[1], "%B %d, %Y").date() if closing else None
        except ValueError:
            effective = None
        source_dates = [
            date.fromisoformat(node.get_text())
            for item in paragraph.find_all("ix:nonfraction")
            if (context := soup.find("xbrli:context", attrs={"id": str(item.get("contextref"))}))
            for node in context.find_all(["xbrli:instant", "xbrli:enddate"])
            if _parse_date(node.get_text()) is not None
        ]
        if anchor_start is not None and (
            (effective is not None and effective <= anchor_start)
            or (effective is None and source_dates and max(source_dates) <= anchor_start)
        ):
            excluded.append(text)
            continue
        if effective is None and historical_debt_offering(text):
            excluded.append(text)
            continue
        if effective is None and re.search(r"\bSee Note\s+\d+", text, re.I):
            corroborating.append(text)
            continue
        if effective is None or effective > cutoff.date():
            unresolved.append(text)
            continue
        if completed is None:
            unresolved.append(text)
            continue
        candidates = [
            item
            for item in paragraph.find_all("ix:nonfraction")
            if str(item.get("name", "")).removeprefix("us-gaap:") in cash_names
        ]
        if (
            not candidates
            and re.search(r"\bselling (?:stockholders?|shareholders?)\b", text, re.I)
            and re.search(
                r"\b(?:the company|we)\s+(?:did not|will not|does not)\s+receive\s+"
                r"(?:any\s+)?proceeds",
                text,
                re.I,
            )
            and re.search(
                r"\b(?:no new shares|no shares (?:were|will be) issued|"
                r"solely (?:by|from) (?:the )?selling)",
                text,
                re.I,
            )
        ):
            excluded.append(text)
            continue
        before_cash = (
            _html_to_text(str(paragraph).partition(str(candidates[0]))[0].encode())[0]
            if len(candidates) == 1
            else ""
        )
        cash_clause = re.split(r"[.;]\s+", before_cash)[-1]
        net = re.fullmatch(
            r"\s*(?:The\s+)?net proceeds\s+(?:to|received by)\s+"
            r"(?:the\s+)?(?:Company|us)\s+(?:after underwriting fees\s+)?"
            r"(?:were|was|are|is|totaled|amounted to)\s+"
            r"(?:(?:approximately|about)\s+)?\$?\s*",
            cash_clause,
            re.I,
        )
        after_cash = (
            _html_to_text(str(paragraph).partition(str(candidates[0]))[2].encode())[0]
            if len(candidates) == 1
            else ""
        )
        cash_tail = re.split(r";|\.\s+", after_cash, maxsplit=1)[0]
        if (
            not net
            or len(candidates) != 1
            or re.search(
                r"\b(?:gross proceeds|(?:not|no|neither|rather than)\s+(?:the\s+)?"
                r"net proceeds|before\s+deducting\s+(?:underwriting\s+"
                r"(?:fees|discounts|commissions)|(?:estimated\s+)?offering expenses))\b",
                cash_tail,
                re.I,
            )
        ):
            unresolved.append(text)
            continue
        cash = fact(candidates[0])
        if cash is None or cash["dates"][-1:] != [effective.isoformat()]:
            unresolved.append(text)
            continue
        share_candidates = []
        issuance_paragraph = paragraph.find_previous("p")
        share_paragraphs: list[Any] = []
        for item in soup.find_all(
            "ix:nonfraction", attrs={"name": "us-gaap:SaleOfStockNumberOfSharesIssuedInTransaction"}
        ):
            receipt = fact(item, shares=True)
            source = item.find_parent("p")
            sentence = source.get_text(" ", strip=True) if source else ""
            if (
                receipt is not None
                and receipt["members"] == cash["members"]
                and receipt["dates"][-1] <= effective.isoformat()
                and (effective - date.fromisoformat(receipt["dates"][-1])).days <= 7
                and (bool(cash["members"]) or source is issuance_paragraph)
                and re.search(r"\b(?:its|our|Company.s)\s+common stock\b", sentence, re.I)
                and re.search(r"\b(?:issuance and sale|issued and sold)\b", sentence, re.I)
            ):
                share_candidates.append((receipt, _html_to_text(str(source).encode())[0].strip()))
                if not any(source is paired for paired in share_paragraphs):
                    share_paragraphs.append(source)
        aggregate_facts = [
            item
            for paired in share_paragraphs
            for item in paired.find_all("ix:nonfraction")
            if re.search(
                r"aggregate of\s*$",
                _html_to_text(str(paired).partition(str(item))[0].encode())[0],
                re.I,
            )
        ]
        if aggregate_facts and not any(
            receipt["fact"] == str(item)
            for item in aggregate_facts
            for receipt, _ in share_candidates
        ):
            unresolved.append(text)
            continue
        if len(share_candidates) > 1:
            aggregate = []
            for receipt, sentence in share_candidates:
                original = soup.find(
                    "ix:nonfraction",
                    attrs={"contextref": receipt["context_id"], "name": receipt["qname"]},
                )
                if original is None:
                    continue
                parent = original.find_parent("p")
                before = _html_to_text(str(parent).partition(str(original))[0].encode())[0]
                if re.search(r"aggregate of\s*$", before, re.I):
                    aggregate.append((receipt, sentence))
            share_candidates = aggregate
        if len(share_candidates) != 1:
            unresolved.append(text)
            continue
        shares, issuance_text = share_candidates[0]
        # Only actual uses are cash deltas; an intention is neither spending nor proof of zero use.
        uses = []
        unknown_use = False
        program = re.search(r"offering\s*\(the [“\"]([^”\"]+)[”\"]\)", issuance_text, re.I)
        program_name = program[1].casefold() if program else "common-stock-offering"
        for p, narrative in paragraphs:
            if not re.search(r"\b(?:used|paid|repaid|redeemed|settled)\b", narrative, re.I):
                continue
            if not re.search(
                (
                    r"\b(?:offering|issuance) (?:net )?proceeds|"
                    r"\bnet proceeds (?:were|was|have been) used"
                ),
                narrative,
                re.I,
            ):
                continue
            if re.search(r"\b(?:intends?|plans?|expects?|will|may|would)\b", narrative, re.I):
                continue
            dated = re.search(r"\bOn\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})\b", narrative)
            try:
                use_date = datetime.strptime(dated[1], "%B %d, %Y").date() if dated else None
            except ValueError:
                use_date = None
            if use_date is not None and anchor_start is not None and use_date <= anchor_start:
                excluded.append(narrative)
                continue
            payments = [
                item
                for item in p.find_all("ix:nonfraction")
                if str(item.get("name", "")).removeprefix("us-gaap:").startswith("RepaymentsOf")
            ]
            receipts = [fact(item) for item in payments]
            if (
                receipts
                and anchor_start is not None
                and all(
                    receipt is not None and date.fromisoformat(receipt["dates"][-1]) <= anchor_start
                    for receipt in receipts
                )
            ):
                excluded.append(narrative)
                continue
            if (
                len(receipts) != 1
                or receipts[0] is None
                or receipts[0]["dates"][-1] != effective.isoformat()
                or receipts[0]["members"] != cash["members"]
            ):
                unknown_use = True
            else:
                uses.append(
                    {
                        "role": "principal_repayment",
                        "source_text": narrative,
                        "receipt": receipts[0],
                    }
                )
        event_id = sha256(
            json.dumps(
                [issuer, "common", program_name, effective.isoformat()], separators=(",", ":")
            ).encode()
        ).hexdigest()
        event = {
            "event_id": event_id,
            "type": "completed_common_equity_offering",
            "effective_date": effective.isoformat(),
            "issuer_cik": issuer,
            "class": "common",
            "net_cash": cash["value"],
            "issued_shares": shares["value"],
            "cash_receipt": cash,
            "share_receipt": shares,
            "source_text": text,
            "issuance_text": issuance_text,
            "uses": uses,
            "source": proof,
            "approximate": bool(re.search(r"approximately|estimated", text, re.I)),
        }
        if unknown_use:
            unresolved.append(text)
            unsupported_components.update(("cash", "debt_total"))
        if event_id in events and events[event_id] != event:
            unresolved.append(text)
        else:
            events[event_id] = event
    if corroborating and len(events) != 1:
        unresolved.extend(corroborating)
    if any(text not in {event["source_text"] for event in events.values()} for text in unresolved):
        unsupported_components.update(("cash", "current_shares", "debt_total"))
    return {
        "events": list(events.values()),
        "excluded": excluded,
        "unresolved": unresolved,
        "unsupported_components": sorted(unsupported_components),
        "accession": proof.get("accession"),
        "source": proof,
    }


def reconcile_current_capital(
    metrics: dict[str, Any], inventories: list[dict[str, Any]], issuer: str
) -> dict[str, Any]:
    if any(
        not isinstance(metrics.get(name, {}), dict)
        for name in ("cash", "current_shares", "debt_total")
    ):
        raise ValueError("current capital reported anchor structure differs")
    anchors = {
        name: {
            key: value
            for key, value in metrics.get(name, {}).items()
            if key
            in {
                "value",
                "end",
                "unit",
                "currency",
                "accession",
                "concept",
                "metric_id",
                "class_share_reconciliation",
            }
        }
        for name in ("cash", "current_shares", "debt_total")
    }
    events: dict[str, Any] = {}
    unresolved = []
    unsupported_components: set[str] = set()
    for inventory in inventories:
        unresolved.extend(inventory["unresolved"])
        unsupported_components.update(inventory.get("unsupported_components", []))
        for event in inventory["events"]:
            previous = events.get(event["event_id"])
            if previous is not None and any(
                previous.get(key) != event.get(key)
                for key in (
                    "type",
                    "net_cash",
                    "issued_shares",
                    "uses",
                    "period_start",
                    "purchase_consideration",
                    "consideration_basis",
                    "assumed_excise_reserve",
                    "tax_basis",
                    "repurchased_shares",
                    "share_policy",
                    "reserve_amount",
                    "declaration_date",
                    "record_date",
                    "claim_policy",
                )
            ):
                unresolved.append(event["source_text"])
                unsupported_components.update(anchors)
            else:
                events[event["event_id"]] = dict(event)
    deltas = dict.fromkeys(anchors, Decimal(0))
    for event in events.values():
        captures: dict[str, bool | None] = {}
        for name in anchors:
            end = _parse_date(anchors[name].get("end"))
            captures[name] = end is not None and end >= date.fromisoformat(event["effective_date"])
        event["captured_by_reported_anchor"] = captures
        if event["type"] == "declared_common_dividend":
            cash_end = _parse_date(anchors["cash"].get("end"))
            if cash_end is None or cash_end >= date.fromisoformat(event["effective_date"]):
                unresolved.append(event["source_text"])
                unsupported_components.add("cash")
            else:
                deltas["cash"] -= Decimal(event["reserve_amount"])
            captures["cash"] = False
            continue
        if event["type"] == "completed_common_repurchase":
            cash_end = _parse_date(anchors["cash"].get("end"))
            if cash_end is None or cash_end >= date.fromisoformat(event["period_start"]):
                unresolved.append(event["source_text"])
                unsupported_components.add("cash")
            else:
                deltas["cash"] -= Decimal(event["purchase_consideration"]) + Decimal(
                    event["assumed_excise_reserve"]
                )
            # Unknown quantity is not a reported zero or a newly observed share balance.
            captures["cash"] = False
            captures["current_shares"] = None
            continue
        if not captures["cash"]:
            deltas["cash"] += Decimal(event["net_cash"])
        if not captures["current_shares"]:
            deltas["current_shares"] += Decimal(event["issued_shares"])
        for use in event["uses"]:
            amount = Decimal(use["receipt"]["value"])
            if not captures["cash"]:
                deltas["cash"] -= amount
            if not captures["debt_total"]:
                if not anchors["debt_total"].get("value"):
                    unresolved.append(use["source_text"])
                    unsupported_components.add("debt_total")
                else:
                    deltas["debt_total"] -= amount
    selected_accessions = {
        metrics.get(key, {}).get("accession") for key in ("cash", "current_shares")
    }
    missing = (
        selected_accessions - {inventory.get("accession") for inventory in inventories} - {None}
    )
    if missing:
        unsupported_components.update(
            key
            for key in anchors
            if key == "debt_total" or metrics.get(key, {}).get("accession") in missing
        )
    return {
        "contract": CURRENT_CAPITAL_CONTRACT,
        "issuer_cik": issuer,
        "status": "reconciliation_required" if unresolved or missing else "supported",
        "reason": "current_capital_primary_source_unavailable"
        if missing
        else ("completed_capital_transaction_terms_unreconciled" if unresolved else None),
        **({"missing_accessions": sorted(missing)} if missing else {}),
        "anchors": anchors,
        "source_inventory": sorted(
            [inventory["source"] for inventory in inventories],
            key=lambda source: (str(source.get("accession")), str(source.get("raw_sha256"))),
        ),
        "component_status": {
            key: "reconciliation_required" if key in unsupported_components else "supported"
            for key in anchors
        },
        "events": sorted(events.values(), key=lambda event: event["event_id"]),
        "deltas": {key: str(value) for key, value in deltas.items()},
        "unresolved": sorted(set(unresolved)),
        "excluded": sorted({text for inventory in inventories for text in inventory["excluded"]}),
        "basis": (
            "Known-transaction adjusted historical balances; nominal approximate net amounts "
            "where disclosed; ordinary intervening flows and prospective deployment are not "
            "estimated; not current bank cash"
            + (
                ". Declared post-anchor common dividends are reserved once in full; scheduled "
                "payment is not proof of settlement and no debt or share change is assumed"
                if any(event["type"] == "declared_common_dividend" for event in events.values())
                else ""
            )
            + (
                ". Completed repurchase consideration and a 1% no-offset excise proxy are "
                "reserved in full; settlement timing and exact tax are unknown; no unknown "
                "repurchase share-reduction benefit is credited"
                if any(event["type"] == "completed_common_repurchase" for event in events.values())
                else ""
            )
        ),
    }


def _primary_current_capital(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    documents: Iterable[RawDocument],
) -> None:
    accessions = {metrics.get(name, {}).get("accession") for name in ("cash", "current_shares")}
    issuer = str(companyfacts.get("cik") or "").zfill(10)
    inventories = []
    anchor_dates = [
        _parse_date(metrics.get(name, {}).get("end"))
        for name in ("cash", "current_shares", "debt_total")
    ]
    start = min((value for value in anchor_dates if value is not None), default=None)
    for raw in documents:
        if (
            raw.published_at > as_of
            or raw.retrieved_at > as_of
            or (
                raw.provider_id not in accessions
                and str(raw.provider_metadata.get("form")).removesuffix("/A") != "8-K"
            )
        ):
            continue
        if not authenticated_primary_document(
            raw,
            companyfacts,
            accession=raw.provider_id,
            form=str(raw.provider_metadata.get("form")),
        ):
            continue
        soup = parse_primary(raw.raw_bytes)
        try:
            inventory = primary_capital_transactions(soup, issuer, primary_proof(raw), as_of, start)
            if raw.provider_id not in accessions:
                if not inventory["events"] and not inventory["unresolved"]:
                    continue
                # Independent later source is not part of the bounded periodic cash read scope.
                # Retain the actual transaction evidence as a modeling hold, never assume zero.
                inventory["unresolved"].extend(
                    event["source_text"] for event in inventory["events"]
                )
                inventory["events"] = []
                inventory["unsupported_components"] = ["cash", "current_shares", "debt_total"]
            inventories.append(inventory)
        finally:
            soup.decompose()
    ledger = reconcile_current_capital(metrics, inventories, issuer)
    metrics["current_capital_reconciliation"] = ledger
    metrics.update(current_capital_proforma_metrics(metrics, ledger, as_of))


def current_capital_share_proof(ledger: dict[str, Any]) -> dict[str, Any]:
    """Share authority excludes already captured cash-only history, never later issuance."""
    anchor = ledger["anchors"]["current_shares"]
    end = date.fromisoformat(anchor["end"])
    if not isinstance(ledger["events"], list) or any(
        not isinstance(event, dict) or not isinstance(event.get("source"), dict)
        for event in ledger["events"]
    ):
        raise ValueError("current capital share events have invalid structure")
    events = [
        event
        | {
            "captured_by_reported_anchor": {
                "current_shares": event["captured_by_reported_anchor"]["current_shares"]
            }
        }
        for event in ledger["events"]
        if date.fromisoformat(event["effective_date"]) > end
        or event["type"] == "completed_common_repurchase"
    ]
    accessions = {anchor["accession"]} | {event["source"]["accession"] for event in events}
    return {
        "contract": ledger["contract"],
        "component": "current_shares",
        "issuer_cik": ledger["issuer_cik"],
        "anchor": anchor,
        "events": events,
        "source_inventory": [
            source for source in ledger["source_inventory"] if source["accession"] in accessions
        ],
        "status": ledger["component_status"]["current_shares"],
        "delta": ledger["deltas"]["current_shares"],
    }


def current_capital_proforma_metrics(
    metrics: dict[str, Any], ledger: dict[str, Any], as_of: datetime
) -> dict[str, Any]:
    """Produce the same typed nominal arithmetic from the independently reproduced ledger."""
    result = {}
    for name, delta in ledger["deltas"].items():
        anchor = metrics.get(name)
        if (
            ledger["component_status"][name] != "supported"
            or not isinstance(anchor, dict)
            or not anchor.get("value")
            or Decimal(delta) == 0
        ):
            continue
        derived = anchor | {
            "value": str(Decimal(anchor["value"]) + Decimal(delta)),
            "form": "calculated",
            "concept": "KnownTransactionProforma" + str(anchor.get("concept", name)),
            "components": {"reported_anchor": anchor},
            "primary_reconciliation": current_capital_share_proof(ledger)
            if name == "current_shares"
            else ledger,
        }
        selected = typed_metric_payload(name, derived, as_of)
        if anchor.get("metric_id"):
            selected["components"]["reported_anchor"] = anchor
            selected["source_metric_ids"] = [anchor["metric_id"]]
        selected.update(
            {
                "gaap_status": "non_gaap",
                "period_type": "instant",
                "assumption_label": ledger["basis"],
            }
        )
        if name == "cash" and any(
            event["type"] in {"completed_common_repurchase", "declared_common_dividend"}
            for event in ledger["events"]
        ):
            selected["status"] = "assumed"
        if name == "current_shares":
            selected["end"] = max(
                [anchor["end"], *(event["effective_date"] for event in ledger["events"])]
            )
        selected["source_metric_ids"] += [
            f"capital:{event['event_id']}:{name}"
            for event in ledger["events"]
            if not event["captured_by_reported_anchor"][name]
        ]
        result["proforma_" + name] = selected

    return result
