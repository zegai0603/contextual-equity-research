"""Balance-sheet liability rows, borrowing rows and liability note rows."""

from __future__ import annotations

import re
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from typing import Any

from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.cash_presentation import (
    _PRIMARY_CASH_CONCEPTS,
    _PRIMARY_CASH_PRESENTATION_LABEL,
    PRIMARY_SEGMENTED_CASH_CONCEPT,
    _primary_segmented_column,
    _primary_segmented_row_reader,
    primary_segmented_cash_proof,
)
from quant_research.processing.companyfacts.facts import XBRL_METRICS
from quant_research.processing.companyfacts.tables import (
    _primary_statement_cells,
    _primary_table_row,
)
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    inline_primary_values,
    primary_contexts_and_units,
    primary_hidden_element,
    primary_proof,
    primary_signed_row,
)


def _primary_segmented_liability_rows(
    soup: BeautifulSoup,
    row_values: Callable[[Any], dict[str, set[Decimal]]],
    interpretations: list[dict[str, Any]] | None,
) -> tuple[Any, list[tuple[str, str, Decimal]], Decimal] | None:
    """Join only complete segment liabilities from the proven current cash statement."""
    if (
        soup.find("ix:nonfraction", attrs={"name": "us-gaap:" + PRIMARY_SEGMENTED_CASH_CONCEPT})
        is None
    ):
        return None
    contexts, _ = primary_contexts_and_units(soup)
    selected = {
        contexts[str(f.get("contextref"))]
        for f in soup.find_all("ix:nonfraction", attrs={"name": "us-gaap:Assets"})
        if row_values(f).get("Assets") and str(f.get("contextref")) in contexts
    }
    amounts = row_values(soup).get(PRIMARY_SEGMENTED_CASH_CONCEPT, set())
    if len(selected) != 1 or len(amounts) != 1:
        return None
    end, issuer, aggregate = next(iter(selected))
    cash = primary_segmented_cash_proof(soup, issuer, end, next(iter(amounts)), {})
    if not aggregate or cash is None:
        return None
    cash_fact = soup.find(
        "ix:nonfraction", attrs={"name": "us-gaap:CashAndCashEquivalentsAtCarryingValue"}
    )
    if cash_fact is None or (balance := cash_fact.find_parent("table")) is None:
        return None
    table = balance.find_next("table")
    if table is None or re.search(r"eliminat|restricted|discontinued", table.get_text(), re.I):
        return None
    read = _primary_segmented_row_reader(soup, issuer, end)
    try:
        scope = _primary_segmented_column(table, end)
        leaves: dict[str, list[dict[str, Any]]] = {member: [] for member in cash["members"]}
        totals: dict[str, dict[str, Any]] = {}
        current_totals = {}
        blank_rows: list[dict[str, str]] = []
        equity, final = None, None
        in_equity = False
        in_liabilities = False
        captions = {
            "AccountsPayableAndOtherAccruedLiabilitiesCurrent": (
                "accounts payable, accrued expenses and other"
            ),
            "OtherLiabilitiesNoncurrent": "other liabilities",
            "AccountsPayableAndOtherAccruedLiabilities": (
                "accounts payable, accrued expenses and other"
            ),
            "CommercialPaperAndBankLoans": "commercial paper and bank loans",
            "NotesPayable": "term notes",
            "DeferredTaxLiabilitiesAndOtherLiabilities": "deferred taxes and other liabilities",
        }
        for row in table.find_all("tr"):
            cells = _primary_statement_cells(row)
            if not cells:
                continue
            caption = cells[0][2].get_text(" ", strip=True).casefold()
            if caption == "liabilities and stockholders' equity":
                if in_liabilities:
                    return None
                in_liabilities = True
                continue
            if not in_liabilities:
                continue
            current = [cell for a, b, cell in cells if a >= scope[0] and b <= scope[1]]
            facts = [fact for cell in current for fact in cell.find_all("ix:nonfraction")]
            if caption == "stockholders' equity:":
                if in_equity or set(totals) != set(leaves):
                    return None
                in_equity = True
            if in_equity:
                names = {str(f.get("name")) for f in facts}
                if names == {"us-gaap:StockholdersEquity"}:
                    member, proof = read(row, "StockholdersEquity", scope, nonnegative=False)
                    if member is not None or equity is not None:
                        return None
                    equity = proof
                elif names == {"us-gaap:LiabilitiesAndStockholdersEquity"}:
                    member, proof = read(row, "LiabilitiesAndStockholdersEquity", scope)
                    if member is not None or final is not None:
                        return None
                    final = proof
                elif any(
                    "MinorityInterest" in name or "Noncontrolling" in name or "Redeemable" in name
                    for name in names
                ):
                    return None
                continue
            if not facts:
                if any(re.search(r"\d", cell.get_text()) for cell in current):
                    return None
                prior = row.find_all("ix:nonfraction")
                if prior:
                    if (
                        caption != "dividend payable"
                        or len(prior) != 1
                        or prior[0].get("name") != "us-gaap:DividendsPayableCurrent"
                        or blank_rows
                        or any(cell.get_text(strip=True) for cell in current)
                    ):
                        return None
                    blank_rows.append(
                        {
                            "source_text": row.get_text(" ", strip=True),
                            "interpretation": (
                                "blank_current_column_zero_residual_in_full_crossfoot"
                            ),
                        }
                    )
                continue
            if len(facts) != 1:
                return None
            concept = str(facts[0].get("name")).removeprefix("us-gaap:")
            member, proof = read(row, concept, scope)
            if member not in leaves or member in totals:
                return None
            amount = Decimal(proof["value"])
            if concept in {"Liabilities", "LiabilitiesCurrent"}:
                if (
                    not caption.startswith("total ")
                    or sum(Decimal(x["value"]) for x in leaves[member]) != amount
                ):
                    return None
                if concept == "Liabilities":
                    totals[member] = proof
                elif member in current_totals:
                    return None
                else:
                    current_totals[member] = proof
            elif captions.get(concept.split(":")[-1]) != caption or any(
                x["concept"] == concept for x in leaves[member]
            ):
                return None
            else:
                leaves[member].append(proof)
        if set(totals) != set(leaves) or equity is None or final is None:
            return None
        total = sum((Decimal(proof["value"]) for proof in totals.values()), Decimal(0))
        if total + Decimal(equity["value"]) != Decimal(final["value"]) or Decimal(
            final["value"]
        ) != Decimal(cash["assets_total"]["value"]):
            return None
        rows = [
            (part["source_text"], part["concept"], Decimal(part["value"]))
            for parts in leaves.values()
            for part in parts
        ]
        if interpretations is not None:
            interpretations.append(
                {
                    "contract": "sec-segmented-liability-statement.v1",
                    "cash_assets": cash,
                    "members": {
                        member: {
                            "leaves": parts,
                            "current_subtotal": current_totals.get(member),
                            "total": totals[member],
                        }
                        for member, parts in leaves.items()
                    },
                    "blank_current_rows": blank_rows,
                    "equity": equity,
                    "liabilities_and_equity": final,
                }
            )
        return table, rows, total
    except (ValueError, InvalidOperation):
        return None


