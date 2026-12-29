"""The companyfacts reader: which filings it needs, and the normalized metrics."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from quant_research.domain.financials import CashFlowTreatments
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.capital import (
    CURRENT_CAPITAL_CONTRACT,
    _primary_current_capital,
)
from quant_research.processing.companyfacts.cash_flow import (
    _aggregate_capital_expenditure,
    _cash_flow_quality,
    _primary_component_cash_coverage,
    _primary_customer_advance_funding,
    _primary_positioned_capex,
    _reconcile_primary_flow_alias,
)
from quant_research.processing.companyfacts.cash_presentation import (
    _incorporated_exhibit_cash_reconciliation,
    _primary_cash_candidate,
    _primary_cash_reconciliation,
    _supplement_primary_cash_facts,
)
from quant_research.processing.companyfacts.claims import (
    _current_mixed_lease_claim_review,
    _noncontrolling_ownership_observations,
    _reconcile_finance_lease_claims,
    _tagged_senior_claim_observations,
)
from quant_research.processing.companyfacts.debt import (
    _primary_debt_reconciliation,
    _reconcile_debt,
    _reconcile_primary_balance_sheet_debt,
)
from quant_research.processing.companyfacts.facts import (
    _NONCONTROLLING_CONCEPTS,
    FLOW_METRICS,
    XBRL_METRICS,
    _candidate_facts,
    _fact_payload,
    _latest_ltm_fact,
    _latest_point_in_time,
    _parse_date,
    financial_reporting_framework,
)
from quant_research.processing.companyfacts.operating_receipts import (
    _primary_nonrecurring_operating_receipts,
)
from quant_research.processing.companyfacts.parent_earnings import _primary_parent_common_earnings
from quant_research.processing.companyfacts.shares import (
    _share_count_metrics,
    primary_common_class_shares,
)
from quant_research.processing.continuing_parent_earnings import primary_continuing_parent_earnings
from quant_research.processing.financial_metric_payload import (
    fact_duration_days,
    typed_metric_payload,
)
from quant_research.processing.ifrs_parent_earnings import ifrs_parent_metrics
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    inline_primary_values,
    parse_primary,
    primary_contexts_and_units,
    primary_parse_cache,
    primary_proof,
)
from quant_research.processing.sec_native_parent import (
    NativeFinancialLayoutUnsupported,
    sec_native_parent_metrics,
)


def primary_financial_reconciliation_accessions(
    companyfacts: dict[str, Any], as_of: datetime
) -> set[str]:
    """Source bodies required by selected cash periods and current financial reconciliation."""

    from datetime import UTC

    accessions: set[str] = set()
    framework = financial_reporting_framework(companyfacts, as_of)
    if framework["status"] != "selected":
        return accessions
    if framework["framework"] == "ifrs-full":
        # Acquire the same current family as normalization, including its annual flow operands.
        if as_of.utcoffset() is None:
            return accessions
        as_of = as_of.astimezone(UTC)
        facts = companyfacts["facts"]["ifrs-full"]
        for concept in (
            "CashAndCashEquivalents",
            "CashFlowsFromUsedInOperatingActivities",
            "ProfitLoss",
        ):
            eligible = []
            definition = facts.get(concept, {})
            units = definition.get("units") if isinstance(definition, dict) else None
            for unit, rows in units.items() if isinstance(units, dict) else []:
                if unit not in {"USD", "EUR"} or not isinstance(rows, list):
                    continue
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    try:
                        end, filed = _parse_date(row.get("end")), _parse_date(row.get("filed"))
                        duration = fact_duration_days(row)
                        valid = Decimal(str(row.get("val"))).is_finite()
                    except (TypeError, ValueError, InvalidOperation):
                        continue
                    if (
                        valid
                        and end is not None
                        and filed is not None
                        and max(end, filed) <= as_of.date()
                        and str(row.get("form", "")).removesuffix("/A") in {"20-F", "40-F", "6-K"}
                        and re.fullmatch(r"\d{10}-\d{2}-\d{6}", str(row.get("accn", "")))
                        and (
                            duration is None and row.get("start") is None
                            if concept == "CashAndCashEquivalents"
                            else duration is not None and 0 < duration <= 380
                        )
                    ):
                        eligible.append(row | {"unit": unit})
            carrier = {
                "facts": {
                    "us-gaap": {
                        concept: {
                            "units": {
                                unit: [row for row in eligible if row["unit"] == unit]
                                for unit in ("USD", "EUR")
                            }
                        }
                    }
                }
            }
            for annual in (False,) if concept == "CashAndCashEquivalents" else (False, True):
                selected = _latest_point_in_time(carrier, (concept,), as_of, annual=annual)
                if selected and str(selected.get("end", "")) <= as_of.date().isoformat():
                    accessions.add(str(selected["accn"]))
        return accessions
    operating = _latest_ltm_fact(companyfacts, XBRL_METRICS["operating_cash_flow"], as_of)
    if operating is None:
        selected_annual = _latest_point_in_time(
            companyfacts, XBRL_METRICS["operating_cash_flow"], as_of, annual=True
        )
        operating = _fact_payload(selected_annual) if selected_annual is not None else None
    if operating is not None:
        accessions.update(
            str(period["accession"])
            for period in operating.get("components", {"annual": operating}).values()
        )
    periods = list((operating or {}).get("components", {"annual": operating}).values())
    starts: list[date] = []
    for period in periods:
        if not (
            period
            and period.get("unit") == "USD"
            and str(period.get("form", "")).removesuffix("/A") in {"10-K", "10-Q"}
            and (start := _parse_date(period.get("start"))) is not None
            and (end := _parse_date(period.get("end"))) is not None
            and as_of.utcoffset() is not None
            and 0 < (end - start).days <= 380
            and end <= as_of.date()
        ):
            starts = []
            break
        starts.append(start)
    shares = _share_count_metrics(companyfacts, as_of).get("current_shares", {})
    if shares.get("accession"):
        accessions.add(str(shares["accession"]))
    cash = _primary_cash_candidate(companyfacts, as_of) or _latest_point_in_time(
        companyfacts, XBRL_METRICS["cash"], as_of
    )
    if cash:
        accessions.add(str(cash["accn"]))
    debt = _latest_point_in_time(companyfacts, XBRL_METRICS["debt_total"], as_of)
    noncurrent = _latest_point_in_time(companyfacts, XBRL_METRICS["debt_noncurrent"], as_of)
    if cash and (debt is None or noncurrent is None):
        accessions.add(str(cash["accn"]))
        annual_cash = _latest_point_in_time(
            companyfacts, XBRL_METRICS["operating_cash_flow"], as_of, annual=True
        )
        if annual_cash is not None:
            accessions.add(str(annual_cash["accn"]))
    settlement = _latest_point_in_time(
        companyfacts, ("GainLossRelatedToLitigationSettlement",), as_of, annual=True
    )
    if (
        cash
        and settlement
        and settlement.get("unit") == "USD"
        and Decimal(str(settlement["val"])) > 0
    ):
        operating = _latest_ltm_fact(companyfacts, XBRL_METRICS["operating_cash_flow"], as_of)
        if operating is None:
            annual_operating = _latest_point_in_time(
                companyfacts, XBRL_METRICS["operating_cash_flow"], as_of, annual=True
            )
            operating = _fact_payload(annual_operating) if annual_operating is not None else None
        period = (
            (operating.get("components", {}).get("current_ytd") or operating) if operating else {}
        )
        start = (
            _parse_date(period.get("start"))
            if period.get("unit") == "USD"
            and str(period.get("form", "")).removesuffix("/A") in {"10-K", "10-Q"}
            else None
        )
        gain_end = _parse_date(settlement.get("end"))
        end = _parse_date(period.get("end"))
        # Unknown flow preserves the old requirement; a proven obsolete gain is not a dependency.
        if (
            start is None
            or end is None
            or as_of.utcoffset() is None
            or not start <= end <= as_of.astimezone(UTC).date()
            or gain_end is None
            or 0 < (start - gain_end).days <= 7
        ):
            accessions.update((str(cash["accn"]), str(settlement["accn"])))
    interest = _latest_point_in_time(
        companyfacts, XBRL_METRICS["interest_paid"], as_of, annual=True
    )
    latest_interest = _latest_point_in_time(companyfacts, XBRL_METRICS["interest_paid"], as_of)
    if interest and latest_interest and interest["concept"] != latest_interest["concept"]:
        accessions.update((str(interest["accn"]), str(latest_interest["accn"])))
    software = _latest_point_in_time(
        companyfacts, XBRL_METRICS["capital_expenditure_software"], as_of, annual=True
    )
    latest_software = _latest_point_in_time(
        companyfacts, XBRL_METRICS["capital_expenditure_software"], as_of
    )
    if software and latest_software and software["concept"] != latest_software["concept"]:
        accessions.update((str(software["accn"]), str(latest_software["accn"])))
    for annual in (False, True):
        rental_fact = _latest_point_in_time(
            companyfacts, XBRL_METRICS["capital_expenditure_rental_equipment"], as_of, annual=annual
        )
        operating_fact = _latest_point_in_time(
            companyfacts, XBRL_METRICS["operating_cash_flow"], as_of, annual=annual
        )
        rental = _fact_payload(rental_fact) if rental_fact else None
        operating = _fact_payload(operating_fact) if operating_fact else None
        if not annual:
            operating = (
                _latest_ltm_fact(companyfacts, XBRL_METRICS["operating_cash_flow"], as_of)
                or operating
            )
        if rental is not None and (operating is None or rental["end"] == operating["end"]):
            selected = operating or rental
            accessions.update(
                str(period["accession"])
                for period in selected.get("components", {"annual": selected}).values()
            )
    for annual in (False, True):
        productive = _latest_point_in_time(
            companyfacts, ("PaymentsToAcquireProductiveAssets",), as_of, annual=annual
        )
        # Historical tags outside every selected cash period are not current source dependencies.
        if productive is not None and not (
            starts
            and productive.get("unit") == "USD"
            and str(productive.get("form", "")).removesuffix("/A") in {"10-K", "10-Q", "8-K"}
            and (duration := fact_duration_days(productive)) is not None
            and duration > 0
            and (_parse_date(productive.get("end")) or date.max) < min(starts)
        ):
            accessions.add(str(productive["accn"]))
    if cash:
        if any(
            (ownership := _latest_point_in_time(companyfacts, (concept,), as_of))
            and ownership.get("unit") == "USD"
            and str(ownership.get("end")) < str(cash.get("end"))
            and Decimal(str(ownership["val"])) != 0
            for _, concept in _NONCONTROLLING_CONCEPTS
        ):
            accessions.add(str(cash["accn"]))
        lease_readers = [
            cash,
            _latest_point_in_time(
                companyfacts, XBRL_METRICS["operating_cash_flow"], as_of, annual=True
            ),
        ]
        if lease_debt := _latest_point_in_time(
            companyfacts, XBRL_METRICS["debt_long_term_total"], as_of
        ):
            lease_readers.append(lease_debt)
        lease_reader_ends = [
            _parse_date(reader.get("end"))
            if reader
            and reader.get("unit") == "USD"
            and str(reader.get("form", "")).removesuffix("/A") in {"10-K", "10-Q"}
            else None
            for reader in lease_readers
        ]
        for concept in (
            "FinanceLeaseLiability",
            "FinanceLeaseLiabilityCurrent",
            "FinanceLeaseLiabilityNoncurrent",
        ):
            lease = _latest_point_in_time(companyfacts, (concept,), as_of)
            if lease and Decimal(str(lease["val"])) > 0:
                if lease.get("end") == cash.get("end"):
                    accessions.add(str(cash["accn"]))
                elif lease.get("form") in {"10-K", "10-K/A"}:
                    # A prior taxonomy component outside every reader period is not consumed.
                    lease_end = _parse_date(lease.get("end"))
                    if (
                        lease.get("unit") == "USD"
                        and not lease.get("start")
                        and lease_end is not None
                        and as_of.utcoffset() is not None
                        and all(
                            end is not None and lease_end < end <= as_of.astimezone(UTC).date()
                            for end in lease_reader_ends
                        )
                    ):
                        continue
                    accessions.update((str(cash["accn"]), str(lease["accn"])))
    if any(
        (outside := _latest_point_in_time(companyfacts, (concept,), as_of))
        and Decimal(str(outside["val"])) != 0
        for _, concept in _NONCONTROLLING_CONCEPTS
        if "Redeemable" not in concept
    ):
        # A rounded proxy numerator cannot replace the exact periodic common-income source.
        concepts = ("NetIncomeLossAvailableToCommonStockholdersBasic", "NetIncomeLoss")
        periodic = {
            "facts": {
                "us-gaap": {
                    concept: {
                        "units": {
                            "USD": [
                                fact
                                for fact in _candidate_facts(companyfacts, (concept,))
                                if fact.get("form") in {"10-K", "10-K/A", "10-Q", "10-Q/A"}
                                and fact.get("unit") == "USD"
                            ]
                        }
                    }
                    for concept in concepts
                }
            }
        }
        income = _latest_ltm_fact(periodic, concepts, as_of)
        if income is None:
            annual_income = _latest_point_in_time(periodic, concepts, as_of, annual=True)
            income = _fact_payload(annual_income) if annual_income is not None else None
        if income is not None:
            selected_income = _latest_ltm_fact(companyfacts, XBRL_METRICS["net_income"], as_of)
            if selected_income is None:
                annual_income = _latest_point_in_time(
                    companyfacts, XBRL_METRICS["net_income"], as_of, annual=True
                )
                selected_income = _fact_payload(annual_income) if annual_income else None
            reader_starts: list[date] = []
            income_periods = list(
                (selected_income or {}).get("components", {"annual": selected_income}).values()
            )
            for reader in [*periods, *income_periods]:
                if not (
                    reader
                    and reader.get("unit") == "USD"
                    and (
                        str(reader.get("form", "")).removesuffix("/A") in {"10-K", "10-Q"}
                        # A selected proxy period bounds obsolescence, never parent cash authority.
                        or (
                            reader in income_periods
                            and reader.get("form") == "DEF 14A"
                            and (selected_income or {}).get("components")
                            and (selected_income or {}).get("end") == (cash or {}).get("end")
                        )
                    )
                    and "ContinuingOperations" not in str(reader.get("concept"))
                    and (start := _parse_date(reader.get("start"))) is not None
                    and (end := _parse_date(reader.get("end"))) is not None
                    and as_of.utcoffset() is not None
                    and 0 < (end - start).days <= 380
                    and end <= as_of.astimezone(UTC).date()
                ):
                    reader_starts = []
                    break
                reader_starts.append(start)
            if not (
                cash
                and cash.get("unit") == "USD"
                and not cash.get("start")
                and str(cash.get("form", "")).removesuffix("/A") in {"10-K", "10-Q"}
                and (cash_end := _parse_date(cash.get("end"))) is not None
                and as_of.utcoffset() is not None
                and cash_end <= as_of.astimezone(UTC).date()
            ):
                reader_starts = []
            elif reader_starts:
                reader_starts.append(cash_end)
            # Old common-income tags cannot supply the required current periodic authority.
            accessions.update(
                str(component["accession"])
                for component in income.get("components", {"annual": income}).values()
                if not (
                    reader_starts
                    and component.get("unit") == "USD"
                    and str(component.get("form", "")).removesuffix("/A") in {"10-K", "10-Q"}
                    and (duration := fact_duration_days(component)) is not None
                    and 0 < duration <= 380
                    and (_parse_date(component.get("end")) or date.max) < min(reader_starts)
                )
            )
    return accessions


def _normalize_ifrs_primary(
    companyfacts: dict[str, Any], as_of: datetime, documents: Iterable[RawDocument]
) -> dict[str, Any]:
    """Expose reported IFRS cash facts without applying US-GAAP debt/interest assumptions."""
    mapping = {
        "cash": "CashAndCashEquivalents",
        "operating_cash_flow": "CashFlowsFromUsedInOperatingActivities",
        "capital_expenditure_ppe": (
            "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"
        ),
        "capital_expenditure_exploration": "PurchaseOfExplorationAndEvaluationAssets",
        "capital_expenditure_intangibles": (
            "PurchaseOfIntangibleAssetsClassifiedAsInvestingActivities"
        ),
        "revenue": "Revenue",
        "net_income": "ProfitLoss",
        "interest_paid_operating": "InterestPaidClassifiedAsOperatingActivities",
        "interest_paid_financing": "InterestPaidClassifiedAsFinancingActivities",
        "noncontrolling_interest_book_equity": "NoncontrollingInterests",
        "reported_borrowings": "Borrowings",
        "reported_lease_liabilities": "LeaseLiabilities",
    }
    instants = {
        "cash",
        "noncontrolling_interest_book_equity",
        "reported_borrowings",
        "reported_lease_liabilities",
    }
    facts = {
        concept: {"units": {unit: list(rows) for unit, rows in data.get("units", {}).items()}}
        for concept, data in companyfacts.get("facts", {}).get("ifrs-full", {}).items()
    }
    for raw in documents:
        form = str(raw.provider_metadata.get("form") or "")
        if (
            raw.published_at > as_of
            or form not in {"20-F", "20-F/A", "40-F", "40-F/A"}
            or not authenticated_primary_document(
                raw, companyfacts, accession=raw.provider_id, form=form
            )
        ):
            continue
        soup = parse_primary(raw.raw_bytes)
        contexts, units = primary_contexts_and_units(soup)
        for item in soup.find_all("ix:nonfraction"):
            concept = str(item.get("name", "")).removeprefix("ifrs-full:")
            if item.get("name") != "ifrs-full:" + concept or concept not in mapping.values():
                continue
            context_id = str(item.get("contextref") or "")
            context = contexts.get(context_id)
            if context is None or context[1:] != (str(companyfacts["cik"]).zfill(10), True):
                continue
            period = soup.find(None, attrs={"id": context_id})
            if period is None:
                continue
            instant = period.find("xbrli:instant")
            start, end = period.find("xbrli:startdate"), period.find("xbrli:enddate")
            if instant is None and (start is None or end is None):
                continue
            if instant is not None:
                period_end = instant.get_text()
            elif end is not None:
                period_end = end.get_text()
            else:
                continue
            if period_end > as_of.date().isoformat():
                continue
            values = inline_primary_values(
                item,
                period_end=context[0],
                issuer_cik=str(companyfacts["cik"]).zfill(10),
                contexts={context_id: context},
                units=units,
                require_aggregate_context=True,
            ).get("ifrs-full:" + concept, set())
            if len(values) != 1:
                continue
            row = {
                "val": str(next(iter(values))),
                "end": period_end,
                "filed": raw.published_at.date().isoformat(),
                "accn": raw.provider_id,
                "form": form,
                "fp": "FY",
                "primary_reconciliation": primary_proof(raw) | {"context_id": context_id},
            }
            if start is not None:
                row["start"] = start.get_text()
            rows = facts.setdefault(concept, {}).setdefault("units", {}).setdefault("USD", [])
            same = [
                old
                for old in rows
                if old.get("accn") == row["accn"]
                and old.get("start") == row.get("start")
                and old.get("end") == row["end"]
            ]
            if not same:
                rows.append(row)
            elif any(Decimal(str(old["val"])) != Decimal(str(row["val"])) for old in same):
                # Keep the disagreement until all repeated inline facts are collected.
                rows.append(row)
    conflicts: list[dict[str, Any]] = []
    for concept, definition in facts.items():
        for unit, rows in definition.get("units", {}).items():
            groups: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = {}
            for row in rows:
                groups.setdefault((row.get("accn"), row.get("start"), row.get("end")), []).append(
                    row
                )
            bad = {
                identity
                for identity, group in groups.items()
                if len({Decimal(str(row["val"])) for row in group}) > 1
            }
            conflicts.extend(
                {"concept": concept, "unit": unit, "source_period": identity}
                for identity in sorted(bad, key=str)  # set order varies per process
            )
            rows[:] = [
                row
                for row in rows
                if (row.get("accn"), row.get("start"), row.get("end")) not in bad
            ]
    carrier = {"facts": {"us-gaap": facts}}
    metrics = _share_count_metrics(companyfacts, as_of)
    for name in ("current_shares", "weighted_average_diluted_shares"):
        if name in metrics:
            metrics[name] = typed_metric_payload(name, metrics[name], as_of)
    for name, concept in mapping.items():
        fact = _latest_point_in_time(carrier, (concept,), as_of, annual=name not in instants)
        if (
            fact is None
            or fact.get("unit") != "USD"
            or (name in instants and fact.get("start"))
            or str(fact.get("end")) > as_of.date().isoformat()
        ):
            continue
        payload = _fact_payload(fact) | {
            "concept": "ifrs-full:" + concept,
            "accounting_basis": "IFRS",
        }
        metrics[name] = typed_metric_payload(name, payload, as_of)
        if name == "operating_cash_flow":
            metrics[name]["treatments"] = CashFlowTreatments().model_dump(mode="json")
    ocf = metrics.get("operating_cash_flow", {})
    for name in set(mapping) - instants - {"operating_cash_flow"}:
        value = metrics.get(name)
        if value and (value.get("start"), value.get("end")) != (ocf.get("start"), ocf.get("end")):
            del metrics[name]
    capex = {
        key: value
        for key, value in metrics.items()
        if key.startswith("capital_expenditure_")
        and (value.get("start"), value.get("end")) == (ocf.get("start"), ocf.get("end"))
    }
    if capex:
        first = next(iter(capex.values()))
        payload = first | {
            "value": str(sum((Decimal(value["value"]) for value in capex.values()), Decimal(0))),
            "concept": "IFRSEconomicCapitalExpenditure",
            "unit": "USD",
            "form": "calculated",
            "components": capex,
            "coverage": {
                "status": "partial",
                "included": list(capex),
                "reason": "IFRS_investment_components_need_economic_capex_proof",
            },
        }
        metrics["capital_expenditure"] = typed_metric_payload("capital_expenditure", payload, as_of)
    ownership = metrics.get("noncontrolling_interest_book_equity")
    if ownership and Decimal(ownership["value"]) != 0:
        metrics["noncontrolling_ownership"] = {
            "status": "reported_interests",
            "issuer_cik": str(companyfacts["cik"]).zfill(10),
            "period_end": ownership["end"],
            "currency": "USD",
            "observations": {"noncontrolling_interest_book_equity": ownership},
            "treatment": "book_equity_observations_not_market_value_or_cash_flow_deductions",
        }
    metrics["financial_reporting_coverage"] = {
        "accounting_basis": "IFRS",
        "status": "source_conflict" if conflicts else "reported_cash_facts",
        "source_conflicts": conflicts,
        "valuation_requirements": [
            "IFRS_interest_cashflow_classification",
            "current_borrowing_lease_and_other_claims_reconciliation",
            "parent_attributable_cashflow_or_source_bounded_ownership_claim",
        ],
        "reported_operating_cashflow_positive": Decimal(ocf["value"]) > 0 if ocf else None,
    }
    return metrics


def normalize_companyfacts(
    companyfacts: dict[str, Any],
    as_of: datetime,
    *,
    primary_documents: Iterable[RawDocument] = (),
    supplementary_documents: Iterable[RawDocument] = (),
) -> dict[str, Any]:
    """Map common XBRL concepts without discarding the source observation."""
    with primary_parse_cache():
        return _normalize_companyfacts(
            companyfacts,
            as_of,
            primary_documents=primary_documents,
            supplementary_documents=supplementary_documents,
        )


def _normalize_companyfacts(
    companyfacts: dict[str, Any],
    as_of: datetime,
    *,
    primary_documents: Iterable[RawDocument] = (),
    supplementary_documents: Iterable[RawDocument] = (),
) -> dict[str, Any]:

    primary_documents = tuple(primary_documents)
    supplementary_documents = tuple(supplementary_documents)
    framework = financial_reporting_framework(companyfacts, as_of)
    if framework["status"] != "selected":
        return {"financial_reporting_framework": framework}
    if framework["framework"] == "ifrs-full":
        parent_metrics = ifrs_parent_metrics(
            str(companyfacts.get("cik") or "").zfill(10),
            as_of,
            primary_documents,
            supplementary_documents,
        )
        native_layout_failure = None
        if parent_metrics is None:
            try:
                parent_metrics = sec_native_parent_metrics(
                    str(companyfacts.get("cik") or "").zfill(10),
                    as_of,
                    primary_documents,
                    supplementary_documents,
                )
            except NativeFinancialLayoutUnsupported as error:
                native_layout_failure = str(error)
        if parent_metrics is not None:
            parent_metrics["financial_reporting_framework"] = framework
            parent_metrics["financial_reporting_coverage"] = {
                "accounting_basis": "IFRS",
                "status": "parent_earnings_only",
                "valuation_requirements": ["current_mandatory_funding_review"],
            }
            return parent_metrics
        ifrs_metrics = _normalize_ifrs_primary(companyfacts, as_of, primary_documents)
        ifrs_metrics["financial_reporting_framework"] = framework
        if native_layout_failure is not None:
            ifrs_metrics["parent_common_earnings"] = {
                "status": "unsupported",
                "reason": "SEC_native_parent_financial_layout_unsupported",
                "detail": native_layout_failure,
            }
        ifrs_metrics["current_capital_reconciliation"] = {
            "contract": CURRENT_CAPITAL_CONTRACT,
            "issuer_cik": str(companyfacts.get("cik") or "").zfill(10),
            "status": "reconciliation_required",
            "component_status": dict.fromkeys(
                ("cash", "current_shares", "debt_total"), "reconciliation_required"
            ),
            "reason": "IFRS_current_capital_transaction_layout_unsupported",
        }
        return ifrs_metrics
    companyfacts = _supplement_primary_cash_facts(companyfacts, as_of, primary_documents)
    metrics: dict[str, Any] = {}
    for metric, concepts in XBRL_METRICS.items():
        if metric == "diluted_shares":
            continue
        fact = _latest_point_in_time(
            companyfacts,
            concepts,
            as_of,
            annual=metric in FLOW_METRICS,
        )
        if fact is None:
            continue
        metrics[metric] = _fact_payload(fact)
    if "ContinuingOperations" in str((metrics.get("operating_cash_flow") or {}).get("concept")):
        continuing_income = _latest_point_in_time(
            companyfacts, ("IncomeLossFromContinuingOperations",), as_of, annual=True
        )
        if continuing_income is not None:
            metrics["net_income"] = _fact_payload(continuing_income)
    metrics.update(_share_count_metrics(companyfacts, as_of))
    class_shares = primary_common_class_shares(
        companyfacts, as_of, primary_documents, supplementary_documents
    )
    if class_shares is not None:
        metrics["current_shares"] = class_shares
        metrics["share_count_quality"] = {
            "status": "ok",
            "selected_method": "source_proven_equal_economic_classes",
            "current_outstanding": class_shares,
            "weighted_average_diluted": metrics.get("weighted_average_diluted_shares"),
        }
    cash_flow_end = (metrics.get("operating_cash_flow") or {}).get("end")
    if cash_flow_end:
        for metric in FLOW_METRICS - {"operating_cash_flow"}:
            observation = metrics.get(metric)
            if observation and observation.get("end") != cash_flow_end:
                del metrics[metric]
    for metric in FLOW_METRICS:
        ltm = _latest_ltm_fact(companyfacts, XBRL_METRICS[metric], as_of)
        if ltm is not None:
            metrics[f"{metric}_ltm"] = ltm
    if "ContinuingOperations" in str((metrics.get("operating_cash_flow_ltm") or {}).get("concept")):
        continuing_income_ltm = _latest_ltm_fact(
            companyfacts, ("IncomeLossFromContinuingOperations",), as_of
        )
        if continuing_income_ltm is not None:
            metrics["net_income_ltm"] = continuing_income_ltm
        else:
            metrics.pop("net_income_ltm", None)
    _reconcile_primary_flow_alias(companyfacts, metrics, as_of, primary_documents)
    _reconcile_primary_flow_alias(companyfacts, metrics, as_of, primary_documents, software=True)
    _primary_positioned_capex(companyfacts, metrics, as_of, primary_documents)
    _primary_customer_advance_funding(companyfacts, metrics, as_of, primary_documents)
    _primary_nonrecurring_operating_receipts(companyfacts, metrics, as_of, primary_documents)
    scope_mismatch = False
    for suffix in ("", "_ltm"):
        continuing = metrics.get(f"operating_cash_flow{suffix}") or {}
        if "ContinuingOperations" not in str(continuing.get("concept")):
            continue
        consolidated = (
            _latest_ltm_fact(companyfacts, ("NetCashProvidedByUsedInOperatingActivities",), as_of)
            if suffix
            else _latest_point_in_time(
                companyfacts, ("NetCashProvidedByUsedInOperatingActivities",), as_of, annual=True
            )
        )
        if consolidated and consolidated.get("end") == continuing.get("end"):
            consolidated_value = consolidated.get("value", consolidated.get("val"))
            scope_mismatch |= Decimal(str(consolidated_value)) != Decimal(str(continuing["value"]))
    if scope_mismatch:
        # Supplemental interest is commonly consolidated even when the cash-flow
        # statement has been recast. Never capitalize sold-business interest.
        for suffix in ("", "_ltm"):
            interest = metrics.pop(f"interest_paid{suffix}", None)
            if interest is not None:
                metrics[f"interest_paid_consolidated{suffix}"] = interest
        metrics["cash_flow_scope"] = {
            "status": "continuing_operations",
            "interest_status": "continuing_interest_reconciliation_required",
            "reason": "consolidated_supplemental_interest_not_proven_continuing",
        }
    cash_flow_ltm_end = (metrics.get("operating_cash_flow_ltm") or {}).get("end")
    if cash_flow_ltm_end:
        for metric in (FLOW_METRICS | {"capital_expenditure_reported_total"}) - {
            "operating_cash_flow"
        }:
            key = f"{metric}_ltm"
            observation = metrics.get(key)
            if observation and observation.get("end") != cash_flow_ltm_end:
                del metrics[key]

    capital_expenditure = _aggregate_capital_expenditure(metrics)
    if capital_expenditure is not None:
        metrics["capital_expenditure"] = capital_expenditure
    capital_expenditure_ltm = _aggregate_capital_expenditure(metrics, suffix="_ltm")
    if capital_expenditure_ltm is not None:
        metrics["capital_expenditure_ltm"] = capital_expenditure_ltm
    _primary_component_cash_coverage(companyfacts, metrics, as_of, primary_documents)
    metrics["cash_flow_quality"] = _cash_flow_quality(metrics)

    primary_cash = _primary_cash_reconciliation(companyfacts, metrics, as_of, primary_documents)
    if primary_cash is not None:
        metrics["cash"] = primary_cash
    elif (
        incorporated_cash := _incorporated_exhibit_cash_reconciliation(
            companyfacts, metrics, as_of, supplementary_documents
        )
    ) is not None:
        metrics["cash"] = incorporated_cash
    elif (pending_cash := _primary_cash_candidate(companyfacts, as_of)) is not None:
        metrics.pop("cash", None)
        metrics["cash_primary_coverage"] = {
            "status": "primary_reconciliation_required",
            "reason": "newer_primary_cash_presentation_unreconciled",
            "accession": pending_cash["accn"],
        }

    balance_sheet_end = (metrics.get("cash") or {}).get("end")
    if balance_sheet_end:
        for metric in (key for key in XBRL_METRICS if key.startswith("debt_")):
            observation = metrics.get(metric)
            if observation and observation.get("end") != balance_sheet_end:
                del metrics[metric]
    _reconcile_debt(metrics)
    primary_debt = _primary_debt_reconciliation(companyfacts, metrics, as_of, primary_documents)
    if primary_debt is not None:
        metrics["debt_total"] = primary_debt
    _reconcile_primary_balance_sheet_debt(companyfacts, metrics, as_of, primary_documents)
    _reconcile_finance_lease_claims(companyfacts, metrics, as_of, primary_documents)
    _current_mixed_lease_claim_review(companyfacts, metrics, as_of, primary_documents)
    _noncontrolling_ownership_observations(companyfacts, metrics, as_of, primary_documents)
    _tagged_senior_claim_observations(companyfacts, metrics, as_of, primary_documents)
    for name, payload in tuple(metrics.items()):
        if isinstance(payload, dict) and "value" in payload:
            metrics[name] = typed_metric_payload(name, payload, as_of)
    metrics["parent_common_earnings"] = _primary_parent_common_earnings(
        companyfacts, as_of, primary_documents
    )
    if (
        metrics["parent_common_earnings"]["status"] != "supported"
        and supplementary_documents
        and companyfacts.get("facts", {})
        .get("us-gaap", {})
        .get("IncomeLossFromContinuingOperations")
    ):
        from itertools import chain

        forecast = primary_continuing_parent_earnings(
            str(companyfacts.get("cik", "")),
            as_of,
            chain(primary_documents, supplementary_documents),
        )
        if forecast["status"] == "supported":
            metrics["parent_common_earnings"] = forecast
    _primary_current_capital(companyfacts, metrics, as_of, primary_documents)
    metrics["financial_reporting_framework"] = framework
    return metrics
