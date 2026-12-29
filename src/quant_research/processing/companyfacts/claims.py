"""Senior claims besides debt: tagged claims, noncontrolling ownership and leases."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from functools import partial
from hashlib import sha256
from typing import Any

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.facts import (
    _NONCONTROLLING_CONCEPTS,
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
)
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    inline_primary_values,
    parse_primary,
    primary_contexts_and_units,
    primary_proof,
)
from quant_research.processing.tagged_claims import statement_class_values, tagged_senior_claims


def _tagged_senior_claim_observations(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    primary_documents: Iterable[RawDocument] = (),
) -> None:
    """Record the claim amounts the balance-sheet filing tags, including extension facts."""

    cash = metrics.get("cash") or {}
    end = _parse_date(cash.get("end"))
    if not companyfacts.get("cik") or not end or end > as_of.date() or cash.get("unit") != "USD":
        return
    for raw in primary_documents:
        if raw.published_at > as_of or not authenticated_primary_document(
            raw, companyfacts, accession=str(cash.get("accession")), form=cash.get("form")
        ):
            continue
        metrics["tagged_senior_claims"] = tagged_senior_claims(
            parse_primary(raw.raw_bytes), str(companyfacts["cik"]), end.isoformat()
        ) | {"accession": raw.provider_id, "primary_reconciliation": primary_proof(raw)}
        return


def _noncontrolling_ownership_observations(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    primary_documents: Iterable[RawDocument] = (),
) -> None:
    """Expose current outside ownership; book equity is not its market value or FCFF."""

    cash = metrics.get("cash") or {}
    end = _parse_date(cash.get("end"))
    if not companyfacts.get("cik") or not end or end > as_of.date() or cash.get("unit") != "USD":
        return
    observations = {}
    flow = (metrics.get("operating_cash_flow_ltm") or {}).get("components", {}).get("current_ytd")
    flow = flow or metrics.get("operating_cash_flow") or {}
    income_attribution = [
        _fact_payload(fact)
        for fact in _candidate_facts(
            companyfacts,
            (
                "NetIncomeLossAttributableToNoncontrollingInterest",
                "ComprehensiveIncomeNetOfTaxAttributableToNoncontrollingInterest",
            ),
        )
        if flow.get("unit") == "USD"
        and fact.get("unit") == "USD"
        and fact.get("accn") == flow.get("accession") == cash.get("accession")
        and fact.get("end") == flow.get("end") == end.isoformat()
        and fact.get("start")
        and str(flow.get("start") or "") <= str(fact["start"]) < str(fact["end"])
        and (filed := _parse_date(fact.get("filed"))) is not None
        and filed <= as_of.date()
        and Decimal(str(fact["val"])).is_finite()
        and Decimal(str(fact["val"])) != 0
    ]
    current_period_reconciled = True
    for name, concept in _NONCONTROLLING_CONCEPTS:
        eligible = [
            fact
            for fact in _candidate_facts(companyfacts, (concept,))
            if fact.get("unit") == "USD"
            and fact.get("end") == end.isoformat()
            and not fact.get("start")
            and (filed := _parse_date(fact.get("filed"))) is not None
            and filed <= as_of.date()
            and Decimal(str(fact["val"])).is_finite()
        ]
        if eligible:
            observations[name] = _fact_payload(max(eligible, key=lambda fact: fact["filed"]))
        else:
            historical = _latest_point_in_time(companyfacts, (concept,), as_of)
            if (
                historical
                and historical.get("unit") == "USD"
                and not historical.get("start")
                and str(historical.get("end") or "") < end.isoformat()
                and Decimal(str(historical["val"])).is_finite()
                and Decimal(str(historical["val"])) != 0
            ):
                observations[name] = _fact_payload(historical)
                current_period_reconciled = False
    if observations or income_attribution:
        metrics["noncontrolling_ownership"] = {
            "status": "reported_interests"
            if income_attribution
            or any(Decimal(item["value"]) != 0 for item in observations.values())
            else "explicit_zero_observations",
            "issuer_cik": str(companyfacts["cik"]).zfill(10),
            "period_end": end.isoformat(),
            "currency": "USD",
            "observations": observations,
            "income_attribution_observations": income_attribution,
            "treatment": "book_equity_observations_not_market_value_or_cash_flow_deductions",
            **(
                {
                    "current_period_reconciled": False,
                    "reason": "historical_interests_require_current_ownership_reconciliation",
                }
                if not current_period_reconciled
                else {}
            ),
        }
        if income_attribution:
            metrics["noncontrolling_ownership"].update(
                current_period_reconciled=False,
                reason="current_nonzero_noncontrolling_income_requires_ownership_attribution_reconciliation",
                treatment="outside_income_attribution_not_a_cash_or_capital_claim_adjustment",
            )
            return
        if current_period_reconciled or any(
            item.get("end") == end.isoformat() and Decimal(item["value"]) != 0
            for item in observations.values()
        ):
            return
        # Omission alone is not nil ownership. A current consolidated balance-sheet
        # identity can retire historical observations while preserving their history.
        for raw in primary_documents:
            if raw.published_at > as_of or not authenticated_primary_document(
                raw, companyfacts, accession=str(cash.get("accession")), form=cash.get("form")
            ):
                continue
            soup = parse_primary(raw.raw_bytes)
            contexts, units = primary_contexts_and_units(soup)
            read = partial(
                inline_primary_values,
                period_end=end.isoformat(),
                issuer_cik=str(companyfacts["cik"]).zfill(10),
                contexts=contexts,
                units=units,
                require_aggregate_context=True,
            )
            statement = _primary_liability_rows(soup, read)
            if statement is None:
                continue
            values = read(statement[0])
            values.setdefault("Liabilities", {statement[2]})
            if "StockholdersEquity" not in values:
                # An aggregate equity tag is parent equity only when every displayed
                # equity component is a known parent-common claim and crossfoots.
                parent_components = {
                    "CommonStockValue",
                    "CommonStockValueOutstanding",
                    "AdditionalPaidInCapital",
                    "AdditionalPaidInCapitalCommonStock",
                    "RetainedEarningsAccumulatedDeficit",
                    "AccumulatedOtherComprehensiveIncomeLossNetOfTax",
                    "TreasuryStockValue",
                    "TreasuryStockCommonValue",
                }
                components: dict[str, Decimal] = {}
                in_equity = False
                for row in statement[0].find_all("tr"):
                    row_amounts = read(row)
                    text = " ".join(row.stripped_strings)
                    if (
                        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"
                        in row_amounts
                    ):
                        break
                    if not in_equity:
                        in_equity = "Liabilities" in row_amounts or (
                            not row_amounts
                            and re.search(r"\bequity\b", text, re.I) is not None
                            and re.search(r"liabilities", text, re.I) is None
                        )
                        continue
                    row_amounts.pop("CommonStockParOrStatedValuePerShare", None)
                    if not row_amounts:
                        continue
                    if (
                        len(row_amounts) != 1
                        or not row_amounts.keys() <= parent_components
                        or len(next(iter(row_amounts.values()))) != 1
                    ):
                        components = {}
                        break
                    concept, component_values = next(iter(row_amounts.items()))
                    if concept in components:
                        components = {}
                        break
                    amount = next(iter(component_values))
                    components[concept] = (
                        -abs(amount) if concept.startswith("TreasuryStock") else amount
                    )
                aggregate = values.get(
                    "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest", set()
                )
                if (
                    components
                    and len(aggregate) == 1
                    and sum(components.values(), Decimal(0)) == next(iter(aggregate))
                ):
                    values["StockholdersEquity"] = aggregate
            keys = (
                "Assets",
                "Liabilities",
                "StockholdersEquity",
                "LiabilitiesAndStockholdersEquity",
            )
            if any(len(values.get(key, set())) != 1 for key in keys) or any(
                value != 0
                for _, concept in _NONCONTROLLING_CONCEPTS
                for value in values.get(concept, set())
            ):
                continue
            amounts = {key: next(iter(values[key])) for key in keys}
            # Parent mezzanine equity (redeemable preferred) sits between liabilities and
            # equity; a temporary-equity total that may include outside owners never counts.
            parent_temporary = values.get(
                "TemporaryEquityCarryingAmountAttributableToParent", set()
            ) or statement_class_values(
                statement[0],
                "us-gaap:TemporaryEquityCarryingAmountAttributableToParent",
                end.isoformat(),
                str(companyfacts["cik"]).zfill(10),
            )
            if len(parent_temporary) > 1 or values.get(
                "TemporaryEquityCarryingAmountIncludingPortionAttributableToNoncontrollingInterests"
            ):
                continue
            if parent_temporary:
                amounts["TemporaryEquityCarryingAmountAttributableToParent"] = next(
                    iter(parent_temporary)
                )
            if (
                amounts["Assets"] != amounts["LiabilitiesAndStockholdersEquity"]
                or amounts["Assets"]
                != amounts["Liabilities"]
                + amounts.get("TemporaryEquityCarryingAmountAttributableToParent", Decimal(0))
                + amounts["StockholdersEquity"]
            ):
                continue
            metrics["noncontrolling_ownership"].update(
                status="current_parent_equity_reconciled",
                current_period_reconciled=True,
                reason="current_assets_equal_liabilities_plus_parent_equity",
                primary_reconciliation=primary_proof(raw)
                | {
                    "period_end": end.isoformat(),
                    "currency": "USD",
                    "balance_sheet_identity": {key: str(value) for key, value in amounts.items()},
                    "historical_observations_retained": True,
                },
            )
            return


def _reconcile_finance_lease_claims(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    primary_documents: Iterable[RawDocument],
) -> None:
    """Close positively disclosed current finance-lease claims without adding operating leases."""

    cash = metrics.get("cash", {})
    end = str(cash.get("end") or "")
    observations = {
        key: fact
        for key, concept in (
            ("total", "FinanceLeaseLiability"),
            ("current", "FinanceLeaseLiabilityCurrent"),
            ("noncurrent", "FinanceLeaseLiabilityNoncurrent"),
        )
        if (fact := _latest_point_in_time(companyfacts, (concept,), as_of)) is not None
        and fact.get("end") == end
    }
    if not any(Decimal(str(fact["val"])) > 0 for fact in observations.values()):
        return
    coverage = {
        "status": "primary_reconciliation_required",
        "reason": "current_finance_lease_claim_not_proven_in_debt_or_nonoverlapping",
        "period_end": end,
        "observations": {key: _fact_payload(fact) for key, fact in observations.items()},
    }
    metrics["finance_lease_claim_coverage"] = coverage
    debt = metrics.get("debt_total")
    if not debt or debt.get("end") != end:
        return

    def concepts(item: dict[str, Any]) -> set[str]:
        return {str(item.get("concept", ""))} | {
            name for child in item.get("components", {}).values() for name in concepts(child)
        }

    if (metrics.get("debt_balance_sheet_coverage") or {}).get(
        "status"
    ) == "current_borrowing_reconciliation_required":
        coverage["reason"] = "known_current_borrowing_not_proven_in_primary_debt_components"
        return

    debt_concepts = concepts(debt)

    def contains_component(concept: str, value: Decimal, item: dict[str, Any] = debt) -> bool:
        return (
            item.get("concept") == concept
            and Decimal(str(item.get("value", "NaN"))) == value
            and item.get("end") == end
        ) or any(
            contains_component(concept, value, child)
            for child in item.get("components", {}).values()
        )

    inclusive_totals = {
        "DebtAndCapitalLeaseObligations",
        "PrimaryReconciledDebtIncludingFinanceLeaseLiabilities",
        "LongTermDebtAndFinanceLeaseObligationsIncludingCurrentMaturities",
        "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
    }
    if (
        all(
            fact.get("unit") == "USD"
            and fact.get("accn") == debt.get("accession")
            and contains_component(fact["concept"], Decimal(str(fact["val"])))
            for fact in observations.values()
        )
        and (
            len(observations) >= 2
            or debt.get("calculation") == "sum_nonoverlapping_balance_sheet_debt_rows"
        )
        or debt_concepts & inclusive_totals
        or (
            debt_concepts
            & {
                "LongTermDebtAndFinanceLeaseObligationsCurrent",
                "LongTermDebtAndCapitalLeaseObligationsCurrent",
            }
            and debt_concepts
            & {
                "LongTermDebtAndFinanceLeaseObligationsNoncurrent",
                "LongTermDebtAndCapitalLeaseObligationsNoncurrent",
                "LongTermDebtAndFinanceLeaseObligations",
                "LongTermDebtAndCapitalLeaseObligations",
            }
        )
    ):
        coverage.update(
            status="included_in_debt", reason="explicit_debt_concept_includes_finance_leases"
        )
        return
    parts = {key: observations.get(key) for key in ("current", "noncurrent")}
    current, noncurrent = parts["current"], parts["noncurrent"]
    values = {key: Decimal(str(fact["val"])) for key, fact in observations.items()}
    total = (
        values["current"] + values["noncurrent"] if current and noncurrent else values.get("total")
    )
    if total is None:
        return
    if (
        any(not value.is_finite() or value < 0 for value in values.values())
        or ("total" in values and values["total"] != total)
        or any(
            fact.get("unit") != "USD" or fact.get("accn") != debt.get("accession")
            for fact in observations.values()
        )
    ):
        return
    for raw in primary_documents:
        declared = (raw.provider_metadata.get("_contextual_normalization_proof") or {}).get(
            "raw_sha256"
        )
        if (
            raw.published_at > as_of
            or not authenticated_primary_document(
                raw,
                companyfacts,
                accession=str(debt["accession"]),
                form=str(cash.get("form") or ""),
            )
            or raw.provider_metadata.get("header_accepted_at") != raw.published_at.isoformat()
            or raw.provider_metadata.get("public_available_at", raw.published_at.isoformat())
            != raw.published_at.isoformat()
            or (declared is not None and declared != sha256(raw.raw_bytes).hexdigest())
        ):
            continue
        soup = parse_primary(raw.raw_bytes)
        contexts, units = primary_contexts_and_units(soup)
        row_values = partial(
            inline_primary_values,
            period_end=end,
            issuer_cik=str(companyfacts["cik"]).zfill(10),
            contexts=contexts,
            units=units,
            require_aggregate_context=True,
        )
        statement = _primary_liability_rows(soup, row_values)
        source_values = row_values(soup)
        if any(
            len(source_values.get(fact["concept"], set())) > 1 for fact in observations.values()
        ):
            continue
        # A source-reported total needs no fictional current/noncurrent split.
        # Accept only a carrying-value identity tied to the same current lease fact.
        inclusion_proof: dict[str, Any] | None = None
        if statement is not None:
            lease_rows = [
                row for row in statement[1] if re.search(r"finance leases?", row[0], re.I)
            ]
            borrowing_rows = [
                row for row in statement[1] if _is_primary_borrowing_row(row[0], row[1])
            ]
            if (
                lease_rows
                and row_values(soup).get("FinanceLeaseLiability") == {total}
                and sum((row[2] for row in lease_rows), Decimal(0)) == total
                and sum((row[2] for row in borrowing_rows), Decimal(0))
                == Decimal(str(debt["value"]))
            ):
                inclusion_proof = {
                    "identity": "finance_lease_total_equals_source_borrowing_components",
                    "lease_total": str(total),
                }
        for table in soup.find_all("table"):
            table_values = row_values(table)
            if table_values.get("FinanceLeaseLiability") != {total}:
                continue
            gross = set().union(*(table_values.get(key, set()) for key in inclusive_totals))
            fees = set().union(
                *(
                    table_values.get(key, set())
                    for key in (
                        "DeferredFinanceCostsNet",
                        "DeferredFinanceCostsNoncurrentNet",
                        "DebtInstrumentUnamortizedDiscountPremiumAndDebtIssuanceCostsNet",
                    )
                )
            )
            if len(gross) == 1 and (
                Decimal(str(debt["value"])) == next(iter(gross))
                or (
                    len(fees) == 1
                    and Decimal(str(debt["value"])) == next(iter(gross)) - next(iter(fees))
                )
            ):
                inclusion_proof = {
                    "identity": "inclusive_gross_less_reported_financing_costs",
                    "gross": str(next(iter(gross))),
                    "financing_costs": [str(v) for v in fees],
                }
                break
        if inclusion_proof is None:
            for paragraph in soup.find_all(["p", "div"]):
                text = " ".join(paragraph.stripped_strings)
                if len(text) > 1200 or not re.search(
                    r"excludes? finance lease obligations", text, re.I
                ):
                    continue
                footnote = row_values(paragraph)
                short = footnote.get("ShortTermBorrowings", set())
                if footnote.get("FinanceLeaseLiability") != {total} or len(short) != 1:
                    continue
                for table in soup.find_all("table"):
                    carrying = row_values(table).get("LongTermDebt", set())
                    if (
                        len(carrying) == 1
                        and "carrying" in table.get_text().casefold()
                        and next(iter(carrying)) + total + next(iter(short))
                        == Decimal(str(debt["value"]))
                    ):
                        inclusion_proof = {
                            "identity": "carrying_excluding_leases_and_short_plus_both",
                            "carrying": str(next(iter(carrying))),
                            "short_borrowings": str(next(iter(short))),
                            "source_text": text,
                        }
                        break
        if inclusion_proof is not None:
            coverage.update(
                status="included_in_debt",
                reason="primary_debt_note_exact_carrying_crossfoot",
                finance_lease_liability=str(total),
                primary_reconciliation=primary_proof(raw)
                | {"period_end": end, "currency": "USD", "identity": inclusion_proof},
            )
            return
        if current is None or noncurrent is None:
            continue
        liability_rows = statement[1] if statement else []
        borrowing_rows = [
            row for row in liability_rows if _is_primary_borrowing_row(row[0], row[1])
        ]
        borrowing_total = sum((row[2] for row in borrowing_rows), Decimal(0))
        proof_rows = {}
        included = set()
        for key, fact in (("current", current), ("noncurrent", noncurrent)):
            if contains_component(fact["concept"], values[key]):
                included.add(key)
                proof_rows[key] = {
                    "concept": fact["concept"],
                    "value": str(values[key]),
                    "included_in_borrowings": True,
                    "balance_sheet_location": "separately reconciled debt component",
                }
                continue
            if statement:
                for parent in liability_rows:
                    note_parts = _primary_liability_note_rows(
                        soup, statement[0], parent, row_values
                    )
                    if not any(c == fact["concept"] and v == values[key] for _, c, v in note_parts):
                        continue
                    if contains_component(parent[1], parent[2]):
                        included.add(key)
                    elif parent in borrowing_rows:
                        continue
                    proof_rows[key] = {
                        "concept": fact["concept"],
                        "value": str(values[key]),
                        "included_in_borrowings": key in included,
                        "balance_sheet_location": parent[0],
                        "parent_concept": parent[1],
                        "parent_value": str(parent[2]),
                    }
            if key in proof_rows:
                continue
            for paragraph in soup.find_all(["p", "div"]):
                text = " ".join(paragraph.stripped_strings)
                if len(text) > 1500:
                    continue
                pattern = (
                    r"short-term operating and finance lease liabilities are included in ([^;.]+)"
                    if key == "current"
                    else (
                        r"long-term operating and finance lease liabilities are included in "
                        r"operating lease liabilities and ([^,;]+), respectively"
                    )
                )
                match = re.search(pattern, text, re.I)
                if match is None:
                    continue
                parents = [
                    parent
                    for parent in liability_rows
                    if parent[0].casefold() == match.group(1).strip().casefold()
                ]
                if (
                    len(parents) == 1
                    and parents[0] not in borrowing_rows
                    and row_values(soup).get(fact["concept"]) == {values[key]}
                ):
                    proof_rows[key] = {
                        "concept": fact["concept"],
                        "value": str(values[key]),
                        "balance_sheet_location": parents[0][0],
                        "source_text": text,
                        "included_in_borrowings": False,
                    }
                    break
            if key in proof_rows:
                continue
            for row in soup.find_all("tr"):
                if row_values(row).get(fact["concept"]) != {values[key]}:
                    continue
                cells = [
                    cell
                    for cell in row.find_all("td", recursive=False)
                    if cell.get_text(strip=True)
                ]
                if not cells:
                    continue
                text = " ".join(row.stripped_strings)
                named_location = re.search(r'classified within [“"]([^”"]+)[”"]', text, re.I)
                location = (
                    named_location.group(1)
                    if named_location
                    else " ".join(cells[1].stripped_strings)
                    if len(cells) >= 3
                    else ""
                )

                def location_key(label: str, part: str = key) -> str:
                    # "Net" describes the carrying amount, not a different debt location.
                    label = re.sub(r",?\s+net$", "", label.casefold())
                    return re.sub(r"\bcurrent\s+", "", label) if part == "current" else label

                locations = [location] + [" ".join(cell.stripped_strings) for cell in cells]
                parents = [
                    parent
                    for parent in liability_rows
                    if any(location_key(parent[0]) == location_key(label) for label in locations)
                ]
                if parents:
                    parent = parents[0]
                    location = parent[0]
                    if parent in borrowing_rows:
                        # The reported total must reconcile to these borrowing parents;
                        # otherwise the location alone cannot prove the total includes it.
                        if Decimal(str(debt["value"])) != borrowing_total:
                            continue
                        included.add(key)
                elif not re.fullmatch(
                    r"other current liabilities"
                    if key == "current"
                    else r"other long[- ]term liabilities",
                    location,
                    re.I,
                ):
                    continue
                proof_rows[key] = {
                    "row_text": text,
                    "concept": fact["concept"],
                    "value": str(values[key]),
                    "balance_sheet_location": location,
                    "included_in_borrowings": key in included,
                }
        if len(proof_rows) != 2:
            continue
        proof = primary_proof(raw) | {"period_end": end, "currency": "USD", "rows": proof_rows}
        lease = _fact_payload(current) | {
            "value": str(total),
            "concept": "FinanceLeaseLiability",
            "form": "calculated",
            "calculation": "current_plus_noncurrent_finance_lease_liability",
            "components": {
                "current": _fact_payload(current),
                "noncurrent": _fact_payload(noncurrent),
            },
            "primary_reconciliation": proof,
        }
        additional = sum(
            (values[key] for key in ("current", "noncurrent") if key not in included), Decimal(0)
        )
        if not additional:
            coverage.update(
                status="included_in_debt",
                reason="primary_borrowing_locations_prove_inclusion",
                finance_lease_liability=str(total),
                primary_reconciliation=proof,
            )
            return
        lease["value"] = str(additional)
        lease["components"] = {
            key: value for key, value in lease["components"].items() if key not in included
        }
        metrics["debt_total"] = debt | {
            "value": str(Decimal(str(debt["value"])) + additional),
            "concept": "PrimaryReconciledDebtIncludingFinanceLeaseLiabilities",
            "form": "calculated",
            "calculation": "borrowings_plus_separately_reported_finance_leases",
            "debt_basis": "reported_borrowings_plus_finance_lease_liability",
            "components": {"borrowings": debt, "finance_lease": lease},
            "primary_reconciliation": proof,
        }
        coverage.update(
            status="added_to_debt",
            reason="primary_liability_locations_prove_nonoverlap",
            finance_lease_liability=str(total),
            primary_reconciliation=proof,
        )
        return


def _current_mixed_lease_claim_review(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    documents: Iterable[RawDocument],
) -> None:
    """Disclose a current mixed claim whose prior finance component is not a current estimate."""

    cash = metrics.get("cash") or {}
    annual = _latest_point_in_time(
        companyfacts, XBRL_METRICS["operating_cash_flow"], as_of, annual=True
    )
    if not documents or not annual or annual["end"] >= str(cash.get("end") or ""):
        return
    if (metrics.get("finance_lease_claim_coverage") or {}).get("status") in {
        "included_in_debt",
        "added_to_debt",
    }:
        return
    observations = {
        key: fact
        for key, concept in (
            ("total", "FinanceLeaseLiability"),
            ("current", "FinanceLeaseLiabilityCurrent"),
            ("noncurrent", "FinanceLeaseLiabilityNoncurrent"),
        )
        if (
            fact := _same_source_fact(
                companyfacts, concept, accession=annual["accn"], end=annual["end"]
            )
        )
        is not None
    }
    if not any(Decimal(str(fact["val"])) > 0 for fact in observations.values()):
        return
    issuer = str(companyfacts.get("cik") or "").zfill(10)
    sources = {}
    for name, period in (("current", cash), ("annual", _fact_payload(annual))):
        for raw in documents:
            if raw.published_at > as_of or not authenticated_primary_document(
                raw,
                companyfacts,
                accession=str(period.get("accession") or ""),
                form=str(period.get("form") or ""),
            ):
                continue
            soup = parse_primary(raw.raw_bytes)
            contexts, units = primary_contexts_and_units(soup)
            row_values = partial(
                inline_primary_values,
                period_end=period["end"],
                issuer_cik=issuer,
                contexts=contexts,
                units=units,
                require_aggregate_context=True,
            )
            statement = _primary_liability_rows(soup, row_values)
            if statement is not None:
                sources[name] = (raw, soup, row_values, statement)
                break
    if sources.keys() != {"current", "annual"}:
        return
    current_raw, current_soup, current_values, (_, current_rows, _) = sources["current"]
    annual_raw, annual_soup, annual_values, (_, annual_rows, _) = sources["annual"]
    observations = {
        key: fact
        for key, fact in observations.items()
        if annual_values(annual_soup).get(fact["concept"]) == {Decimal(str(fact["val"]))}
    }
    mixed = []
    for label, concept, value in current_rows:
        if (
            value <= 0
            or _is_primary_borrowing_row(label, concept)
            or not re.search(r"(?:long.term|noncurrent).*lease.*liabilit", label, re.I)
            or concept.startswith(("OperatingLease", "FinanceLease"))
        ):
            continue
        old = next((row for row in annual_rows if row[1] == concept), None)
        if old is None:
            continue
        # Exact same noncurrent parent: operating plus financing must crossfoot.
        finance, operating = "FinanceLeaseLiabilityNoncurrent", "OperatingLeaseLiabilityNoncurrent"
        fact = observations.get("noncurrent")
        if fact is None or Decimal(str(fact["val"])) <= 0:
            continue
        finance_value = Decimal(str(fact["val"]))
        if not any(
            annual_values(table).get(finance) == {finance_value}
            and annual_values(table).get(operating) == {old[2] - finance_value}
            and all(
                any(
                    old[0].casefold() in " ".join(row.stripped_strings).casefold()
                    and key in annual_values(row)
                    for row in table.find_all("tr")
                )
                for key in (finance, operating)
            )
            for table in annual_soup.find_all("table")
        ):
            continue
        if any(
            current_values(table).get(operating) == {value}
            and current_values(table).get(finance, {Decimal(0)}) == {Decimal(0)}
            and any(
                label.casefold() in " ".join(row.stripped_strings).casefold()
                and current_values(row).get(operating) == {value}
                for row in table.find_all("tr")
            )
            for table in current_soup.find_all("table")
        ):
            continue
        mixed.append(
            {
                "label": label,
                "concept": concept,
                "value": str(value),
                "primary_reconciliation": primary_proof(current_raw),
                "historical_parent_value": str(old[2]),
                "historical_operating_component": str(old[2] - finance_value),
                "historical_finance_component": str(finance_value),
            }
        )
    if mixed:
        metrics["current_financing_claim_review"] = {
            "status": "current_lease_split_unreconciled",
            "period_end": cash["end"],
            "currency": "USD",
            "current_mixed_lease_liabilities": mixed,
            "historical_finance_lease_observations": {
                key: _fact_payload(fact) for key, fact in observations.items()
            },
            "historical_primary_reconciliation": primary_proof(annual_raw),
            "treatment": "historical_finance_lease_amounts_are_not_current_claim_estimates",
        }
