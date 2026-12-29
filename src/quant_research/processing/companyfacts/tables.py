"""Cell and row helpers for tables in primary financial statements."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from bs4 import BeautifulSoup

from quant_research.processing.inline_xbrl import primary_hidden_element


def _primary_table(soup: BeautifulSoup, labels: tuple[str, ...]) -> Any | None:
    """Return the one primary table that carries every required source label."""

    matches: list[Any] = []
    for table in soup.find_all("table"):
        text = " ".join(table.get_text(" ", strip=True).split())
        if all(label.casefold() in text.casefold() for label in labels):
            matches.append(table)
    return matches[0] if len(matches) == 1 else None


def _primary_table_row(table: Any, label: str) -> Any | None:
    rows = [
        row
        for row in table.find_all("tr")
        if (cells := row.find_all("td", recursive=False))
        and cells[0].get_text(" ", strip=True).casefold() == label.casefold()
    ]
    return rows[0] if len(rows) == 1 else None


def _statement_cell_position(cell: Any, axis: str) -> Decimal | None:
    match = re.search(rf"(?:^|;)\s*{axis}\s*:\s*([\d.]+)px\s*(?:;|$)", str(cell.get("style", "")))
    if match is None:
        return None
    try:
        return Decimal(match.group(1))
    except InvalidOperation:
        return None


def _primary_statement_cells(row: Any) -> list[tuple[int, int, Any]]:
    output = []
    column = 0
    for cell in row.find_all(["td", "th"], recursive=False):
        width = int(cell.get("colspan", 1))
        if primary_hidden_element(cell):
            if cell.get_text(strip=True) or cell.find("ix:nonfraction"):
                raise ValueError("statement hidden column value")
            continue
        if width <= 0:
            raise ValueError("statement column scope invalid")
        output.append((column, column + width, cell))
        column += width
    return output
