"""Debt-table and balance-sheet debt reconciliations."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from hashlib import sha256
from typing import Any

from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.facts import (
    XBRL_METRICS,
    _candidate_facts,
    _fact_payload,
    _latest_point_in_time,
    _parse_date,
    _same_source_fact,
)
from quant_research.processing.companyfacts.liabilities import (
    _is_primary_borrowing_row,
    _primary_liability_note_rows,
    _primary_liability_rows,
    primary_liability_statement_interpretation,
)
from quant_research.processing.companyfacts.tables import _primary_table, _primary_table_row
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    inline_primary_number,
    inline_primary_values,
    parse_primary,
    primary_contexts_and_units,
    primary_hidden_element,
    primary_namespace,
    primary_proof,
    primary_signed_row,
)
from quant_research.processing.normalize import _html_to_text

_PRIMARY_DEBT_RECONCILIATION_CONTRACT = "sec-primary-debt-table.v1"
_PRIMARY_DEBT_TABLE_LABELS = (
    "Term loan",
    "Revolving credit facility",
    "Total debt",
    "Total debt, net of unamortized debt issuance costs",
    "Less: current portion of long-term debt",
)
_PRIMARY_FINANCE_LEASE_TABLE_LABELS = (
    "Finance leases:",
    "Current lease liabilities",
    "Noncurrent lease liabilities",
    "Total finance lease liabilities",
    "Accrued liabilities",
    "Other liabilities",
)


def _has_nonzero_current_borrowing_fact(
    companyfacts: dict[str, Any], *, accession: str, end: str
) -> bool:
    """Reject a table zero when same-filing facts report current borrowing."""

    concepts = (
        "DebtCurrent",
        "LongTermDebtCurrent",
        "ShortTermBorrowings",
        "ShortTermDebtCurrent",
        "CommercialPaper",
        "TransfersAccountedForAsSecuredBorrowingsAssociatedLiabilitiesCarryingAmount",
    )
    for concept in concepts:
        for item in _candidate_facts(companyfacts, (concept,)):
            if (
                str(item.get("accn") or "") != accession
                or str(item.get("end") or "") != end
                or str(item.get("unit") or "") != "USD"
            ):
                continue
            try:
                if Decimal(str(item["val"])) != 0:
                    return True
            except (InvalidOperation, KeyError):
                return True
    return False


def _selected_current_debt_is_zero(table: Any, *, period_label: str) -> bool:
    """Prove the current-period debt column is zero, never a comparative column."""

    rows: list[list[str]] = []
    for row in table.find_all("tr"):
        expanded: list[str] = []
        for cell in row.find_all("td", recursive=False):
            try:
                colspan = int(str(cell.get("colspan") or "1"))
            except ValueError:
                return False
            expanded.extend([cell.get_text(" ", strip=True).replace("\xa0", " ")] * colspan)
        if expanded:
            rows.append(expanded)
    target_index = next(
        (
            index
            for index, row in enumerate(rows)
            if row[0].casefold() == "less: current portion of long-term debt"
        ),
        None,
    )
    if target_index is None:
        return False
    width = max(len(row) for row in rows[: target_index + 1])
    header_end = next(
        (index for index, row in enumerate(rows) if row[0].casefold() == "term loan"),
        target_index,
    )
    headers = ["" for _ in range(width)]
    for row in rows[:header_end]:
        for index, value in enumerate(row):
            normalized = " ".join(value.replace("\u200b", " ").split())
            if normalized:
                headers[index] = f"{headers[index]} {normalized}".strip()
    current_columns = {
        index for index, value in enumerate(headers) if " ".join(value.split()) == period_label
    }
    if not current_columns:
        return False
    selected = rows[target_index]
    values = [
        selected[index].strip()
        for index in current_columns
        if index < len(selected)
        and selected[index].strip()
        and selected[index].strip("\u200b ") not in {"", "$"}
    ]
    return len(values) == 1 and values[0] in {"—", "-", "0", "(0)"}


def _primary_debt_reconciliation(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    primary_documents: Iterable[RawDocument],
) -> dict[str, Any] | None:
    """Recover carrying debt only from a primary table that proves every component.

    This is intentionally narrower than a LongTermDebt fallback.  The source table
    must identify total debt, its issuance-cost bridge, current debt as zero, an
    unused revolver, and a separately reported finance-lease balance.
    """

    if "debt_total" in metrics:
        return None
    debt = metrics.get("debt_long_term_total")
    if not isinstance(debt, dict):
        return None
    accession = str(debt.get("accession") or "")
    end = str(debt.get("end") or "")
    if not accession or not end or (debt.get("currency") or debt.get("unit")) != "USD":
        return None
    debt_net = _same_source_fact(companyfacts, "LongTermDebt", accession=accession, end=end)
    principal = _same_source_fact(
        companyfacts, "DebtInstrumentCarryingAmount", accession=accession, end=end
    )
    issuance_cost = _same_source_fact(
        companyfacts,
        "DebtInstrumentUnamortizedDiscountPremiumAndDebtIssuanceCostsNet",
        accession=accession,
        end=end,
    )
    lease_total = _same_source_fact(
        companyfacts, "FinanceLeaseLiability", accession=accession, end=end
    )
    lease_current = _same_source_fact(
        companyfacts, "FinanceLeaseLiabilityCurrent", accession=accession, end=end
    )
    lease_noncurrent = _same_source_fact(
        companyfacts, "FinanceLeaseLiabilityNoncurrent", accession=accession, end=end
    )
    if any(
        item is None
        for item in (
            debt_net,
            principal,
            issuance_cost,
            lease_total,
            lease_current,
            lease_noncurrent,
        )
    ):
        return None
    assert debt_net is not None
    assert principal is not None
    assert issuance_cost is not None
    assert lease_total is not None
    assert lease_current is not None
    assert lease_noncurrent is not None
    try:
        debt_value = Decimal(str(debt["value"]))
        net_value = Decimal(str(debt_net["val"]))
        principal_value = Decimal(str(principal["val"]))
        issuance_cost_value = Decimal(str(issuance_cost["val"]))
        lease_value = Decimal(str(lease_total["val"]))
        lease_current_value = Decimal(str(lease_current["val"]))
        lease_noncurrent_value = Decimal(str(lease_noncurrent["val"]))
    except (InvalidOperation, KeyError):
        return None
    if not all(
        value.is_finite()
        for value in (
            debt_value,
            net_value,
            principal_value,
            issuance_cost_value,
            lease_value,
            lease_current_value,
            lease_noncurrent_value,
        )
    ):
        return None
    if (
        debt_value != net_value
        or principal_value <= 0
        or issuance_cost_value <= 0
        or principal_value - issuance_cost_value != net_value
        or lease_value <= 0
        or lease_current_value < 0
        or lease_noncurrent_value < 0
        or lease_current_value + lease_noncurrent_value != lease_value
    ):
        return None
    document = next(
        (
            raw
            for raw in primary_documents
            if raw.provider_id == accession
            and raw.published_at <= as_of
            and raw.published_at.date() == _parse_date(str(debt.get("filed") or ""))
            and authenticated_primary_document(
                raw,
                companyfacts,
                accession=accession,
                form=str(debt.get("form") or "") or None,
            )
        ),
        None,
    )
    if document is None:
        return None
    soup = parse_primary(document.raw_bytes)
    debt_table = _primary_table(soup, _PRIMARY_DEBT_TABLE_LABELS)
    lease_table = _primary_table(soup, _PRIMARY_FINANCE_LEASE_TABLE_LABELS)
    if debt_table is None or lease_table is None:
        return None
    issuer_cik = str(companyfacts.get("cik") or "").zfill(10)
    contexts, units = primary_contexts_and_units(soup)
    debt_inline = inline_primary_values(
        debt_table,
        period_end=end,
        issuer_cik=issuer_cik,
        contexts=contexts,
        units=units,
    )
    aggregate_debt_inline = inline_primary_values(
        debt_table,
        period_end=end,
        issuer_cik=issuer_cik,
        contexts=contexts,
        units=units,
        require_aggregate_context=True,
    )
    lease_inline = inline_primary_values(
        lease_table,
        period_end=end,
        issuer_cik=issuer_cik,
        contexts=contexts,
        units=units,
        require_aggregate_context=True,
    )
    total_debt_row = _primary_table_row(debt_table, "Total debt")
    total_net_debt_row = _primary_table_row(
        debt_table, "Total debt, net of unamortized debt issuance costs"
    )
    if total_debt_row is None or total_net_debt_row is None:
        return None
    total_debt_inline = inline_primary_values(
        total_debt_row,
        period_end=end,
        issuer_cik=issuer_cik,
        contexts=contexts,
        units=units,
        require_aggregate_context=True,
    )
    total_net_debt_inline = inline_primary_values(
        total_net_debt_row,
        period_end=end,
        issuer_cik=issuer_cik,
        contexts=contexts,
        units=units,
        require_aggregate_context=True,
    )
    primary_debt_values = debt_inline.get("DebtInstrumentCarryingAmount", set())
    primary_cost_values = aggregate_debt_inline.get(
        "DebtInstrumentUnamortizedDiscountPremiumAndDebtIssuanceCostsNet", set()
    )
    primary_net_values = aggregate_debt_inline.get("LongTermDebt", set())
    primary_lease_values = lease_inline.get("FinanceLeaseLiability", set())
    primary_current_lease_values = lease_inline.get("FinanceLeaseLiabilityCurrent", set())
    primary_noncurrent_lease_values = lease_inline.get("FinanceLeaseLiabilityNoncurrent", set())
    primary_total_debt_values = total_debt_inline.get("DebtInstrumentCarryingAmount", set())
    primary_total_net_values = total_net_debt_inline.get("LongTermDebt", set())
    if (
        any(
            len(values) != 1
            for values in (
                primary_debt_values,
                primary_cost_values,
                primary_net_values,
                primary_lease_values,
                primary_current_lease_values,
                primary_noncurrent_lease_values,
                primary_total_debt_values,
                primary_total_net_values,
            )
        )
        or _has_nonzero_current_borrowing_fact(companyfacts, accession=accession, end=end)
        or principal_value not in primary_debt_values
        or principal_value not in primary_total_debt_values
        or issuance_cost_value not in primary_cost_values
        or net_value not in primary_net_values
        or net_value not in primary_total_net_values
        or lease_value not in primary_lease_values
        or lease_current_value not in primary_current_lease_values
        or lease_noncurrent_value not in primary_noncurrent_lease_values
    ):
        return None
    period_label = date.fromisoformat(end).strftime("%B %-d, %Y")
    primary_text = " ".join(soup.get_text(" ", strip=True).split())
    unused_revolver = (
        f"No borrowings were outstanding under the Revolving Credit Facility as of {period_label}."
    )
    unused_other_line = f"As of {period_label}, no amount was outstanding on this line of credit."
    if (
        not _selected_current_debt_is_zero(debt_table, period_label=period_label)
        or unused_revolver not in primary_text
        or unused_other_line not in primary_text
    ):
        return None
    debt_payload = _fact_payload(debt_net)
    principal_payload = _fact_payload(principal)
    issuance_cost_payload = _fact_payload(issuance_cost)
    lease_payload = _fact_payload(lease_total)
    lease_current_payload = _fact_payload(lease_current)
    lease_noncurrent_payload = _fact_payload(lease_noncurrent)
    return debt_payload | {
        "value": str(net_value + lease_value),
        "concept": "PrimaryReconciledDebtIncludingFinanceLeaseLiabilities",
        "form": "calculated",
        "calculation": "primary_total_debt_net_of_issuance_costs_plus_nonoverlapping_finance_lease",
        "components": {
            "debt_carrying": debt_payload,
            "debt_principal": principal_payload,
            "unamortized_debt_issuance_costs": issuance_cost_payload,
            "finance_lease": lease_payload,
            "finance_lease_current": lease_current_payload,
            "finance_lease_noncurrent": lease_noncurrent_payload,
        },
        "primary_reconciliation": {
            "contract": _PRIMARY_DEBT_RECONCILIATION_CONTRACT,
            "accession": accession,
            "accepted_at": document.published_at.isoformat(),
            "raw_sha256": sha256(document.raw_bytes).hexdigest(),
            "period_end": end,
            "currency": "USD",
            "gross_debt_principal": str(principal_value),
            "unamortized_debt_issuance_costs": str(issuance_cost_value),
            "debt_carrying": str(net_value),
            "finance_lease_liability": str(lease_value),
            "total_carrying_debt": str(net_value + lease_value),
            "current_debt": "0",
            "revolver_outstanding": "0",
            "other_line_outstanding": "0",
        },
    }


def primary_debt_reconciliation_candidate(
    companyfacts: dict[str, Any],
    as_of: datetime,
    metrics: dict[str, Any] | None = None,
) -> bool:
    """Check exact compatible facts before fetching a primary body or re-normalizing."""

    if metrics is None:
        if _latest_point_in_time(companyfacts, XBRL_METRICS["debt_total"], as_of) is not None:
            return False
        debt = _latest_point_in_time(companyfacts, XBRL_METRICS["debt_long_term_total"], as_of)
        if debt is None:
            return False
        accession = str(debt.get("accn") or "")
        end = str(debt.get("end") or "")
        unit = str(debt.get("unit") or "")
    else:
        if "debt_total" in metrics:
            return False
        debt = metrics.get("debt_long_term_total")
        if not isinstance(debt, dict):
            return False
        accession = str(debt.get("accession") or "")
        end = str(debt.get("end") or "")
        unit = str(debt.get("currency") or debt.get("unit") or "")
    if not accession or not end or unit != "USD":
        return False
    required = (
        "LongTermDebt",
        "DebtInstrumentCarryingAmount",
        "DebtInstrumentUnamortizedDiscountPremiumAndDebtIssuanceCostsNet",
        "FinanceLeaseLiability",
        "FinanceLeaseLiabilityCurrent",
        "FinanceLeaseLiabilityNoncurrent",
    )
    return all(
        _same_source_fact(companyfacts, concept, accession=accession, end=end) is not None
        for concept in required
    )


def _reconcile_debt(metrics: dict[str, Any]) -> None:
    """Keep broad debt totals distinct from long-term debt including current maturities."""

    if "debt_total" in metrics:
        return
    alternatives = (
        ("debt_noncurrent", "debt_current"),
        ("debt_long_term_total", "debt_short_term"),
        ("debt_noncurrent", "debt_long_term_current", "debt_short_term"),
    )
    for keys in alternatives:
        if not all(key in metrics for key in keys):
            continue
        # A broad `DebtCurrent` is an issuer-reported current-debt aggregate.
        # Other additive combinations cannot silently exclude a separately tagged
        # commercial-paper, secured-borrowing, or borrowing balance.
        nested_components = (
            {"debt_noncurrent", "debt_long_term_current"}
            if "debt_long_term_total" in keys
            else {"debt_long_term_total"}
            if {"debt_noncurrent", "debt_long_term_current"}.issubset(keys)
            else set()
        )
        if "debt_current" not in keys and any(
            key.startswith("debt_") and key not in {*keys, *nested_components, "debt_total"}
            for key in metrics
        ):
            continue
        components = {key: metrics[key] for key in keys}
        periods = {(item.get("end"), item.get("unit")) for item in components.values()}
        if len(periods) != 1:
            continue
        latest = max(components.values(), key=lambda item: str(item.get("filed") or ""))
        metrics["debt_total"] = latest | {
            "value": str(sum((Decimal(item["value"]) for item in components.values()), Decimal(0))),
            "concept": "TotalDebt",
            "form": "calculated",
            "calculation": "sum_nonoverlapping_debt_components",
            "components": components,
        }
        return
    component_keys = (
        "debt_noncurrent",
        "debt_long_term_current",
        "debt_commercial_paper",
        "debt_secured_borrowings",
    )
    if not all(key in metrics for key in component_keys):
        return
    components = {key: metrics[key] for key in component_keys}
    periods = {(item.get("end"), item.get("unit")) for item in components.values()}
    if len(periods) != 1:
        return
    omitted = sorted(
        key
        for key in metrics
        if key.startswith("debt_") and key not in {*component_keys, "debt_total"}
    )
    latest = max(components.values(), key=lambda item: str(item.get("filed") or ""))
    metrics["debt_component_subtotal"] = latest | {
        "value": str(sum((Decimal(item["value"]) for item in components.values()), Decimal(0))),
        "concept": "UnverifiedDebtComponentSubtotal",
        "form": "calculated",
        "calculation": "sum_components_not_proven_exhaustive",
        "components": components,
    }
    metrics["debt_component_coverage"] = {
        "status": "primary_reconciliation_required",
        "reason": "component_subtotal_is_not_a_source_total_debt_balance",
        "included_components": list(component_keys),
        "known_omitted_components": omitted,
    }


# A caption naming an instrument; it never classifies a row, only blocks an incomplete total.
_BORROWING_CAPTION = (
    r"\b(?:loans?|notes|bonds|debentures|borrowed funds|borrowings?|credit facilit\w*|"
    r"securitiz\w*|commercial paper)\b"
)


def _current_debt_caption(label: str) -> bool:
    """An issuer caption for current debt, never a noncurrent remainder."""
    return (
        re.search(r"\bcurrent (?:portion|maturities)\b", label, re.I) is not None
        and re.search(r"\b(?:net of|less|excluding|non-?current)\b", label, re.I) is None
    )


def _whole_parent_gross_principal(
    soup: BeautifulSoup,
    raw: RawDocument,
    companyfacts: dict[str, Any],
    debt_rows: list[tuple[str, str, Decimal]],
    end: str,
    contexts: dict[str, tuple[str, str, bool]],
    units: dict[str, str],
) -> dict[str, dict[str, Any]]:
    """Gross debt requires a whole-parent fee bridge and complete principal maturities."""
    if len(debt_rows) != 1 or _has_nonzero_current_borrowing_fact(
        companyfacts, accession=raw.provider_id, end=end
    ):
        return {}
    declared = (raw.provider_metadata.get("_contextual_normalization_proof") or {}).get(
        "raw_sha256"
    )
    if (
        raw.provider_metadata.get("header_accepted_at") != raw.published_at.isoformat()
        or (declared is not None and declared != sha256(raw.raw_bytes).hexdigest())
        or any(
            Decimal(str(fact["val"])) != 0
            for concept in (
                "FinanceLeaseLiability",
                "FinanceLeaseLiabilityCurrent",
                "FinanceLeaseLiabilityNoncurrent",
            )
            for fact in _candidate_facts(companyfacts, (concept,))
            if (fact.get("accn"), fact.get("end"), fact.get("unit"))
            == (raw.provider_id, end, "USD")
        )
    ):
        return {}
    issuer = str(companyfacts["cik"]).zfill(10)
    instant = {key: value for key, value in contexts.items() if value == (end, issuer, True)}
    read = partial(primary_signed_row, issuer=issuer, contexts=instant, units=units, period_end=end)
    note_expected = {
        "total debt, gross": "DebtInstrumentCarryingAmount",
        "unamortized debt issuance cost, net": "DeferredFinanceCostsNet",
        "long-term debt, net": "LongTermDebt",
    }
    notes = []
    schedules = []
    slots = (
        "RemainderOfFiscalYear",
        "InNextTwelveMonths",
        "InYearTwo",
        "InYearThree",
        "InYearFour",
        "InYearFive",
        "AfterYearFive",
    )
    for table in soup.find_all("table"):
        if table.find("table") is not None:
            continue
        rows = table.find_all("tr")
        selected = [
            row for row in rows if row.find("ix:nonfraction", attrs={"contextref": set(instant)})
        ]
        labels = [
            " ".join(row.find_all("td", recursive=False)[0].stripped_strings).casefold()
            for row in selected
        ]
        if len(selected) == 3 and set(labels) == set(note_expected):
            note = {
                label: read(row, concept=note_expected[label])
                for label, row in zip(labels, selected, strict=True)
            }
            if all(note.values()):
                notes.append({key: value for key, value in note.items() if value is not None})
        concepts = {"LongTermDebtMaturitiesRepaymentsOfPrincipal" + slot for slot in slots}
        if not table.find(
            "ix:nonfraction",
            attrs={"name": "us-gaap:LongTermDebtMaturitiesRepaymentsOfPrincipal" + slots[0]},
        ):
            continue
        if len(selected) != 8:
            return {}
        schedule = {}
        fiscal_year = None
        for index, row in enumerate(selected):
            label = labels[index]
            if index == 0:
                match = re.fullmatch(r"remainder of fiscal (20\d{2})", label)
                fiscal_year = int(match[1]) if match else None
            expected_label = (
                f"remainder of fiscal {fiscal_year}"
                if index == 0
                else f"fiscal {fiscal_year + index}"
                if index < 6 and fiscal_year is not None
                else "thereafter"
                if index == 6
                else "total debt, gross"
            )
            concept = (
                "LongTermDebtMaturitiesRepaymentsOfPrincipal" + slots[index]
                if index < 7
                else "DebtInstrumentCarryingAmount"
            )
            value = read(row, concept=concept)
            if (
                fiscal_year is None
                or label != expected_label
                or value is None
                or Decimal(value["value"]) != Decimal(value["cash_value"])
                or Decimal(value["value"]) < 0
            ):
                return {}
            schedule[concept] = value
        if set(schedule) != concepts | {"DebtInstrumentCarryingAmount"}:
            return {}
        schedules.append(schedule)
    if len(notes) != 1 or len(schedules) != 1:
        # A complete dimensioned instrument hierarchy can corroborate the aggregate principal.
        tables = [table for table in soup.find_all("table") if table.find("table") is None]
        note_tables = [table for table in tables if _primary_table_row(table, "Total debt, net")]
        activity_tables = [
            table for table in tables if _primary_table_row(table, "Total gross debt")
        ]
        rolling = (
            "InNextRollingTwelveMonths",
            "InRollingYearTwo",
            "InRollingYearThree",
            "InRollingYearFour",
            "InRollingYearFive",
            "InRollingAfterYearFive",
        )
        rolling_tables = [
            table
            for table in tables
            if table.find(
                "ix:nonfraction",
                attrs={"name": "us-gaap:LongTermDebtMaturitiesRepaymentsOfPrincipal" + rolling[0]},
            )
        ]
        if any(len(matches) != 1 for matches in (note_tables, activity_tables, rolling_tables)):
            return {}

        def identity(node: Any, qname: str) -> tuple[str, str] | None:
            prefix, separator, local = qname.partition(":")
            namespace = primary_namespace(node, prefix)
            if not separator or not isinstance(namespace, str):
                return None
            if re.fullmatch(r"https?://fasb\.org/us-gaap/\d{4}", namespace):
                return "standard", local
            html = soup.find("html")
            if (
                html is not None
                and html.get("xmlns:" + prefix) == namespace
                and re.fullmatch(r"https?://[^/]+/" + end.replace("-", ""), namespace)
            ):
                return "issuer", local
            return None

        def source_row(row: Any) -> dict[str, Any] | None:
            current = [
                item
                for item in row.find_all("ix:nonfraction")
                if (selected_context := contexts.get(str(item.get("contextref"))))
                and selected_context[0] == end
            ]
            monetary = []
            for item in current:
                unit = soup.find("xbrli:unit", id=str(item.get("unitref")))
                measures = unit.find_all(recursive=False) if unit is not None else []
                coupon = (
                    identity(item, str(item.get("name")))
                    == ("standard", "DebtInstrumentInterestRateStatedPercentage")
                    and len(measures) == 1
                    and measures[0].name == "xbrli:measure"
                    and measures[0].get_text(strip=True) == "xbrli:pure"
                    and all(
                        primary_namespace(node, "xbrli") == "http://www.xbrl.org/2003/instance"
                        for node in (unit, measures[0])
                    )
                    and inline_primary_number(item) is not None
                )
                if not coupon:
                    monetary.append(item)
            if len(monetary) != 1:
                return None
            item = monetary[0]
            context_id = str(item["contextref"])
            context_node = soup.find("xbrli:context", id=context_id)
            fact_identity = identity(item, str(item.get("name")))
            if (
                contexts[context_id][:2] != (end, issuer)
                or context_node is None
                or units.get(str(item.get("unitref"))) != "iso4217:USD"
                or fact_identity is None
                or fact_identity[0] != "standard"
                or any(primary_hidden_element(n) for n in (item, *item.parents))
            ):
                return None
            segments = context_node.find_all("xbrli:segment")
            if len(segments) > 1:
                return None
            members = segments[0].find_all(recursive=False) if segments else []
            if any(
                member.name != "xbrldi:explicitmember"
                or member.find() is not None
                or primary_namespace(member, "xbrldi") != "http://xbrl.org/2006/xbrldi"
                for member in members
            ):
                return None
            dimensions = {}
            for member in members:
                axis = identity(member, str(member.get("dimension")))
                value = identity(member, member.get_text(strip=True))
                if (
                    axis is None
                    or axis[0] != "standard"
                    or axis[1] not in {"DebtInstrumentAxis", "LongtermDebtTypeAxis"}
                    or value is None
                    or axis[1] in dimensions
                ):
                    return None
                dimensions[axis[1]] = value
            if (
                context_node.find("xbrldi:typedmember") is not None
                or context_node.find("xbrli:scenario") is not None
                or (not contexts[context_id][2] and not dimensions)
            ):
                return None
            if not item.get("id") or len(row.find_all("ix:nonfraction", id=item["id"])) != 1:
                return None
            copied = deepcopy(row)
            # Preserve displayed cells; only the independently bound monetary fact is selected.
            for other in copied.find_all("ix:nonfraction"):
                if other.get("id") != item.get("id"):
                    other.unwrap()
            for node in (item, *item.parents):
                for key, value in node.attrs.items():
                    if key.startswith("xmlns:") and key not in copied.attrs:
                        copied[key] = value
            parsed = primary_signed_row(
                copied,
                concept=str(item["name"]).removeprefix("us-gaap:"),
                issuer=issuer,
                contexts={context_id: (end, issuer, True)},
                units=units,
                period_end=end,
            )
            return parsed | {"dimensions": dimensions} if parsed is not None else None

        group_roles = {
            "corporate debt": {
                "DebtInstrumentAxis": ("issuer", "CorporateDebtMember"),
                "LongtermDebtTypeAxis": ("issuer", "CorporateDebtMember"),
            },
            "asset-backed debt": {
                "DebtInstrumentAxis": ("standard", "AssetBackedSecuritiesMember"),
                "LongtermDebtTypeAxis": ("standard", "SecuredDebtMember"),
            },
        }

        def hierarchy(table: Any, *, net: bool) -> dict[str, Any] | None:
            groups: dict[str, Any] = {}
            group = ""
            total = None
            for row in table.find_all("tr"):
                cells = row.find_all("td", recursive=False)
                label = " ".join(cells[0].stripped_strings).casefold() if cells else ""
                if label in group_roles:
                    if row.find(
                        "ix:nonfraction",
                        attrs={"contextref": {key for key, c in contexts.items() if c[0] == end}},
                    ):
                        return None
                    if label in groups:
                        return None
                    group = label
                    groups[group] = {"instruments": {}, "fees": None, "subtotal": None}
                    continue
                if not group or not label:
                    if row.find(
                        "ix:nonfraction",
                        attrs={"contextref": {key for key, c in contexts.items() if c[0] == end}},
                    ):
                        return None
                    continue
                parsed = source_row(row)
                if parsed is None:
                    return None
                amount, displayed = Decimal(parsed["value"]), Decimal(parsed["cash_value"])
                if amount < 0:
                    return None
                concept, dimensions = parsed["concept"], parsed["dimensions"]
                if label == ("total debt, net" if net else "total gross debt"):
                    if (
                        total is not None
                        or dimensions
                        or concept != ("LongTermDebt" if net else "DebtInstrumentCarryingAmount")
                        or displayed != amount
                    ):
                        return None
                    total = parsed
                    group = ""
                    continue
                selected = groups[group]
                if label == "total " + group + (", net" if net else ""):
                    if (
                        selected["subtotal"] is not None
                        or dimensions != group_roles[group]
                        or concept != ("LongTermDebt" if net else "DebtInstrumentCarryingAmount")
                        or displayed != amount
                    ):
                        return None
                    selected["subtotal"] = parsed
                    continue
                if label == "less: unamortized debt issuance costs":
                    expected = dict(group_roles[group])
                    if group == "corporate debt":
                        del expected["LongtermDebtTypeAxis"]
                    if (
                        not net
                        or selected["fees"] is not None
                        or dimensions != expected
                        or concept != "DeferredFinanceCostsNet"
                        or displayed != -amount
                    ):
                        return None
                    selected["fees"] = parsed
                    continue
                if (
                    concept != "DebtInstrumentCarryingAmount"
                    or displayed != amount
                    or set(dimensions) != {"DebtInstrumentAxis", "LongtermDebtTypeAxis"}
                ):
                    return None
                member = dimensions["DebtInstrumentAxis"]
                kind = dimensions["LongtermDebtTypeAxis"]
                label_key = re.sub(r"[^a-z0-9]", "", label)
                if group == "corporate debt":
                    valid = (
                        (
                            kind == ("standard", "UnsecuredDebtMember")
                            and label == "senior unsecured notes"
                            and re.fullmatch(
                                r"SeniorUnsecuredNotes[\d.]+Due20\d{2}Member", member[1]
                            )
                        )
                        or (
                            kind == ("issuer", "TermLoanMember")
                            and member[1] == "TermLoanAMember"
                            and label == "term loan a"
                        )
                        or (
                            kind == ("standard", "LineOfCreditMember")
                            and member[1] == "RevolvingFacilityMember"
                            and re.fullmatch(r"revolving facility(?: outstanding| \d+)?", label)
                        )
                    ) and member[0] == "issuer"
                elif net:
                    valid = (
                        kind == ("standard", "SecuredDebtMember")
                        and member[0] == "issuer"
                        and member[1].casefold() == label_key + "member"
                        and re.fullmatch(r"class[a-z]series20\d{2}[a-z]", label_key)
                    )
                else:
                    valid = (
                        kind == ("standard", "SecuredDebtMember")
                        and member[0] == "issuer"
                        and member[1].casefold() == label_key + "member"
                        and re.fullmatch(
                            r"(?:series20\d{2}[a-z]|ppf\d+(?:[a-z])?)(?:facility)?", label_key
                        )
                    )
                if not valid or member[1] in selected["instruments"]:
                    return None
                selected["instruments"][member[1]] = parsed
            if set(groups) != set(group_roles) or total is None:
                return None
            corporate_members = set(groups["corporate debt"]["instruments"])
            if (
                len(corporate_members) != 3
                or not {"TermLoanAMember", "RevolvingFacilityMember"} <= corporate_members
            ):
                return None
            for selected in groups.values():
                if (
                    not selected["instruments"]
                    or selected["subtotal"] is None
                    or (net and selected["fees"] is None)
                ):
                    return None
                subtotal = sum(
                    (Decimal(r["value"]) for r in selected["instruments"].values()), Decimal(0)
                )
                if net:
                    subtotal -= Decimal(selected["fees"]["value"])
                if subtotal != Decimal(selected["subtotal"]["value"]):
                    return None
            if sum(
                (Decimal(g["subtotal"]["value"]) for g in groups.values()), Decimal(0)
            ) != Decimal(total["value"]):
                return None
            return {"groups": groups, "total": total}

        net_hierarchy, activity = (
            hierarchy(note_tables[0], net=True),
            hierarchy(activity_tables[0], net=False),
        )
        if net_hierarchy is None or activity is None:
            return {}
        corporate = [
            {
                k: (v["value"], v["dimensions"])
                for k, v in h["groups"]["corporate debt"]["instruments"].items()
            }
            for h in (net_hierarchy, activity)
        ]
        if corporate[0] != corporate[1]:
            return {}
        series: dict[str, Decimal] = {}
        for member, row in net_hierarchy["groups"]["asset-backed debt"]["instruments"].items():
            match = re.fullmatch(r"Class[A-Z]Series(20\d{2}[A-Z])Member", member)
            if match is None:
                return {}
            series[match[1]] = series.get(match[1], Decimal(0)) + Decimal(row["value"])
        facilities: dict[str, Decimal] = {}
        for member, row in activity["groups"]["asset-backed debt"]["instruments"].items():
            amount = Decimal(row["value"])
            match = re.search(r"(20\d{2}[A-Z])", member)
            if match and match[1] in series:
                if match[1] in facilities:
                    return {}
                facilities[match[1]] = amount
            elif amount != 0:
                return {}
        if series != facilities:
            return {}
        activity_parent = activity_tables[0].parent
        if activity_parent is None:
            return {}
        statement = [p for p in activity_parent.previous_siblings if getattr(p, "name", None)]
        if not statement or not re.search(
            r"balances in the activity table reflect gross principal amounts "
            r"and exclude unamortized debt issuance costs",
            _html_to_text(str(statement[0]).encode())[0],
            re.I,
        ):
            return {}
        selected = [r for r in rolling_tables[0].find_all("tr") if r.find("ix:nonfraction")]
        if len(selected) != 7:
            return {}
        schedule = {}
        for index, row in enumerate(selected):
            expected = (
                str(date.fromisoformat(end).year + index + 1)
                if index < 5
                else "thereafter"
                if index == 5
                else "total"
            )
            parsed = source_row(row)
            concept = (
                "LongTermDebtMaturitiesRepaymentsOfPrincipal" + rolling[index]
                if index < 6
                else "DebtInstrumentCarryingAmount"
            )
            if (
                parsed is None
                or parsed["source_text"] != expected
                or parsed["concept"] != concept
                or parsed["dimensions"]
                or Decimal(parsed["value"]) < 0
                or parsed["value"] != parsed["cash_value"]
            ):
                return {}
            schedule[concept] = parsed
        gross, net = activity["total"], net_hierarchy["total"]
        fee_rows = {key: group["fees"] for key, group in net_hierarchy["groups"].items()}
        fees_value = sum((Decimal(row["value"]) for row in fee_rows.values()), Decimal(0))
        fees = {
            "value": str(fees_value),
            "cash_value": str(-fees_value),
            "context_id": gross["context_id"],
            "calculation": "sum_source_group_issuance_costs",
            "source_text": "sum of corporate and asset-backed unamortized debt issuance costs",
            "components": fee_rows,
        }
        if inline_primary_values(
            soup,
            period_end=end,
            issuer_cik=issuer,
            contexts=contexts,
            units=units,
            require_aggregate_context=True,
        ).get("DebtInstrumentCarryingAmount") != {Decimal(gross["value"])}:
            return {}
        gross_note = dict(zip(note_expected, (gross, fees, net), strict=True))
        gross_note["total debt, gross"]["instrument_hierarchy"] = {
            "net_note": net_hierarchy,
            "gross_activity": activity["groups"],
            "gross_basis_source_line": _html_to_text(str(statement[0]).encode())[0],
        }
        concepts = set(schedule) - {"DebtInstrumentCarryingAmount"}
        notes.append(gross_note)
        schedules.append(schedule)
    if len(notes) != 1 or len(schedules) != 1:
        return {}
    gross_note, schedule = notes[0], schedules[0]
    gross, fees, net = (gross_note[label] for label in note_expected)
    principal = Decimal(gross["value"])
    if (
        principal <= 0
        or Decimal(fees["value"]) < 0
        or principal - Decimal(fees["value"]) != Decimal(net["value"])
        or Decimal(net["value"]) != debt_rows[0][2]
        or Decimal(gross["cash_value"]) != principal
        or Decimal(fees["cash_value"]) != -Decimal(fees["value"])
        or Decimal(net["cash_value"]) != Decimal(net["value"])
        or sum((Decimal(schedule[concept]["value"]) for concept in concepts), Decimal(0))
        != principal
        or Decimal(schedule["DebtInstrumentCarryingAmount"]["value"]) != principal
        or len({row["context_id"] for row in [*gross_note.values(), *schedule.values()]}) != 1
    ):
        return {}
    return {
        debt_rows[0][1]: {
            "value": str(principal),
            "source_label": gross["source_text"],
            "carrying_value": str(debt_rows[0][2]),
            "unamortized_issuance_costs": fees,
            "gross_to_net": gross_note,
            "principal_maturities": schedule,
        }
    }


def _primary_inclusive_debt_containment(
    soup: BeautifulSoup,
    debt_rows: list[tuple[str, str, Decimal]],
    row_values: Callable[..., dict[str, set[Decimal]]],
    companyfacts: dict[str, Any],
    accession: str,
    end: str,
    signed_row: Callable[..., dict[str, Any] | None],
) -> list[dict[str, str]]:
    """An explicit lease-inclusive parent contains the exact lease-exclusive note split."""

    parents = []
    source_values = row_values(soup)
    for caption, suffix in (
        ("Current portion of long-term debt including obligations under finance leases", "Current"),
        ("Long-term debt including obligations under finance leases", "(?:Noncurrent)?"),
    ):
        matches = [
            row
            for row in debt_rows
            if row[0].casefold() == caption.casefold()
            and re.fullmatch(rf"[^:]+:LongTermDebtAndFinanceLease{suffix}", row[1], re.I)
            and row[2] > 0
            and source_values.get(row[1]) == {row[2]}
        ]
        if len(matches) != 1:
            return []
        parents.append(matches[0])
    expected = {
        "total debt, excluding obligations under finance leases": "LongTermDebt",
        "less current portion": "LongTermDebtCurrent",
        "total long-term debt, excluding obligations under finance leases": (
            "LongTermDebtNoncurrent"
        ),
    }
    notes = []
    for table in soup.find_all("table"):
        if (
            table.find("table") is not None
            or table.find("ix:nonfraction", attrs={"name": "us-gaap:LongTermDebtNoncurrent"})
            is None
        ):
            continue
        selected: list[tuple[str, str, Decimal]] = []
        for row in table.find_all("tr"):
            values = row_values(row)
            if not values:
                continue
            cells = row.find_all("td", recursive=False)
            label = " ".join(cells[0].stripped_strings).casefold() if cells else ""
            if label not in expected or set(values) != {expected[label]}:
                selected = []
                break
            concept = expected[label]
            amounts = values[concept]
            if len(amounts) != 1 or source_values.get(concept) != amounts:
                selected = []
                break
            amount = next(iter(amounts))
            fact = _same_source_fact(companyfacts, concept, accession=accession, end=end)
            if amount < 0 or fact is None or Decimal(str(fact["val"])) != amount:
                selected = []
                break
            # Validate the exact current-period cell, including its displayed subtraction.
            signed = signed_row(row, concept=concept)
            direction = -1 if concept == "LongTermDebtCurrent" else 1
            if signed is None or Decimal(signed["cash_value"]) != amount * direction:
                selected = []
                break
            selected.append((label, concept, amount))
        if (
            len(selected) == 3
            and [row[0] for row in selected] == list(expected)
            and selected[0][2] - selected[1][2] == selected[2][2]
            and selected[1][2] <= parents[0][2]
            and selected[2][2] <= parents[1][2]
        ):
            notes.append(selected)
    if len(notes) != 1:
        return []
    return [
        {
            "identity": "lease_exclusive_debt_within_explicit_lease_inclusive_parent",
            "concept": child[1],
            "value": str(child[2]),
            "source_label": child[0],
            "parent_concept": parent[1],
            "parent_value": str(parent[2]),
            "parent_label": parent[0],
            "exclusive_note_total": str(notes[0][0][2]),
        }
        for child, parent in zip(notes[0][1:], parents, strict=True)
    ]


def _primary_failed_sale_financing(
    soup: BeautifulSoup,
    balance_table: Any,
    rows: list[tuple[str, str, Decimal]],
    row_values: Callable[..., dict[str, set[Decimal]]],
    signed_row: Callable[..., dict[str, Any] | None],
    end: str,
) -> dict[str, Any] | None:
    """Prove a separate carrying claim, including the disclosed residual obligation."""

    parents = [row for row in rows if row[1].split(":")[-1] == "SaleLeaseBackFinancing"]
    if len(parents) != 1:
        return None
    label, concept, amount = parents[0]
    if amount <= 0 or not re.fullmatch(r"sale lease[- ]back financing", label, re.I):
        return None
    if any(
        len(text := " ".join(paragraph.stripped_strings)) <= 1500
        and re.search(
            r"failed sale[- ]leaseback[^.]{0,200}(?:included in|part of|contained in)"
            r"[^.]{0,100}(?:debt|borrowings|finance lease)"
            r"|(?:debt|borrowings|finance lease)[^.]{0,100}(?:includes?|contains?)"
            r"[^.]{0,100}failed sale[- ]leaseback",
            text,
            re.I,
        )
        for paragraph in soup.find_all("p")
    ):
        return None
    balance_rows = [
        row for row in balance_table.find_all("tr") if row_values(row).get(concept) == {amount}
    ]
    if len(balance_rows) != 1:
        return None
    balance_proof = signed_row(balance_rows[0], concept)
    if balance_proof is None or Decimal(balance_proof["cash_value"]) != amount:
        return None
    prefix, separator, _ = concept.partition(":")
    html = soup.find("html")
    namespace = html.get(f"xmlns:{prefix}") if html is not None else None
    if (
        not separator
        or not isinstance(namespace, str)
        or not re.fullmatch(r"https?://[^/]+/" + end.replace("-", ""), namespace)
    ):
        return None
    for item in soup.find_all("ix:nonfraction", attrs={"name": concept}):
        binding = next(
            (
                node.get(f"xmlns:{prefix}")
                for node in (item, *item.parents)
                if node.get(f"xmlns:{prefix}") is not None
            ),
            None,
        )
        if binding != namespace:
            return None
    liability = f"{prefix}:FailedSaleLeasebackLiability"
    tables = [
        table
        for table in soup.find_all("table")
        if table.find("ix:nonfraction", attrs={"name": liability}) is not None
    ]
    if len(tables) != 1:
        return None
    table = tables[0]
    preceding = [" ".join(p.stripped_strings) for p in table.find_all_previous("p", limit=6)]
    narrative = (
        r"Upon lease commencement, the Company determined that it did not meet the criteria "
        r"under ASC 606-10-25-30 to derecognize the asset as the Company retained control of "
        r"the asset and the risks and rewards of ownership did not transfer to the landlord\. "
        r"As such the transaction is considered a failed sale leaseback and the Company will "
        r"retain the asset on its (?:condensed )?consolidated balance sheet and depreciate the "
        r"asset over its useful life\. A financing obligation liability was recognized in the "
        r"amount of the net proceeds received\. The Company will not recognize rent expense "
        r"related to the leased asset\. Instead, monthly rent payments under the lease "
        r"agreement will be recorded as interest expense and a reduction "
        r"of the outstanding liability\."
    )
    substance = [text for text in preceding if re.fullmatch(narrative, text, re.I)]
    source_date = date.fromisoformat(end)
    dated_intro = (
        "Future minimum lease payments for failed sale-leaseback financing transactions as of "
        f"{source_date.strftime('%B')} {source_date.day}, {source_date.year} are as follows:"
    )
    if len(substance) != 1 or preceding.count(dated_intro) != 1:
        return None
    year = source_date.year
    expected = (
        (
            "FutureMinimumLeasePaymentsSaleLeasebackTransactionsDueRemainderOfFiscalYear",
            rf"{year} \(1\)",
        ),
        ("FutureMinimumLeasePaymentsSaleLeaseBackTransactionsDueNextTwelveMonths", str(year + 1)),
        ("FutureMinimumLeasePaymentsSaleLeasebackTransactionsDueYearTwo", str(year + 2)),
        ("FutureMinimumLeasePaymentsSaleLeasebackTransactionsDueYearThree", str(year + 3)),
        ("FutureMinimumLeasePaymentsSaleLeasebackTransactionsDueYearFour", str(year + 4)),
        (
            "FutureMinimumLeasePaymentsSaleLeasebackTransactionsDueYearFiveAndThereafter",
            rf"{year + 5} and thereafter",
        ),
        ("FutureMinimumLeasePaymentsSaleLeaseBackTransactions", "total minimum lease payments"),
        (
            "InterestPortionOfFutureMinimumLeasePaymentsSaleLeasebackTransactions",
            "less [–-] amount representing interest",
        ),
        (
            "PresentValueOfFutureMinimumLeasePaymentsSaleLeasebackTransactions1",
            "present value of minimum lease payments",
        ),
        (
            "LiabilityRemainingAtTermEndRepresentingResidualValueOfAssetSaleLeasebackTransactions",
            "plus - liability remaining at term end representing residual value of asset",
        ),
        ("FailedSaleLeasebackLiability", "failed sale leaseback liability"),
    )
    source_rows = [
        row
        for row in table.find_all("tr")
        if " ".join(row.stripped_strings) not in {"", "Sale Leaseback Payments"}
    ]
    if len(source_rows) != len(expected):
        return None
    evidence = []
    source_values = row_values(soup)
    for row, (local_name, caption) in zip(source_rows, expected, strict=True):
        name = f"{prefix}:{local_name}"
        proof = signed_row(row, name)
        if (
            proof is None
            or not re.fullmatch(caption, proof["source_text"], re.I)
            or len(row.find_all("ix:nonfraction")) != 1
            or Decimal(proof["value"]) <= 0
        ):
            return None
        # Rebinding a custom QName locally must not borrow the root declaration.
        for item in row.find_all("ix:nonfraction"):
            binding = next(
                (
                    node.get(f"xmlns:{prefix}")
                    for node in (item, *item.parents)
                    if node.get(f"xmlns:{prefix}") is not None
                ),
                None,
            )
            if item.get("name") != name or binding != namespace:
                return None
        value = Decimal(proof["cash_value"])
        if source_values.get(name) != {Decimal(proof["value"])} or (
            value >= 0 if local_name.startswith("InterestPortion") else value <= 0
        ):
            return None
        evidence.append(proof)
    values = [Decimal(proof["cash_value"]) for proof in evidence]
    if (
        sum(values[:6], Decimal(0)) != values[6]
        or values[6] + values[7] != values[8]
        or values[8] + values[9] != values[10]
        or values[10] != amount
        or source_values.get(concept) != {amount}
    ):
        return None
    # The source labels the first bucket as the remainder of its calendar fiscal year.
    footer = " ".join(table.parent.stripped_strings) if table.parent is not None else ""
    if f"Liabilities remaining for the year ending December 31, {year}." not in footer:
        return None
    return {
        "identity": "separate_failed_sale_leaseback_carrying_financing",
        "concept": concept,
        "value": str(amount),
        "source_label": label,
        "debt_basis": "carrying",
        "financing_source_text": substance[0],
        "period_source_text": dated_intro,
        "balance_sheet_row": balance_proof,
        "schedule": evidence,
        "calculation": "maturity_payments_less_future_interest_plus_residual_liability",
    }


def _reconcile_primary_balance_sheet_debt(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    documents: Iterable[RawDocument],
) -> None:
    """Reconcile liability rows to their total before relying on custom-tagged debt."""

    cash = metrics.get("cash")
    if not isinstance(cash, dict):
        return
    accession, end = str(cash.get("accession") or ""), str(cash.get("end") or "")
    unreconciled = None
    for raw in documents:
        declared = (raw.provider_metadata.get("_contextual_normalization_proof") or {}).get(
            "raw_sha256"
        )
        if (
            raw.provider_id != accession
            or raw.published_at > as_of
            or raw.provider_metadata.get("header_accepted_at") != raw.published_at.isoformat()
            or raw.provider_metadata.get("public_available_at", raw.published_at.isoformat())
            != raw.published_at.isoformat()
            or (declared is not None and declared != sha256(raw.raw_bytes).hexdigest())
            or not (
                authenticated_primary_document(
                    raw, companyfacts, accession=accession, form=str(cash.get("form") or "")
                )
            )
        ):
            continue
        soup = parse_primary(raw.raw_bytes)
        contexts, units = primary_contexts_and_units(soup)
        issuer = str(companyfacts["cik"]).zfill(10)

        row_values = partial(
            inline_primary_values,
            period_end=end,
            issuer_cik=issuer,
            contexts=contexts,
            units=units,
            require_aggregate_context=True,
        )

        failed_sale_disclosed = any(
            str(item.get("name", "")).split(":")[-1]
            in {"SaleLeaseBackFinancing", "FailedSaleLeasebackLiability"}
            for item in soup.find_all("ix:nonfraction")
        )
        if failed_sale_disclosed:
            # Do not certify a partial total while a disclosed financing claim
            # lacks its complete same-period liability/note reconciliation.
            metrics.pop("debt_total", None)
            metrics["debt_balance_sheet_coverage"] = {
                "status": "current_borrowing_reconciliation_required",
                "reason": "failed_sale_financing_reconciliation_required",
                "primary_reconciliation": primary_proof(raw),
            }
        existing = metrics.get("debt_total")
        if existing:
            carrying = Decimal(str(existing["value"]))
            for table in soup.find_all("table"):
                if row_values(table).get("LongTermDebt") != {carrying}:
                    continue
                notes = []
                for row in table.find_all("tr"):
                    cells = row.find_all("td", recursive=False)
                    label = cells[0].get_text(" ", strip=True) if cells else ""
                    face = re.match(
                        r"\$\s*([\d,.]+)\s+million,.*(?:Notes|Debentures)\s+due", label, re.I
                    )
                    amounts = row_values(row, require_aggregate_context=False).get(
                        "LongTermDebt", set()
                    )
                    if face and len(amounts) == 1 and next(iter(amounts)) > 0:
                        notes.append(
                            {
                                "source_label": label,
                                "value": str(Decimal(face.group(1).replace(",", "")) * 1_000_000),
                                "carrying_value": str(next(iter(amounts))),
                            }
                        )
                if (
                    notes
                    and sum((Decimal(row["carrying_value"]) for row in notes), Decimal(0))
                    == carrying
                ):
                    principal = sum((Decimal(row["value"]) for row in notes), Decimal(0))
                    metrics["debt_total"] = existing | {
                        "value": str(principal),
                        "concept": "PrimaryDebtPrincipal",
                        "debt_basis": "principal",
                        "form": "calculated",
                        "calculation": "sum_primary_note_principal_components",
                        "components": {
                            str(index): cash | row | {"concept": "PrimaryDebtPrincipalComponent"}
                            for index, row in enumerate(notes)
                        },
                        "primary_reconciliation": primary_proof(raw)
                        | {
                            "total_carrying_debt": str(carrying),
                            "total_principal": str(principal),
                            "principal_less_carrying": str(principal - carrying),
                            "balance_sheet_period_end": end,
                            "subsequent_transactions": "not_pro_forma_adjusted",
                        },
                    }
                    return
        interpretations: list[dict[str, Any]] = []
        statement = _primary_liability_rows(soup, row_values, interpretations=interpretations)
        if statement is None:
            unreconciled = primary_proof(raw)
            continue
        balance_table, rows, total = statement
        if interpretations:
            metrics["primary_liability_statement_interpretation"] = (
                primary_liability_statement_interpretation(
                    statement, interpretations, primary_proof(raw), end
                )
            )
        segmented = any(
            item.get("contract") == "sec-segmented-liability-statement.v1"
            for item in interpretations
        )
        debt_rows = [
            row
            for row in rows
            if _is_primary_borrowing_row(row[0], row[1])
            or segmented
            and row[0] in {"commercial paper and bank loans", "term notes"}
        ]
        containment = _primary_inclusive_debt_containment(
            soup,
            debt_rows,
            row_values,
            companyfacts,
            accession,
            end,
            partial(
                primary_signed_row,
                issuer=issuer,
                period_end=end,
                units=units,
                contexts={k: v for k, v in contexts.items() if v == (end, issuer, True)},
            ),
        )
        note_proof: list[dict[str, Any]] = list(containment)
        if failed_sale_disclosed:
            failed_sale = _primary_failed_sale_financing(
                soup,
                balance_table,
                rows,
                row_values,
                partial(
                    primary_signed_row,
                    issuer=issuer,
                    period_end=end,
                    units=units,
                    contexts={k: v for k, v in contexts.items() if v == (end, issuer, True)},
                ),
                end,
            )
            if failed_sale is None:
                continue
            parent = next(row for row in rows if row[1] == failed_sale["concept"])
            if parent not in debt_rows:
                debt_rows.append(parent)
            note_proof.append(failed_sale)
            metrics.pop("debt_balance_sheet_coverage", None)
        financing_text = re.search(
            r"financing arrangements whereby[^.]{0,800}in exchange for cash"
            r"[^.]{0,400}financed[^.]*",
            " ".join(soup.stripped_strings),
            re.I,
        )
        for parent in rows:
            if parent in debt_rows:
                continue  # A selected borrowing parent already contains every note child.
            children = _primary_liability_note_rows(soup, balance_table, parent, row_values)
            for child in children:
                label, concept, value = child
                financed_cash = financing_text is not None and re.match(
                    r"financing arrangements\b", label, re.I
                )
                if _is_primary_borrowing_row(label, concept) or financed_cash:
                    debt_rows.append(child)
                    note_proof.append(
                        {
                            "concept": concept,
                            "value": str(value),
                            "source_label": label,
                            "balance_sheet_parent": parent[0],
                            "parent_concept": parent[1],
                            "parent_value": str(parent[2]),
                            "financing_source_text": financing_text.group(0)
                            if financed_cash and financing_text is not None
                            else None,
                        }
                    )
                    if concept.startswith("FinanceLeaseLiability"):
                        note_proof[-1]["parent_components"] = [
                            {"source_label": label, "concept": concept, "value": str(value)}
                            for label, concept, value in children
                        ]
        # A noncurrent debt note's explicit subtraction of current principal
        # proves that current amount is outside the selected noncurrent parent.
        current_total = metrics.get("debt_current") or {}
        current_parent_concepts = {
            concept
            for label, concept, value in debt_rows
            if concept == "DebtCurrent"
            or (
                current_total.get("end") == end
                and current_total.get("accession") == accession
                and value == Decimal(str(current_total.get("value", "NaN")))
                and re.search(r"short-term debt and current portion of long-term debt", label, re.I)
            )
        }
        current_parents = [
            row
            for row in debt_rows
            if row[1] in XBRL_METRICS["debt_current"] + XBRL_METRICS["debt_long_term_current"]
            # An issuer-defined current debt caption already holds the note's current principal.
            or _current_debt_caption(row[0])
        ]
        if not current_parents:
            for parent in list(debt_rows):
                if parent[1] not in XBRL_METRICS["debt_noncurrent"]:
                    continue
                for label, concept, value in _primary_liability_note_rows(
                    soup, balance_table, parent, row_values
                ):
                    if concept in XBRL_METRICS["debt_long_term_current"] and value < 0:
                        debt_rows.append((label.removeprefix("Less: "), concept, -value))
                        note_proof.append(
                            {
                                "concept": concept,
                                "value": str(-value),
                                "source_label": label,
                                "parent_concept": parent[1],
                                "parent_value": str(parent[2]),
                                "identity": "current_principal_outside_noncurrent_note",
                            }
                        )
        short_term_concepts = {
            *XBRL_METRICS["debt_short_term"],
            *XBRL_METRICS["debt_commercial_paper"],
            "LinesOfCreditCurrent",
            "OtherShortTermBorrowings",
            "ShortTermBankLoansAndNotesPayable",
        }
        # A presented short-term borrowing row already contains its commercial paper.
        if (
            debt_rows
            and not current_parent_concepts
            and not any(row[1] in short_term_concepts for row in debt_rows)
        ):
            for key in ("debt_short_term", "debt_commercial_paper"):
                short = metrics.get(key) or {}
                concept = str(short.get("concept") or "")
                if (
                    short.get("end") == end
                    and short.get("accession") == accession
                    and short.get("unit") == "USD"
                    and concept
                    and not any(row[1] == concept for row in debt_rows)
                ):
                    value = Decimal(str(short["value"]))
                    if value > 0 and row_values(soup).get(concept) == {value}:
                        debt_rows.append(
                            ("Separately reported short-term borrowings", concept, value)
                        )
                        note_proof.append(
                            {
                                "concept": concept,
                                "value": str(value),
                                "identity": "separate_current_borrowing_outside_noncurrent_debt",
                            }
                        )
        unresolved_financing = []
        # Non-cancellable financing obligations, excluding interest, are distinct
        # cash claims when the issuer explicitly locates them in nondebt parents.
        for paragraph in soup.find_all(["p", "div"]):
            text = " ".join(paragraph.stripped_strings)
            if (
                len(text) > 1500
                or not re.search(r"non-cancellable financing obligations", text, re.I)
                or not re.search(r"excluding interest", text, re.I)
            ):
                continue
            values = row_values(paragraph)
            for concept, amounts in values.items():
                if (
                    not re.fullmatch(r"[^:]+:FinancingObligations(?:Current|Noncurrent)", concept)
                    or len(amounts) != 1
                ):
                    continue
                current = concept.endswith("Current")
                locations = re.findall(r'[“"]([^”"]+)[”"]', text)
                parents = [
                    row
                    for row in rows
                    if row[0] in locations
                    and ("current" in row[1].casefold() and "noncurrent" not in row[1].casefold())
                    == current
                ]
                value = next(iter(amounts))
                if value > 0 and (len(parents) != 1 or parents[0] in debt_rows):
                    unresolved_financing.append(
                        cash | {"concept": concept, "value": str(value), "source_text": text}
                    )
                if (
                    value > 0
                    and len(parents) == 1
                    and parents[0] not in debt_rows
                    and not any(row[1] == concept for row in debt_rows)
                ):
                    debt_rows.append(("Non-cancellable financing obligations", concept, value))
                    note_proof.append(
                        {
                            "concept": concept,
                            "value": str(value),
                            "parent_concept": parents[0][1],
                            "parent_value": str(parents[0][2]),
                            "source_text": text,
                        }
                    )
        if any(row[1] == "FinanceLeaseLiabilityNoncurrent" for row in debt_rows) and any(
            proof.get("identity") == "current_principal_outside_noncurrent_note"
            for proof in note_proof
        ):
            # A horizontal operating/finance lease matrix has a separate current
            # lease parent, outside the source-reconciled current note principal.
            for row in soup.find_all("tr"):
                values = row_values(row)
                current_lease = values.get("FinanceLeaseLiabilityCurrent", set())
                operating = values.get("OperatingLeaseLiabilityCurrent", set())
                lease_parents = [
                    v for c, v in values.items() if c.split(":")[-1] == "LeaseLiabilityCurrent"
                ]
                if (
                    len(current_lease) == len(operating) == len(lease_parents) == 1
                    and lease_parents[0] == {next(iter(current_lease)) + next(iter(operating))}
                    and not any(part[1] == "FinanceLeaseLiabilityCurrent" for part in debt_rows)
                ):
                    value = next(iter(current_lease))
                    debt_rows.append(
                        ("Current finance lease liabilities", "FinanceLeaseLiabilityCurrent", value)
                    )
                    note_proof.append(
                        {
                            "concept": "FinanceLeaseLiabilityCurrent",
                            "value": str(value),
                            "source_text": " ".join(row.stripped_strings),
                            "identity": "current_lease_matrix_outside_note_principal",
                        }
                    )
        unresolved_current = []
        for key in ("debt_long_term_current", "debt_short_term", "debt_commercial_paper"):
            fact = metrics.get(key) or {}
            if (
                fact.get("end") != end
                or fact.get("accession") != accession
                or fact.get("unit") != "USD"
            ):
                continue
            value = Decimal(str(fact["value"]))
            if (
                value > 0
                and not any(
                    (concept in XBRL_METRICS[key] and amount == value)
                    or (concept in current_parent_concepts and amount >= value)
                    # The same claim under the issuer's current-debt caption or short-term tag.
                    or (
                        amount == value
                        and (
                            (key == "debt_long_term_current" and _current_debt_caption(label))
                            or (key != "debt_long_term_current" and concept in short_term_concepts)
                        )
                    )
                    for label, concept, amount in debt_rows
                )
                and not any(
                    proof["concept"] == fact.get("concept") and Decimal(proof["value"]) == value
                    for proof in containment
                )
            ):
                unresolved_current.append(fact)
        if debt_rows and not any(amount for _, _, amount in debt_rows):
            debt_rows = []  # zero-valued borrowing rows never prove zero debt
        # Selected rows must be the whole borrowing set: an uncaptured borrowing caption,
        # a negative component or a larger same-filing debt fact holds the total.
        incomplete = [
            {"label": label, "concept": concept, "value": str(amount)}
            for label, concept, amount in rows
            if (label, concept, amount) not in debt_rows
            and amount
            and label not in {proof.get("balance_sheet_parent") for proof in note_proof}
            # "(Notes 4 and 5)" cites the notes; it names no instrument.
            and re.search(
                _BORROWING_CAPTION, re.sub(r"\(\s*notes?\b[^)]*\)?", "", label, flags=re.I), re.I
            )
            and not re.search(r"\b(?:interest|lease|receivable)", label, re.I)
        ] + [
            {"label": label, "concept": concept, "value": str(amount)}
            for label, concept, amount in debt_rows
            if amount < 0
        ]
        selected = sum((amount for _, _, amount in debt_rows), Decimal(0))
        incomplete += [
            fact
            # Balance-sheet line tags; a note's gross long-term total may exceed net carrying.
            for key in (
                "debt_noncurrent",
                "debt_current",
                "debt_long_term_current",
                "debt_short_term",
            )
            if (fact := metrics.get(key) or {}).get("accession") == accession
            and fact.get("end") == end
            # shortcut: 2% absorbs gross-vs-net issuance costs (TPR, BROS); use the cost facts
            # instead if a real omission below 2% of debt is ever found.
            and Decimal(str(fact["value"])) > selected * Decimal("1.02")
        ]
        if debt_rows and incomplete:
            reported = metrics.get("debt_total") or {}
            if reported and Decimal(str(reported["value"])) < selected:
                metrics.pop("debt_total")  # contradicted by the proven borrowing rows
            metrics["debt_balance_sheet_coverage"] = {
                "status": "primary_reconciliation_required",
                "reason": "borrowing_rows_not_proven_complete",
                "observations": incomplete,
                "primary_reconciliation": primary_proof(raw),
            }
            continue
        if debt_rows and (unresolved_current or unresolved_financing):
            metrics["debt_balance_sheet_coverage"] = {
                "status": "current_borrowing_reconciliation_required",
                "reason": "known_current_borrowing_not_proven_in_primary_debt_components",
                "observations": unresolved_current + unresolved_financing,
                "primary_reconciliation": primary_proof(raw),
            }
            continue
        if not debt_rows:
            # An empty debt row set is not evidence of zero. Preserve the source
            # liability reconciliation for a bounded obligations assessment.
            unclassified: list[dict[str, str]] = []
            for label, concept, amount in rows:
                expanded = [(label, concept, amount)]
                if concept in {"OtherLiabilitiesCurrent", "OtherLiabilitiesNoncurrent"}:
                    candidates = [
                        table
                        for table in soup.find_all("table")
                        if table is not balance_table and row_values(table).get(concept) == {amount}
                    ]
                    if len(candidates) == 1:
                        parts: list[tuple[str, str, Decimal]] = []
                        for row in candidates[0].find_all("tr"):
                            values = row_values(row, require_aggregate_context=False)
                            if not values or concept in values:
                                continue
                            if len(values) != 1 or len(next(iter(values.values()))) != 1:
                                parts = []
                                break
                            part_concept, amounts = next(iter(values.items()))
                            text = " ".join(
                                row.get_text(" ", strip=True).replace("\u200b", "").split()
                            )
                            part_label = re.split(r"[$\d]", text, maxsplit=1)[0].strip()
                            parts.append((part_label, part_concept, next(iter(amounts))))
                        if parts and sum((value for _, _, value in parts), Decimal(0)) == amount:
                            expanded = parts
                for part_label, part_concept, part_amount in expanded:
                    nondebt = (
                        part_concept.split(":")[-1].startswith("OperatingLeaseLiabilit")
                        or re.fullmatch(
                            r"(?:trade payables|outstanding operating balances|"
                            r"deferred tax liabilities, net|employee related compensation|"
                            r"accrued expenses|commissions payable|deferred revenue|"
                            r"income tax payable|reserves for uncertain income tax positions|"
                            r"other tax provisions|severance pay liabilities)",
                            part_label,
                            re.I,
                        )
                        is not None
                    )
                    if not nondebt:
                        unclassified.append(
                            {
                                "label": part_label,
                                "concept": part_concept,
                                "value": str(part_amount),
                            }
                        )
            metrics["debt_upper_bound"] = {
                "status": "bounded_unclassified_liabilities",
                "upper_bound": str(
                    sum((Decimal(row["value"]) for row in unclassified), Decimal(0))
                ),
                "currency": "USD",
                "period_end": end,
                "unclassified_liabilities": unclassified,
                "reason": "includes_all_liabilities_not_proven_nonborrowings;not_reported_debt",
                "primary_reconciliation": primary_proof(raw),
            }
            metrics["debt_balance_sheet_coverage"] = {
                "status": "no_separately_presented_borrowings",
                "reason": "other_liabilities_require_classification_before_zero_debt",
                "liability_rows": [
                    {"label": label, "concept": concept, "value": str(value)}
                    for label, concept, value in rows
                ],
                "total_liabilities": str(total),
                "primary_reconciliation": primary_proof(raw),
            }
            continue
        carrying = sum((value for _, _, value in debt_rows), Decimal(0))
        principal_rows = _whole_parent_gross_principal(
            soup, raw, companyfacts, debt_rows, end, contexts, units
        )
        for label, concept, amount in debt_rows:
            if concept in principal_rows:
                continue
            base_label = re.sub(r",?\s+net$", "", label, flags=re.I).casefold()
            if not base_label:
                continue  # an uncaptioned row cannot name its note principal
            matches: dict[str, tuple[Decimal, str]] = {}
            for row in soup.find_all("tr"):
                cells = row.find_all("td", recursive=False)
                if not cells:
                    continue
                source_label = " ".join(cells[0].get_text(" ", strip=True).split())
                if source_label.casefold() not in {base_label, "total " + base_label}:
                    continue
                values = row_values(row, require_aggregate_context=False)
                amounts = values.get("DebtInstrumentFaceAmount", set())
                maturity_table = row.find_parent("table")
                table_text = (
                    maturity_table.get_text(" ", strip=True) if maturity_table is not None else ""
                )
                if not amounts and re.search(r"20\d{2}.*Thereafter", table_text, re.S | re.I):
                    amounts = row_values(row).get("DebtAndCapitalLeaseObligations", set())
                if len(amounts) == 1:
                    matches[str(next(iter(amounts)))] = (next(iter(amounts)), source_label)
            if len(matches) == 1:
                principal, source_label = next(iter(matches.values()))
                if principal >= amount:
                    principal_rows[concept] = {
                        "value": str(principal),
                        "source_label": source_label,
                        "carrying_value": str(amount),
                    }
        value = (
            sum((Decimal(row["value"]) for row in principal_rows.values()), Decimal(0))
            if len(principal_rows) == len(debt_rows)
            else carrying
        )
        principal_proven = len(principal_rows) == len(debt_rows)
        concepts = [concept for _, concept, _ in debt_rows]
        repeated = {concept for concept in concepts if concepts.count(concept) > 1}
        existing = metrics.get("debt_total")
        if existing and Decimal(str(existing["value"])) > value and not principal_proven:
            metrics["debt_total"]["debt_basis"] = "as_reported_not_proven_principal"
            continue
        metrics["debt_total"] = cash | {
            "value": str(value),
            "concept": "PrimaryDebtPrincipal"
            if principal_proven
            else "PrimaryBalanceSheetDebtCarryingAmount",
            "debt_basis": "principal" if principal_proven else "carrying",
            "form": "calculated",
            "calculation": "sum_primary_note_principal_components"
            if principal_proven
            else "sum_nonoverlapping_balance_sheet_debt_rows",
            "components": {
                key: cash | part | {"concept": "PrimaryDebtPrincipalComponent"}
                for key, part in principal_rows.items()
            }
            if principal_proven
            else {
                # Party-member rows may repeat one concept; keep every summed row.
                (f"{concept}:{index}" if concept in repeated else concept): cash
                | {"value": str(amount), "concept": concept, "source_label": label}
                for index, (label, concept, amount) in enumerate(debt_rows)
            },
            "primary_reconciliation": primary_proof(raw)
            | {
                "total_liabilities": str(total),
                "total_carrying_debt": str(carrying),
                "reconciled_note_components": note_proof,
                "principal_components": principal_rows if principal_proven else {},
                "total_principal": str(value) if principal_proven else None,
                "principal_less_carrying": str(value - carrying) if principal_proven else None,
                "source_reported_subtotal": existing,
                "liability_rows": [
                    {"label": label, "concept": concept, "value": str(amount)}
                    for label, concept, amount in rows
                ],
            },
        }
        return
    recorded = "debt_total" in metrics or "debt_balance_sheet_coverage" in metrics
    if unreconciled is not None and not recorded:
        metrics["debt_balance_sheet_coverage"] = {
            "status": "primary_reconciliation_required",
            "reason": "liability_rows_do_not_crossfoot_to_source_total",
            "primary_reconciliation": unreconciled,
        }