def _primary_liability_rows(
    soup: BeautifulSoup,
    row_values: Callable[..., dict[str, set[Decimal]]],
    *,
    interpretations: list[dict[str, Any]] | None = None,
) -> tuple[Any, list[tuple[str, str, Decimal]], Decimal] | None:
    """Accept a statement only when every liability row crossfoots to its source total."""

    tables = [
        table
        for table in soup.find_all("table")
        if "Assets" in row_values(table)
        and (
            "CashAndCashEquivalentsAtCarryingValue" in row_values(table)
            or (
                (cash_row := _primary_table_row(table, _PRIMARY_CASH_PRESENTATION_LABEL))
                is not None
                and any(concept in row_values(cash_row) for concept in _PRIMARY_CASH_CONCEPTS)
            )
            or (
                (cash_row := _primary_table_row(table, "cash")) is not None
                and set(row_values(cash_row)) == {"Cash"}
            )
        )
    ]
    if not tables:
        segmented = _primary_segmented_liability_rows(soup, row_values, interpretations)
        if segmented is not None:
            return segmented
        # A cash caption that includes restricted cash still leaves the statement's
        # own assets = liabilities-and-equity identity to locate it.
        tables = [
            table
            for table in soup.find_all("table")
            if table.find("table") is None  # an outer layout table repeats its child's facts
            and (identity := row_values(table)).get("Assets")
            and identity.get("LiabilitiesAndStockholdersEquity") == identity["Assets"]
        ]
    if len(tables) != 1:
        return None
    table = tables[0]
    statement = row_values(table)
    if not any(
        key in statement for key in ("Liabilities", "LiabilitiesCurrent", "LiabilitiesNoncurrent")
    ):
        # A paginated balance sheet may put assets and liabilities in adjacent
        # tables. Join only a unique matching continuation of the same identity.
        following = table.find_next("table")
        while following is not None and following.find("ix:nonfraction") is None:
            following = following.find_next("table")  # a page footer or header carries no facts
        continuations = [
            candidate
            for candidate in soup.find_all("table")
            if candidate is not table
            and (half := row_values(candidate)).get("LiabilitiesAndStockholdersEquity")
            == statement.get("Assets")
            # The liability total may be omitted; the joined crossfoot then derives it.
            and any(
                key in half
                for key in ("Liabilities", "LiabilitiesCurrent", "LiabilitiesNoncurrent")
            )
        ]
        if len(continuations) != 1 or continuations[0] is not following:
            return None
        joined = BeautifulSoup("<table></table>", "lxml").find("table")
        assert joined is not None
        for part in (table, following):
            for row in part.find_all("tr"):
                copied = deepcopy(row)
                # Preserve the exact source scope when moving rows out of their
                # original ancestors; local descendant rebindings remain intact.
                for ancestor in row.parents:
                    for attribute, value in ancestor.attrs.items():
                        if attribute == "xmlns" or attribute.startswith("xmlns:"):
                            copied.attrs.setdefault(attribute, value)
                joined.append(copied)
        table = joined
        statement = row_values(table)
    statement_rows = table.find_all("tr")
    subtotals = [
        (index, row)
        for index, row in enumerate(statement_rows)
        if (cell := row.find("td")) is not None
        and re.fullmatch(
            r"Current liabilities before [A-Za-z ,'-]+",
            " ".join(cell.get_text(" ", strip=True).split()),
            re.I,
        )
    ]
    subtotal_row = None
    subtotal_interpretation = None
    if subtotals:
        # A source-labelled subtotal is redundant only if both sides of its
        # current-liability block reconcile. Keep every underlying claim row.
        headings = [
            index
            for index, row in enumerate(statement_rows)
            if re.fullmatch(r"Current liabilities\s*:", row.get_text(" ", strip=True), re.I)
        ]
        current_totals = [
            index
            for index, row in enumerate(statement_rows)
            if "LiabilitiesCurrent" in row_values(row)
        ]
        if len(subtotals) != 1 or len(headings) != 1 or len(current_totals) != 1:
            return None
        index, subtotal_row = subtotals[0]
        if not headings[0] < index < current_totals[0]:
            return None
        if any(
            element.get_text(" ", strip=True) and primary_hidden_element(element)
            for row in statement_rows[headings[0] : current_totals[0] + 1]
            for element in (row, *row.parents, *row.find_all())
        ):
            return None
        contexts, units = primary_contexts_and_units(soup)

        def leaf_sum(parts: list[Any]) -> Decimal | None:
            total = Decimal(0)
            for part in parts:
                values = row_values(part)
                if not values:
                    if any(re.search(r"\d", cell.get_text()) for cell in part.find_all("td")[1:]):
                        return None
                    continue
                if len(values) != 1 or len(next(iter(values.values()))) != 1:
                    return None
                value = next(iter(next(iter(values.values()))))
                if not value.is_finite() or value < 0:
                    return None
                items = [item for item in part.find_all("ix:nonfraction") if row_values(item)]
                if not items or (context := contexts.get(str(items[0].get("contextref")))) is None:
                    return None
                end, issuer, aggregate = context
                signed = primary_signed_row(
                    part,
                    next(iter(values)),
                    issuer,
                    {key: value for key, value in contexts.items() if value == context},
                    units,
                    end,
                )
                if not aggregate or signed is None or Decimal(signed["cash_value"]) != value:
                    return None
                total += value
            return total

        before = leaf_sum(statement_rows[headings[0] + 1 : index])
        after = leaf_sum(statement_rows[index + 1 : current_totals[0]])
        subtotal = row_values(subtotal_row)
        current_total = row_values(statement_rows[current_totals[0]])
        if (
            before is None
            or after is None
            or len(subtotal) != 1
            or not next(iter(subtotal)).split(":")[-1].startswith("CurrentLiabilitiesBefore")
            or next(iter(subtotal.values())) != {before}
            or leaf_sum([subtotal_row]) != before
            or before <= 0
            or current_total != {"LiabilitiesCurrent": {before + after}}
            or leaf_sum([statement_rows[current_totals[0]]]) != before + after
        ):
            return None
        subtotal_label = subtotal_row.find("td")
        assert subtotal_label is not None
        subtotal_interpretation = {
            "contract": "sec-current-liability-subtotal.v1",
            "source_label": " ".join(subtotal_label.stripped_strings),
            "source_concept": next(iter(subtotal)),
            "subtotal_value": str(before),
            "following_liabilities": str(after),
            "current_liabilities": str(before + after),
            "interpretation": "aggregation_only_all_underlying_liability_rows_retained",
        }
    rows: list[tuple[str, str, Decimal]] = []
    # Member-context rows (companyfacts drops them) and unlabeled subtotals are read
    # only when the aggregate-only reading fails and this one crossfoots exactly.
    extended: list[tuple[str, str, Decimal]] = []
    member_rows: list[dict[str, str]] = []
    collapsed: list[dict[str, Any]] = []
    heading, group = "", 0
    in_liabilities = False
    for row in statement_rows:
        if row is subtotal_row:
            continue
        text = " ".join(row.get_text(" ", strip=True).replace("\u200b", "").split())
        values = row_values(row)
        if not in_liabilities:
            in_liabilities = re.match(r"(?:current )?liabilities\b", text, re.I) is not None
            continue
        if "Liabilities" in values or any(
            "Equity" in concept or concept.startswith("Redeemable") for concept in values
        ):
            break
        if not values and re.search(
            r"(?:stockholders|shareholders).*(?:equity|deficit|investment)|^equity\b", text, re.I
        ):
            break
        if not values and not text.casefold().startswith("total "):
            members = row_values(row, require_aggregate_context=False)
            if (
                len(members) == 1
                and len(member_amounts := next(iter(members.values()))) == 1
                and _additive_member_row(soup, row)
            ):
                member = (
                    re.split(r"[$\d]", text, maxsplit=1)[0].strip(),
                    next(iter(members)),
                    next(iter(member_amounts)),
                )
                extended.append(member)
                member_rows.append(
                    {"label": member[0], "concept": member[1], "value": str(member[2])}
                )
            else:
                heading, group = text.rstrip(":").strip(), len(extended)
            continue
        if (
            text.casefold().startswith("total ")
            or not values
            or values.keys() <= {"LiabilitiesCurrent", "LiabilitiesNoncurrent"}
        ):
            continue
        if len(values) > 1:
            cells = row.find_all("td", recursive=False)
            label = cells[0].get_text(" ", strip=True) if cells else ""
            if re.search(r"less unamortized debt issuance costs", label, re.I):
                cell_amounts: dict[str, set[Decimal]] = {}
                for cell in cells[1:]:
                    for concept, entries in row_values(cell).items():
                        cell_amounts.setdefault(concept, set()).update(entries)
                if values.keys() - cell_amounts.keys() == {"UnamortizedDebtIssuanceExpense"}:
                    values = cell_amounts
        if len(values) != 1 or len(next(iter(values.values()))) != 1:
            return None
        concept, amounts = next(iter(values.items()))
        label = re.split(r"[$\d]", text, maxsplit=1)[0].strip()
        amount = next(iter(amounts))
        rows.append((label, concept, amount))
        parts = extended[group:]
        if not label and len(parts) > 1 and sum((part[2] for part in parts), Decimal(0)) == amount:
            # An unlabeled subtotal repeats its heading's rows; a borrowing subtotal
            # is the issuer's own classification of every row it totals.
            replaces = _is_primary_borrowing_row(heading, concept)
            if replaces:
                extended[group:] = [(heading, concept, amount)]
            collapsed.append(
                {
                    "heading": heading,
                    "concept": concept,
                    "value": str(amount),
                    "replaces_rows": replaces,
                    "rows": [
                        {"label": part[0], "concept": part[1], "value": str(part[2])}
                        for part in parts
                    ],
                }
            )
            group = len(extended)
            continue
        extended.append((label, concept, amount))
    # Consolidated equity already contains nonredeemable NCI; deduct mezzanine ownership once.
    assets = statement.get("Assets", set())
    equity = statement.get(
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest", set()
    )
    if not equity and len(statement.get("StockholdersEquity", set())) == 1:
        minority = statement.get("MinorityInterest", {Decimal(0)})
        if len(minority) == 1:
            equity = {next(iter(statement["StockholdersEquity"])) + next(iter(minority))}
    mezzanine = [values for key, values in statement.items() if key.startswith("Redeemable")]
    balanced = (
        {
            next(iter(assets))
            - next(iter(equity))
            - sum((next(iter(values)) for values in mezzanine), Decimal(0))
        }
        if len(assets) == 1
        and len(equity) == 1
        and all(len(values) == 1 for values in mezzanine)
        and statement.get("LiabilitiesAndStockholdersEquity") == assets
        else None
    )
    totals = statement.get("Liabilities", set())
    if not totals and all(
        len(statement.get(key, set())) == 1
        for key in ("LiabilitiesCurrent", "LiabilitiesNoncurrent")
    ):
        totals = {
            next(iter(statement["LiabilitiesCurrent"]))
            + next(iter(statement["LiabilitiesNoncurrent"]))
        }
        # Liabilities outside both subtotals (a utility's capitalization debt) break this.
        if balanced is not None and totals != balanced:
            return None
    if not totals:
        # Some issuers omit a liabilities subtotal; derive it from the balance identity.
        if balanced is None:
            return None
        totals = balanced
    if len(totals) != 1:
        return None
    total = next(iter(totals))
    aggregate_only = sum((value for _, _, value in rows), Decimal(0)) == total
    if not aggregate_only and (
        not (member_rows or collapsed)
        or sum((value for _, _, value in extended), Decimal(0)) != total
    ):
        return None
    if interpretations is not None and subtotal_interpretation is not None:
        interpretations.append(subtotal_interpretation)
    if aggregate_only:
        return table, rows, total
    if interpretations is not None:
        interpretations.append(
            {
                "contract": "sec-liability-statement-member-rows.v1",
                "member_context_rows": member_rows,
                "unlabeled_subtotals": collapsed,
                "interpretation": "admitted_only_by_exact_total_liabilities_crossfoot",
            }
        )
    return table, extended, total


