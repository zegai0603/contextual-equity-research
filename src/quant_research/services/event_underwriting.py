from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    Candidate,
    CapitalStructureSnapshot,
    Document,
    EvidenceItem,
    FundamentalSnapshot,
    MarketEvent,
    ModelRun,
    Security,
    Source,
)
from quant_research.domain.enums import (
    EVENT_DETECTOR_TYPES,
    DetectorType,
    EvidenceTier,
    SourceType,
)
from quant_research.domain.falsifiers import (
    INTRINSIC_DOWNSIDE_MONITORING,
    event_underwritten_falsifiers,
)
from quant_research.domain.financials import (
    CapitalClaim,
    CapitalStructure,
    CashFlowAdjustment,
    CashStatus,
    FinancialMetric,
    GAAPStatus,
    LeverageStatus,
    MetricStatus,
    MetricUnit,
    PeriodType,
    SBCMethod,
    SBCTreatment,
    ShareCountDefinition,
    ShareSchedule,
    SourceReference,
    TargetPriceContract,
    TreatmentDisposition,
    ValuationMethod,
    ValuationScenario,
    ValuationTarget,
)
from quant_research.domain.source_schemas import ExtractedEvent
from quant_research.processing.companyfacts.capital import selected_capital_metric
from quant_research.processing.companyfacts.cash_flow import PRIMARY_ZERO_CASH_INTEREST_CONTRACT
from quant_research.processing.companyfacts.facts import (
    financial_component_source_metrics,
    financial_source_metric,
)
from quant_research.processing.noncontrolling_reserve import (
    NONCONTROLLING_RESERVE_SNAPSHOT_KEY,
    noncontrolling_ownership_reserve,
    noncontrolling_reserve_basis,
)
from quant_research.processing.reverse_cash_flows import (
    build_reverse_cash_flows,
    nonrecurring_operating_receipt_metric,
    select_cash_flows,
)
from quant_research.processing.share_basis import reconcile_share_basis
from quant_research.processing.valuation import (
    discounted_cash_flow_value,
    per_share_value,
    reconcile_cash_flow,
    reward_risk_entry_ceiling,
)
from quant_research.services.coverage_authentication import (
    authenticated_component_periods,
    claims_coverage_screen,
    complete_economic_capex,
    economic_sbc_is_authenticated,
    has_economic_sbc_signal,
    resolved_capex_coverage,
)
from quant_research.services.event_case_evidence import persist_event_case_evidence
from quant_research.services.fundamentals import (
    capital_debt_assumption,
    capital_inputs_are_compatible,
    cash_interest_assessment_supports_valuation,
    has_reported_noncontrolling_interests,
    has_unreconciled_current_financing_claims,
    listed_share_count,
    paid_interest_retained_in_reported_ocf,
    untagged_cash_interest_assessment,
)
from quant_research.services.market_calendar import market_data_is_current
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.reverse_expectations_inputs import _manifest_document_ids
from quant_research.services.sec_event_terms import (
    noncurrent_event_classification,
    resolved_event_model_run,
)
from quant_research.services.sec_evidence_resolution import (
    PPE_ONLY_CAPEX_RESERVE_CONTRACT,
    accepted_assumed_capex_forecast,
    reproduce_primary_component_rows,
    resolved_treasury_income_assessment,
    treasury_assessment_supports_valuation,
)
from quant_research.services.sec_obligation_resolution import (
    ASSOCIATED_CLAIM_FORMS,
    CLAIMS_GAP,
    authenticate_reserve_originals,
    claims_adjustment,
    persist_claims_evidence,
)

DISCOUNT_RATE = Decimal("0.10")
TERMINAL_GROWTH = Decimal("0.02")
EXPLICIT_FORECAST_YEARS = 5
DOWNSIDE_CASH_STRESS = Decimal("0.20")
RESTRUCTURING_SAVINGS_HAIRCUT = Decimal("0.50")
BASE_MARGINAL_CASH_TAX_RATE = Decimal("0.20")
DOWNSIDE_MARGINAL_CASH_TAX_RATE = Decimal("0.30")
MAX_FINANCIAL_PERIOD_AGE_DAYS = 550


