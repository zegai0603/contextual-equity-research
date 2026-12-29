"""Native-currency parent statements in authenticated SEC-linked financial exhibits."""

import re
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any

from bs4 import BeautifulSoup, Tag

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.financial_metric_payload import typed_metric_payload
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    inline_primary_number,
    primary_contexts_and_units,
    primary_hidden_element,
    primary_namespace,
    primary_proof,
)
from quant_research.processing.normalize import sec_submission_documents

CONTRACT = "sec-native-parent-forecast.v1"
MILLION = Decimal(1_000_000)


class NativeFinancialLayoutUnsupported(ValueError):
    """Authenticated source exists, but the required financial presentation is unsupported."""


@contextmanager
def _financial_soup(body: bytes) -> Iterator[BeautifulSoup]:
    wrapped = re.fullmatch(rb"\s*<XBRL>\s*(.*?)\s*</XBRL>\s*", body, re.S)
    if wrapped:
        body = wrapped[1]
    if re.search(rb"</?XBRL\s*>", body, re.I):
        raise ValueError("financial exhibit transport wrapper differs")
    soup = BeautifulSoup(body, "lxml")
    try:
        yield soup
    finally:
        soup.decompose()


def _text(node: Any) -> str:
    return " ".join(node.get_text(" ", strip=True).split())


def _visible(node: Any) -> bool:

    return not any(primary_hidden_element(n) for n in (node, *node.parents)) and not any(
        primary_hidden_element(n) and _text(n) for n in node.find_all(True)
    )


def _number(text: str) -> Decimal:
    text = re.sub(r"\s", "", text)
    if text in {"—", "–", "-"}:
        return Decimal(0)
    if re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", text):
        return Decimal(text.replace(",", ""))
    if re.fullmatch(r"\((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\)", text):
        return -Decimal(text[1:-1].replace(",", ""))
    raise ValueError("financial cell amount is ambiguous")


def _proof(raw: RawDocument) -> dict[str, Any]:

    return primary_proof(raw) | {
        "provider_id": raw.provider_id,
        "form": raw.provider_metadata["form"],
    }


def _known(raw: RawDocument, issuer: str, cutoff: datetime, *, primary: bool) -> None:
    from quant_research.adapters.sec import sec_submission_header

    accession = raw.provider_metadata.get("accession")
    clocks = (raw.effective_at, raw.published_at, raw.first_seen_at, raw.retrieved_at)
    if (
        cutoff.utcoffset() is None
        or any(clock.utcoffset() is None for clock in clocks)
        or not clocks[0] <= clocks[1] <= clocks[2] <= clocks[3] <= cutoff
        or raw.provider_id != accession
    ):
        raise ValueError("native statement original clock or accession differs")
    if primary:
        valid = authenticated_primary_document(
            raw, {"cik": issuer}, accession=accession, form=raw.provider_metadata.get("form")
        )
    else:
        header = sec_submission_header(raw.raw_bytes)
        valid = bool(
            header
            and header.accession == accession
            and issuer in (header.issuer_ciks or header.filer_ciks)
            and header.form == raw.provider_metadata.get("form")
            and header.accepted_at == raw.effective_at
            and str(raw.canonical_url)
            == f"https://www.sec.gov/Archives/edgar/data/{int(issuer)}/{accession}.txt"
            and raw.provider_metadata.get("complete_submission") is True
            and raw.provider_metadata.get("authenticated_origin") == "https://www.sec.gov"
            and raw.provider_metadata.get("issuer_cik") == issuer
            and raw.source_name == "sec_edgar"
            and raw.source_type.value == "sec"
            and raw.evidence_tier.value == "tier_1_primary"
        )
    if not valid:
        raise ValueError("native statement original identity differs")


def financial_exhibit_reference(primary: RawDocument) -> tuple[str, str]:
    soup = BeautifulSoup(primary.raw_bytes, "lxml")
    try:
        links = []
        for row in soup.find_all("tr"):
            text = _text(row)
            if not re.search(r"financial statements|interim report", text, re.I):
                continue
            for link in row.find_all("a", href=True):
                if not re.search(r"financial statements|interim report", _text(link), re.I):
                    continue
                href = str(link["href"])
                if not _visible(row) or not re.fullmatch(r"[\w.-]+\.html?", href):
                    raise ValueError("financial exhibit link is hidden or not local")
                exhibit = re.search(r"(?:^|\s)(?:EX-)?(99\.\d+|[12])(?:\s|$)", text)
                if exhibit is None:
                    raise ValueError("financial exhibit index type missing")
                links.append((href, "EX-" + exhibit[1]))
        if len(links) != 1:
            raise ValueError("financial exhibit reference is not unique")
        return links[0]
    finally:
        soup.decompose()


def financial_exhibit(
    primary: RawDocument, complete: RawDocument, issuer: str, cutoff: datetime
) -> tuple[bytes, dict[str, Any]]:
    """One exact financial exhibit named by the authentic primary index."""
    _known(primary, issuer, cutoff, primary=True)
    _known(complete, issuer, cutoff, primary=False)
    if primary.provider_id != complete.provider_id or primary.published_at != complete.published_at:
        raise ValueError("financial exhibit submission differs")
    filename, kind = financial_exhibit_reference(primary)
    names = set()
    selected = None
    primary_part = None
    count = 0
    for part in sec_submission_documents(complete.raw_bytes):
        count += 1
        if not part.filename or part.filename in names:
            raise ValueError("financial submission part inventory is ambiguous")
        names.add(part.filename)
        if part.filename == filename:
            if part.document_type != kind:
                raise ValueError("financial exhibit type differs")
            selected = part
        if part.filename == primary.provider_metadata.get("primary_document"):
            primary_part = part
    direct_body, direct_transform = _primary_content(
        primary.raw_bytes,
        primary.provider_metadata["form"],
        primary.provider_metadata["primary_document"],
    )
    part_body, part_transform = _primary_content(
        primary_part.content if primary_part else b"",
        primary.provider_metadata["form"],
        primary.provider_metadata["primary_document"],
    )
    if (
        selected is None
        or primary_part is None
        or primary_part.document_type != primary.provider_metadata["form"]
        or direct_body != part_body
        or count != len(re.findall(rb"<DOCUMENT\s*>", complete.raw_bytes, re.I))
        or count != len(re.findall(rb"</DOCUMENT\s*>", complete.raw_bytes, re.I))
    ):
        raise ValueError("financial exhibit or primary part does not reproduce")
    return selected.content, {
        "primary_proof": _proof(primary),
        "submission_proof": _proof(complete),
        "exhibit_filename": filename,
        "exhibit_type": kind,
        "exhibit_sha256": sha256(selected.content).hexdigest(),
        "content_span": list(selected.content_span),
        "primary_part_sha256": sha256(primary_part.content).hexdigest(),
        "primary_content_contract": "sec-single-primary-delivery-envelope.v1",
        "primary_delivery_transform": direct_transform,
        "primary_part_transform": part_transform,
        "compared_content_sha256": sha256(direct_body).hexdigest(),
    }


def _primary_content(body: bytes, form: str, filename: str) -> tuple[bytes, list[str]]:
    from quant_research.processing.sec_delivery import primary_document_content
    from quant_research.services.sec_filing_evidence import _TERMINAL_DELIVERY_SCRIPT

    transforms = []
    if re.match(rb"\s*<DOCUMENT\s*>", body, re.I):
        body = primary_document_content(body, form, filename)
        transforms.append("single_declared_document")
    if re.search(rb"</?DOCUMENT\s*>", body, re.I):
        raise ValueError("extra primary document envelope")
    wrapped = re.fullmatch(rb"\s*<XBRL>\s*(.*?)\s*</XBRL>\s*", body, re.S)
    if wrapped:
        body = wrapped[1]
        transforms.append("single_xbrl_transport")
    if re.search(rb"</?XBRL\s*>", body, re.I):
        raise ValueError("extra primary XBRL envelope")
    body, count = _TERMINAL_DELIVERY_SCRIPT.subn(b"", body, count=1)
    if count:
        transforms.append("existing_terminal_delivery_script")
    return body.strip(), transforms