def primary_liability_subtotal_review_required(
    companyfacts: dict[str, Any], metrics: dict[str, Any], raw: RawDocument, as_of: datetime
) -> bool:
    """Revisit an unsupported old result only for this source-proven new presentation."""
    cash = metrics.get("cash")
    if (
        metrics.get("debt_total")
        or metrics.get("debt_upper_bound")
        or not isinstance(cash, dict)
        or cash.get("accession") != raw.provider_id
        or raw.published_at > as_of
        or b"CurrentLiabilitiesBefore" not in raw.raw_bytes
        or not authenticated_primary_document(
            raw, companyfacts, accession=raw.provider_id, form=str(cash.get("form") or "")
        )
    ):
        return False
    receipt = metrics.get("primary_liability_statement_interpretation")
    if (
        isinstance(receipt, dict)
        and receipt.get("contract") == "sec-current-liability-subtotal.v1"
        and receipt.get("period_end") == cash.get("end")
        and receipt.get("primary_reconciliation") == primary_proof(raw)
    ):
        return False
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        contexts, units = primary_contexts_and_units(soup)
        interpretations: list[dict[str, Any]] = []
        _primary_liability_rows(
            soup,
            partial(
                inline_primary_values,
                period_end=str(cash.get("end") or ""),
                issuer_cik=str(companyfacts.get("cik") or "").zfill(10),
                contexts=contexts,
                units=units,
                require_aggregate_context=True,
            ),
            interpretations=interpretations,
        )
        return bool(interpretations)
    finally:
        soup.decompose()


