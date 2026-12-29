"""Cash-flow metrics: capex, cash components, flow aliases and customer advances."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from hashlib import sha256
from typing import Any

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.facts import (
    CAPEX_COMPONENT_KEYS,
    XBRL_METRICS,
    _candidate_facts,
    _fact_payload,
    _latest_ltm_fact,
    _latest_point_in_time,
)
from quant_research.processing.companyfacts.investing import (
    _primary_investing_section,
    _rental_capex_rows_are_disjoint,
    primary_investing_row_classification,
    primary_operating_deposit_review,
)
from quant_research.processing.companyfacts.tables import (
    _primary_table_row,
    _statement_cell_position,
)
from quant_research.processing.financial_metric_payload import (
    INCLUSIVE_EQUITY_SBC_CONCEPT,
    INCLUSIVE_EQUITY_SBC_LABEL,
    INCLUSIVE_EQUITY_SBC_TREATMENT,
)
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    inline_primary_values,
    parse_primary,
    primary_contexts_and_units,
    primary_duration_rows,
    primary_earnings_namespace,
    primary_proof,
    primary_signed_row,
)

PRIMARY_CASH_COMPONENTS_CONTRACT = "sec-primary-cash-components.v2"
PRIMARY_ECONOMIC_SBC_CONTRACT = "sec-primary-economic-sbc.v1"
PRIMARY_ZERO_CASH_INTEREST_CONTRACT = "sec-primary-zero-paid-interest.v1"


def _aggregate_capital_expenditure(
    metrics: dict[str, Any], *, suffix: str = ""
) -> dict[str, Any] | None:
    """Build economic capex from separately tagged tangible and intangible investment."""

    if (metrics.get("capital_expenditure_total_coverage") or {}).get("status") == "partial":
        return None
    components = {
        key: metrics[f"{key}{suffix}"]
        for key in CAPEX_COMPONENT_KEYS
        if isinstance(metrics.get(f"{key}{suffix}"), dict)
    }
    rental = components.get("capital_expenditure_rental_equipment")
    ppe = components.get("capital_expenditure_ppe")
    if rental is not None and ppe is not None:
        rental_periods = rental.get("components", {"annual": rental})
        ppe_periods = ppe.get("components", {"annual": ppe})
        disjoint = set(rental_periods) == set(ppe_periods)
        for role, period in rental_periods.items():
            if not disjoint or Decimal(period["value"]) <= 0:
                continue
            pair = (period, ppe_periods[role])
            proofs = [operand.get("primary_reconciliation") or {} for operand in pair]
            section = proofs[0].get("investing_section")
            disjoint = bool(
                isinstance(section, dict)
                and section == proofs[1].get("investing_section")
                and all(
                    operand.get(key) == pair[0].get(key)
                    for operand in pair
                    for key in ("unit", "start", "end", "accession")
                )
                and _rental_capex_rows_are_disjoint(section["investing_rows"])
                and all(proof.get("source_row") in section["investing_rows"] for proof in proofs)
            )
        if not disjoint:
            metrics["capital_expenditure_total_coverage"] = {
                "status": "partial",
                "reason": "rental_and_non_rental_capex_overlap_unreconciled",
            }
            return None
    reported_total = metrics.get(f"capital_expenditure_reported_total{suffix}")
    if not components and not isinstance(reported_total, dict):
        return None
    software = components.get("capital_expenditure_software", {})
    development = components.get("capital_expenditure_software_development")
    if (
        software.get("concept") in {"PaymentsForSoftware", "LTM(PaymentsForSoftware)"}
        and development is not None
    ):
        if any(software.get(key) != development.get(key) for key in ("unit", "start", "end")):
            return None
        # PaymentsForSoftware includes acquired and internally developed software;
        # its separately tagged child is not an additional cash outflow.
        del components["capital_expenditure_software_development"]
    if isinstance(reported_total, dict):
        if components and (
            any(
                any(item.get(key) != reported_total.get(key) for key in ("unit", "start", "end"))
                for item in components.values()
            )
            or sum((Decimal(str(item["value"])) for item in components.values()), Decimal(0))
            != Decimal(str(reported_total["value"]))
        ):
            metrics["capital_expenditure_total_coverage"] = {
                "status": "partial",
                "reason": "reported_total_and_separate_capex_components_unreconciled",
            }
            return None
        return reported_total | {
            "components": {"capital_expenditure_reported_total": reported_total},
            "coverage": {
                "included": ["capital_expenditure_reported_total"],
                "status": "broader_economic_capex",
            },
        }
    units = {str(item.get("unit")) for item in components.values() if item.get("unit")}
    ends = {str(item.get("end")) for item in components.values() if item.get("end")}
    starts = {str(item.get("start")) for item in components.values() if item.get("start")}
    if len(units) != 1 or len(ends) != 1 or len(starts) > 1:
        return None
    value = sum((Decimal(str(item["value"])) for item in components.values()), Decimal("0"))
    latest = max(components.values(), key=lambda item: str(item.get("filed") or ""))
    return {
        "value": str(value),
        "unit": next(iter(units)),
        "concept": "LTM(EconomicCapitalExpenditure)" if suffix else "EconomicCapitalExpenditure",
        "form": "calculated",
        "fiscal_period": "LTM" if suffix else latest.get("fiscal_period"),
        "start": min(
            (str(item["start"]) for item in components.values() if item.get("start")),
            default=None,
        ),
        "end": next(iter(ends)),
        "filed": latest.get("filed"),
        "accession": latest.get("accession"),
        "frame": None,
        "calculation": "sum_recognized_economic_capex_components",
        "components": components,
        "coverage": {
            "included": list(components),
            "status": (
                "broader_economic_capex"
                if len(components) > 1
                else "ppe_only"
                if "capital_expenditure_ppe" in components
                else "partial"
            ),
        },
    }


def _ytd_pair(metrics: dict[str, Any], metric: str) -> tuple[Decimal, Decimal] | None:
    item = metrics.get(f"{metric}_ltm")
    components = item.get("components", {}) if isinstance(item, dict) else {}
    current = components.get("current_ytd")
    prior = components.get("prior_ytd")
    if not isinstance(current, dict) or not isinstance(prior, dict):
        return None
    try:
        return Decimal(str(current["value"])), Decimal(str(prior["value"]))
    except (InvalidOperation, KeyError):
        return None


def _cash_flow_quality(metrics: dict[str, Any]) -> dict[str, Any]:
    """Flag when trailing CFO is unsuitable as a normalized valuation denominator."""

    reasons: list[str] = []
    if metrics.get("operating_customer_deposit_funding_review", {}).get("status") == (
        "normalization_required"
    ):
        reasons.append("operating_customer_deposit_refund_reconciliation_required")
    funding_coverage = metrics.get("customer_cash_advance_funding_coverage", {})
    if funding_coverage.get("status") == "partial":
        reasons.append("customer_cash_advance_funding_period_reconciliation_required")
    if metrics.get("nonrecurring_operating_cash_receipts_coverage", {}).get("status") == "partial":
        reasons.append("nonrecurring_operating_cash_receipt_reconciliation_required")
    ocf = _ytd_pair(metrics, "operating_cash_flow")
    earnings = _ytd_pair(metrics, "net_income")
    taxes = _ytd_pair(metrics, "income_taxes_paid")
    if ocf and earnings:
        ocf_change = ocf[0] - ocf[1]
        earnings_change = earnings[0] - earnings[1]
        material_ocf_change = abs(ocf_change) >= max(abs(ocf[1]) * Decimal("0.10"), Decimal("1"))
        if material_ocf_change and ocf_change > 0 > earnings_change:
            reasons.append("ocf_improved_while_net_income_declined")
    if ocf and taxes:
        ocf_improvement = ocf[0] - ocf[1]
        tax_reduction = taxes[1] - taxes[0]
        if ocf_improvement > 0 and tax_reduction > 0 and tax_reduction >= ocf_improvement / 2:
            reasons.append("lower_cash_tax_payments_materially_support_ocf_improvement")
    status = (
        "normalization_required" if reasons else "supported" if ocf and earnings else "not_assessed"
    )
    return {
        "status": status,
        "reasons": reasons,
        "ytd_comparisons": {
            "operating_cash_flow": [str(value) for value in ocf] if ocf else None,
            "net_income": [str(value) for value in earnings] if earnings else None,
            "income_taxes_paid": [str(value) for value in taxes] if taxes else None,
        },
    }


def _primary_component_cash_coverage(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    documents: Iterable[RawDocument],
) -> None:
    """Bind complete cash components and separately capitalized compensation to source."""

    issuer = str(companyfacts.get("cik") or "").zfill(10)
    capitalized_concept = XBRL_METRICS["stock_based_compensation_capitalized"][0]
    selected_periods = [
        period
        for suffix in ("", "_ltm")
        for period in (
            (metrics.get("operating_cash_flow" + suffix) or {}).get("components", {}).values()
            if suffix
            else [metrics.get("operating_cash_flow") or {}]
        )
    ]
    has_capitalized_signal = any(
        (fact.get("accn"), fact.get("start"), fact.get("end"), fact.get("unit"))
        == (period.get("accession"), period.get("start"), period.get("end"), "USD")
        for fact in _candidate_facts(companyfacts, (capitalized_concept,))
        for period in selected_periods
    )
    documents = tuple(documents)
    has_raw_signal = any(
        capitalized_concept.encode() in raw.raw_bytes
        or b"Capitalized in intangible assets" in raw.raw_bytes
        or b"client deposits" in raw.raw_bytes.lower()
        or b"customer deposits" in raw.raw_bytes.lower()
        for raw in documents
    )
    has_zero_interest = any(
        Decimal(str((metrics.get("interest_paid" + suffix) or {}).get("value", "NaN"))) == 0
        for suffix in ("", "_ltm")
    )
    if (
        not has_capitalized_signal
        and not has_raw_signal
        and not has_zero_interest
        and not any(
            "investing_section" in (period.get("primary_reconciliation") or {})
            for key in CAPEX_COMPONENT_KEYS
            for suffix in ("", "_ltm")
            for period in (
                (metrics.get(key + suffix) or {}).get("components", {}).values()
                if suffix
                else [metrics.get(key) or {}]
            )
        )
        and not any(
            set((metrics.get("capital_expenditure" + suffix) or {}).get("components", {}))
            == {"capital_expenditure_ppe", "capital_expenditure_software"}
            for suffix in ("", "_ltm")
        )
    ):
        return
    sources = {}
    for raw in documents:
        if raw.provider_id not in {period.get("accession") for period in selected_periods}:
            continue
        form = str(raw.provider_metadata.get("form") or "")
        declared = (raw.provider_metadata.get("_contextual_normalization_proof") or {}).get(
            "raw_sha256"
        )
        if (
            raw.published_at > as_of
            or form not in {"10-K", "10-Q"}
            or not authenticated_primary_document(
                raw, companyfacts, accession=raw.provider_id, form=form
            )
            or raw.provider_metadata.get("header_accepted_at") != raw.published_at.isoformat()
            or raw.provider_metadata.get("public_available_at", raw.published_at.isoformat())
            != raw.published_at.isoformat()
            or (declared is not None and declared != sha256(raw.raw_bytes).hexdigest())
        ):
            continue
        sources[raw.provider_id] = (raw, parse_primary(raw.raw_bytes))
    for suffix in ("", "_ltm"):
        operating = metrics.get("operating_cash_flow" + suffix) or {}
        periods = operating.get("components") if suffix else {"annual": operating}
        if not isinstance(periods, dict) or not periods:
            continue
        capex = metrics.get("capital_expenditure" + suffix) or {}
        components = capex.get("components", {})
        cash_proofs, compensation_proofs, zero_proofs, inclusive_proofs = {}, {}, {}, {}
        interest = metrics.get("interest_paid" + suffix) or {}
        zero_interest = Decimal(str(interest.get("value", "NaN"))) == 0
        interest_proofs = {}
        capitalized = metrics.get("stock_based_compensation_capitalized" + suffix)
        relevant_capitalized = any(
            (row.get("accn"), row.get("start"), row.get("end"), row.get("unit"))
            == (period.get("accession"), period.get("start"), period.get("end"), "USD")
            and Decimal(str(row.get("val"))) != 0
            for period in periods.values()
            for row in _candidate_facts(companyfacts, (capitalized_concept,))
        )
        period_sources = {}
        for name, period in periods.items():
            if (source := sources.get(period.get("accession"))) is None:
                continue
            raw, soup = source
            contexts, units = primary_duration_rows(soup, period, issuer)
            if contexts:
                period_sources[name] = (raw, soup, contexts, units)
                for note in soup.find_all("table"):
                    capitalized_row = _primary_table_row(note, "Capitalized in intangible assets")
                    if capitalized_row is None or not capitalized_row.find(
                        "ix:nonfraction", attrs={"contextref": set(contexts)}
                    ):
                        continue
                    amounts = inline_primary_values(
                        capitalized_row,
                        period_end="",
                        issuer_cik=issuer,
                        contexts=contexts,
                        units=units,
                        require_aggregate_context=True,
                    ).get(capitalized_concept, set())
                    relevant_capitalized |= amounts != {Decimal(0)}
        for name, period in periods.items():
            if name not in period_sources:
                continue
            raw, soup, contexts, units = period_sources[name]
            read = partial(primary_signed_row, issuer=issuer, contexts=contexts, units=units)
            tables = [
                table
                for table in soup.find_all("table")
                if table.find("table") is None
                and table.find(
                    "ix:nonfraction",
                    attrs={
                        "name": f"us-gaap:{period['concept']}",
                        "contextref": set(contexts),
                    },
                )
            ]
            if len(tables) != 1:
                continue
            table = tables[0]
            if period["end"] == max(item["end"] for item in selected_periods if item):
                anchor = table.find(
                    "ix:nonfraction",
                    attrs={
                        "name": f"us-gaap:{period['concept']}",
                        "contextref": set(contexts),
                    },
                )
                assert anchor is not None  # The unique table was selected by this exact anchor.
                row = read(anchor.find_parent("tr"), concept=period["concept"])
                if (
                    row is not None
                    and Decimal(row["value"]) == Decimal(period["value"])
                    and re.fullmatch(
                        r"https?://fasb\.org/us-gaap/\d{4}",
                        primary_earnings_namespace(anchor) or "",
                    )
                    and (review := primary_operating_deposit_review(soup, period)) is not None
                ):
                    metrics["operating_customer_deposit_funding_review"] = review | {
                        "accession": period["accession"],
                        "primary_reconciliation": primary_proof(raw),
                    }
            cash_rows = table.find_all("tr")
            labels = [
                " ".join(row.find_all("td", recursive=False)[0].stripped_strings).casefold()
                if row.find_all("td", recursive=False)
                else ""
                for row in cash_rows
            ]
            interest_period = interest.get("components", {}).get(name) if suffix else interest
            if (
                zero_interest
                and isinstance(interest_period, dict)
                and interest_period.get("unit") == "USD"
                and interest_period.get("concept") == "InterestPaid"
                and Decimal(str(interest_period.get("value", "NaN"))) == 0
                and all(
                    interest_period.get(key) == period.get(key)
                    for key in ("accession", "start", "end", "filed")
                )
            ):
                items = soup.find_all(
                    "ix:nonfraction",
                    attrs={"name": "us-gaap:InterestPaid", "contextref": set(contexts)},
                )
                if len(items) == 1 and items[0].find_parent("tr") is not None:
                    row = read(items[0].find_parent("tr"), concept="InterestPaid")
                    if (
                        row is not None
                        and row["source_text"] == "cash paid for interest"
                        and Decimal(row["value"]) == Decimal(row["cash_value"]) == 0
                    ):
                        interest_proofs[name] = period | {
                            "primary_reconciliation": primary_proof(raw),
                            "rows": {"interest_paid": row},
                        }
            component_periods = {
                key: (value.get("components", {}).get(name) if suffix else value)
                for key, value in components.items()
            }
            sections = [
                (value.get("primary_reconciliation") or {}).get("investing_section")
                for value in component_periods.values()
                if isinstance(value, dict)
            ]
            if sections and all(section == sections[0] for section in sections):
                section = sections[0]
                if isinstance(section, dict):
                    cash_components = {
                        row["classification"]: row
                        for row in section["investing_rows"]
                        if row["classification"] in components
                    }
                    if (
                        set(cash_components) == set(component_periods)
                        and not any(
                            row["classification"] == "unclassified"
                            for row in section["investing_rows"]
                        )
                        and all(
                            isinstance(component, dict)
                            and all(
                                component.get(key) == period.get(key)
                                for key in ("accession", "start", "end")
                            )
                            and Decimal(str(component["value"]))
                            == -Decimal(cash_components[key]["cash_value"])
                            for key, component in component_periods.items()
                        )
                    ):
                        cash_proofs[name] = (
                            period
                            | {
                                "primary_reconciliation": primary_proof(raw),
                                "rows": cash_components,
                            }
                            | section
                        )
            if not isinstance(capitalized, dict):
                continue
            expense = metrics.get("stock_based_compensation" + suffix) or {}
            expense_period = expense.get("components", {}).get(name) if suffix else expense
            capitalized_period = (
                capitalized.get("components", {}).get(name) if suffix else capitalized
            )
            if not isinstance(expense_period, dict) or not isinstance(capitalized_period, dict):
                continue
            observed_costs = inline_primary_values(
                soup,
                period_end="",
                issuer_cik=issuer,
                contexts=contexts,
                units=units,
                require_aggregate_context=True,
            ).get(capitalized_concept, set())
            if observed_costs != {Decimal(str(capitalized_period["value"]))}:
                relevant_capitalized = True
                continue
            expense_rows = [
                read(row, concept=str(expense_period["concept"]))
                for row, label in zip(cash_rows, labels, strict=True)
                if label in {"share-based compensation expense", "stock-based compensation"}
            ]
            inclusive_rows = [
                parsed
                for row in soup.find_all("tr")
                if (parsed := read(row, concept=INCLUSIVE_EQUITY_SBC_CONCEPT)) is not None
                and parsed["source_text"] == INCLUSIVE_EQUITY_SBC_LABEL
            ]
            if (
                len(expense_rows) == len(inclusive_rows) == 1
                and expense_rows[0] is not None
                and Decimal(expense_rows[0]["value"]) == Decimal(str(expense_period["value"]))
                and all(
                    Decimal(row["value"]) == Decimal(row["cash_value"]) >= 0
                    for row in (expense_rows[0], inclusive_rows[0])
                )
                and Decimal(inclusive_rows[0]["value"]) >= Decimal(expense_rows[0]["value"])
                and all(
                    all(value.get(key) == period.get(key) for key in ("accession", "start", "end"))
                    for value in (expense_period, capitalized_period)
                )
            ):
                inclusive_proofs[name] = period | {
                    "primary_reconciliation": primary_proof(raw),
                    "rows": {"expense": expense_rows[0], "inclusive": inclusive_rows[0]},
                }
            if observed_costs == {Decimal(0)}:
                zero_rows = [
                    read(item.find_parent("tr"), concept=capitalized_concept)
                    for item in soup.find_all(
                        "ix:nonfraction",
                        attrs={
                            "name": f"us-gaap:{capitalized_concept}",
                            "contextref": set(contexts),
                        },
                    )
                    if item.find_parent("tr") is not None
                ]
                if zero_rows and all(row is not None for row in zero_rows):
                    zero_proofs[name] = period | {
                        "primary_reconciliation": primary_proof(raw),
                        "rows": {"capitalized": zero_rows[0]},
                    }
                else:
                    relevant_capitalized = True
                continue
            relevant_capitalized = True
            expense_rows = [
                read(row, concept=str(expense_period["concept"]))
                for row, label in zip(cash_rows, labels, strict=True)
                if label == "share-based compensation expense"
            ]
            if len(expense_rows) != 1 or expense_rows[0] is None:
                continue
            note_matches = []
            for note in soup.find_all("table"):
                capitalized_row = _primary_table_row(note, "Capitalized in intangible assets")
                total_row = _primary_table_row(note, "Total")
                if capitalized_row is None or total_row is None:
                    continue
                cost = read(capitalized_row, concept=capitalized_concept)
                total = read(
                    total_row,
                    concept="SharebasedCompensationArrangementBySharebasedPaymentAwardCompensationCost1",
                )
                if cost is None or total is None:
                    continue
                reported = expense_rows[0]
                if (
                    Decimal(reported["value"]) == Decimal(str(expense_period["value"]))
                    and Decimal(cost["value"]) == Decimal(str(capitalized_period["value"]))
                    and all(
                        Decimal(row["value"]) == Decimal(row["cash_value"]) >= 0
                        for row in (reported, cost, total)
                    )
                    and Decimal(reported["value"]) + Decimal(cost["value"])
                    == Decimal(total["value"])
                    and all(
                        (value.get("accession"), value.get("start"), value.get("end"))
                        == (period["accession"], period["start"], period["end"])
                        for value in (expense_period, capitalized_period)
                    )
                ):
                    note_matches.append({"expense": reported, "capitalized": cost, "total": total})
            if len(note_matches) == 1:
                compensation_proofs[name] = period | {
                    "primary_reconciliation": primary_proof(raw),
                    "rows": note_matches[0],
                }
        if cash_proofs and set(cash_proofs) == set(periods):
            capex["coverage"] = capex.get("coverage", {}) | {
                "status": "primary_components_proven",
                "contract": PRIMARY_CASH_COMPONENTS_CONTRACT,
                "periods": cash_proofs,
            }
        if zero_interest:
            metrics["interest_paid_zero_coverage" + suffix] = {
                "status": "primary_components_proven"
                if set(interest_proofs) == set(periods)
                else "partial",
                "contract": PRIMARY_ZERO_CASH_INTEREST_CONTRACT,
                "periods": interest_proofs,
            }
        if capitalized is not None and not relevant_capitalized:
            metrics["stock_based_compensation_economic_coverage" + suffix] = {
                "status": "primary_components_proven"
                if set(zero_proofs) == set(periods)
                else "partial",
                "contract": PRIMARY_ECONOMIC_SBC_CONTRACT,
                "treatment": "reported_expense_with_explicit_zero_capitalized_cost",
                "periods": zero_proofs,
            }
        if relevant_capitalized:
            coverage: dict[str, Any] = {
                "status": "partial",
                "contract": PRIMARY_ECONOMIC_SBC_CONTRACT,
            }
            if set(compensation_proofs) == set(periods) and isinstance(capitalized, dict):
                expense = metrics["stock_based_compensation" + suffix]
                coverage |= {"status": "primary_components_proven", "periods": compensation_proofs}
                metrics["stock_based_compensation_economic" + suffix] = expense | {
                    "value": str(
                        Decimal(str(expense["value"])) + Decimal(str(capitalized["value"]))
                    ),
                    "concept": "EconomicCurrentShareBasedCompensation",
                    "form": "calculated",
                    "calculation": "reported_expense_plus_current_capitalized_compensation",
                    "components": {"reported_expense": expense, "capitalized": capitalized},
                    "coverage": coverage,
                }
            metrics["stock_based_compensation_economic_coverage" + suffix] = coverage
            if (
                coverage["status"] == "partial"
                and isinstance(capitalized, dict)
                and set(inclusive_proofs) == set(periods)
            ):
                expense = metrics["stock_based_compensation" + suffix]
                inclusive = sum(
                    (
                        Decimal(proof["rows"]["inclusive"]["value"])
                        * (-1 if name == "prior_ytd" else 1)
                        for name, proof in inclusive_proofs.items()
                    ),
                    Decimal(0),
                )
                conventional = Decimal(str(expense["value"])) + Decimal(str(capitalized["value"]))
                if inclusive >= conventional > 0:
                    coverage = {
                        "status": "primary_components_proven",
                        "contract": PRIMARY_ECONOMIC_SBC_CONTRACT,
                        "treatment": INCLUSIVE_EQUITY_SBC_TREATMENT,
                        "periods": inclusive_proofs,
                        "expense_plus_capitalized": str(conventional),
                        "unexplained_presentation_difference": str(inclusive - conventional),
                    }
                    metrics["stock_based_compensation_economic" + suffix] = expense | {
                        "value": str(inclusive),
                        "concept": "InclusiveEquityEconomicCompensationProxy",
                        "form": "calculated",
                        "calculation": INCLUSIVE_EQUITY_SBC_TREATMENT,
                        "components": {"reported_expense": expense, "capitalized": capitalized},
                        "coverage": coverage,
                    }
                    metrics["stock_based_compensation_economic_coverage" + suffix] = coverage


def _reconcile_primary_flow_alias(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    documents: Iterable[RawDocument],
    *,
    software: bool = False,
) -> None:
    """Bridge changed taxonomy only when the issuer explicitly presents the same cash measure."""

    metric = "capital_expenditure_software_ltm" if software else "interest_paid_ltm"
    existing = metrics.get(metric) or {}
    if existing and existing.get("end") == (metrics.get("operating_cash_flow_ltm") or {}).get(
        "end"
    ):
        return
    observations: list[dict[str, Any]] = []
    for raw in documents:
        form = str(raw.provider_metadata.get("form") or "")
        if (
            raw.published_at > as_of
            or form not in {"10-K", "10-Q"}
            or not (
                authenticated_primary_document(
                    raw, companyfacts, accession=raw.provider_id, form=form
                )
            )
        ):
            continue
        soup = parse_primary(raw.raw_bytes)
        contexts, units = primary_contexts_and_units(soup)
        for item in soup.find_all(
            None,
            attrs={
                "name": re.compile(
                    r"^us-gaap:(?:PaymentsForSoftware|PaymentsToAcquireSoftware)$"
                    if software
                    else r"^us-gaap:InterestPaid(?:Net)?$"
                )
            },
        ):
            context_id = str(item.get("contextref") or "")
            context = contexts.get(context_id)
            if context is None or context[1:] != (str(companyfacts["cik"]).zfill(10), True):
                continue
            # A cash paid sentence establishes presentation equivalence. Do not
            # reinterpret net-of-capitalized-interest or interest-and-fees rows.
            paragraph = item.find_parent("tr" if software else ["div", "p"])
            if paragraph is None:
                continue
            sentence = " ".join(paragraph.get_text(" ", strip=True).split())
            if software:
                cells = paragraph.find_all("td", recursive=False)
                label = " ".join(cells[0].stripped_strings) if cells else ""
                table = paragraph.find_parent("table")
                section = " ".join(table.stripped_strings).casefold() if table else ""
                if (
                    label.casefold() != "software purchased and developed"
                    or "cash flows from investing activities" not in section
                    or "net cash used in investing activities" not in section
                    or not section.index("cash flows from investing activities")
                    < section.index(label.casefold())
                    < section.index("net cash used in investing activities")
                ):
                    continue
            else:
                if not re.fullmatch(r"Cash paid for interest was \$ [\d\s$,.a-zA-Z-]+\.", sentence):
                    continue
                if any(word in sentence.casefold() for word in ("capitaliz", "net of", "fees")):
                    continue
            period_context = soup.find(None, attrs={"id": context_id})
            assert period_context is not None
            start = period_context.find("xbrli:startdate")
            end = period_context.find("xbrli:enddate")
            if start is None or end is None:
                continue
            values = inline_primary_values(
                paragraph,
                period_end="",
                issuer_cik=str(companyfacts["cik"]).zfill(10),
                contexts={context_id: context},
                units=units,
                require_aggregate_context=True,
            )
            concept = str(item["name"]).removeprefix("us-gaap:")
            amounts = values.get(concept, set())
            if len(amounts) != 1:
                continue
            observations.append(
                {
                    "val": str(next(iter(amounts))),
                    "unit": "USD",
                    "start": start.get_text(),
                    "end": end.get_text(),
                    "filed": raw.published_at.date().isoformat(),
                    "accn": raw.provider_id,
                    "form": form,
                    "fp": "FY" if form == "10-K" else "Q",
                    "primary_reconciliation": primary_proof(raw)
                    | {
                        "source_concept": concept,
                        "source_text": sentence,
                        "context_id": context_id,
                    },
                }
            )
    # A primary document may be supplied twice by separate immutable provenance
    # records; identical observations are one fact, never double-counted.
    observations = list({str(item): item for item in observations}.values())
    concept = "PaymentsForSoftware" if software else "PrimaryCashInterestPaid"
    facts = {"facts": {"us-gaap": {concept: {"units": {"USD": observations}}}}}
    if (ltm := _latest_ltm_fact(facts, (concept,), as_of)) is not None:
        metrics[metric] = ltm


def _primary_positioned_capex(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    documents: Iterable[RawDocument],
) -> None:
    """Read explicitly captioned investing cash rows from primary SEC statements."""
    observations: dict[str, list[dict[str, Any]]] = {}
    productive_concepts = {
        concept
        for key, concepts in XBRL_METRICS.items()
        if key.startswith("capital_expenditure_")
        for concept in concepts
    } | {
        "PaymentsToAcquireRealEstate",
        "PaymentsForCapitalImprovements",
        "PaymentsToAcquirePropertyAndEquipmentNet",
        "PaymentsToAcquireProductiveAssets",
    }
    selected_periods = {
        (p.get("accession"), p.get("start"), p.get("end")): p
        for suffix in ("", "_ltm")
        for p in (
            (metrics.get("operating_cash_flow" + suffix) or {}).get("components", {}).values()
            if suffix
            else [metrics.get("operating_cash_flow") or {}]
        )
        if p.get("accession")
    }
    for raw in documents:
        form = str(raw.provider_metadata.get("form") or "")
        if (
            raw.published_at > as_of
            or form not in {"10-K", "10-Q"}
            or not authenticated_primary_document(
                raw, companyfacts, accession=raw.provider_id, form=form
            )
        ):
            continue
        soup = parse_primary(raw.raw_bytes)
        contexts, units = primary_contexts_and_units(soup)
        issuer = str(companyfacts["cik"]).zfill(10)
        for period in selected_periods.values():
            if period["accession"] != raw.provider_id:
                continue
            duration_contexts, duration_units = primary_duration_rows(soup, period, issuer)
            tables = [
                t
                for t in soup.find_all("table")
                if t.find("table") is None
                and t.find(
                    "ix:nonfraction",
                    attrs={
                        "name": f"us-gaap:{period['concept']}",
                        "contextref": set(duration_contexts),
                    },
                )
            ]
            if len(tables) != 1:
                continue
            section = _primary_investing_section(
                tables[0], soup, period, issuer, duration_contexts, duration_units
            )
            if section is None:
                # The existing broad ProductiveAssets contract proves its scope without
                # classifying unrelated investing flows; retain that narrower source path.
                total = tables[0].find_all(
                    "ix:nonfraction",
                    attrs={
                        "name": "us-gaap:PaymentsToAcquireProductiveAssets",
                        "contextref": set(duration_contexts),
                    },
                )
                rows = tables[0].find_all("tr")
                heads = [
                    i
                    for i, row in enumerate(rows)
                    if re.match(
                        r"cash flows from investing activities\b",
                        " ".join(row.stripped_strings),
                        re.I,
                    )
                ]
                ends = [
                    i
                    for i, row in enumerate(rows)
                    if re.match(
                        r"net cash (?:used in|provided by) investing activities\b",
                        " ".join(row.stripped_strings),
                        re.I,
                    )
                ]
                if len(total) != 1 or len(heads) != 1 or len(ends) != 1:
                    if total:
                        metrics["capital_expenditure_total_coverage"] = {
                            "status": "partial",
                            "reason": "ambiguous_primary_investing_cash_section",
                        }
                    continue
                row = total[0].find_parent("tr")
                if row is None:
                    continue
                parsed = primary_signed_row(
                    row,
                    "PaymentsToAcquireProductiveAssets",
                    issuer,
                    duration_contexts,
                    duration_units,
                )
                if (
                    parsed is None
                    or parsed["source_text"] != "capital expenditures"
                    or (not heads[0] < rows.index(row) < ends[0])
                ):
                    continue
                separate_spend = False
                for other in rows[heads[0] + 1 : ends[0]]:
                    if other is row:
                        continue
                    if re.search(
                        r"capital expenditures|capitalized software"
                        r"|purchases of property and equipment",
                        " ".join(other.stripped_strings),
                        re.I,
                    ):
                        separate_spend = True
                    for item in other.find_all(
                        "ix:nonfraction",
                        attrs={"contextref": set(duration_contexts)},
                    ):
                        if str(item.get("name", "")).split(":")[-1] not in productive_concepts:
                            continue
                        extra = primary_signed_row(
                            other,
                            str(item["name"]).removeprefix("us-gaap:"),
                            issuer,
                            duration_contexts,
                            duration_units,
                        )
                        if extra is None or Decimal(extra["cash_value"]) != 0:
                            separate_spend = True
                if separate_spend:
                    metrics["capital_expenditure_total_coverage"] = {
                        "status": "partial",
                        "reason": "separate_primary_capital_spend_requires_reconciliation",
                    }
                    continue
                if (
                    primary_investing_row_classification(parsed)
                    != "capital_expenditure_reported_total"
                ):
                    continue
                observations.setdefault("capital_expenditure_reported_total", []).append(
                    {
                        "val": str(-Decimal(parsed["cash_value"])),
                        "unit": "USD",
                        "start": period["start"],
                        "end": period["end"],
                        "filed": raw.published_at.date().isoformat(),
                        "accn": raw.provider_id,
                        "form": form,
                        "fp": "FY" if form == "10-K" else "Q",
                        "primary_reconciliation": primary_proof(raw)
                        | {
                            "source_concept": parsed["concept"],
                            "source_text": parsed["source_text"],
                            "context_id": parsed["context_id"],
                            "cash_flow_classification": "investing",
                            "source_row": parsed,
                        },
                    }
                )
                continue
            capital_rows = [
                r
                for r in section["investing_rows"]
                if str(r["classification"]).startswith("capital_expenditure_")
            ]
            keys = [r["classification"] for r in capital_rows]
            if len(keys) != len(set(keys)) or (
                "capital_expenditure_reported_total" in keys and len(keys) != 1
            ):
                metrics["capital_expenditure_total_coverage"] = {
                    "status": "partial",
                    "reason": "separate_primary_capital_spend_requires_reconciliation",
                }
                continue
            for r in capital_rows:
                metric = r["classification"]
                if metric != "capital_expenditure_reported_total" and any(
                    other["classification"] == "unclassified" for other in section["investing_rows"]
                ):
                    continue
                observations.setdefault(metric, []).append(
                    {
                        "val": str(-Decimal(r["cash_value"])),
                        "unit": "USD",
                        "start": period["start"],
                        "end": period["end"],
                        "filed": raw.published_at.date().isoformat(),
                        "accn": raw.provider_id,
                        "form": form,
                        "fp": "FY" if form == "10-K" else "Q",
                        "primary_reconciliation": primary_proof(raw)
                        | {
                            "source_concept": r["concept"],
                            "source_text": r["source_text"],
                            "context_id": r["context_id"],
                            "cash_flow_classification": "investing",
                            "source_row": r,
                            "investing_section": section,
                        },
                    }
                )
        for item in soup.find_all(
            "ix:nonfraction",
            attrs={
                "name": re.compile(
                    r"^(?:us-gaap:PaymentsToAcquireProductiveAssets|[^:]+:CapitalizedSoftwareCostsInvestmentActivities)$"
                )
            },
        ):
            row = item.find_parent("tr")
            if row is not None:
                continue  # Table rows require the complete selected investing proof above.
            candidate = item.find_parent("div")
            if (
                candidate is None
                or candidate.parent is None
                or (top := _statement_cell_position(candidate, "top")) is None
            ):
                continue
            cell = candidate
            container = candidate.parent
            assert container is not None
            metric = (
                "capital_expenditure_ppe"
                if item["name"] == "us-gaap:PaymentsToAcquireProductiveAssets"
                else "capital_expenditure_software_development"
            )
            expected = (
                "purchases of property and equipment"
                if metric.endswith("ppe")
                else "capitalized software costs"
            )
            labels = [
                label
                for label in container.find_all("div", recursive=False)
                if (label_top := _statement_cell_position(label, "top")) is not None
                and abs(label_top - top) <= 1
                and " ".join(label.stripped_strings).casefold() == expected
            ]
            positioned_section = " ".join(container.stripped_strings).casefold()
            if (
                len(labels) != 1
                or not all(
                    label in positioned_section
                    for label in (
                        "cash flows from investing activities",
                        "net cash used in investing activities",
                    )
                )
                or not (
                    positioned_section.index("cash flows from investing activities")
                    < positioned_section.index(expected)
                    < positioned_section.index("net cash used in investing activities")
                )
            ):
                continue
            context_id = str(item.get("contextref") or "")
            context = contexts.get(context_id)
            if context is None or context[1:] != (str(companyfacts["cik"]).zfill(10), True):
                continue
            context_node = soup.find(None, attrs={"id": context_id})
            if context_node is None:
                continue
            start, end = context_node.find("xbrli:startdate"), context_node.find("xbrli:enddate")
            if start is None or end is None:
                continue
            concept = str(item["name"]).removeprefix("us-gaap:")
            amounts = inline_primary_values(
                cell,
                period_end="",
                issuer_cik=str(companyfacts["cik"]).zfill(10),
                contexts={context_id: context},
                units=units,
                require_aggregate_context=True,
            ).get(concept, set())
            if len(amounts) != 1 or next(iter(amounts)) < 0:
                continue
            observations.setdefault(metric, []).append(
                {
                    "val": str(next(iter(amounts))),
                    "unit": "USD",
                    "start": start.get_text(),
                    "end": end.get_text(),
                    "filed": raw.published_at.date().isoformat(),
                    "accn": raw.provider_id,
                    "form": form,
                    "fp": "FY" if form == "10-K" else "Q",
                    "primary_reconciliation": primary_proof(raw)
                    | {
                        "source_concept": concept,
                        "source_text": expected,
                        "context_id": context_id,
                        "cash_flow_classification": "investing",
                    },
                }
            )
    for metric, observation_rows in observations.items():
        concept = (
            "PrimaryReportedTotalCapitalExpenditures"
            if metric == "capital_expenditure_reported_total"
            else XBRL_METRICS[metric][0]
        )
        facts = {
            "facts": {
                "us-gaap": {
                    concept: {
                        "units": {"USD": list({str(row): row for row in observation_rows}.values())}
                    }
                }
            }
        }
        annual = _latest_point_in_time(facts, (concept,), as_of, annual=True)
        ltm = _latest_ltm_fact(facts, (concept,), as_of)
        for key, value in (
            (metric, _fact_payload(annual) if annual else None),
            (metric + "_ltm", ltm),
        ):
            if value is None:
                continue
            existing = metrics.get(key)
            if (
                existing is not None
                and existing.get("end") == value.get("end")
                and any(
                    existing.get(field) != value.get(field)
                    for field in ("value", "unit", "start", "end", "accession")
                )
            ):
                metrics["capital_expenditure_total_coverage"] = {
                    "status": "partial",
                    "reason": "primary_cash_capex_operand_conflict",
                }
                continue
            metrics[key] = value


def _primary_customer_advance_funding(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    documents: Iterable[RawDocument],
) -> None:
    """Preserve investing-classified customer funding as economic reinvestment."""

    observations = []
    found_funding_presentation = False
    for raw in documents:
        form = str(raw.provider_metadata.get("form") or "")
        if (
            raw.published_at > as_of
            or form not in {"10-K", "10-Q"}
            or not (
                authenticated_primary_document(
                    raw, companyfacts, accession=raw.provider_id, form=form
                )
            )
        ):
            continue
        soup = parse_primary(raw.raw_bytes)
        contexts, units = primary_contexts_and_units(soup)
        for row in soup.find_all("tr"):
            label = " ".join(row.get_text(" ", strip=True).split())
            if not label.casefold().startswith(
                "net originations and collections of customer cash advances"
            ):
                continue
            table = row.find_parent("table")
            if table is None:
                continue
            preceding = (
                " ".join(table.get_text(" ", strip=True).split()).split(label, 1)[0].casefold()
            )
            if preceding.rfind("cash flows from investing") <= max(
                preceding.rfind("cash flows from operating"),
                preceding.rfind("cash flows from financing"),
            ):
                continue
            found_funding_presentation = True
            for item in row.find_all("ix:nonfraction"):
                concept = str(item.get("name") or "")
                if concept.split(":")[-1] != "NetOriginationsAndCollectionsOfCustomerCashAdvances":
                    continue
                context_id = str(item.get("contextref") or "")
                context = contexts.get(context_id)
                if context is None or context[1:] != (str(companyfacts["cik"]).zfill(10), True):
                    continue
                period = soup.find(None, attrs={"id": context_id})
                if period is None:
                    continue
                start, end = period.find("xbrli:startdate"), period.find("xbrli:enddate")
                if start is None or end is None:
                    continue
                amounts = inline_primary_values(
                    row,
                    period_end="",
                    issuer_cik=str(companyfacts["cik"]).zfill(10),
                    contexts={context_id: context},
                    units=units,
                    require_aggregate_context=True,
                ).get(concept, set())
                if (
                    not amounts
                    and str(item.get("format") or "").split(":")[-1]
                    in {"fixed-zero", "zerodash", "numdash"}
                    and item.get_text(strip=True) in {"—", "–", "-"}
                    and units.get(str(item.get("unitref") or "")) == "iso4217:USD"
                ):
                    amounts = {Decimal(0)}
                if len(amounts) != 1:
                    continue
                observations.append(
                    {
                        "val": str(next(iter(amounts))),
                        "unit": "USD",
                        "start": start.get_text(),
                        "end": end.get_text(),
                        "filed": raw.published_at.date().isoformat(),
                        "accn": raw.provider_id,
                        "form": form,
                        "fp": "FY" if form == "10-K" else "Q",
                        "primary_reconciliation": primary_proof(raw)
                        | {
                            "source_concept": concept,
                            "source_text": label,
                            "cash_flow_classification": "investing",
                            "context_id": context_id,
                        },
                    }
                )
    observations = list({str(item): item for item in observations}.values())
    concept = "PrimaryCustomerCashAdvanceFunding"
    facts = {"facts": {"us-gaap": {concept: {"units": {"USD": observations}}}}}
    annual = _latest_point_in_time(facts, (concept,), as_of, annual=True)
    if annual is not None:
        metrics["customer_cash_advance_funding"] = _fact_payload(annual)
    if (ltm := _latest_ltm_fact(facts, (concept,), as_of)) is not None:
        metrics["customer_cash_advance_funding_ltm"] = ltm
    if found_funding_presentation:
        suffix = "_ltm" if "operating_cash_flow_ltm" in metrics else ""
        funding = metrics.get(f"customer_cash_advance_funding{suffix}") or {}
        ocf = metrics.get(f"operating_cash_flow{suffix}") or {}
        metrics["customer_cash_advance_funding_coverage"] = {
            "status": "supported"
            if funding.get("end") == ocf.get("end") and funding
            else "partial",
            "reason": "investing_customer_funding_requires_separate_economic_cash_deduction",
            "source_accessions": sorted({str(item["accn"]) for item in observations}),
        }