def _table(soup: BeautifulSoup, required: tuple[str, ...]) -> Tag:
    matches = []
    for table in soup.find_all("table"):
        text = _text(table)
        if all(label in text for label in required):
            # A containing layout table is not another statement.
            if any(
                all(label in _text(child) for label in required)
                for child in table.find_all("table")
            ):
                continue
            matches.append(table)
    if not matches:
        raise NativeFinancialLayoutUnsupported("required financial statement table is missing")
    if len(matches) != 1 or not _visible(matches[0]):
        raise ValueError("financial statement table is missing, hidden or ambiguous")
    return matches[0]


def _rows(table: Tag, columns: int, *, start: str, stop: str | None = None) -> list[dict[str, Any]]:
    selected = []
    active = False
    note_column = any(_text(c) == "Notes" for c in table.find_all(["td", "th"]))
    for tr in table.find_all("tr"):
        cells = [_text(c) for c in tr.find_all(["td", "th"], recursive=False)]
        cells = [c for c in cells if c]
        if not cells:
            continue
        label = re.sub(r"\s*\(\s*Note\s+\d+\s*\)", "", cells[0]).strip()
        if label == start:
            active = True
        if not active:
            continue
        if stop is not None and label.startswith(stop):
            break
        if len(cells) == 1:
            continue
        values = cells[1:]
        if len(cells) == columns:
            try:
                [_number(cell) for cell in cells]
            except ValueError:
                pass
            else:
                label, values = "", cells
        if note_column and len(values) == columns + 1 and re.fullmatch(r"\d{1,2}", values[0]):
            values = values[1:]
        if len(values) != columns:
            raise ValueError("financial row column inventory differs")
        selected.append(
            {"label": label, "values": [str(_number(v)) for v in values], "cells": cells}
        )
    if not active or not selected:
        raise ValueError("financial statement start row missing")
    return selected


def _value(rows: list[dict[str, Any]], label: str, column: int) -> Decimal:
    matches = [r for r in rows if r["label"] == label]
    if len(matches) != 1:
        raise ValueError("financial row is missing or repeated: " + label)
    return Decimal(matches[0]["values"][column]) * MILLION


def _header(table: Tag, currency: str, *, annual: bool) -> tuple[int, int]:
    text = _text(table).split("Revenue", 1)[0]
    if currency == "GBP":
        if text.count("£m") != (3 if annual else 2) or re.search(r"USD|CAD|EUR|\$", text):
            raise ValueError("GBP statement units differ")
        if annual:
            years = re.findall(r"\b20\d{2}\b", text)
            if len(years) != 3 or list(map(int, years)) != list(
                range(int(years[0]), int(years[0]) - 3, -1)
            ):
                raise ValueError("annual statement columns differ")
            return int(years[0]), 3
        years = re.findall(r"Six months ended 30 June (20\d{2})", text, re.I)
        columns = 2
    else:
        if "($ millions, except per share amounts)" not in text:
            raise ValueError("CAD statement units differ")
        years = re.findall(r"\b20\d{2}\b", text)
        columns = 2 if annual else 4
        if (annual and "For the years ended December 31" not in text) or (
            not annual and "3 Months Ended June 30 6 Months Ended June 30" not in text
        ):
            raise ValueError("statement duration header differs")
    if len(years) != columns or list(map(int, years)) != [int(years[0]), int(years[0]) - 1] * (
        columns // 2
    ):
        raise ValueError("financial statement current/comparative columns differ")
    return int(years[0]), columns


def parent_statement(soup: BeautifulSoup, currency: str, *, annual: bool) -> dict[str, Any]:
    """Complete income rows, with period and parent/common incidence crossfooted."""
    if currency == "GBP":
        table = _table(
            soup,
            ("Costs of services", "Equity holders of the parent", "Finance and investment income"),
        )
    else:
        table = _table(
            soup,
            (
                "Cost of sales",
                "Earnings attributable to common shareholders, net of preferred share dividends",
                "Net finance costs",
            ),
        )
    year, columns = _header(table, currency, annual=annual)
    rows = _rows(
        table,
        columns,
        start="Revenue",
        stop="Attributable to:"
        if currency == "GBP"
        else "Earnings attributable to:"
        if annual
        else "Other comprehensive",
    )
    parent_rows = (
        _rows(table, columns, start="Equity holders of the parent", stop="Earnings per share")
        if currency == "GBP"
        else []
    )
    common_rows = (
        _rows(
            table,
            columns,
            start="Earnings attributable to common shareholders, net of preferred share dividends",
            stop="Earnings per common share",
        )
        if currency == "CAD"
        else []
    )
    periods = []
    for column in [0] if annual else [0, 1] if currency == "GBP" else [2, 3]:

        def value(label: str, selected_column: int = column) -> Decimal:
            return _value(rows, label, selected_column)

        if currency == "GBP":
            names = {
                "revenue": "Revenue",
                "cost": "Costs of services",
                "gross": "Gross profit",
                "sga": "General and administrative costs",
                "operating": "Operating profit",
                "associates": "Earnings from associates",
                "before_interest": "Profit before interest and taxation",
                "finance_income": "Finance and investment income",
                "finance_cost": "Finance costs",
                "financial_revaluation": "Revaluation and retranslation of financial instruments",
                "pretax": "Profit before taxation",
                "tax": "Taxation",
                "net": "(Loss)/profit for the year" if annual else "Profit for the period",
            }
            values = {k: value(v) for k, v in names.items()}
            values["parent"] = _value(parent_rows, "Equity holders of the parent", column)
            values["nci"] = _value(parent_rows, "Non-controlling interests", column)
            expected = [
                (values["gross"], values["revenue"] + values["cost"]),
                (values["operating"], values["gross"] + values["sga"]),
                (values["before_interest"], values["operating"] + values["associates"]),
                (
                    values["pretax"],
                    values["before_interest"]
                    + values["finance_income"]
                    + values["finance_cost"]
                    + values["financial_revaluation"],
                ),
                (values["net"], values["pretax"] + values["tax"]),
                (values["net"], values["parent"] + values["nci"]),
            ]
            if {r["label"] for r in rows} != set(names.values()):
                raise ValueError("income row inventory differs")
        else:
            names = {
                "revenue": "Revenue",
                "cost": "Cost of sales",
                "associates": "Share of profit from equity accounted investees",
                "gross": "Gross profit",
                "sga": "General and administrative",
                "other": "Other expense (income)" if annual else "Other (income) expense",
                "operating": "Results from operating activities",
                "finance_cost": "Net finance costs",
                "pretax": "Earnings before income tax",
                "current_tax": "Current tax expense",
                "deferred_tax": "Deferred tax expense (recovery)"
                if annual
                else "Deferred tax expense",
                "tax": "Income tax expense (recovery)" if annual else "Income tax expense",
                "net": "Earnings",
            }
            if annual:
                names.update(
                    disposal="Gain on disposal of assets", acquisition="Loss on acquisition"
                )
            values = {k: value(v) for k, v in names.items()}
            values["parent"] = values["net"]
            if annual:
                attributed = _rows(table, columns, start="Shareholders", stop="Other comprehensive")
                values["parent"] = _value(attributed, "Shareholders", column)
                values["nci"] = _value(attributed, "Non-controlling interest", column)
            values["common"] = _value(
                common_rows,
                "Earnings attributable to common shareholders, net of preferred share dividends",
                column,
            )
            values["preferred_and_tax"] = values["parent"] - values["common"]
            expected = [
                (values["gross"], values["revenue"] - values["cost"] + values["associates"]),
                (
                    values["operating"],
                    values["gross"]
                    - values["sga"]
                    - values["other"]
                    - values.get("disposal", Decimal(0))
                    - values.get("acquisition", Decimal(0)),
                ),
                (values["pretax"], values["operating"] - values["finance_cost"]),
                (values["tax"], values["current_tax"] + values["deferred_tax"]),
                (values["net"], values["pretax"] - values["tax"]),
                (values["net"], values["parent"] + values.get("nci", Decimal(0))),
            ]
            if {r["label"] for r in rows} != set(names.values()) or values["preferred_and_tax"] < 0:
                raise ValueError("income or preferred row inventory differs")
        if any(a != b for a, b in expected):
            raise ValueError("parent income statement does not crossfoot")
        selected_year = year if annual or column in {0, 2} else year - 1
        periods.append(
            {
                "start": f"{selected_year}-01-01",
                "end": f"{selected_year}-12-31" if annual else f"{selected_year}-06-30",
                "currency": currency,
                "values": {k: str(v) for k, v in values.items()},
                "rows": rows,
                "parent_rows": parent_rows,
                "common_rows": common_rows,
                "column": column,
            }
        )
    return {"periods": periods}