def primary_liability_statement_interpretation(
    statement: tuple[Any, list[tuple[str, str, Decimal]], Decimal],
    interpretations: list[dict[str, Any]],
    proof: dict[str, Any],
    end: str,
) -> dict[str, Any]:
    return {
        "contract": interpretations[0]["contract"],
        "period_end": end,
        "currency": "USD",
        "primary_reconciliation": proof,
        "subtotals": interpretations,
        "liability_rows": [
            {"label": label, "concept": concept, "value": str(value)}
            for label, concept, value in statement[1]
        ],
        "total_liabilities": str(statement[2]),
    }


def _primary_mixed_lease_rows(
    soup: BeautifulSoup,
    statement: Any,
    parent: tuple[str, str, Decimal],
    row_values: Callable[..., dict[str, set[Decimal]]],
) -> list[tuple[str, str, Decimal]]:
    """Prove both liability splits, excluding the note's separate ROU asset rows."""

    matches = []
    statement_values = row_values(statement)
    source_values = row_values(soup)
    if parent[0].casefold() != "lease liabilities":
        return []
    for table in soup.find_all("table"):
        if (
            table is statement
            or table.find("table") is not None
            or table.find("ix:nonfraction", attrs={"name": "us-gaap:FinanceLeaseLiabilityCurrent"})
            is None
        ):
            continue
        rows = []
        for row in table.find_all("tr"):
            cells = row.find_all("td", recursive=False)
            label = " ".join(cells[0].stripped_strings) if cells else ""
            row_amounts = row_values(row)
            if "liabilit" in label.casefold() or any("LeaseLiabilit" in c for c in row_amounts):
                rows.append((label, row_amounts))
        if len(rows) != 6:
            continue
        parts = {}
        for index, (suffix, caption) in enumerate(
            (("Current", "current"), ("Noncurrent", "long-term"))
        ):
            group = rows[index * 3 : index * 3 + 3]
            expected = [
                (f"Operating lease liabilities - {caption}", f"OperatingLeaseLiability{suffix}"),
                (f"Finance lease liabilities - {caption}", f"FinanceLeaseLiability{suffix}"),
                (f"Total lease liabilities - {caption}", None),
            ]
            values = []
            for (label, found), (expected_label, concept) in zip(group, expected, strict=True):
                if label.casefold() != expected_label.casefold() or len(found) != 1:
                    break
                key, amounts = next(iter(found.items()))
                if (
                    len(amounts) != 1
                    or (concept is not None and key != concept)
                    or (
                        concept is None
                        and not re.fullmatch(
                            rf"[^:]+:(?:OperatingAndFinance)?Leases?Liabilit(?:y|ies){suffix}",
                            key,
                            re.I,
                        )
                    )
                    or source_values.get(key) != amounts
                    or next(iter(amounts)) < 0
                ):
                    break
                values.append((label, key, next(iter(amounts))))
            parents = [
                concept
                for concept in statement_values
                if re.fullmatch(
                    rf"{re.escape(parent[1].split(':')[0])}:Leases?Liabilit(?:y|ies){suffix}",
                    concept,
                    re.I,
                )
            ]
            if (
                len(values) == 3
                and len(parents) == 1
                and values[0][2] + values[1][2] == values[2][2]
                and statement_values[parents[0]] == {values[2][2]}
                and len(
                    [
                        row
                        for row in statement.find_all("tr")
                        if row_values(row).get(parents[0]) == {values[2][2]}
                        and (cells := row.find_all("td", recursive=False))
                        and " ".join(cells[0].stripped_strings).casefold() == "lease liabilities"
                    ]
                )
                == 1
            ):
                parts[parents[0]] = values[:2]
        if len(parts) == 2 and parent[1] in parts:
            matches.append(parts[parent[1]])
    return matches[0] if len(matches) == 1 else []


