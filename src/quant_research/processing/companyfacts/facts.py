"""XBRL fact selection and the metric and concept tables shared by every reader."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from quant_research.domain.financials import FinancialMetric
from quant_research.processing.financial_metric_payload import (
    fact_duration_days,
    typed_metric_payload,
)

_NONCONTROLLING_CONCEPTS = (
    ("noncontrolling_interest_book_equity", "MinorityInterest"),
    (
        "redeemable_noncontrolling_interest_book_equity",
        "RedeemableNoncontrollingInterestEquityCarryingAmount",
    ),
    (
        "redeemable_noncontrolling_interest_fair_value",
        "RedeemableNoncontrollingInterestEquityFairValue",
    ),
    (
        "redeemable_noncontrolling_interest_common_book_equity",
        "RedeemableNoncontrollingInterestEquityCommonCarryingAmount",
    ),
)

XBRL_METRICS: dict[str, tuple[str, ...]] = {
    "revenue": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "SalesRevenueNet",
        "Revenues",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
    ),
    "operating_cash_flow": (
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
        "NetCashProvidedByUsedInOperatingActivities",
    ),
    "capital_expenditure_ppe": (
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsForAdditionsToPropertyPlantAndEquipment",
    ),
    "capital_expenditure_rental_equipment": ("PaymentsToAcquireEquipmentOnLease",),
    "capital_expenditure_software": (
        "PaymentsForSoftware",
        "PaymentsToAcquireSoftware",
    ),
    "capital_expenditure_software_development": ("PaymentsToDevelopSoftware",),
    "capital_expenditure_intangibles": ("PaymentsToAcquireIntangibleAssets",),
    "net_income": ("NetIncomeLoss", "ProfitLoss"),
    "income_taxes_paid": ("IncomeTaxesPaidNet", "IncomeTaxesPaid"),
    "stock_based_compensation": (
        "ShareBasedCompensation",
        "AllocatedShareBasedCompensationExpense",
    ),
    "stock_based_compensation_capitalized": (
        "EmployeeServiceShareBasedCompensationAllocationOfRecognizedPeriodCostsCapitalizedAmount",
    ),
    "cash": ("CashAndCashEquivalentsAtCarryingValue",),
    "debt_noncurrent": (
        "LongTermDebtAndFinanceLeaseObligationsNoncurrent",
        "LongTermDebtAndCapitalLeaseObligationsNoncurrent",
        "LongTermDebtAndFinanceLeaseObligations",
        "LongTermDebtAndCapitalLeaseObligations",
        "LongTermDebtNoncurrent",
    ),
    "debt_current": ("DebtCurrent",),
    "debt_long_term_current": (
        "LongTermDebtAndFinanceLeaseObligationsCurrent",
        "LongTermDebtAndCapitalLeaseObligationsCurrent",
        "LongTermDebtCurrent",
        "NotesPayableCurrent",
    ),
    "debt_short_term": (
        "ShortTermBorrowings",
        "ShortTermDebtCurrent",
    ),
    "debt_commercial_paper": ("CommercialPaper",),
    "debt_secured_borrowings": (
        "TransfersAccountedForAsSecuredBorrowingsAssociatedLiabilitiesCarryingAmount",
    ),
    "debt_total": ("DebtAndCapitalLeaseObligations", "DebtLongtermAndShorttermCombinedAmount"),
    "debt_long_term_total": (
        "LongTermDebtAndFinanceLeaseObligationsIncludingCurrentMaturities",
        "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
        "LongTermDebt",
    ),
    "diluted_shares": (
        "WeightedAverageNumberOfDilutedSharesOutstanding",
        "CommonStockSharesOutstanding",
        "EntityCommonStockSharesOutstanding",
    ),
    "restructuring_cash": ("PaymentsForRestructuring", "RestructuringPayments"),
    "interest_paid": ("InterestPaidNet", "InterestPaid"),
    "tra_payments": (
        "PaymentsRelatedToTaxReceivableAgreement",
        "PaymentsUnderTaxReceivableAgreement",
    ),
}
FLOW_METRICS = {
    "revenue",
    "operating_cash_flow",
    "capital_expenditure_ppe",
    "capital_expenditure_rental_equipment",
    "capital_expenditure_software",
    "capital_expenditure_software_development",
    "capital_expenditure_intangibles",
    "net_income",
    "income_taxes_paid",
    "stock_based_compensation",
    "stock_based_compensation_capitalized",
    "restructuring_cash",
    "interest_paid",
    "tra_payments",
}
CURRENT_SHARE_CONCEPTS = (
    "EntityCommonStockSharesOutstanding",
    "CommonStockSharesOutstanding",
)
DILUTED_SHARE_CONCEPTS = ("WeightedAverageNumberOfDilutedSharesOutstanding",)
CAPEX_COMPONENT_KEYS = (
    "capital_expenditure_ppe",
    "capital_expenditure_rental_equipment",
    "capital_expenditure_software",
    "capital_expenditure_software_development",
    "capital_expenditure_intangibles",
)


def financial_source_metric(payload: dict[str, Any]) -> FinancialMetric:
    """Preserve a selected source payload without relabeling derived cash as reported."""
    return FinancialMetric.model_validate(
        {key: value for key, value in payload.items() if key in FinancialMetric.model_fields}
        | {
            "source": {
                "document": payload.get("accession"),
                "location": json.dumps(payload, sort_keys=True),
            }
        }
    )


def financial_component_source_metrics(
    payload: dict[str, Any],
    as_of: datetime,
) -> tuple[FinancialMetric, ...]:
    """Embed the selected compensation or capex component tree in typed cash bridges."""
    sources = []
    for key, child in payload.get("components", {}).items():
        typed = (
            child
            if "metric_name" in child
            else typed_metric_payload(
                f"{payload['metric_name']}.{key}",
                child,
                as_of,
            )
        )
        metric = financial_source_metric(typed)
        sources.append(metric)
        sources.extend(financial_component_source_metrics(typed, as_of))
    return tuple(sources)


def _parse_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _candidate_facts(
    companyfacts: dict[str, Any], concepts: tuple[str, ...]
) -> list[dict[str, Any]]:
    namespaces = companyfacts.get("facts", {})
    output: list[dict[str, Any]] = []
    for namespace in ("us-gaap", "dei"):
        facts = namespaces.get(namespace, {})
        for concept in concepts:
            fact = facts.get(concept)
            if not fact:
                continue
            for unit, observations in fact.get("units", {}).items():
                for observation in observations:
                    output.append(
                        {
                            **observation,
                            "concept": concept,
                            "unit": unit,
                            "label": fact.get("label"),
                        }
                    )
    return output


def _latest_point_in_time(
    companyfacts: dict[str, Any],
    concepts: tuple[str, ...],
    as_of: datetime,
    *,
    annual: bool = False,
) -> dict[str, Any] | None:
    eligible = []
    for item in _candidate_facts(companyfacts, concepts):
        filed = _parse_date(item.get("filed"))
        end = _parse_date(item.get("end"))
        if filed is None or end is None or filed > as_of.date():
            continue
        duration = fact_duration_days(item)
        if annual and (duration is None or not 350 <= duration <= 380):
            continue
        eligible.append(item)
    if not eligible:
        return None
    # Prefer the latest economic period. A newly filed comparative for an old
    # period must not displace a newer balance or cash-flow observation.
    concept_priority = {concept: len(concepts) - index for index, concept in enumerate(concepts)}
    return max(
        eligible,
        key=lambda item: (
            _parse_date(item.get("end")) or date.min,
            _parse_date(item.get("filed")) or date.min,
            item.get("fp") == "FY",
            concept_priority.get(str(item.get("concept")), 0),
        ),
    )


def _fact_payload(fact: dict[str, Any]) -> dict[str, Any]:
    return {
        "value": str(fact["val"]),
        "unit": fact["unit"],
        "concept": fact["concept"],
        "form": fact.get("form"),
        "fiscal_period": fact.get("fp"),
        "start": fact.get("start"),
        "end": fact.get("end"),
        "filed": fact.get("filed"),
        "accession": fact.get("accn"),
        "frame": fact.get("frame"),
        **(
            {"primary_reconciliation": fact["primary_reconciliation"]}
            if "primary_reconciliation" in fact
            else {}
        ),
    }


def financial_reporting_framework(companyfacts: dict[str, Any], as_of: datetime) -> dict[str, Any]:
    """Select a coherent current source family; this does not authenticate financial values."""
    from datetime import UTC

    families = companyfacts.get("facts", {})
    present = {name for name in ("us-gaap", "ifrs-full") if families.get(name)}
    receipt: dict[str, Any] = {
        "contract": "sec-financial-framework.v1",
        "issuer_cik": str(companyfacts.get("cik") or "").zfill(10),
        "status": "selected",
        "framework": "ifrs-full" if present == {"ifrs-full"} else "us-gaap",
        "anchors": {},
    }
    if len(present) < 2:
        return receipt
    if as_of.utcoffset() is None:
        return receipt | {"status": "unresolved", "framework": None, "reason": "unknown_cutoff"}
    cutoff = as_of.astimezone(UTC).date()

    def source_date(value: Any) -> date | None:
        try:
            return date.fromisoformat(value) if isinstance(value, str) else None
        except ValueError:
            return None

    definitions: dict[str, dict[str, tuple[str, ...]]] = {
        "us-gaap": {
            "cash": XBRL_METRICS["cash"],
            "operating_cash_flow": XBRL_METRICS["operating_cash_flow"],
            "net_income": ("NetIncomeLoss", "ProfitLoss"),
        },
        "ifrs-full": {
            "cash": ("CashAndCashEquivalents",),
            "operating_cash_flow": ("CashFlowsFromUsedInOperatingActivities",),
            "net_income": ("ProfitLoss",),
        },
    }
    ends: dict[str, dict[str, date]] = {}
    for family, metrics in definitions.items():
        anchors: dict[str, Any] = {}
        currency: set[str] = set()
        for metric, concepts in metrics.items():
            eligible = []
            for concept in concepts:
                definition = families[family].get(concept)
                units = definition.get("units") if isinstance(definition, dict) else None
                if not isinstance(units, dict):
                    continue
                for unit, rows in units.items():
                    # Dispatch currently supports the currencies with downstream source models.
                    if unit not in {"USD", "EUR"} or not isinstance(rows, list):
                        continue
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        end, filed = source_date(row.get("end")), source_date(row.get("filed"))
                        start = source_date(row.get("start"))
                        try:
                            finite = Decimal(str(row.get("val"))).is_finite()
                        except InvalidOperation:
                            finite = False
                        if (
                            not finite
                            or end is None
                            or filed is None
                            or max(end, filed) > cutoff
                            or str(row.get("form", "")).removesuffix("/A")
                            not in {"10-K", "10-Q", "20-F", "40-F", "6-K"}
                            or re.fullmatch(r"\d{10}-\d{2}-\d{6}", str(row.get("accn", ""))) is None
                            or (metric == "cash" and row.get("start") is not None)
                            or (
                                metric != "cash"
                                and (start is None or not 0 < (end - start).days <= 380)
                            )
                        ):
                            continue
                        eligible.append(row | {"unit": unit, "concept": concept})
            if not eligible:
                break
            latest = max(str(row["end"]) for row in eligible)
            selected = [row for row in eligible if row["end"] == latest]
            currency.update(row["unit"] for row in selected)
            anchors[metric] = [_fact_payload(row) for row in selected]
        receipt["anchors"][family] = anchors
        if len(anchors) == 3 and len(currency) == 1:
            ends[family] = {
                metric: date.fromisoformat(rows[0]["end"]) for metric, rows in anchors.items()
            }
    if len(ends) == 2:
        for family, other in (("us-gaap", "ifrs-full"), ("ifrs-full", "us-gaap")):
            if all(ends[family][metric] > ends[other][metric] for metric in ends[family]):
                return receipt | {"framework": family}
    return receipt | {
        "status": "unresolved",
        "framework": None,
        "reason": "mixed_framework_current_period_scope_ambiguous",
    }


def _latest_ltm_fact(
    companyfacts: dict[str, Any],
    concepts: tuple[str, ...],
    as_of: datetime,
) -> dict[str, Any] | None:
    """Calculate LTM from an annual fact and same-filing current/comparative YTD facts."""

    annual = _latest_point_in_time(companyfacts, concepts, as_of, annual=True)
    annual_end = _parse_date(annual.get("end")) if annual else None
    if len(concepts) > 1:
        # Each series keeps one concept; an incomplete preferred alias cannot hide
        # a complete registered series for the same metric.
        complete = [
            series
            for concept in concepts
            if (series := _latest_ltm_fact(companyfacts, (concept,), as_of)) is not None
            # An obsolete complete alias must not displace a newer full annual period.
            and (annual_end is None or (_parse_date(series["end"]) or date.min) > annual_end)
        ]
        return max(
            complete,
            key=lambda series: (
                _parse_date(series.get("end")) or date.min,
                _parse_date(series.get("filed")) or date.min,
            ),
            default=None,
        )
    if annual is None:
        return None
    candidates = [
        item
        for item in _candidate_facts(companyfacts, concepts)
        if str(item.get("form", "")).removesuffix("/A") == "10-Q"
        and item.get("concept") == annual.get("concept")
        and (filed := _parse_date(item.get("filed"))) is not None
        and filed <= as_of.date()
        and item.get("unit") == annual.get("unit")
        and fact_duration_days(item) is not None
    ]
    facts_by_accession: dict[str, list[dict[str, Any]]] = {}
    for item in candidates:
        if accession := item.get("accn"):
            facts_by_accession.setdefault(str(accession), []).append(item)
    groups = sorted(
        facts_by_accession.values(),
        key=lambda group: max(
            (
                _parse_date(item.get("end")) or date.min,
                _parse_date(item.get("filed")) or date.min,
            )
            for item in group
        ),
        reverse=True,
    )
    for group in groups:
        current = max(
            group,
            key=lambda item: (
                _parse_date(item.get("end")) or date.min,
                fact_duration_days(item) or 0,
            ),
        )
        current_end = _parse_date(current.get("end"))
        current_duration = fact_duration_days(current)
        if current_end is None or current_duration is None:
            continue
        comparable = [
            item
            for item in group
            if (end := _parse_date(item.get("end"))) is not None
            and end < current_end
            and (duration := fact_duration_days(item)) is not None
            and abs(duration - current_duration) <= 7
        ]
        if not comparable:
            continue
        prior = max(
            comparable,
            key=lambda item: _parse_date(item.get("end")) or date.min,
        )
        prior_end = _parse_date(prior.get("end"))
        annual_start = _parse_date(annual.get("start"))
        current_start = _parse_date(current.get("start"))
        prior_start = _parse_date(prior.get("start"))
        if (
            annual_end is None
            or prior_end is None
            or annual_start is None
            or current_start is None
            or prior_start is None
            or not prior_end < annual_end < current_end
            or abs((prior_start - annual_start).days) > 7
            or abs((current_start - annual_end).days - 1) > 7
            or not 350 <= (current_end - prior_end).days <= 380
        ):
            continue
        value = (
            Decimal(str(annual["val"])) + Decimal(str(current["val"])) - Decimal(str(prior["val"]))
        )
        return {
            "value": str(value),
            "unit": annual["unit"],
            "concept": f"LTM({annual['concept']})",
            "form": "calculated",
            "fiscal_period": "LTM",
            "start": (prior_end + timedelta(days=1)).isoformat(),
            "end": current.get("end"),
            "filed": current.get("filed"),
            "accession": current.get("accn"),
            "frame": None,
            "calculation": "annual_plus_current_ytd_minus_prior_ytd",
            "components": {
                "annual": _fact_payload(annual),
                "current_ytd": _fact_payload(current),
                "prior_ytd": _fact_payload(prior),
            },
        }
    return None


def _same_source_fact(
    companyfacts: dict[str, Any],
    concept: str,
    *,
    accession: str,
    end: str,
) -> dict[str, Any] | None:
    candidates = [
        item
        for item in _candidate_facts(companyfacts, (concept,))
        if str(item.get("accn") or "") == accession
        and str(item.get("end") or "") == end
        and str(item.get("unit") or "") == "USD"
    ]
    return candidates[-1] if len(candidates) == 1 else None