def capital_statement(soup: BeautifulSoup, currency: str, end: str) -> dict[str, Any]:
    table = _table(soup, ("Cash and cash equivalents", "Total equity", "Non-current liabilities"))
    header = _text(table).split("assets", 1)[0]
    selected_day = date.fromisoformat(end)
    expected_dates = (
        (
            selected_day.strftime("%d %B %Y"),
            date(selected_day.year - 1, 12, 31).strftime("%d %B %Y"),
        )
        if currency == "GBP"
        else (
            selected_day.strftime("%B %d, %Y"),
            date(selected_day.year - 1, 12, 31).strftime("%B %d, %Y"),
        )
    )
    if (
        any(day not in header for day in expected_dates)
        or header.find(expected_dates[0]) >= header.find(expected_dates[1])
        or ("£m" if currency == "GBP" else "($ millions)") not in header
    ):
        raise ValueError("capital statement date or unit differs")
    rows = _rows(table, 2, start="Goodwill" if currency == "GBP" else "Cash and cash equivalents")
    groups = []
    current = []
    for row in rows:
        current.append(row)
        if row["label"] == "":
            groups.append(current)
            current = []
            if len(groups) == 4:
                break
    if len(groups) != 4:
        raise ValueError("capital subtotal inventory differs")
    # Labeled totals between leaf groups are cross-checks, not additional leaves.
    between = {"Net current liabilities", "Total assets"}
    groups = [[r for r in group if r["label"] not in between] for group in groups]
    for group in groups:
        for col in (0, 1):
            if sum((Decimal(r["values"][col]) for r in group[:-1]), Decimal(0)) != Decimal(
                group[-1]["values"][col]
            ):
                raise ValueError("capital leaf subtotal differs")
    nca, ca, cl, ncl = groups if currency == "GBP" else [groups[i] for i in (1, 0, 2, 3)]
    expected_liabilities = (
        (
            {
                "Trade and other payables",
                "Corporate income tax payable",
                "Lease liabilities",
                "Borrowings",
                "Provisions for liabilities and charges",
            },
            {
                "Borrowings",
                "Trade and other payables",
                "Deferred tax liabilities",
                "Employee benefit obligations",
                "Provisions for liabilities and charges",
                "Lease liabilities",
            },
        )
        if currency == "GBP"
        else (
            {
                "Trade payables and other",
                "Loans and borrowings",
                "Lease liabilities",
                "Contract liabilities",
                "Derivative financial instruments",
            },
            {
                "Loans and borrowings",
                "Subordinated hybrid notes",
                "Lease liabilities",
                "Decommissioning provision",
                "Contract liabilities",
                "Deferred tax liabilities",
                "Derivative financial instruments",
                "Other liabilities",
            },
        )
    )
    if any(
        len(group[:-1]) != len(expected) or {r["label"] for r in group[:-1]} != expected
        for group, expected in zip((cl, ncl), expected_liabilities, strict=True)
    ):
        raise ValueError("unclassified or duplicate capital liability incidence")

    def amount(group: list[dict[str, Any]], label: str) -> Decimal:
        return _value(group, label, 0)

    def total(group: list[dict[str, Any]]) -> Decimal:
        return Decimal(group[-1]["values"][0]) * MILLION

    sign = -1 if currency == "GBP" else 1
    assets = total(nca) + total(ca)
    liabilities = (total(cl) + total(ncl)) * sign
    equity = _value(rows, "Total equity", 0)
    if assets != liabilities + equity:
        raise ValueError("capital full statement differs")
    if currency == "CAD" and (
        _value(rows, "Total assets", 0) != assets
        or _value(rows, "Total liabilities", 0) != liabilities
        or _value(rows, "Total liabilities and equity", 0) != assets
    ):
        raise ValueError("capital totals differ")
    debt_label = "Borrowings" if currency == "GBP" else "Loans and borrowings"
    balances = {
        "cash": amount(ca, "Cash and cash equivalents"),
        "debt_current": amount(cl, debt_label) * sign,
        "debt_noncurrent": amount(ncl, debt_label) * sign,
        "hybrid_notes": amount(ncl, "Subordinated hybrid notes")
        if currency == "CAD"
        else Decimal(0),
        "lease_current": amount(cl, "Lease liabilities") * sign,
        "lease_noncurrent": amount(ncl, "Lease liabilities") * sign,
        "assets": assets,
        "liabilities": liabilities,
        "equity": equity,
    }
    balances["debt_total"] = (
        balances["debt_current"] + balances["debt_noncurrent"] + balances["hybrid_notes"]
    )
    if any(value < 0 for value in balances.values()):
        raise ValueError("capital stock sign differs")
    if currency == "GBP":
        balances["nci"] = _value(rows, "Non-controlling interests", 0)
        if _value(rows, "Equity shareholders’ funds", 0) + balances["nci"] != equity:
            raise ValueError("capital ownership differs")
    return {
        "period_end": end,
        "currency": currency,
        "values": {k: str(v) for k, v in balances.items()},
        "rows": rows,
    }