def _primary_liability_note_rows(
    soup: BeautifulSoup,
    statement: Any,
    parent: tuple[str, str, Decimal],
    row_values: Callable[..., dict[str, set[Decimal]]],
) -> list[tuple[str, str, Decimal]]:
    """Expand a liability parent only through a unique, exactly reconciled note table."""

    _, concept, amount = parent
    if re.fullmatch(r"[^:]+:LeasesLiabilit(?:y|ies)(?:Non)?Current", concept, re.I):
        return _primary_mixed_lease_rows(soup, statement, parent, row_values)
    candidates: list[list[tuple[str, str, Decimal]]] = []
    # Instrument dimensions are admissible only inside an exact aggregate-parent
    # crossfoot. They never substitute for the issuer's consolidated observation.
    detail_values = partial(row_values, require_aggregate_context=False)
    for table in soup.find_all("table"):
        if table is statement:
            continue
        table_concept = concept
        if row_values(table).get(concept) != {amount}:
            if concept != "LongTermDebtNoncurrent" or not any(
                row_values(row).get("DebtInstrumentCarryingAmount") == {amount}
                and (alias_cells := row.find_all("td", recursive=False))
                and re.sub(r"^total ", "", alias_cells[0].get_text(" ", strip=True).casefold())
                == parent[0].casefold()
                for row in table.find_all("tr")
            ):
                continue
            table_concept = "DebtInstrumentCarryingAmount"
        parts: list[tuple[str, str, Decimal]] = []
        for row in table.find_all("tr"):
            cells = [
                cell for cell in row.find_all("td", recursive=False) if cell.get_text(strip=True)
            ]
            label = " ".join(cells[0].stripped_strings) if cells else ""
            values: dict[str, set[Decimal]] = {}
            for cell in cells[1:] if len(cells) > 1 else [row]:
                for key, amounts in detail_values(cell).items():
                    text = " ".join(cell.stripped_strings)
                    if text.startswith("("):
                        amounts = {-abs(value) for value in amounts}
                    values.setdefault(key, set()).update(amounts)
            if not values:
                if label.rstrip(":").casefold() == parent[0].casefold():
                    parts = []
                continue
            if any(len(amounts) != 1 for amounts in values.values()):
                parts = []
                continue
            if row_values(row).get(table_concept) == {amount}:
                horizontal = [
                    (label, key, next(iter(amounts)))
                    for key, amounts in values.items()
                    if key != table_concept
                ]
                if horizontal and sum((v for _, _, v in horizontal), Decimal(0)) == amount:
                    candidates.append(horizontal)
                if parts and sum((v for _, _, v in parts), Decimal(0)) == amount:
                    candidates.append(parts)
                parts = []
                continue
            if len(values) != 1:
                parts = []
                continue
            key, amounts = next(iter(values.items()))
            value = next(iter(amounts))
            # Replace a crossfooted subtotal, rather than counting both its
            # instruments and their total in a later gross-to-net bridge.
            if (
                row_values(row).get(key) == {value}
                and parts
                and sum((v for _, _, v in parts), Decimal(0)) == value
            ):
                parts = []
            parts.append((label, key, value))
        if parts and sum((v for _, _, v in parts), Decimal(0)) == amount:
            candidates.append(parts)
    unique = {tuple(parts): parts for parts in candidates}
    return next(iter(unique.values())) if len(unique) == 1 else []