def _decimal(value: object, blocker: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ResearchReadinessError(blocker) from error
    if not result.is_finite():
        raise ResearchReadinessError(blocker)
    return result


def _date(value: object, blocker: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError) as error:
        raise ResearchReadinessError(blocker) from error


def _money(term: dict[str, Any], name: str) -> Decimal:
    unit = str(term.get("unit") or "").casefold()
    if not unit.startswith("usd_") or unit == "usd_per_share":
        raise ResearchReadinessError(f"event_underwriting_missing_usd_{name}")
    value = _decimal(term.get("value"), f"event_underwriting_invalid_{name}")
    if unit.endswith("million") or unit.endswith("_m"):
        return value * Decimal("1000000")
    if unit.endswith("billion") or unit.endswith("_bn"):
        return value * Decimal("1000000000")
    return value


def _per_share(term: dict[str, Any], name: str) -> Decimal:
    if str(term.get("unit") or "").casefold() != "usd_per_share":
        raise ResearchReadinessError(f"event_underwriting_missing_usd_per_share_{name}")
    value = _decimal(term.get("value"), f"event_underwriting_invalid_{name}")
    if value <= 0:
        raise ResearchReadinessError(f"event_underwriting_nonpositive_{name}")
    return value


def _shares(term: dict[str, Any], name: str) -> Decimal:
    unit = str(term.get("unit") or "").casefold()
    if unit not in {"shares", "shares_million", "shares_m", "shares_billion", "shares_bn"}:
        raise ResearchReadinessError(f"event_underwriting_missing_share_unit_{name}")
    value = _decimal(term.get("value"), f"event_underwriting_invalid_{name}")
    if unit in {"shares_million", "shares_m"}:
        value *= Decimal("1000000")
    if unit in {"shares_billion", "shares_bn"}:
        value *= Decimal("1000000000")
    if value <= 0:
        raise ResearchReadinessError(f"event_underwriting_nonpositive_{name}")
    return value


def _term(terms: dict[str, Any], name: str) -> dict[str, Any]:
    term = terms.get(name)
    if not isinstance(term, dict):
        raise ResearchReadinessError(f"event_underwriting_missing_{name}")
    return term


def _period_metric(
    metrics: dict[str, Any], name: str, market_as_of: datetime, *, ltm_end: date | None = None
) -> tuple[dict[str, Any], date]:
    item = metrics.get(name)
    if not isinstance(item, dict):
        raise ResearchReadinessError(f"event_underwriting_missing_{name}")
    unit = str(item.get("unit") or "")
    if (
        not (unit == "USD" or (unit == MetricUnit.CURRENCY.value and item.get("currency") == "USD"))
        or "value" not in item
    ):
        raise ResearchReadinessError(f"event_underwriting_missing_usd_{name}")
    end = _date(item.get("end"), f"event_underwriting_missing_period_end_{name}")
    filed = _date(item.get("filed"), f"event_underwriting_missing_source_clock_{name}")
    if filed > aware_datetime(market_as_of).date() or end > aware_datetime(market_as_of).date():
        raise ResearchReadinessError(f"event_underwriting_future_source_metric_{name}")
    if (aware_datetime(market_as_of).date() - end).days > MAX_FINANCIAL_PERIOD_AGE_DAYS:
        raise ResearchReadinessError(f"event_underwriting_stale_source_metric_{name}")
    if ltm_end is not None and end != ltm_end:
        raise ResearchReadinessError(f"event_underwriting_mixed_period_cash_flows:{name}")
    _decimal(item["value"], f"event_underwriting_invalid_{name}")
    return item, end


def _event_flow_inputs(
    fundamentals: FundamentalSnapshot,
    market_as_of: datetime,
    *,
    omit_interest_addback: bool = False,
    capex_coverage: object | None = None,
    economic_sbc_authenticated: bool = False,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal, date, tuple[str, ...]]:
    """Use the reverse scanner's selected LTM set, then enforce event-writer source clocks."""

    if has_unreconciled_current_financing_claims(fundamentals):
        raise ResearchReadinessError("event_underwriting_current_financing_claim_model_unsupported")
    if (
        has_reported_noncontrolling_interests(fundamentals)
        and noncontrolling_reserve_basis(fundamentals.metrics) is None
    ):
        raise ResearchReadinessError(
            "event_underwriting_noncontrolling_ownership_model_unsupported"
        )
    operating_key = (
        "operating_cash_flow_ltm"
        if "operating_cash_flow_ltm" in fundamentals.metrics
        else "operating_cash_flow"
    )
    operating, end = _period_metric(fundamentals.metrics, operating_key, market_as_of)
    flows = select_cash_flows(fundamentals.metrics)
    if flows is None:
        raise ResearchReadinessError("event_underwriting_missing_compatible_ltm_cash_flows")
    suffix = "_ltm" if flows.selected_keys[0].endswith("_ltm") else ""
    if has_economic_sbc_signal(fundamentals.metrics, suffix) and not economic_sbc_authenticated:
        raise ResearchReadinessError("event_underwriting_economic_sbc_source_reconciliation")
    if not suffix and fundamentals.metrics.get("cash", {}).get("end") != end.isoformat():
        raise ResearchReadinessError("event_underwriting_annual_cashflow_period_not_current")
    start = _date(operating.get("start"), "event_underwriting_missing_cash_flow_start")
    if not 350 <= (end - start).days <= 380:
        raise ResearchReadinessError("event_underwriting_requires_full_year_cash_flows")

    def flow_metric(name: str) -> dict[str, Any]:
        item, _ = _period_metric(fundamentals.metrics, name + suffix, market_as_of, ltm_end=end)
        if item.get("start") != start.isoformat():
            raise ResearchReadinessError(f"event_underwriting_mixed_period_cash_flows:{name}")
        return item

    capex = flow_metric("capital_expenditure")
    sbc = flow_metric(
        flows.selected_keys[-1].removesuffix(suffix) if suffix else flows.selected_keys[-1]
    )
    interest = (
        flow_metric("interest_paid")
        if not omit_interest_addback or "interest_paid" + suffix in fundamentals.metrics
        else None
    )
    revenue = flow_metric("revenue")
    funding_coverage = fundamentals.metrics.get("customer_cash_advance_funding_coverage", {})
    if funding_coverage and (
        not isinstance(funding_coverage, dict)
        or funding_coverage.get("status") != "supported"
        or flows.customer_funding is None
    ):
        raise ResearchReadinessError("event_underwriting_incomplete_customer_cash_advance_funding")
    funding_value = Decimal("0")
    flow_keys = tuple(key for key in flows.selected_keys if key in fundamentals.metrics)
    if flows.customer_funding is not None:
        funding = flow_metric("customer_cash_advance_funding")
        funding_value = _decimal(funding["value"], "event_underwriting_invalid_customer_funding")
        flow_keys += ("customer_cash_advance_funding" + suffix,)
    capex_coverage = capex.get("coverage") if capex_coverage is None else capex_coverage
    if (
        isinstance(capex_coverage, dict)
        and capex_coverage.get("cash_normalization", {}).get("status") == "normalization_required"
    ):
        raise ResearchReadinessError(
            str(
                capex_coverage["cash_normalization"].get(
                    "reason", "nonrecurring_operating_cash_receipt_reconciliation_required"
                )
            )
        )
    if fundamentals.metrics.get("cash_flow_quality", {}).get("status") == "normalization_required":
        raise ResearchReadinessError("event_underwriting_cash_flow_normalization_required")
    forecast = accepted_assumed_capex_forecast(capex_coverage)
    forecast_supported = forecast is not None and forecast.get("productive_capex") == capex["value"]
    if not complete_economic_capex(capex_coverage) and not forecast_supported:
        raise ResearchReadinessError("event_underwriting_incomplete_economic_capex")
    operating_value = _decimal(operating["value"], "event_underwriting_invalid_operating_cash_flow")
    capex_value = _decimal(capex["value"], "event_underwriting_invalid_economic_capex")
    sbc_value = _decimal(sbc["value"], "event_underwriting_invalid_economic_sbc")
    interest_value = (
        _decimal(interest["value"], "event_underwriting_invalid_cash_interest")
        if interest is not None
        else Decimal("0")
    )
    if interest_value < 0:
        raise ResearchReadinessError("event_underwriting_invalid_cash_interest")
    if omit_interest_addback:
        interest_value = Decimal("0")  # Model addback only; the reported metric is unchanged.
    revenue_value = _decimal(revenue["value"], "event_underwriting_invalid_revenue")
    return (
        operating_value,
        capex_value,
        sbc_value,
        interest_value,
        revenue_value,
        funding_value,
        end,
        flow_keys,
    )


def _bounded_liability_zero_interest_is_authenticated(
    security: Security,
    fundamentals: FundamentalSnapshot,
    documents_by_id: dict[str, Document],
    cutoff: datetime,
) -> bool:
    assumption = capital_debt_assumption(fundamentals)
    if assumption is None:
        return False
    flows = select_cash_flows(fundamentals.metrics)
    suffix = "_ltm" if flows and flows.selected_keys[0].endswith("_ltm") else ""
    metric = fundamentals.metrics.get("interest_paid" + suffix) or {}
    coverage = fundamentals.metrics.get("interest_paid_zero_coverage" + suffix)
    sources = authenticated_component_periods(
        coverage,
        PRIMARY_ZERO_CASH_INTEREST_CONTRACT,
        fundamentals,
        documents_by_id,
        security.cik or "",
        min(aware_datetime(cutoff), aware_datetime(fundamentals.as_of)),
    )
    if (
        not sources
        or not isinstance(coverage, dict)
        or assumption["primary_reconciliation"]
        not in [period["primary_reconciliation"] for period in coverage["periods"].values()]
    ):
        return False
    try:
        if (
            Decimal(str(metric["value"])) != 0
            or metric.get("unit") != "currency"
            or metric.get("currency") != "USD"
            or metric.get("cash_status") != "cash"
            or metric.get("concept") != ("LTM(InterestPaid)" if suffix else "InterestPaid")
        ):
            return False
        for name, source in sources.items():
            period = coverage["periods"][name]
            component = metric.get("components", {}).get(name) if suffix else metric
            row = period.get("rows", {}).get("interest_paid", {})
            if (
                not isinstance(component, dict)
                or component.get("unit") != ("USD" if suffix else "currency")
                or component.get("concept") != "InterestPaid"
                or Decimal(str(component["value"])) != 0
                or any(
                    component.get(key) != period.get(key)
                    for key in ("accession", "start", "end", "filed")
                )
                or row.get("concept") != "InterestPaid"
                or row.get("source_text") != "cash paid for interest"
                or Decimal(str(row["value"])) != Decimal(str(row["cash_value"]))
                or Decimal(str(row["value"])) != 0
                or not reproduce_primary_component_rows(source.normalized_text, {"interest": row})
            ):
                return False
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return False
    return True


def _balance_periods(
    metrics: dict[str, Any], market_as_of: datetime, debt_assumption: dict[str, Any] | None = None
) -> tuple[date, date, date]:
    _, cash_end = _period_metric(metrics, "cash", market_as_of)
    debt_metrics = metrics
    debt_key = "debt_total"
    if debt_assumption:
        debt_key = "debt_upper_bound"
        debt_metrics = metrics | {
            debt_key: debt_assumption
            | {
                "filed": aware_datetime(
                    datetime.fromisoformat(debt_assumption["primary_reconciliation"]["accepted_at"])
                )
                .date()
                .isoformat()
            }
        }
    _, debt_end = _period_metric(debt_metrics, debt_key, market_as_of)
    basis = metrics.get("share_basis")
    if not isinstance(basis, dict) or basis.get("status") != "ok":
        raise ResearchReadinessError("event_underwriting_missing_reconciled_share_basis")
    share_end = _date(basis.get("share_period_end"), "event_underwriting_missing_share_basis_date")
    published = _date(
        basis.get("source_published_at"), "event_underwriting_missing_share_source_clock"
    )
    if (
        published > aware_datetime(market_as_of).date()
        or share_end > aware_datetime(market_as_of).date()
    ):
        raise ResearchReadinessError("event_underwriting_future_share_basis")
    if (aware_datetime(market_as_of).date() - share_end).days > MAX_FINANCIAL_PERIOD_AGE_DAYS:
        raise ResearchReadinessError("event_underwriting_stale_share_basis")
    return cash_end, debt_end, share_end


def _model_run_terms(
    session: Session, candidate: Candidate
) -> tuple[dict[str, Any], ModelRun, MarketEvent]:
    """Load terms from the event's persisted model response, never candidate JSON."""

    event = session.get(MarketEvent, candidate.market_event_id)
    if event is None or event.model_run_id is None:
        raise ResearchReadinessError("event_underwriting_missing_event_model_run")
    run = session.get(ModelRun, event.model_run_id)
    if run is None or not run.success or not isinstance(run.response_payload, dict):
        raise ResearchReadinessError("event_underwriting_missing_event_model_run")
    if noncurrent_event_classification(run):
        raise ResearchReadinessError("event_classification_requires_reextraction")
    try:
        extracted = ExtractedEvent.model_validate(run.response_payload)
    except ValueError as error:
        raise ResearchReadinessError("event_underwriting_invalid_event_model_run") from error
    run = resolved_event_model_run(session, candidate, run, extracted)
    extracted = ExtractedEvent.model_validate(run.response_payload)
    return extracted.underwriting_terms.model_dump(mode="json"), run, event


def _expected_term_provenance(terms: dict[str, Any], name: str) -> dict[str, Any]:
    if name == "condition":
        conditions = terms.get("conditions")
        if (
            not isinstance(conditions, list)
            or not conditions
            or not isinstance(conditions[0], dict)
        ):
            raise ResearchReadinessError("event_underwriting_missing_condition")
        return {"value": None, "unit": "source_terms", **conditions[0]}
    if name == "financing_debt_terms":
        evidence = terms.get(name)
        if not isinstance(evidence, dict):
            raise ResearchReadinessError(f"event_underwriting_missing_{name}")
        return {"value": None, "unit": "source_terms", **evidence}
    if name in {
        "effective_date",
        "forecast_period_end",
        "cash_charge_date",
        "close_date",
        "close_window_end",
        "repurchase_period_end",
    }:
        value = terms.get(name)
        evidence = terms.get(f"{name}_evidence")
        if not isinstance(value, str) or not isinstance(evidence, dict):
            raise ResearchReadinessError(f"event_underwriting_missing_{name}")
        return {"value": value, "unit": "date", **evidence}
    term = _term(terms, name)
    evidence = term.get("evidence")
    if not isinstance(evidence, dict):
        raise ResearchReadinessError(f"event_underwriting_missing_{name}")
    return {
        "value": str(_decimal(term.get("value"), f"event_underwriting_invalid_{name}")),
        "unit": term.get("unit"),
        "payer": term.get("payer"),
        "recipient": term.get("recipient"),
        "conditions": term.get("conditions"),
        **evidence,
    }


def _reject_associated_party_contradiction(
    session: Session, document: Document, name: str, text: str, issuer: Security
) -> None:
    """Reject explicit conflicting names, not unsupported semantic wording.

    These narrow source patterns are a contradiction check, not an independent
    verification of every semantic recipient/payer label or a parser admission gate.
    """
    if (
        document.source.source_type != SourceType.SEC
        or str((document.provider_metadata or {}).get("form", "")).upper().removesuffix("/A")
        not in ASSOCIATED_CLAIM_FORMS
    ):
        return
    named_party = r"(?P<party>[A-Z][\w&'-]+(?:[ \t]+[A-Z][\w&'-]+){1,9})"
    if name == "cash_consideration_per_share":
        match = re.search(
            r"under which " + named_party + r" (?:stockholders|shareholders) will receive\b",
            text,
        )
        code = "event_underwriting_corporate_action_requires_issuer_target"
    elif name == "termination_fee":
        match = re.search(r"payable by " + named_party + r"\.\s*$", text)
        code = "event_underwriting_corporate_action_requires_fee_payer"
    else:
        return
    if match is None or not issuer.cik:
        return
    source_date = document.published_at.date()
    party_ciks = {
        cik.zfill(10) if cik else None
        for cik in session.scalars(
            select(Security.cik).where(
                func.lower(Security.name) == match["party"].lower(),
                Security.active_from <= source_date,
                or_(Security.active_to.is_(None), Security.active_to >= source_date),
            )
        )
    }
    # Name inequality alone is not a contradiction: aliases and missing/ambiguous
    # identities preserve existing semantic treatment. Require a distinct known issuer.
    if len(party_ciks) == 1 and None not in party_ciks and issuer.cik.zfill(10) not in party_ciks:
        raise ResearchReadinessError(code)


def _require_term_evidence(
    session: Session,
    evidence: list[EvidenceItem],
    terms: dict[str, Any],
    names: tuple[str, ...],
    *,
    model_run: ModelRun,
    corporate_issuer: Security | None = None,
    matched_evidence_ids: list[str] | None = None,
) -> list[str]:
    """Require every used term to reproduce from the exact primary document span."""

    request_document_id = str((model_run.request_payload or {}).get("document_id") or "")
    if not request_document_id:
        raise ResearchReadinessError("event_underwriting_missing_event_document_binding")
    term_document_ids = model_run.request_payload.get("term_document_ids") or {}
    bound_document_ids = tuple(term_document_ids.get(name, request_document_id) for name in names)
    evidence_document_ids = {
        item.document_id
        for item in evidence
        if item.document_id is not None and str(item.document_id) in bound_document_ids
    }
    documents = {
        str(document.id): document
        for document in session.scalars(
            select(Document)
            .join(Source, Source.id == Document.source_id)
            .where(
                Source.evidence_tier == EvidenceTier.PRIMARY,
                Document.id.in_(evidence_document_ids),
            )
        )
    }
    document_ids: list[str] = []
    for name in names:
        expected = _expected_term_provenance(terms, name)
        start = expected.get("start")
        end = expected.get("end")
        if not isinstance(start, int) or not isinstance(end, int):
            raise ResearchReadinessError(f"event_underwriting_missing_{name}")
        matched = False
        bound_document_id = term_document_ids.get(name, request_document_id)
        for item in evidence:
            document = documents.get(str(item.document_id)) if item.document_id else None
            if (
                document is None
                or str(document.id) != bound_document_id
                or item.status != "active"
                or item.role.value != "core"
                or item.confidence < 0.70
                or item.provenance.get("underwriting_term") != name
            ):
                continue
            linked_hash = (model_run.request_payload.get("source_document_hashes") or {}).get(
                str(document.id)
            )
            if bound_document_id != request_document_id and (
                linked_hash != document.normalized_text_sha256
                or item.provenance.get("linked_event_model_run_id") != str(model_run.id)
            ):
                continue
            observed = item.provenance
            keys = ("value", "unit", "payer", "recipient", "conditions", "start", "end")
            if any(observed.get(key) != expected.get(key) for key in keys):
                continue
            if document.normalized_text[start:end] != expected.get("text"):
                continue
            if item.evidence_text != expected.get("text") or item.statement != expected.get("text"):
                continue
            if corporate_issuer is not None:
                _reject_associated_party_contradiction(
                    session, document, name, document.normalized_text[start:end], corporate_issuer
                )
            matched = True
            document_ids.append(str(document.id))
            if matched_evidence_ids is not None:
                matched_evidence_ids.append(str(item.id))
            break
        if not matched:
            raise ResearchReadinessError("event_underwriting_missing_primary_provenance:" + name)
    return list(dict.fromkeys(document_ids))


def _event_date(terms: dict[str, Any]) -> date:
    return _date(terms.get("effective_date"), "event_underwriting_missing_effective_date")


def _captured_capital_terms(
    session: Session, metrics: dict[str, Any], model_run: ModelRun, terms: dict[str, Any]
) -> frozenset[str]:
    """After strict term authentication, suppress only a source-identical applied ledger leg."""
    captured_terms: set[str] = set()
    ledger = metrics.get("current_capital_reconciliation")
    ledger = ledger if isinstance(ledger, dict) else {}
    request = model_run.request_payload or {}
    bound_ids = request.get("term_document_ids") or {}
    for event in ledger.get("events", []):
        if event["type"] != "completed_common_equity_offering":
            continue
        if event["effective_date"] != terms.get("effective_date"):
            continue
        for field, narrative, value in [
            ("cash_proceeds", event["source_text"], event["net_cash"]),
            *(
                (field, use["source_text"], use["receipt"]["value"])
                for use in event["uses"]
                for field in ("cash_repayment", "retired_debt_principal")
            ),
        ]:
            term = terms.get(field)
            if not isinstance(term, dict):
                continue
            identity = bound_ids.get(field, request.get("document_id"))
            document = session.get(Document, UUID(identity)) if identity else None
            evidence = term.get("evidence", {})
            if (
                document is not None
                and document.sha256 == event["source"]["raw_sha256"]
                and document.provider_id == event["source"]["accession"]
                and isinstance(evidence, dict)
                and evidence.get("text")
                and evidence["text"] in narrative
                and _money(term, field) == Decimal(value)
            ):
                captured_terms.add(field)
    return frozenset(captured_terms)


def _event_balance_delta(
    candidate: Candidate,
    terms: dict[str, Any],
    *,
    cash_end: date,
    debt_end: date,
    share_end: date,
    decision_date: date,
    current_debt: Decimal,
    captured_terms: frozenset[str] = frozenset(),
) -> tuple[Decimal, Decimal, Decimal, dict[str, bool]]:
    """Bridge only completed transactions after their underlying balance dates."""

    if candidate.detector_type == DetectorType.CAPITAL_ALLOCATION and terms.get(
        "repurchase_period_end"
    ):
        period_end = _date(
            terms["repurchase_period_end"], "event_underwriting_invalid_repurchase_period"
        )
        if (
            terms.get("repurchase_period_basis") != "completed_reported_period"
            or terms.get("effective_date") is not None
            or period_end > decision_date
            or cash_end < period_end
            or share_end < period_end
            or _money(_term(terms, "repurchase_cash"), "repurchase_cash") <= 0
        ):
            raise ResearchReadinessError("event_underwriting_repurchase_period_not_captured")
        _shares(_term(terms, "repurchased_shares"), "repurchased_shares")
        # Period totals are already in both balances; their end is not an execution date.
        return (
            Decimal("0"),
            Decimal("0"),
            Decimal("0"),
            {"cash": False, "debt": False, "shares": False},
        )
    effective = _event_date(terms)
    if candidate.detector_type in {DetectorType.CAPITAL_ALLOCATION, DetectorType.FINANCING} and (
        effective > decision_date
    ):
        raise ResearchReadinessError("event_underwriting_completed_event_not_effective")
    after_cash = effective > cash_end
    after_debt = effective > debt_end
    after_shares = effective > share_end
    if candidate.detector_type == DetectorType.RESTRUCTURING:
        charge_date = _date(
            terms.get("cash_charge_date"), "event_underwriting_missing_cash_charge_date"
        )
        return (
            -_money(_term(terms, "cash_restructuring_charge"), "cash_restructuring_charge")
            if charge_date > cash_end
            else Decimal("0"),
            Decimal("0"),
            Decimal("0"),
            {"cash": charge_date > cash_end, "debt": False, "shares": False},
        )
    if candidate.detector_type == DetectorType.CAPITAL_ALLOCATION:
        return (
            -_money(_term(terms, "repurchase_cash"), "repurchase_cash")
            if after_cash
            else Decimal("0"),
            Decimal("0"),
            -_shares(_term(terms, "repurchased_shares"), "repurchased_shares")
            if after_shares
            else Decimal("0"),
            {"cash": after_cash, "debt": False, "shares": after_shares},
        )
    if candidate.detector_type == DetectorType.FINANCING:
        proceeds = _money(_term(terms, "cash_proceeds"), "cash_proceeds")
        repayment = _money(_term(terms, "cash_repayment"), "cash_repayment")
        fees = _money(_term(terms, "financing_fees"), "financing_fees")
        issued = _money(_term(terms, "new_debt_principal"), "new_debt_principal")
        retired = _money(_term(terms, "retired_debt_principal"), "retired_debt_principal")
        if retired > current_debt and after_debt and "retired_debt_principal" not in captured_terms:
            raise ResearchReadinessError("event_underwriting_retired_debt_exceeds_snapshot")
        return (
            (
                (Decimal(0) if "cash_proceeds" in captured_terms else proceeds)
                - (Decimal(0) if "cash_repayment" in captured_terms else repayment)
                - fees
            )
            if after_cash
            else Decimal("0"),
            issued - (Decimal(0) if "retired_debt_principal" in captured_terms else retired)
            if after_debt
            else Decimal("0"),
            Decimal("0"),
            {"cash": after_cash, "debt": after_debt, "shares": False},
        )
    return (
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
        {
            "cash": False,
            "debt": False,
            "shares": False,
        },
    )


def _finite_event_cash_effect(
    candidate: Candidate,
    terms: dict[str, Any],
    *,
    fcff: Decimal,
    ltm_revenue: Decimal,
    ltm_end: date,
    decision_date: date,
) -> tuple[Decimal, date]:
    """Value a disclosed event window once; never carry event benefits into terminal cash."""

    period_end = _date(
        terms.get("forecast_period_end"), "event_underwriting_missing_forecast_period_end"
    )
    effective = _event_date(terms)
    if candidate.detector_type == DetectorType.EARNINGS_GUIDANCE and effective > decision_date:
        raise ResearchReadinessError("event_underwriting_event_effect_not_effective")
    if period_end <= decision_date or period_end <= effective:
        raise ResearchReadinessError("event_underwriting_invalid_event_forecast_period")
    if candidate.detector_type == DetectorType.EARNINGS_GUIDANCE:
        prior = _money(_term(terms, "guidance_prior_revenue"), "guidance_prior_revenue")
        revised = _money(_term(terms, "guidance_new_revenue"), "guidance_new_revenue")
        if prior <= 0 or revised <= prior or ltm_revenue <= 0 or fcff <= 0:
            raise ResearchReadinessError("event_underwriting_guidance_requires_positive_revision")
        # This is a stated policy proxy, capped by actual positive LTM cash conversion;
        # it does not relabel the revenue guidance as disclosed cash guidance.
        margin_proxy = min(fcff / ltm_revenue, Decimal("1"))
        return (revised - prior) * margin_proxy, period_end
    if candidate.detector_type == DetectorType.RESTRUCTURING:
        if effective <= ltm_end:
            raise ResearchReadinessError("event_underwriting_restructuring_overlap_unreconciled")
        savings = _money(_term(terms, "annual_cash_savings"), "annual_cash_savings")
        days = Decimal((period_end - effective).days)
        return savings * RESTRUCTURING_SAVINGS_HAIRCUT * days / Decimal("365"), period_end
    return Decimal("0"), decision_date


def _ordinary_equity_value(
    fcff: Decimal, *, cash: Decimal, debt: Decimal, senior_claims: Decimal
) -> Decimal:
    enterprise_value = discounted_cash_flow_value(
        fcff, Decimal("0"), EXPLICIT_FORECAST_YEARS, DISCOUNT_RATE, TERMINAL_GROWTH
    )
    return enterprise_value + cash - debt - senior_claims


def _metric(
    *,
    metric_id: str,
    name: str,
    value: Decimal,
    unit: MetricUnit,
    as_of: datetime,
    document_ids: list[str],
    claim: CapitalClaim,
    leverage: LeverageStatus,
    sbc: SBCTreatment,
    status: MetricStatus,
    gaap: GAAPStatus,
    source_metric_ids: tuple[str, ...] = (),
    assumption_label: str | None = None,
    share_definition: ShareCountDefinition | None = None,
) -> FinancialMetric:
    return FinancialMetric(
        metric_id=metric_id,
        metric_name=name,
        value=value,
        unit=unit,
        currency="USD" if unit in {MetricUnit.CURRENCY, MetricUnit.PER_SHARE} else None,
        fiscal_period="event_underwriting",
        period_type=PeriodType.LTM if unit == MetricUnit.CURRENCY else PeriodType.INSTANT,
        as_of=as_of,
        status=status,
        source=SourceReference(document=",".join(document_ids) or None),
        gaap_status=gaap,
        capital_claim=claim,
        leverage=leverage,
        cash_status=CashStatus.CASH if unit == MetricUnit.CURRENCY else CashStatus.NON_CASH,
        sbc_treatment=sbc,
        confidence=0.82,
        source_metric_ids=source_metric_ids,
        share_count_definition=share_definition,
        assumption_label=assumption_label,
    )


def event_underwritten_research_assumptions(
    session: Session, candidate: Candidate, security: Security, *, object_store: Any = None
) -> dict[str, Any]:
    """Produce a source-authenticated FCFF target for a supported event family."""

    if candidate.detector_type not in EVENT_DETECTOR_TYPES:
        raise ResearchReadinessError("event_underwriting_detector_unsupported")
    if not market_data_is_current(security.market_data_as_of) or security.last_price is None:
        raise ResearchReadinessError("event_underwriting_missing_current_market_price")
    market_as_of = security.market_data_as_of
    assert market_as_of is not None
    decision_as_of = utc_now()
    decision_date = aware_datetime(market_as_of).date()
    terms, model_run, _event = _model_run_terms(session, candidate)
    fundamentals = session.scalar(
        select(FundamentalSnapshot)
        .where(
            FundamentalSnapshot.security_id == security.id,
            FundamentalSnapshot.as_of <= decision_as_of,
        )
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    capital = session.scalar(
        select(CapitalStructureSnapshot)
        .where(
            CapitalStructureSnapshot.security_id == security.id,
            CapitalStructureSnapshot.as_of <= decision_as_of,
        )
        .order_by(CapitalStructureSnapshot.as_of.desc())
    )
    if fundamentals is None or capital is None:
        raise ResearchReadinessError("event_underwriting_missing_current_common_equity_bridge")
    # Snapshot calculation timestamps may follow the market close. The source-period
    # and filing clocks below are the point-in-time controls, not refresh timestamps.
    if not capital_inputs_are_compatible(capital, fundamentals):
        raise ResearchReadinessError("event_underwriting_incompatible_capital_inputs")
    basis = reconcile_share_basis(
        selected_capital_metric(fundamentals.metrics, "current_shares"),
        fundamentals.metrics.get("share_actions_coverage"),
        price_as_of=market_as_of,
        as_of=decision_as_of,
    )
    if (
        basis.get("status") != "ok"
        or listed_share_count(security, Decimal(str(basis["shares"]))) != capital.current_shares
    ):
        raise ResearchReadinessError("event_underwriting_incompatible_capital_inputs")
    debt_assumption = capital_debt_assumption(fundamentals)
    flows = select_cash_flows(fundamentals.metrics)
    operating_key = flows.selected_keys[0] if flows else "operating_cash_flow_ltm"
    interest_key = "interest_paid_ltm" if operating_key.endswith("_ltm") else "interest_paid"
    # Retaining paid interest understates this fixed-stress enterprise model; missing is not zero.
    retained_interest_supported = paid_interest_retained_in_reported_ocf(
        fundamentals.metrics, operating_key
    )
    # The reverse screen and publication share this receipt for debt without an interest tag.
    cash_interest = untagged_cash_interest_assessment(fundamentals, operating_key)
    untagged_interest = (
        cash_interest if cash_interest_assessment_supports_valuation(cash_interest) else None
    )
    assumed_capital_cash = (
        selected_capital_metric(fundamentals.metrics, "cash").get("status") == "assumed"
    )
    if assumed_capital_cash and not retained_interest_supported:
        raise ResearchReadinessError("event_underwriting_cash_proxy_requires_consolidated_gaap_ocf")
    omit_interest_addback = retained_interest_supported and (
        interest_key not in fundamentals.metrics or assumed_capital_cash
    )
    capex_key = flows.selected_keys[1] if flows else "capital_expenditure_ltm"
    capex_payload = fundamentals.metrics.get(capex_key, {})
    capex_coverage = capex_payload.get("coverage", {}) if isinstance(capex_payload, dict) else {}
    economic_sbc_signal = has_economic_sbc_signal(
        fundamentals.metrics, "_ltm" if operating_key.endswith("_ltm") else ""
    )
    filing_documents = {}
    claims_screen: dict[str, Any] = {}
    if flows is not None:
        document_ids = _manifest_document_ids(fundamentals)
        filing_documents = (
            {
                str(document.id): document
                for document in session.scalars(
                    select(Document).where(Document.id.in_(document_ids))
                )
            }
            if document_ids
            else {}
        )
        claims_screen, _ = claims_coverage_screen(
            security, fundamentals, decision_as_of, filing_documents
        )
        try:
            capex_coverage = resolved_capex_coverage(
                security,
                fundamentals,
                flows,
                claims_screen,
                filing_documents,
                decision_as_of,
                object_store=object_store,
                review_cash=True,
            )
        except ValueError as error:
            raise ResearchReadinessError("economic_capex_original_source_unreconciled") from error
    claims_resolution = claims_screen.get("obligation_resolution", {})
    assumed_reserve = claims_resolution.get("status") == "assumed_reserve"
    if claims_resolution.get("method") and not assumed_reserve:
        raise ResearchReadinessError("event_underwriting_unreconciled_liability_reserve")
    authenticate_reserve_originals(
        claims_resolution, filing_documents, object_store=object_store, cutoff=decision_as_of
    )
    additional_claims = claims_adjustment(claims_resolution) if assumed_reserve else Decimal("0")
    if assumed_reserve and (
        capital.other_senior_claims != 0
        or debt_assumption
        or candidate.detector_type == DetectorType.CORPORATE_ACTION
    ):
        raise ResearchReadinessError("event_underwriting_overlapping_or_incompatible_claim_reserve")
    economic_sbc_authenticated = economic_sbc_is_authenticated(
        security, fundamentals, filing_documents, decision_as_of
    )
    operating_cash, capex, sbc, interest, revenue, funding, ltm_end, flow_keys = _event_flow_inputs(
        fundamentals,
        decision_as_of,
        omit_interest_addback=omit_interest_addback,
        capex_coverage=capex_coverage,
        economic_sbc_authenticated=economic_sbc_authenticated,
    )
    treasury_assessment = resolved_treasury_income_assessment(
        fundamentals,
        filing_documents,
        security.cik or "",
        decision_as_of,
        object_store=object_store,
    )
    treasury_status = treasury_assessment.get("status")
    if treasury_assessment.get(
        "contract"
    ) != "sec-treasury-income-assessment.v1" or treasury_status not in {
        "assumed",
        "not_identified",
    }:
        raise ResearchReadinessError("event_underwriting_treasury_income_normalization_unresolved")
    treasury_forecast = treasury_assessment if treasury_status == "assumed" else None
    if treasury_forecast:
        if (
            not treasury_assessment_supports_valuation(treasury_forecast)
            or not retained_interest_supported
        ):
            raise ResearchReadinessError("event_underwriting_treasury_forecast_scope_unreconciled")
        omit_interest_addback = True
        interest = Decimal("0")
    if (
        capital.debt > 0
        and interest <= 0
        and not omit_interest_addback
        and not _bounded_liability_zero_interest_is_authenticated(
            security, fundamentals, filing_documents, decision_as_of
        )
    ):
        raise ResearchReadinessError("event_underwriting_missing_cash_interest")
    try:
        receipt = nonrecurring_operating_receipt_metric(fundamentals.metrics, decision_as_of)
    except ValueError as error:
        raise ResearchReadinessError(
            "event_underwriting_nonrecurring_operating_receipts_source_reconciliation"
        ) from error
    receipt_value = receipt.value if receipt is not None else Decimal("0")
    treasury_haircut = Decimal(treasury_forecast["value"]) if treasury_forecast else Decimal("0")
    capex_forecast = accepted_assumed_capex_forecast(capex_coverage)
    ppe_only_reserve = bool(
        capex_forecast and capex_forecast["contract"] == PPE_ONLY_CAPEX_RESERVE_CONTRACT
    )
    capex_reserve = Decimal(capex_forecast["reserve_amount"]) if capex_forecast else Decimal("0")
    if receipt is not None:
        flow_keys += ("nonrecurring_operating_cash_receipts_ltm",)
    fcff_base = (
        operating_cash
        - receipt_value
        - treasury_haircut
        - capex_reserve
        - capex
        - sbc
        - funding
        + interest * (Decimal("1") - BASE_MARGINAL_CASH_TAX_RATE)
    )
    fcff_downside = (
        operating_cash
        - receipt_value
        - treasury_haircut
        - capex_reserve
        - capex
        - sbc
        - funding
        + interest * (Decimal("1") - DOWNSIDE_MARGINAL_CASH_TAX_RATE)
    ) * (Decimal("1") - DOWNSIDE_CASH_STRESS)
    if fcff_base <= 0 or fcff_downside <= 0:
        raise ResearchReadinessError("event_underwriting_nonpositive_source_fcff")
    cash_end, debt_end, share_end = _balance_periods(
        fundamentals.metrics, decision_as_of, debt_assumption
    )
    required = {
        DetectorType.EARNINGS_GUIDANCE: (
            "guidance_prior_revenue",
            "guidance_new_revenue",
            "effective_date",
            "forecast_period_end",
        ),
        DetectorType.RESTRUCTURING: (
            "annual_cash_savings",
            "cash_restructuring_charge",
            "effective_date",
            "forecast_period_end",
            "cash_charge_date",
        ),
        DetectorType.CAPITAL_ALLOCATION: (
            "repurchase_cash",
            "repurchased_shares",
            "repurchase_period_end" if terms.get("repurchase_period_end") else "effective_date",
        ),
        DetectorType.FINANCING: (
            "new_debt_principal",
            "retired_debt_principal",
            "cash_proceeds",
            "cash_repayment",
            "financing_fees",
            "financing_debt_terms",
            "effective_date",
        ),
        DetectorType.CORPORATE_ACTION: (
            "cash_consideration_per_share",
            "termination_fee",
            "close_date",
            "condition",
        ),
    }[candidate.detector_type]
    if candidate.detector_type == DetectorType.CORPORATE_ACTION and terms.get("close_window_end"):
        required = tuple("close_window_end" if name == "close_date" else name for name in required)
    evidence = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )
    event_evidence_ids: list[str] = []
    event_document_ids = _require_term_evidence(
        session,
        evidence,
        terms,
        required,
        model_run=model_run,
        matched_evidence_ids=event_evidence_ids,
        corporate_issuer=(
            security if candidate.detector_type == DetectorType.CORPORATE_ACTION else None
        ),
    )
    if candidate.detector_type == DetectorType.CORPORATE_ACTION:
        consideration_term = _term(terms, "cash_consideration_per_share")
        fee_term = _term(terms, "termination_fee")
        if consideration_term.get("recipient") != "issuer_shareholders":
            raise ResearchReadinessError(
                "event_underwriting_corporate_action_requires_issuer_target"
            )
        if fee_term.get("payer") != "issuer_target":
            raise ResearchReadinessError("event_underwriting_corporate_action_requires_fee_payer")
        close_date = _date(
            terms.get("close_window_end") or terms.get("close_date"),
            "event_underwriting_missing_close_date",
        )
        if close_date <= decision_date:
            raise ResearchReadinessError("event_underwriting_close_date_not_future")
        cash_delta = debt_delta = share_delta = Decimal("0")
        applied = {"cash": False, "debt": False, "shares": False}
        finite_effect = Decimal("0")
        finite_effect_end = close_date
    else:
        captured_terms = _captured_capital_terms(session, fundamentals.metrics, model_run, terms)
        cash_delta, debt_delta, share_delta, applied = _event_balance_delta(
            candidate,
            terms,
            cash_end=cash_end,
            debt_end=debt_end,
            share_end=share_end,
            decision_date=decision_date,
            current_debt=capital.debt,
            captured_terms=frozenset(captured_terms),
        )
        if candidate.detector_type in {DetectorType.EARNINGS_GUIDANCE, DetectorType.RESTRUCTURING}:
            finite_effect, finite_effect_end = _finite_event_cash_effect(
                candidate,
                terms,
                fcff=fcff_base,
                ltm_revenue=revenue,
                ltm_end=ltm_end,
                decision_date=decision_date,
            )
        else:
            finite_effect = Decimal("0")
            finite_effect_end = decision_date
    projected_shares = capital.current_shares + share_delta
    projected_debt = capital.debt + debt_delta
    projected_cash = capital.cash + cash_delta
    if projected_shares <= 0 or projected_debt < 0 or projected_cash < 0:
        raise ResearchReadinessError("event_underwriting_invalid_common_equity_bridge")
    base_equity = _ordinary_equity_value(
        fcff_base,
        cash=projected_cash,
        debt=projected_debt,
        senior_claims=capital.other_senior_claims + additional_claims,
    )
    downside_equity = _ordinary_equity_value(
        fcff_downside,
        cash=projected_cash,
        debt=projected_debt,
        senior_claims=capital.other_senior_claims + additional_claims,
    )
    finite_effect_pv = Decimal("0")
    if finite_effect:
        years = Decimal((finite_effect_end - decision_date).days) / Decimal("365")
        finite_effect_pv = finite_effect / ((Decimal("1") + DISCOUNT_RATE) ** years)
        base_equity += finite_effect_pv
    if candidate.detector_type == DetectorType.CORPORATE_ACTION:
        consideration = _per_share(
            _term(terms, "cash_consideration_per_share"), "cash_consideration_per_share"
        )
        years = Decimal((close_date - decision_date).days) / Decimal("365")
        base_equity = (
            consideration * capital.current_shares / ((Decimal("1") + DISCOUNT_RATE) ** years)
        )
        downside_equity -= _money(_term(terms, "termination_fee"), "termination_fee")
    ownership_reserve: dict[str, Any] | None = None
    ownership_reserve_value = Decimal("0")
    if has_reported_noncontrolling_interests(fundamentals):
        # The screen's reserve: max(carrying value, outside earnings share x the
        # pre-reserve base equity), deducted once from base and downside as a senior claim.
        ownership_reserve = (
            noncontrolling_ownership_reserve(
                noncontrolling_reserve_basis(fundamentals.metrics), base_equity
            )
            if candidate.detector_type != DetectorType.CORPORATE_ACTION
            else None
        )
        if ownership_reserve is None:
            raise ResearchReadinessError(
                "event_underwriting_noncontrolling_ownership_model_unsupported"
            )
        reserve_value = Decimal(ownership_reserve["value"])
        if base_equity - reserve_value - security.last_price * projected_shares <= 0:
            raise ResearchReadinessError("event_underwriting_outside_ownership_exceeds_capacity")
        base_equity -= reserve_value
        downside_equity -= reserve_value
        ownership_reserve_value = reserve_value
    if base_equity <= downside_equity or downside_equity <= 0:
        raise ResearchReadinessError("event_underwriting_invalid_base_downside_ordering")
    debt_endpoints: list[dict[str, Any]] = []
    if debt_assumption:
        for endpoint in ("lower_bound", "upper_bound"):
            debt = Decimal(debt_assumption[endpoint])
            if debt + debt_delta < 0:
                raise ResearchReadinessError("event_underwriting_bounded_debt_delta_not_supported")
            base = base_equity + (
                capital.debt - debt
                if candidate.detector_type != DetectorType.CORPORATE_ACTION
                else Decimal("0")
            )
            # Any outside-ownership reserve stays at its reported-debt value; publication
            # reproduces these endpoints from the published base and downside.
            downside = downside_equity + capital.debt - debt
            if base <= downside or downside <= 0:
                raise ResearchReadinessError(
                    "event_underwriting_bounded_capital_invalid_base_downside_ordering"
                )
            ceiling = reward_risk_entry_ceiling(
                base / projected_shares, downside / projected_shares
            )
            debt_endpoints.append(
                {
                    "endpoint": endpoint,
                    "debt": str(debt),
                    "base_equity_value": str(base),
                    "downside_equity_value": str(downside),
                    "base_value_per_share": str(base / projected_shares),
                    "downside_value_per_share": str(downside / projected_shares),
                    "derived_entry_ceiling": str(ceiling),
                    "crosses_entry_ceiling": security.last_price > ceiling,
                }
            )

    # Validation above uses the fresh clock; repeated calculation is not a new
    # financial observation. Preserve the immutable source/market decision identity.
    as_of = max(
        aware_datetime(market_as_of),
        aware_datetime(fundamentals.as_of),
        aware_datetime(capital.as_of),
        aware_datetime(_event.published_at),
        *(
            aware_datetime(clock)
            for document in filing_documents.values()
            for clock in (document.published_at, document.first_seen_at, document.retrieved_at)
            if clock is not None
        ),
        *(
            aware_datetime(clock)
            for document_id in event_document_ids
            if (document := session.get(Document, UUID(document_id))) is not None
            for clock in (document.published_at, document.first_seen_at, document.retrieved_at)
            if clock is not None
        ),
    )
    docs = list(
        dict.fromkeys(
            [*fundamentals.source_document_ids, *capital.source_document_ids, *event_document_ids]
        )
    )
    capex_resolution = (
        capex_coverage.get("issuer_reported_total_resolution")
        if isinstance(capex_coverage, dict)
        else None
    )
    if isinstance(capex_resolution, dict) and isinstance(capex_resolution.get("document_id"), str):
        docs = list(dict.fromkeys([*docs, capex_resolution["document_id"]]))
    current_shares = _metric(
        metric_id=f"{candidate.id}:current-shares",
        name="current_outstanding_shares",
        value=capital.current_shares,
        unit=MetricUnit.SHARES,
        as_of=as_of,
        document_ids=docs,
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.NOT_APPLICABLE,
        sbc=SBCTreatment.ECONOMIC_DEDUCTION,
        status=MetricStatus.REPORTED,
        gaap=GAAPStatus.GAAP,
        share_definition=ShareCountDefinition.CURRENT_OUTSTANDING,
    )
    if "proforma_current_shares" in fundamentals.metrics:
        current_shares = financial_source_metric(
            selected_capital_metric(fundamentals.metrics, "current_shares")
        ).model_copy(
            update={
                "capital_claim": current_shares.capital_claim,
                "sbc_treatment": current_shares.sbc_treatment,
            }
        )
    projected = _metric(
        metric_id=f"{candidate.id}:event-projected-shares",
        name="fixed_current_shares_after_completed_sourced_event",
        value=projected_shares,
        unit=MetricUnit.SHARES,
        as_of=as_of,
        document_ids=docs,
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.NOT_APPLICABLE,
        sbc=SBCTreatment.ECONOMIC_DEDUCTION,
        status=MetricStatus.DERIVED,
        gaap=GAAPStatus.NOT_APPLICABLE,
        source_metric_ids=(current_shares.metric_id, "event:repurchased_shares"),
        share_definition=ShareCountDefinition.FIXED_CURRENT,
    )
    selected_cash = _metric(
        metric_id=f"{candidate.id}:fcff",
        name=(
            "assumed_conservative_enterprise_cash_proxy_after_paid_interest"
            if omit_interest_addback
            else "ltm_fcff_after_economic_sbc_and_policy_cash_interest_tax"
        ),
        value=fcff_base,
        unit=MetricUnit.CURRENCY,
        as_of=as_of,
        document_ids=docs,
        claim=CapitalClaim.ENTERPRISE,
        leverage=LeverageStatus.UNLEVERED,
        sbc=SBCTreatment.ECONOMIC_DEDUCTION,
        status=(
            MetricStatus.ASSUMED
            if omit_interest_addback or capex_forecast
            else MetricStatus.DERIVED
        ),
        gaap=GAAPStatus.NOT_APPLICABLE,
        source_metric_ids=tuple(
            key
            for key in flow_keys
            if not key.startswith(("restructuring_cash", "tra_payments"))
            and not (omit_interest_addback and key.startswith("interest_paid"))
        ),
        assumption_label=(
            "Reported OCF less economic capex, SBC and customer funding; retain paid-interest "
            "burden as a conservative enterprise cash proxy and omit any interest addback. "
            "Missing cash interest is not reported zero."
            if omit_interest_addback
            else None
        ),
    )
    capex_source = financial_source_metric(capex_payload)
    capex_sources = financial_component_source_metrics(capex_payload, as_of)
    if receipt is not None:
        receipt = receipt.model_copy(update={"as_of": as_of})
    funding_metric = (
        _metric(
            metric_id="customer_cash_advance_funding_ltm",
            name="reported_customer_cash_advance_funding",
            value=funding,
            unit=MetricUnit.CURRENCY,
            as_of=as_of,
            document_ids=docs,
            claim=CapitalClaim.EQUITY,
            leverage=LeverageStatus.LEVERED,
            sbc=SBCTreatment.NOT_APPLICABLE,
            status=MetricStatus.REPORTED,
            gaap=GAAPStatus.GAAP,
        )
        if funding
        else None
    )
    cash_flows = build_reverse_cash_flows(
        security_id=security.id,
        as_of=as_of,
        operating_cash_flow=operating_cash,
        capital_expenditure=capex,
        interest_paid=interest,
        assumed_tax_rate=BASE_MARGINAL_CASH_TAX_RATE,
        restructuring_cash=Decimal("0"),
        tra_payments=Decimal("0"),
        restructuring_in_cfo=False,
        tra_in_cfo=False,
        customer_cash_advance_funding=funding_metric,
        nonrecurring_operating_cash_receipts=receipt,
        capital_expenditure_source=capex_source,
        capital_expenditure_source_metrics=capex_sources,
    )
    cash_bridges = [cash_flows.owner_cash_bridge]
    if not omit_interest_addback:
        cash_bridges.append(cash_flows.unlevered_bridge)
    starting = cash_bridges[-1].output_metric
    if economic_sbc_signal and flows is not None:
        sbc_payload = fundamentals.metrics[flows.selected_keys[-1]]
        sbc_metric = financial_source_metric(sbc_payload)
    else:
        sbc_metric = _metric(
            metric_id="economic_sbc_ltm",
            name="reported_stock_based_compensation",
            value=sbc,
            unit=MetricUnit.CURRENCY,
            as_of=as_of,
            document_ids=docs,
            claim=CapitalClaim.EQUITY,
            leverage=LeverageStatus.LEVERED,
            sbc=SBCTreatment.NOT_APPLICABLE,
            status=MetricStatus.REPORTED,
            gaap=GAAPStatus.GAAP,
        )
    selected_cash = selected_cash.model_copy(
        update={
            "source_metric_ids": (starting.metric_id, sbc_metric.metric_id),
            "treatments": starting.treatments,
        }
    )
    treasury_metric = (
        _metric(
            metric_id=f"treasury-forecast:{treasury_forecast['source']['accession']}",
            name="assumed_nonoperating_income_forecast_deduction",
            value=treasury_haircut,
            unit=MetricUnit.CURRENCY,
            as_of=as_of,
            document_ids=treasury_forecast["document_ids"],
            claim=CapitalClaim.ENTERPRISE,
            leverage=LeverageStatus.NOT_APPLICABLE,
            sbc=SBCTreatment.NOT_APPLICABLE,
            status=MetricStatus.ASSUMED,
            gaap=GAAPStatus.NOT_APPLICABLE,
            assumption_label=treasury_forecast["assumption_label"],
        ).model_copy(update={"period_type": PeriodType.FORECAST})
        if treasury_forecast
        else None
    )
    capex_forecast_metric = (
        _metric(
            metric_id=f"combined-capex-forecast:{fundamentals.id}",
            name=(
                "assumed_ppe_only_capex_reserve"
                if ppe_only_reserve
                else "assumed_recurring_investment_purchase_and_net_residual_reserve"
            ),
            value=capex_reserve,
            unit=MetricUnit.CURRENCY,
            as_of=as_of,
            document_ids=capex_forecast["document_ids"],
            claim=CapitalClaim.ENTERPRISE,
            leverage=LeverageStatus.NOT_APPLICABLE,
            sbc=SBCTreatment.NOT_APPLICABLE,
            status=MetricStatus.ASSUMED,
            gaap=GAAPStatus.NOT_APPLICABLE,
            assumption_label=capex_forecast["assumption_label"],
        ).model_copy(update={"period_type": PeriodType.FORECAST})
        if capex_forecast
        else None
    )
    forecast_metrics = tuple(
        metric for metric in (treasury_metric, capex_forecast_metric) if metric is not None
    )
    if forecast_metrics:
        selected_cash = selected_cash.model_copy(
            update={
                "source_metric_ids": (
                    *selected_cash.source_metric_ids,
                    *(metric.metric_id for metric in forecast_metrics),
                ),
                "assumption_label": (selected_cash.assumption_label or "")
                + " "
                + " ".join(metric.assumption_label or "" for metric in forecast_metrics),
            }
        )
    cash_bridges.append(
        reconcile_cash_flow(
            bridge_id=f"{candidate.id}:normalized-cash-after-sbc",
            starting_metric=starting,
            source_metrics=(
                sbc_metric,
                *forecast_metrics,
                *(
                    financial_component_source_metrics(sbc_payload, as_of)
                    if economic_sbc_signal
                    else ()
                ),
            ),
            adjustments=(
                CashFlowAdjustment(
                    adjustment_id="deduct-economic-sbc",
                    label="Economic SBC cost",
                    amount=-sbc,
                    source_metric_ids=(sbc_metric.metric_id,),
                    source_value_factors={sbc_metric.metric_id: Decimal("-1")},
                    recurring=True,
                    disposition=TreatmentDisposition.DEDUCTED,
                ),
                *(
                    (
                        CashFlowAdjustment(
                            adjustment_id="deduct-assumed-treasury-income",
                            label="Assumed nonoperating-income forecast deduction",
                            amount=-treasury_haircut,
                            source_metric_ids=(treasury_metric.metric_id,),
                            source_value_factors={treasury_metric.metric_id: Decimal("-1")},
                            recurring=True,
                            disposition=TreatmentDisposition.DEDUCTED,
                        ),
                    )
                    if treasury_metric
                    else ()
                ),
                *(
                    (
                        CashFlowAdjustment(
                            adjustment_id="deduct-assumed-combined-capex-reserve",
                            label=(
                                "Assumed capex reserve beside PP&E-only capex"
                                if ppe_only_reserve
                                else "Assumed recurring investment purchases and net "
                                "residual reserve"
                            ),
                            amount=-capex_reserve,
                            source_metric_ids=(capex_forecast_metric.metric_id,),
                            source_value_factors={capex_forecast_metric.metric_id: Decimal("-1")},
                            recurring=True,
                            disposition=TreatmentDisposition.DEDUCTED,
                        ),
                    )
                    if capex_forecast_metric
                    else ()
                ),
            ),
            output_metric=selected_cash,
        )
    )
    reference = _metric(
        metric_id=f"{candidate.id}:reference-price",
        name="current_review_price",
        value=security.last_price,
        unit=MetricUnit.PER_SHARE,
        as_of=as_of,
        document_ids=[],
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.NOT_APPLICABLE,
        sbc=SBCTreatment.NOT_APPLICABLE,
        status=MetricStatus.REPORTED,
        gaap=GAAPStatus.NOT_APPLICABLE,
    )

    def balance(name: str, value: Decimal, source_key: str) -> FinancialMetric:
        payload = selected_capital_metric(fundamentals.metrics, source_key)
        if (
            "proforma_" + source_key in fundamentals.metrics
            and payload.get("value") is not None
            and Decimal(str(payload["value"])) == value
        ):
            return financial_source_metric(payload)
        assumed_debt = debt_assumption if source_key == "debt_total" else None
        reserve_metric = assumed_reserve and source_key == "other_senior_claims"
        ownership_metric = ownership_reserve is not None and source_key == "other_senior_claims"
        return _metric(
            metric_id=f"{candidate.id}:{name}",
            name=name,
            value=value,
            unit=MetricUnit.CURRENCY,
            as_of=as_of,
            document_ids=[assumed_debt["accession"]] if assumed_debt else docs,
            claim=CapitalClaim.ENTERPRISE,
            leverage=LeverageStatus.NOT_APPLICABLE,
            sbc=SBCTreatment.NOT_APPLICABLE,
            status=MetricStatus.ASSUMED
            if assumed_debt or reserve_metric or ownership_metric
            else MetricStatus.REPORTED,
            gaap=GAAPStatus.NOT_APPLICABLE
            if assumed_debt or reserve_metric or ownership_metric
            else GAAPStatus.GAAP,
            source_metric_ids=("debt_upper_bound",) if assumed_debt else (source_key,),
            assumption_label=(
                "; ".join(
                    label
                    for label in (
                        claims_resolution["assumption_label"] if reserve_metric else None,
                        ownership_reserve["assumption_label"]
                        if ownership_metric and ownership_reserve is not None
                        else None,
                    )
                    if label
                )
                if reserve_metric or ownership_metric
                else assumed_debt["assumption_label"]
                if assumed_debt
                else None
            ),
        )

    scenario = ValuationScenario(
        scenario_id=f"event-underwrite:{candidate.id}",
        version=1,
        as_of=as_of,
        reference_price=reference,
        time_horizon="ordinary FCFF DCF plus finite source-bounded event effect",
        method=ValuationMethod.BASE_DOWNSIDE_SCENARIO,
        target=ValuationTarget.ENTERPRISE_VALUE,
        selected_cash_flow=selected_cash,
        share_schedule=ShareSchedule(current_shares=current_shares, projected_shares=projected),
        capital_structure=CapitalStructure(
            gross_debt=balance("gross_debt", capital.debt, "debt_total"),
            cash=balance("cash", capital.cash, "cash"),
            other_senior_claims=balance(
                "other_senior_claims",
                capital.other_senior_claims + additional_claims + ownership_reserve_value,
                "other_senior_claims",
            ),
        ),
        sbc_method=SBCMethod.OWNER_EARNINGS,
        discount_rate=DISCOUNT_RATE,
        explicit_forecast_years=EXPLICIT_FORECAST_YEARS,
        source_assumption_snapshot={
            "monitoring_policy": INTRINSIC_DOWNSIDE_MONITORING,
            "treasury_income_assessment": json.dumps(treasury_assessment, sort_keys=True),
            **(
                {"combined_capex_forecast": json.dumps(capex_forecast, sort_keys=True)}
                if capex_forecast
                else {}
            ),
            **(
                {NONCONTROLLING_RESERVE_SNAPSHOT_KEY: json.dumps(ownership_reserve, sort_keys=True)}
                if ownership_reserve is not None
                else {}
            ),
            **(
                {"treasury_income_forecast": json.dumps(treasury_forecast, sort_keys=True)}
                if treasury_forecast
                else {}
            ),
            **(
                {"cash_interest_assessment": json.dumps(untagged_interest, sort_keys=True)}
                if untagged_interest is not None and omit_interest_addback
                else {}
            ),
            **(
                {
                    "claims_reserve_policy": claims_resolution["required_model_policy"],
                    "common_equity_claims_resolution": json.dumps(
                        claims_resolution, sort_keys=True
                    ),
                }
                if assumed_reserve
                else {}
            ),
            **(
                {
                    "current_capital_reconciliation": json.dumps(
                        fundamentals.metrics["current_capital_reconciliation"], sort_keys=True
                    )
                }
                if "current_capital_reconciliation" in fundamentals.metrics
                else {}
            ),
            "economic_capex_coverage": json.dumps(capex_coverage, sort_keys=True),
            "economic_capex_source": json.dumps(
                {
                    "selected_metric": capex_source.model_dump(mode="json"),
                    "source_metrics": [metric.model_dump(mode="json") for metric in capex_sources],
                },
                sort_keys=True,
            ),
            **(
                {
                    "economic_compensation_source": json.dumps(
                        {
                            "fundamental_snapshot_id": str(fundamentals.id),
                            "selected_metric": fundamentals.metrics[flows.selected_keys[-1]],
                        },
                        sort_keys=True,
                    )
                }
                if economic_sbc_signal and flows is not None
                else {}
            ),
            **(
                {
                    "cash_flow_bridges": json.dumps(
                        [bridge.model_dump(mode="json") for bridge in cash_bridges],
                        sort_keys=True,
                    )
                }
                if cash_bridges
                else {}
            ),
            **(
                {
                    "bounded_capital": debt_assumption["assumption_label"],
                    "bounded_capital_event_contract": (
                        "cash_merger_issuer_target.v1"
                        if candidate.detector_type == DetectorType.CORPORATE_ACTION
                        else "fixed_stress_event.v1"
                    ),
                    "capital_debt_evidence_hash": debt_assumption["evidence_hash"],
                    "capital_debt_endpoints": json.dumps(debt_endpoints, sort_keys=True),
                }
                if debt_assumption
                else {}
            ),
            **(
                {"conservative_cash_proxy": selected_cash.assumption_label or ""}
                if omit_interest_addback
                else {}
            ),
            "ordinary_baseline": (
                selected_cash.assumption_label or ""
                if omit_interest_addback
                else "FCFF equals LTM operating cash flow less complete economic capex, SBC and "
                "net customer cash-advance funding classified in investing, "
                "plus after-tax cash interest addback."
            ),
            "cash_tax_policy": (
                "Modeled marginal cash-interest tax rate is 20% base and 30% downside; it is "
                "not a reported GAAP tax rate or a claimed usable tax asset."
            ),
            "event_window": (
                "Guidance and savings effects are discounted once through their cited end date "
                "and excluded from terminal cash; refinancing has no interest-savings EV uplift."
            ),
            "common_equity_bridge": (
                "Cash is added and gross debt and senior claims are deducted once. Completed "
                "post-period cash, debt, and share deltas are separately source-bounded."
            ),
            "share_policy": (
                "Economic SBC is deducted once. A completed post-basis repurchase changes fixed "
                "shares and its actual cash outlay changes cash once."
            ),
            **(
                {
                    "completed_repurchase_period": (
                        f"Repurchases through {terms['repurchase_period_end']} "
                        "are already captured "
                        "in source cash and current shares; no further cash or share adjustment."
                    )
                }
                if terms.get("repurchase_period_end")
                else {}
            ),
        },
    )
    base_metric = _metric(
        metric_id=f"{candidate.id}:base-equity",
        name="event_base_equity_value",
        value=base_equity,
        unit=MetricUnit.CURRENCY,
        as_of=as_of,
        document_ids=docs,
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.NOT_APPLICABLE,
        sbc=SBCTreatment.NOT_APPLICABLE,
        status=MetricStatus.ASSUMED,
        gaap=GAAPStatus.NOT_APPLICABLE,
        assumption_label="Modeled FCFF valuation with explicit source-bounded event terms",
    )
    downside_metric = _metric(
        metric_id=f"{candidate.id}:downside-equity",
        name="event_downside_equity_value",
        value=downside_equity,
        unit=MetricUnit.CURRENCY,
        as_of=as_of,
        document_ids=docs,
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.NOT_APPLICABLE,
        sbc=SBCTreatment.NOT_APPLICABLE,
        status=MetricStatus.ASSUMED,
        gaap=GAAPStatus.NOT_APPLICABLE,
        assumption_label="Modeled lower FCFF and no positive finite event benefit",
    )
    contract = TargetPriceContract(
        scenario=scenario, base_equity_value=base_metric, downside_equity_value=downside_metric
    )
    downside_price = per_share_value(downside_equity, projected)
    deadline = candidate.expires_at or as_of + timedelta(days=7)
    assumptions: dict[str, Any] = {
        "valuation_role": "underwritten_target",
        "valuation_contract": contract.model_dump(mode="json"),
        "underwriting_basis": "event_source_bounded",
        "catalyst_or_evidence_window": (
            f"Re-underwrite on primary event status evidence or by "
            f"{aware_datetime(deadline).date()}"
        ),
        "evidence_deadline_at": aware_datetime(deadline).isoformat(),
        "falsifiers": event_underwritten_falsifiers(
            detector_type=candidate.detector_type,
            downside_price=downside_price,
            deadline_at=aware_datetime(deadline),
            monitoring_policy=INTRINSIC_DOWNSIDE_MONITORING,
        ),
        "sensitivities": {
            "policy": "event-underwriting.v10",
            "bounded_capital": debt_assumption,
            "debt_endpoints": debt_endpoints,
            "bounded_capital_decision_safe": (
                all(not point["crosses_entry_ceiling"] for point in debt_endpoints)
                if debt_endpoints
                else None
            ),
            "cash_interest_policy": (
                "omitted_addback_after_interest_conservative_cash_proxy"
                if omit_interest_addback
                else "reported_cash_interest_after_tax_addback"
            ),
            "discount_rate": str(DISCOUNT_RATE),
            "terminal_growth": str(TERMINAL_GROWTH),
            "explicit_forecast_years": EXPLICIT_FORECAST_YEARS,
            "downside_cash_stress": str(DOWNSIDE_CASH_STRESS),
            "base_marginal_cash_interest_tax_rate": str(BASE_MARGINAL_CASH_TAX_RATE),
            "downside_marginal_cash_interest_tax_rate": str(DOWNSIDE_MARGINAL_CASH_TAX_RATE),
            "base_after_tax_interest_addback": str(
                interest * (Decimal("1") - BASE_MARGINAL_CASH_TAX_RATE)
            ),
            "downside_after_tax_interest_addback": str(
                interest * (Decimal("1") - DOWNSIDE_MARGINAL_CASH_TAX_RATE)
            ),
            "base_fcff": str(fcff_base),
            "customer_cash_advance_funding": str(funding),
            "economic_capex_coverage": capex_coverage,
            "downside_fcff": str(fcff_downside),
            "finite_event_cash_effect": str(finite_effect),
            "finite_event_cash_effect_pv": str(finite_effect_pv),
            "finite_event_effect_end": finite_effect_end.isoformat(),
            "cash_delta": str(cash_delta),
            "debt_delta": str(debt_delta),
            "share_delta": str(share_delta),
            "event_balance_applied_after_period": applied,
            "cash_flow_keys": list(flow_keys),
            "model_run_id": str(model_run.id),
            "event_document_ids": event_document_ids,
            "event_source_evidence_ids": event_evidence_ids,
            "event_source_terms": {
                name: {
                    key: value
                    for key, value in _expected_term_provenance(terms, name).items()
                    if key in {"value", "unit", "payer", "recipient", "conditions"}
                    and value is not None
                }
                for name in required
            },
            **(
                {
                    "repurchase_period_end": terms["repurchase_period_end"],
                    "repurchase_period_basis": terms["repurchase_period_basis"],
                }
                if terms.get("repurchase_period_end")
                else {}
            ),
            "closing_window_basis": terms.get("close_window_basis")
            or "disclosed_expected_close_date",
            "termination_fee_sensitivity": (
                "Deduct the full issuer termination fee in the downside as a conservative "
                "conditional exposure; no buyer reverse-fee recovery is assumed."
                if candidate.detector_type == DetectorType.CORPORATE_ACTION
                else None
            ),
        },
    }

    if assumed_reserve:
        spread = additional_claims - Decimal(claims_resolution["overlap_endpoint_amount"])
        assumptions["common_equity_claims_resolution"] = claims_resolution
        assumptions["decision_sensitivities"] = [
            {
                "gap": CLAIMS_GAP,
                "status": "assumed_reserve",
                "base_value_per_share": str(base_equity / projected_shares),
                "downside_value_per_share": str(downside_equity / projected_shares),
                "overlap_endpoint_base_value_per_share": str(
                    (base_equity + spread) / projected_shares
                ),
                "overlap_endpoint_downside_value_per_share": str(
                    (downside_equity + spread) / projected_shares
                ),
                "calculation": (
                    "Fixed stress cash forecast; full adverse assumed reserve deducted once, "
                    "with uncertain tax exposure fully incremental."
                ),
                "source_resolution": claims_resolution,
            }
        ]
        persist_claims_evidence(session, candidate, fundamentals, capital, claims_screen)

    case_hash = persist_event_case_evidence(
        session,
        candidate=candidate,
        security=security,
        fundamentals=fundamentals,
        capital=capital,
        contract=contract,
        sensitivities=assumptions["sensitivities"],
        event_evidence=[item for item in evidence if str(item.id) in event_evidence_ids],
        as_of=decision_as_of,
    )
    if case_hash is not None:
        assumptions["event_case_evidence_hash"] = case_hash
    return assumptions