def _validate_tagged_cells(
    table: Tag,
    resources: BeautifulSoup,
    issuer: str,
    currency: str,
    periods: Sequence[tuple[str | None, str]],
    labels: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Bind displayed numeric cells to the exact primary-hosted XBRL resources."""

    _, units = primary_contexts_and_units(resources)
    inventory = []
    for row in table.find_all("tr"):
        cells = [c for c in row.find_all(["td", "th"], recursive=False) if _text(c)]
        if labels is not None and (
            not cells
            or re.sub(r"\s*\(\s*Note\s+\d+\s*\)", "", _text(cells[0])).strip() not in labels
        ):
            continue
        numeric = []
        for cell in cells:
            try:
                _number(_text(cell))
            except ValueError:
                continue
            numeric.append(cell)
        if not row.find("ix:nonfraction"):
            continue
        if len(numeric) == len(periods) + 1 and not numeric[0].find("ix:nonfraction"):
            numeric = numeric[1:]
        if len(numeric) != len(periods):
            raise ValueError("tagged financial column count differs")
        for cell, (start, end) in zip(numeric, periods, strict=True):
            facts = cell.find_all("ix:nonfraction")
            if not facts:
                continue
            names = {fact.get("name") for fact in facts}
            if (
                len(names) != 1
                or len(facts) > 2
                or (len(facts) == 2 and not any(node is facts[0] for node in facts[1].parents))
            ):
                raise ValueError("numeric cell has competing facts")
            for fact in facts:
                contexts = resources.find_all("xbrli:context", id=str(fact.get("contextref") or ""))
                if len(contexts) != 1:
                    raise ValueError("financial context is missing or duplicated")
                context = contexts[0]
                identifiers = context.find_all("xbrli:identifier")
                period = context.find("xbrli:period")
                children = [] if period is None else period.find_all(recursive=False)
                expected = (
                    ["xbrli:instant"] if start is None else ["xbrli:startdate", "xbrli:enddate"]
                )
                if (
                    len(identifiers) != 1
                    or identifiers[0].get("scheme") != "http://www.sec.gov/CIK"
                    or identifiers[0].get_text(strip=True).zfill(10) != issuer
                    or sorted(n.name for n in children) != sorted(expected)
                    or [n.get_text(strip=True) for n in children]
                    != ([end] if start is None else [start, end])
                    or context.find(["xbrli:segment", "xbrli:scenario"]) is not None
                    or any(
                        primary_namespace(n, "xbrli") != "http://www.xbrl.org/2003/instance"
                        for n in (context, *context.find_all(True))
                    )
                    or units.get(str(fact.get("unitref"))) != "iso4217:" + currency
                    or str(fact.get("scale")) != "6"
                    or not _visible(cell)
                ):
                    raise ValueError("financial context, currency or visible scale differs")
                prefix = str(fact.get("name", "")).partition(":")[0]
                namespace = primary_namespace(fact, prefix) or ""
                if prefix == "ifrs-full" and not re.fullmatch(
                    r"https?://xbrl.ifrs.org/taxonomy/\d{4}-\d{2}-\d{2}/ifrs-full", namespace
                ):
                    raise ValueError("IFRS concept namespace differs")
                number = inline_primary_number(fact)
                if (
                    not namespace
                    or number is None
                    or abs(number) != abs(_number(_text(cell)) * MILLION)
                ):
                    raise ValueError("tagged amount does not reproduce complete visible cell")
                inventory.append(
                    {
                        "concept": fact["name"],
                        "context": fact["contextref"],
                        "unit": fact["unitref"],
                        "value": str(number),
                        "displayed": _text(cell),
                        "period_start": start,
                        "period_end": end,
                    }
                )
    return inventory


def annual_listing(raw: RawDocument, issuer: str, cutoff: datetime) -> dict[str, Any]:
    _known(raw, issuer, cutoff, primary=True)
    if raw.provider_metadata.get("form") not in {"20-F", "40-F"}:
        raise ValueError("listing requires annual issuer original")
    with _financial_soup(raw.raw_bytes) as soup:
        rows = [row for row in soup.find_all("tr") if "New York Stock Exchange" in _text(row)]
        if len(rows) != 1 or not _visible(rows[0]):
            raise ValueError("NYSE class listing missing or ambiguous")
        cells = [_text(c) for c in rows[0].find_all("td", recursive=False) if _text(c)]
        if (
            len(cells) != 3
            or not re.fullmatch(r"[A-Z]{1,5}", cells[1])
            or cells[2] != "New York Stock Exchange"
        ):
            raise ValueError("NYSE listing columns differ")
        if cells[0] == "Common Shares":
            return {
                "status": "supported",
                "security_type": "common_stock",
                "ticker": cells[1],
                "issuer_cik": issuer,
                "source_proof": _proof(raw),
                "source_row": cells,
            }
        match = re.fullmatch(
            r"American Depositary Shares, each representing (one|two|five|ten|\d+) "
            r"Ordinary Shares\s*\(ADSs\)",
            cells[0],
        )
        if match is None:
            raise ValueError("NYSE depositary entitlement unsupported")
        ratio = {"one": "1", "two": "2", "five": "5", "ten": "10"}.get(match[1], match[1])
        if Decimal(ratio) <= 0:
            raise ValueError("depositary ratio must be positive")
        return {
            "status": "supported",
            "ordinary_per_ads": ratio,
            "ticker": cells[1],
            "issuer_cik": issuer,
            "source_proof": {
                "accession": raw.provider_id,
                "raw_sha256": sha256(raw.raw_bytes).hexdigest(),
                "canonical_url": str(raw.canonical_url),
                **{
                    k: getattr(raw, k).isoformat()
                    for k in ("published_at", "first_seen_at", "retrieved_at")
                },
            },
            "observed_at": max(
                raw.published_at, raw.effective_at, raw.first_seen_at, raw.retrieved_at
            ).isoformat(),
            "contract": "sec-native-listing.v1",
            "source_row": cells,
        }


def _shares(soup: BeautifulSoup, currency: str, end: str) -> dict[str, Any]:
    if currency == "GBP":
        day = date.fromisoformat(end)
        current = day.strftime("%d %B %Y")
        prior = day.replace(year=day.year - 1).strftime("%d %B %Y")
        pattern = (
            rf"At {current} there were ([\d,]+) \({prior}: ([\d,]+)\s*\) "
            rf"ordinary shares in issue, including ([\d,]+) treasury shares "
            rf"\({prior}: ([\d,]+)\s*\)\."
        )
        matches = list(re.finditer(pattern, _text(soup)))
        if len(matches) != 1:
            raise ValueError("current issued/treasury assertion is ambiguous")
        span = matches[0][0]
        # Require one fully visible enclosing assertion; hidden duplicate text cannot supply it.
        nodes = [
            n
            for n in soup.find_all(["p", "div"])
            if span in _text(n) and not any(span in _text(c) for c in n.find_all(["p", "div"]))
        ]
        if len(nodes) != 1 or not _visible(nodes[0]):
            raise ValueError("issued/treasury assertion is hidden or ambiguous")
        issued, _, treasury, _ = [Decimal(x.replace(",", "")) for x in matches[0].groups()]
        if not 0 <= treasury < issued:
            raise ValueError("treasury count exceeds issued count")
        return {
            "status": "supported",
            "as_of": end,
            "issued": str(issued),
            "treasury": str(treasury),
            "ordinary_outstanding": str(issued - treasury),
            "source_text": span,
        }
    table = _table(soup, ("Issued and outstanding (thousands)", "Common shares", "Stock options"))
    text = _text(table)
    dates = re.findall(
        r"(?:January|February|March|April|May|June|July|August|September|October|"
        r"November|December) "
        r"\d{1,2}, 20\d{2}",
        text,
    )
    if len(dates) != 1:
        raise ValueError("rounded share count date ambiguous")
    day = datetime.strptime(dates[0], "%B %d, %Y").date()
    rows = _rows(table, 1, start="Common shares")
    amount = _value(rows, "Common shares", 0) / MILLION
    if day < date.fromisoformat(end) or amount <= 0:
        raise ValueError("rounded share count scope differs")
    return {
        "status": "reported_thousands",
        "as_of": day.isoformat(),
        "reported_value": str(amount),
        "reported_unit": "thousands",
        "rounding_convention": "not_disclosed",
        "reason": "source_reports_thousands_without_exact_count_or_rounding_convention",
        "rows": rows,
    }


def _finance_note(
    soup: BeautifulSoup, periods: list[dict[str, Any]], annual: bool
) -> dict[str, Any]:
    table = _table(
        soup,
        (
            "Interest expense on financial liabilities measured at amortized cost:",
            "Subordinated hybrid notes",
            "Interest income",
            "Net finance costs",
        ),
    )
    text = _text(table).split("Interest expense", 1)[0]
    year = int(periods[0]["end"][:4])
    years = list(map(int, re.findall(r"\b20\d{2}\b", text)))
    columns = 2 if annual else 4
    if (
        "($ millions)" not in text
        or years != [year, year - 1] * (columns // 2)
        or (
            "For the years ended December 31"
            if annual
            else "3 Months Ended June 30 6 Months Ended June 30"
        )
        not in text
    ):
        raise ValueError("finance note period/units differ")
    rows = _rows(table, columns, start="Loans and borrowings")
    labels = {
        "Loans and borrowings",
        "Subordinated hybrid notes",
        "Leases",
        "Interest income",
        "Unwinding of discount rate",
        "Foreign exchange losses and other"
        if annual
        else "Foreign exchange (gains) losses and other",
        "Net finance costs",
    }
    if {r["label"] for r in rows} != labels:
        raise ValueError("finance note row inventory differs")
    for p in periods:
        column = p["column"]
        if sum(Decimal(r["values"][column]) for r in rows[:-1]) * MILLION != Decimal(
            p["values"]["finance_cost"]
        ) or _value(rows, "Net finance costs", column) != Decimal(p["values"]["finance_cost"]):
            raise ValueError("finance note does not reproduce income cost")
    return {
        "rows": rows,
        "interest_income": str(-_value(rows, "Interest income", 0 if annual else 2)),
    }


def _pba_nonoperating(
    soup: BeautifulSoup, periods: list[dict[str, Any]], annual: bool
) -> dict[str, Any]:
    year = int(periods[0]["end"][:4])
    prefix = "12 Months Ended December 31" if annual else "6 Months Ended June 30"
    label = "Earnings (loss)" if annual else "Earnings"
    table = _table(
        soup,
        (
            prefix,
            "Corporate & Inter-segment Eliminations",
            "Other non-cash provisions",
            "Adjusted EBITDA" if annual else "Adjusted earnings",
        ),
    )
    header = _text(table).split(label, 1)[0]
    if (
        list(map(int, re.findall(r"\b20\d{2}\b", header))) != [year, year - 1] * 6
        or "($ millions, except per share amounts)" not in header
    ):
        raise ValueError("nonoperating source columns differ")

    def row_values(label: str, columns: int) -> dict[str, Any]:
        matching = [
            r
            for r in table.find_all("tr")
            if (c := r.find_all("td", recursive=False)) and _text(c[0]) == label
        ]
        if len(matching) != 1:
            raise ValueError("nonoperating row missing or repeated")
        cells = [_text(c) for c in matching[0].find_all("td", recursive=False) if _text(c)]
        values = [_number(c) for c in cells[1:]]
        if len(values) != columns or any(
            sum(values[col:-2:2]) != values[-2 + col] for col in (0, 1)
        ):
            raise ValueError("nonoperating segment/total incidence differs")
        return {"label": label, "cells": cells, "values": [str(v) for v in values]}

    income = row_values(label, 12)
    if Decimal(income["values"][-2]) * MILLION != Decimal(periods[0]["values"]["net"]):
        raise ValueError("nonoperating reconciliation not selected earnings")
    ledger: dict[str, Any] = {"income": income, "finance": _finance_note(soup, periods, annual)}
    if annual:
        disposal = row_values("(Gain) loss on disposal of assets", 10)
        if Decimal(disposal["values"][-2]) * MILLION != Decimal(periods[0]["values"]["disposal"]):
            raise ValueError("disposal does not reconcile to income")
        gains = -sum(min(Decimal(v), Decimal(0)) for v in disposal["values"][:-2:2]) * MILLION
        matches = [
            t
            for t in soup.find_all("table")
            if all(
                label in _text(t)
                for label in (
                    "Commodity-related (gain) loss",
                    "Cedar LNG capacity commercial arrangement embedded derivative loss",
                    "Interest rate loss recorded in other comprehensive income",
                )
            )
        ]
        if (
            not matches
            or len({re.sub(r"\s", "", _text(t)) for t in matches}) != 1
            or any(not _visible(t) for t in matches)
        ):
            raise ValueError("parent derivative note is ambiguous")
        derivative = matches[0]
        if re.findall(r"\b20\d{2}\b", _text(derivative).split("Derivative instruments", 1)[0]) != [
            str(year),
            str(year - 1),
        ]:
            raise ValueError("parent derivative note year differs")
        rows = _rows(
            derivative, 2, start="Commodity-related (gain) loss", stop="Interest rate loss"
        )
        if [r["label"] for r in rows] != [
            "Commodity-related (gain) loss",
            "Cedar LNG capacity commercial arrangement embedded derivative loss",
        ]:
            raise ValueError("parent derivative note income inventory differs")
        derivative_reconciliation = row_values(
            "Unrealized (gain) loss from derivative instruments", 10
        )
        if sum(Decimal(r["values"][0]) for r in rows) != Decimal(
            derivative_reconciliation["values"][-2]
        ):
            raise ValueError("parent derivative gains/losses do not crossfoot")
        ledger.update(
            disposal=disposal,
            gross_disposal_gains=str(gains),
            derivative_rows=rows,
            derivative_reconciliation=derivative_reconciliation,
        )
    else:
        for key, label in [
            ("derivatives", "Unrealized gain from derivative instruments"),
            ("foreign_exchange", "Unrealized gain on foreign exchange (2)"),
            ("disposal", "Gain on disposal of assets"),
            ("provisions", "Other non-cash provisions"),
        ]:
            ledger[key] = row_values(label, 12)
    return ledger


def _preferred_incidence(
    soup: BeautifulSoup, periods: list[dict[str, Any]], annual: bool
) -> dict[str, Any]:
    if annual:
        table = _table(
            soup,
            (
                "Dividends on preferred shares",
                "Basic and diluted earnings attributable to common shareholders",
            ),
        )
        rows = _rows(table, 2, start="Earnings attributable to common shareholders")
        if [r["label"] for r in rows] != [
            "Earnings attributable to common shareholders",
            "Dividends on preferred shares",
            "Basic and diluted earnings attributable to common shareholders",
        ]:
            raise ValueError("annual common attribution inventory differs")
        values = [Decimal(r["values"][0]) * MILLION for r in rows]
        if (
            values[0] != Decimal(periods[0]["values"]["parent"])
            or values[0] + values[1] != values[2]
            or values[2] != Decimal(periods[0]["values"]["common"])
        ):
            raise ValueError("annual preferred/common attribution differs")
        return {"rows": rows}
    table = _table(
        soup,
        (
            "Attributable to Shareholders of the Company",
            "Total Equity",
            "Part VI.1 tax on preferred shares",
        ),
    )
    text = _text(table)
    if "($ millions)" not in text or "Non-controlling" in text:
        raise ValueError("current shareholder equity ownership scope differs")
    sections = []
    for period in periods:
        year = int(period["end"][:4])
        start = f"December 31, {year - 1}"
        end = f"June 30, {year}"
        rows = _rows(table, 5, start=start, stop=f"December 31, {year - 2}")
        endpoints = [i for i, r in enumerate(rows) if r["label"] == end]
        if len(endpoints) != 1:
            raise ValueError("shareholder equity period is ambiguous")
        rows = rows[: endpoints[0] + 1]
        for row in rows:
            vals = list(map(Decimal, row["values"]))
            if sum(vals[:-1]) != vals[-1]:
                raise ValueError("shareholder equity row ownership does not crossfoot")

        def amount(label: str, selected_rows: list[dict[str, Any]] = rows) -> Decimal:
            return _value(selected_rows, label, 4)

        preferred = -(
            amount("Part VI.1 tax on preferred shares") + amount("Dividends declared – preferred")
        )
        if amount("Earnings") != Decimal(period["values"]["net"]) or amount(
            "Earnings"
        ) - preferred != Decimal(period["values"]["common"]):
            raise ValueError("interim preferred/common attribution differs")
        total_labels = [
            r["label"] for r in rows if r["label"].startswith("Total comprehensive income")
        ]
        if len(total_labels) != 1:
            raise ValueError("shareholder comprehensive total is ambiguous")
        for col in range(5):
            if _value(rows, start, col) + _value(rows, total_labels[0], col) + _value(
                rows, "Total transactions with shareholders of the Company", col
            ) != _value(rows, end, col):
                raise ValueError("shareholder equity rollforward differs")
        sections.append(
            {"period_end": period["end"], "rows": rows, "preferred_and_tax": str(preferred)}
        )
    return {"sections": sections}


def sec_native_currency(
    issuer: str, cutoff: datetime, primary: Iterable[RawDocument]
) -> str | None:
    """A bounded acquisition hint; financial authority requires the full source replay."""
    annuals = [r for r in primary if r.provider_metadata.get("form") in {"20-F", "40-F"}]
    if not annuals:
        return None
    annual = max(annuals, key=lambda r: r.published_at)
    _known(annual, issuer, cutoff, primary=True)
    with _financial_soup(annual.raw_bytes) as soup:
        _, units = primary_contexts_and_units(soup)
        if annual.provider_metadata["form"] == "40-F" and "iso4217:CAD" in units.values():
            try:
                financial_exhibit_reference(annual)
            except ValueError:
                return None
            return "CAD"
        if annual.provider_metadata["form"] == "20-F" and "iso4217:GBP" in units.values():
            try:
                parent_statement(soup, "GBP", annual=True)
            except ValueError:
                return None
            return "GBP"
    return None


def _wpp_nonoperating(soup: BeautifulSoup, year: int, annual: bool) -> dict[str, Any]:
    table = (
        _table(
            soup,
            (
                "Goodwill impairment",
                "Property-related restructuring costs",
                "Headline operating profit",
            ),
        )
        if annual
        else _table(
            soup,
            (
                "Goodwill impairment",
                "Cash used by operations",
                "Net cash outflow from operating activities",
            ),
        )
    )
    text = _text(table)
    header = text.split("Profit before taxation" if annual else "Profit for the period", 1)[0]
    years = re.findall(r"\b20\d{2}\b", header)
    if years != [str(year - i) for i in range(3 if annual else 2)] or header.count("£m") != len(
        years
    ):
        raise ValueError("impairment/nonrecurring ledger date or unit differs")
    rows = _rows(table, len(years), start="Goodwill impairment")
    # Retain the source's reconciliation, without calling noncash impairments recurring cash.
    return {
        "rows": rows,
        "treatment": (
            "No impairment addback in the selected earnings forecast; this is not a "
            "recurring-cash classification."
        ),
    }


def _funding(soup: BeautifulSoup, currency: str, end: str) -> dict[str, Any]:
    result = {
        "status": "required",
        "reason": "IFRS_current_funding_and_mandatory_claims_review",
        "explanation": (
            "Reported native-currency capital and earnings do not establish "
            "complete current funding or subsequent mandatory-payment incidence."
        ),
        "stock_treatment": (
            "Cash is not added to parent equity; debt, leases, preferred and NCI "
            "stocks are not deducted again from earnings-based equity."
        ),
    }
    if currency != "CAD":
        return result
    table = _table(
        soup,
        (
            "Payments Due By Period",
            "Transportation and processing",
            "Construction commitments",
            "Funding commitments, software, and other",
        ),
    )
    columns = ["Total", "Less than 1 year", "1 – 3 years", "3 – 5 years", "After 5 years"]
    header = _text(table).split("Long-term debt (2)", 1)[0].strip()
    if header != "Contractual Obligations (1) Payments Due By Period ($ millions) " + " ".join(
        columns
    ):
        raise ValueError("commitment currency scale or ordered maturity columns differ")
    required_heading = (
        "had the following contractual obligations outstanding as at "
        + date.fromisoformat(end).strftime("%B %d, %Y")
        + ":"
    )
    if _text(soup).count(required_heading) != 1:
        raise ValueError("commitment statement period is missing or ambiguous")
    rows = _rows(table, 5, start="Long-term debt (2)")
    for row in rows:
        if sum(map(Decimal, row["values"][1:])) != Decimal(row["values"][0]):
            raise ValueError("commitment period columns do not crossfoot")
    if (
        not rows
        or rows[-1]["label"] != "Total contractual obligations"
        or any(
            sum(Decimal(row["values"][index]) for row in rows[:-1])
            != Decimal(rows[-1]["values"][index])
            for index in range(5)
        )
    ):
        raise ValueError("commitment category rows do not crossfoot")
    text = _text(soup)
    snippets: list[str] = []
    for pattern in [
        r"had the following contractual obligations outstanding as at ([^.]+):",
        r".{0,100}positive final investment decision.{0,1000}",
        r".{0,200}approximately \$[\d.]+ billion, which will commence.{0,220}",
    ]:
        snippets.extend(m[0] for m in re.finditer(pattern, text, re.I))
    if date.fromisoformat(end).strftime("%B %d, %Y") not in text or not snippets:
        raise ValueError("current commitment source period missing")
    return result | {
        "reported_obligations": rows,
        "reported_obligation_scope": {
            "period_end": end,
            "currency": currency,
            "unit": "millions",
            "columns": columns,
        },
        "source_disclosures": snippets,
        "explanation": (
            "Current reported commitments and subsequent project funding require "
            "timing, offset and cash-incidence review; positive earnings do not "
            "establish current funding sufficiency."
        ),
    }


def native_parent_sources(
    issuer: str,
    cutoff: datetime,
    primary: Iterable[RawDocument],
    supplements: Iterable[RawDocument],
) -> dict[str, Any] | None:
    """Reproduce the complete linked annual/current/common/capital/listing source ledger."""
    primary = tuple(primary)
    supplements = tuple(supplements)
    currency = sec_native_currency(issuer, cutoff, primary)
    if currency is None:
        return None
    annual = max(
        (r for r in primary if r.provider_metadata.get("form") in {"20-F", "40-F"}),
        key=lambda r: r.published_at,
    )
    interims = []
    for raw in primary:
        if raw.provider_metadata.get("form") != "6-K":
            continue
        try:
            financial_exhibit_reference(raw)
        except ValueError:
            continue
        interims.append(raw)
    if not interims:
        raise NativeFinancialLayoutUnsupported("current linked interim financial source missing")
    interim = max(interims, key=lambda r: r.published_at)
    originals = [annual, interim]
    periods = []
    ledgers = []
    receipts = []
    listing = annual_listing(annual, issuer, cutoff)
    with _financial_soup(annual.raw_bytes) as cover:
        names = cover.find_all(True, attrs={"name": "dei:EntityRegistrantName"})
        if len(names) != 1 or not _visible(names[0]):
            raise ValueError("annual financial registrant identity is ambiguous")
        issuer_name = _text(names[0]).casefold()
    for raw, is_annual in [(annual, True), (interim, False)]:
        _known(raw, issuer, cutoff, primary=True)
        if is_annual and currency == "GBP":
            body = raw.raw_bytes
            receipt: dict[str, Any] = {
                "primary_proof": _proof(raw),
                "exhibit_sha256": sha256(body).hexdigest(),
            }
        else:
            matches = [
                r
                for r in supplements
                if r.provider_id == raw.provider_id
                and r.provider_metadata.get("complete_submission") is True
            ]
            if len(matches) != 1:
                if not matches:
                    raise NativeFinancialLayoutUnsupported(
                        "required financial complete original missing"
                    )
                raise ValueError("required financial complete original ambiguous")
            body, receipt = financial_exhibit(raw, matches[0], issuer, cutoff)
            originals.append(matches[0])
        with _financial_soup(raw.raw_bytes) as resources, _financial_soup(body) as soup:
            if body != raw.raw_bytes and soup.find(["xbrli:context", "xbrli:unit"]) is not None:
                raise ValueError("financial exhibit shadows primary resources")
            if issuer_name not in _text(soup).casefold():
                raise ValueError("financial exhibit registrant differs")
            names = resources.find_all(True, attrs={"name": "dei:EntityRegistrantName"})
            if names and (len(names) != 1 or not _visible(names[0])):
                raise ValueError("financial registrant name is ambiguous")
            if names and _text(names[0]).casefold() not in _text(soup).casefold():
                raise ValueError("financial exhibit issuer name differs")
            declarations = re.findall(
                r"(?:expressed in |financial statements are presented in |"
                r"presentation currency of the Group is )"
                r"(Canadian dollars|pounds sterling|U\.S\. dollars|US dollars|euros)",
                _text(soup),
                re.I,
            )
            expected_currency = "canadian dollars" if currency == "CAD" else "pounds sterling"
            if not declarations or any(
                value.casefold() != expected_currency for value in declarations
            ):
                raise ValueError("financial report presentation currency differs")
            assertion = (
                "expressed in Canadian dollars"
                if currency == "CAD"
                else (
                    "financial statements are presented in pounds sterling"
                    if is_annual
                    else "presentation currency of the Group is pounds sterling"
                )
            )
            nodes = [
                n
                for n in soup.find_all(["p", "div"])
                if assertion.casefold() in _text(n).casefold()
                and not any(
                    assertion.casefold() in _text(c).casefold() for c in n.find_all(["p", "div"])
                )
            ]
            if not nodes or any(not _visible(node) for node in nodes):
                raise ValueError("financial presentation currency assertion hidden")
            parsed = parent_statement(soup, currency, annual=is_annual)["periods"]
            if any(
                date.fromisoformat(p["end"]) > raw.published_at.astimezone(UTC).date()
                for p in parsed
            ):
                raise ValueError("financial period is future to source")
            year = int(parsed[0]["end"][:4])
            cols = (
                3 if is_annual and currency == "GBP" else 2 if is_annual or currency == "GBP" else 4
            )
            column_periods = (
                [(f"{year - i}-01-01", f"{year - i}-12-31") for i in range(cols)]
                if is_annual
                else [(f"{year - i}-01-01", f"{year - i}-06-30") for i in range(2)]
            )
            if cols == 4:
                column_periods = [
                    (f"{year - i}-04-01", f"{year - i}-06-30") for i in range(2)
                ] + column_periods
            table = (
                _table(soup, ("Costs of services", "Equity holders of the parent"))
                if currency == "GBP"
                else _table(
                    soup,
                    (
                        "Cost of sales",
                        "Earnings attributable to common shareholders, "
                        "net of preferred share dividends",
                    ),
                )
            )
            selected_labels = {
                r["label"] for key in ("rows", "parent_rows", "common_rows") for r in parsed[0][key]
            }
            receipt["tagged_cells"] = _validate_tagged_cells(
                table, resources, issuer, currency, column_periods, selected_labels
            )
            ledger = (
                _wpp_nonoperating(soup, year, is_annual)
                if currency == "GBP"
                else {
                    "preferred_incidence": _preferred_incidence(soup, parsed, is_annual),
                    "nonoperating": _pba_nonoperating(soup, parsed, is_annual),
                }
            )
            for period in parsed:
                period["primary_proof"] = _proof(raw)
                period["source_receipt"] = receipt
            periods.extend(parsed)
            receipts.append(receipt)
            ledgers.append(ledger)
            if not is_annual:
                capital = capital_statement(soup, currency, parsed[0]["end"])
                capital["source_proof"] = receipt
                capital["shares"] = _shares(soup, currency, parsed[0]["end"])
                if (
                    date.fromisoformat(capital["shares"]["as_of"])
                    > raw.published_at.astimezone(UTC).date()
                ):
                    raise ValueError("share count future to report")
                capital_table = _table(
                    soup, ("Cash and cash equivalents", "Total equity", "Non-current liabilities")
                )
                capital["tagged_cells"] = _validate_tagged_cells(
                    capital_table,
                    resources,
                    issuer,
                    currency,
                    [(None, parsed[0]["end"]), (None, f"{year - 1}-12-31")],
                )
                funding = _funding(soup, currency, parsed[0]["end"])
    if (
        periods[0]["end"][:4] != periods[2]["end"][:4]
        or int(periods[1]["end"][:4]) != int(periods[0]["end"][:4]) + 1
    ):
        raise ValueError("annual/current/prior common scope does not align")
    key = "parent" if currency == "GBP" else "common"
    rolling = sum(
        Decimal(p["values"][key]) * sign for p, sign in zip(periods, (1, 1, -1), strict=True)
    )
    return {
        "contract": CONTRACT,
        "issuer_cik": issuer,
        "currency": currency,
        "periods": periods,
        "source_documents": [_proof(r) for r in originals],
        "source_observed_at": max(
            t
            for r in originals
            for t in (r.published_at, r.effective_at, r.first_seen_at, r.retrieved_at)
        ).isoformat(),
        "reported_common_rolling": str(rolling),
        "reported_capital": capital,
        "listing": listing,
        "source_ledgers": ledgers,
        "funding_review": funding,
    }


def sec_native_parent_metrics(
    issuer: str, as_of: datetime, primary: Iterable[RawDocument], supplements: Iterable[RawDocument]
) -> dict[str, Any] | None:
    from quant_research.domain.financials import (
        CapitalClaim,
        CashStatus,
        FinancialMetric,
        GAAPStatus,
        LeverageStatus,
        MetricStatus,
        MetricUnit,
        PeriodType,
        SBCTreatment,
        SourceReference,
    )
    from quant_research.processing.ifrs_parent_earnings import equity_currency_translation
    from quant_research.processing.parent_earnings_forecast import parent_earnings_forecast

    primary = tuple(primary)
    supplements = tuple(supplements)
    sources = native_parent_sources(issuer, as_of, primary, supplements)
    if sources is None:
        return None
    currency = sources["currency"]
    observed = datetime.fromisoformat(sources["source_observed_at"])
    rates = [r for r in supplements if r.source_name == "ecb_fx"]
    if len(rates) > 1:
        raise ValueError("native parent equity FX original ambiguous")
    fx = equity_currency_translation(rates[0], as_of, source_currency=currency) if rates else None
    metrics = []
    for i, period in enumerate(sources["periods"]):
        for name, value in period["values"].items():
            metrics.append(
                FinancialMetric(
                    metric_id=f"{issuer}:{CONTRACT}:{i}:{name}",
                    metric_name=name,
                    value=Decimal(value),
                    unit=MetricUnit.CURRENCY,
                    currency=currency,
                    fiscal_period=period["start"] + "/" + period["end"],
                    period_type=PeriodType.ANNUAL if i == 0 else PeriodType.YEAR_TO_DATE,
                    as_of=observed,
                    status=MetricStatus.REPORTED,
                    source=SourceReference(
                        document=period["primary_proof"]["accession"],
                        url=period["primary_proof"]["source_url"],
                        location=name,
                    ),
                    gaap_status=GAAPStatus.GAAP,
                    capital_claim=CapitalClaim.EQUITY,
                    leverage=LeverageStatus.LEVERED,
                    cash_status=CashStatus.NON_CASH,
                    sbc_treatment=SBCTreatment.INCLUDED,
                    confidence=1,
                )
            )
    reserves = []
    policy = {
        "method": "source_calibrated_parent_common_earnings",
        "tax_benefit": "none",
        "balance_stock_deductions": "none",
        "reported_rolling_is_not_forecast": True,
        "nonpositive_refusal_is_method_specific": True,
    }
    if currency == "CAD":
        annual, current = sources["source_ledgers"]
        a = annual["nonoperating"]
        c = current["nonoperating"]
        associates = sum(
            Decimal(p["values"]["associates"]) * sign
            for p, sign in zip(sources["periods"], (1, 1, -1), strict=True)
        )
        amounts = {
            "zero_positive_associate_contribution": max(associates, Decimal(0)),
            "annual_gross_disposal_gains": Decimal(a["gross_disposal_gains"]),
            "annual_commodity_gain": max(
                -_value(a["derivative_rows"], "Commodity-related (gain) loss", 0), Decimal(0)
            ),
            "annual_interest_income": Decimal(a["finance"]["interest_income"]),
            "current_interest_income": Decimal(c["finance"]["interest_income"]),
        }
        for name in ("derivatives", "foreign_exchange", "disposal", "provisions"):
            amounts["current_" + name + "_gains"] = (
                -sum(min(Decimal(v), Decimal(0)) for v in c[name]["values"][:-2:2]) * MILLION
            )
        policy.update(
            associate_treatment=(
                "Assume zero positive rolling associate contribution; do not additionally "
                "remove gains within that contribution."
            ),
            positive_income_treatment=(
                "Deduct annual and current parent-level positive items without restoring prior "
                "positives; retain losses, taxes, preferred costs and SBC. This is an additional "
                "conservative forecast haircut, not reported normalization "
                "or a valuation upper bound."
            ),
        )
        for name, amount in amounts.items():
            if amount < 0:
                raise ValueError("forecast reserve sign differs")
            reserves.append(
                {
                    "name": name,
                    "value": str(amount),
                    "source_metric_ids": [m.metric_id for m in metrics],
                    "assumption": policy["associate_treatment"]
                    if name.startswith("zero_")
                    else policy["positive_income_treatment"],
                }
            )
    forecast = parent_earnings_forecast(
        issuer_cik=issuer,
        as_of=observed,
        currency=currency,
        contract=CONTRACT,
        periods=sources["periods"],
        source_documents=sources["source_documents"],
        starting_value=Decimal(sources["reported_common_rolling"]),
        starting_assumption=(
            "Use source-reproduced rolling common earnings as an explicitly assumed future "
            "annual starting point; no subsidiary cash allocation or impairment addback."
        ),
        reserves=reserves,
        source_metrics=metrics,
        forecast_policy=policy,
    )
    coverage = sources | forecast | {"forecast_reserves": reserves, "forecast_policy": policy}
    native = sources["reported_capital"]
    shares = native["shares"]
    precision = None
    if shares["status"] == "reported_thousands" and forecast["status"] == "supported":
        from quant_research.processing.share_basis import (
            SHARE_PRECISION_ASSUMPTION,
            SHARE_PRECISION_CONTRACT,
        )

        estimate = Decimal(shares["reported_value"]) * 1000
        precision = {
            "contract": SHARE_PRECISION_CONTRACT,
            "reported_value": shares["reported_value"],
            "reported_unit": "thousands",
            "rounding_convention": "not_disclosed",
            "estimate": str(estimate),
            "assumed_delta": "1000",
            "lower": str(estimate - 1000),
            "upper": str(estimate + 1000),
            "method": "positive_parent_equity_only",
            "assumption": SHARE_PRECISION_ASSUMPTION,
        }
    shares_supported = shares["status"] == "supported" or precision is not None
    reason = (
        "historical_native_equity_fx_source_unavailable"
        if fx is None
        else "unsupported_denominator_precision"
        if not shares_supported
        else "nonpositive_normalized_common_earnings"
        if forecast["status"] != "supported"
        else sources["funding_review"]["reason"]
    )
    result = {
        "parent_common_earnings": coverage,
        "sec_native_parent_sources": sources,
        "ifrs_reported_capital": native,
        "ifrs_funding_review": sources["funding_review"],
        "listed_security_source": sources["listing"],
        "share_count_quality": {
            "status": "ok" if shares_supported else shares["status"],
            "basis": "source_exact_issued_less_treasury"
            if shares["status"] == "supported"
            else "assumed_precision_endpoints"
            if precision
            else shares["reason"],
            "source": shares,
        },
        "current_capital_reconciliation": {
            "contract": "sec-native-parent-capital.v1",
            "issuer_cik": issuer,
            "status": "reconciliation_required",
            "reason": reason,
            "component_status": {
                "cash": "reconciliation_required",
                "debt_total": "reconciliation_required",
                "current_shares": "supported" if shares_supported else shares["status"],
            },
            "reported_capital": native,
            "currency_translation": fx.model_dump(mode="json") if fx else None,
            "unresolved": [reason, sources["funding_review"]["reason"]],
            "events": [],
        },
    }
    if "ordinary_per_ads" in sources["listing"]:
        result["depositary_receipt"] = sources["listing"]
    if fx is not None:
        result["equity_currency_translation"] = fx.model_dump(mode="json")
    base = {
        "accession": sources["periods"][1]["primary_proof"]["accession"],
        "end": native["period_end"],
        "filed": sources["periods"][1]["primary_proof"]["accepted_at"][:10],
        "form": "calculated",
        "primary_reconciliation": sources["periods"][1]["primary_proof"],
    }
    for name in ("cash", "debt_total"):
        amount = Decimal(native["values"][name])
        if fx is None:
            result[name] = typed_metric_payload(
                name,
                base
                | {
                    "value": str(amount),
                    "unit": currency,
                    "form": "6-K",
                },
                as_of,
            )
            continue
        result[name] = typed_metric_payload(
            name,
            base
            | {
                "value": str(amount * fx.rate),
                "unit": "USD",
                "concept": "ReportedIFRSBalanceTranslatedToUSD",
                "components": {
                    "native_reported_balance": base
                    | {"value": str(amount), "unit": currency, "form": "6-K"},
                    "source_fx": {
                        "value": str(fx.rate),
                        "unit": "USD_per_" + currency,
                        "accession": rates[0].provider_id,
                    },
                },
                "currency_translation": fx.model_dump(mode="json"),
            },
            as_of,
        )
    if shares["status"] == "supported":
        result["current_shares"] = typed_metric_payload(
            "current_shares",
            base
            | {
                "value": shares["ordinary_outstanding"],
                "unit": "shares",
                "concept": "IssuedOrdinarySharesLessTreasury",
                "components": {
                    key: base | {"value": shares[key], "unit": "shares", "form": "6-K"}
                    for key in ("issued", "treasury")
                },
                "ordinary_share_reconciliation": shares,
            },
            as_of,
        )
    elif precision is not None:
        result["current_shares"] = typed_metric_payload(
            "current_shares",
            base
            | {
                "value": precision["upper"],
                "unit": "shares",
                "end": shares["as_of"],
                "concept": "ConservativeReportedShareCountUpper",
                "components": {
                    "reported_thousands": base
                    | {
                        "value": shares["reported_value"],
                        "unit": "thousand_shares",
                        "form": "6-K",
                    }
                },
                "ordinary_share_reconciliation": shares,
                "share_precision": precision,
            },
            as_of,
        ) | {
            "status": "assumed",
            "assumption_label": precision["assumption"],
            "validation_flags": [precision["contract"]],
        }
    return result