# us-gaap borrowing elements outside the selected metric map: the issuer's own tag
# classifies a reconciled liability row as a borrowing whatever its caption says.
_PRIMARY_BORROWING_CONCEPTS = frozenset(
    {
        "AdvancesFromFederalHomeLoanBanks",
        "BridgeLoan",
        "ConvertibleDebt",
        "ConvertibleDebtCurrent",
        "ConvertibleDebtNoncurrent",
        "ConvertibleLongTermNotesPayable",
        "ConvertibleNotesPayable",
        "ConvertibleNotesPayableCurrent",
        "DebtInstrumentCarryingAmount",
        "JuniorSubordinatedLongTermNotes",
        "JuniorSubordinatedNotes",
        "LineOfCredit",
        "LinesOfCreditCurrent",
        "LoansPayable",
        "LoansPayableCurrent",
        "LongTermLineOfCredit",
        "LoansPayableToBank",
        "LoansPayableToBankCurrent",
        "LongTermLoansFromBank",
        "LongTermLoansPayable",
        "LongTermNotesAndLoans",
        "LongTermNotesPayable",
        "NotesPayable",
        "NotesPayableRelatedPartiesClassifiedCurrent",
        "NotesPayableRelatedPartiesNoncurrent",
        "NotesPayableToBankCurrent",
        "NotesPayableToBankNoncurrent",
        "OtherLoansPayable",
        "OtherLoansPayableCurrent",
        "OtherLoansPayableLongTerm",
        "OtherLongTermDebt",
        "OtherLongTermDebtCurrent",
        "OtherLongTermDebtNoncurrent",
        "OtherNotesPayable",
        "OtherNotesPayableCurrent",
        "OtherSecuredFinancings",
        "OtherShortTermBorrowings",
        "SecuredDebt",
        "SecuredDebtCurrent",
        "SecuredLongTermDebt",
        "SeniorLongTermNotes",
        "SeniorNotes",
        "SeniorNotesCurrent",
        "ShortTermBankLoansAndNotesPayable",
        "ShortTermNonBankLoansAndNotesPayable",
        "SubordinatedDebt",
        "SubordinatedLongTermDebt",
        "UnsecuredDebt",
        "UnsecuredDebtCurrent",
        "UnsecuredLongTermDebt",
        "WarehouseAgreementBorrowings",
    }
)


# Consolidated-entity members present "of which" VIE memo amounts, never additive parts.
_MEMO_MEMBER_AXES = frozenset({"ConsolidatedEntitiesAxis"})


def _additive_member_row(soup: BeautifulSoup, row: Any) -> bool:
    """Every dimensioned fact in the row sits on one explicit, non-memo member."""
    for item in row.find_all("ix:nonfraction"):
        context = soup.find("xbrli:context", id=str(item.get("contextref") or ""))
        if context is None:
            return False
        segment = context.find(
            lambda tag: tag.name and tag.name.casefold() in {"xbrli:segment", "xbrli:scenario"}
        )
        if segment is None:
            continue
        members = segment.find_all(True, recursive=False)
        if (
            len(members) != 1
            or members[0].name.casefold() != "xbrldi:explicitmember"
            or str(members[0].get("dimension") or "").split(":")[-1] in _MEMO_MEMBER_AXES
        ):
            return False
    return True


def _is_primary_borrowing_row(label: str, concept: str) -> bool:
    if concept.startswith(("InterestPayable", "OperatingLease", "DeferredFinanceCosts")):
        return False
    if (
        concept in _PRIMARY_BORROWING_CONCEPTS
        or concept.startswith("FinanceLeaseLiability")
        or concept
        in {
            name for key, names in XBRL_METRICS.items() if key.startswith("debt_") for name in names
        }
    ):
        return True
    # A cost row, not a debt row reported net of its costs.
    costs = re.sub(r"\bnet of [^,;]*issuance costs?", "", label, flags=re.I)
    if re.search(r"\b(?:interest|issuance costs?|operating lease)", costs, re.I):
        return False
    return (
        re.search(
            r"\b(?:debt|borrowings|senior notes|notes payable|financ(?:e|ing) lease)", label, re.I
        )
        is not None
    )
