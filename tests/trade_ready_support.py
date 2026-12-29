from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime, time
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.db.models import Document, FundamentalSnapshot, Security
from quant_research.domain.enums import (
    DetectorMaturity,
    DetectorType,
    EvidenceRole,
    OpportunityOrigin,
)
from quant_research.domain.falsifiers import underwritten_falsifiers
from quant_research.domain.financials import (
    CapitalClaim,
    CapitalStructure,
    CashFlowAdjustment,
    CashFlowBridge,
    CashFlowTreatments,
    CashStatus,
    DebtDefinition,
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
    TargetPriceContract,
    TreatmentDisposition,
    ValuationMethod,
    ValuationScenario,
    ValuationTarget,
)
from quant_research.domain.source_schemas import DetectorFinding, EvidenceFinding


def _security(session: Session) -> Security:
    return session.scalar(select(Security).where(Security.ticker == "TEST"))  # type: ignore[return-value]


def _finding(security: Security, maturity: DetectorMaturity) -> DetectorFinding:
    return DetectorFinding(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        security_id=security.id,
        as_of=utc_now(),
        origin_type=OpportunityOrigin.UNIVERSE_SCAN,
        variant_wedge="Price implies a permanent decline despite stable owner cash flow.",
        market_implied_assumption="Five-year implied owner-cash-flow decline is 12% annually.",
        economic_mechanism="After-interest owner cash flow accrues to common equity.",
        preliminary_valuation={"method": "reverse_equity_dcf", "flat_value": "14"},
        downside_mechanism="Cash flow falls faster than the implied decline.",
        falsifiers=("Owner cash flow falls below 80.", "Refinancing requires equity issuance."),
        evidence=(
            EvidenceFinding(
                role=EvidenceRole.CORE,
                evidence_type="sec_filing",
                statement="Owner cash flow was 100 after capex.",
                source_url="https://www.sec.gov/example",
                evidence_text="Net cash provided was 120 and capital expenditure was 20.",
                confidence=0.99,
                provenance={
                    "supports_case_pillars": [
                        "variant_wedge",
                        "market_implied_assumption",
                        "economic_mechanism",
                    ]
                },
            ),
        ),
        maturity_status=maturity,
        research_priority_score=82,
        calculation_version="fixture.v1",
    )


def _capital_structure(session: Session, security: Security) -> None:
    from quant_research.services.market_calendar import latest_completed_us_equity_session
    from tests.test_event_underwriting import _fundamentals

    quote = (
        security.market_data_as_of,
        security.eligibility_price,
        security.eligibility_price_as_of,
    )
    if not security.cik:
        security.cik = "0000123456"
    # Fixture source availability is current; stale review quotes remain independently stale.
    security.market_data_as_of = utc_now()
    security.eligibility_price = (
        security.eligibility_price or security.last_price or Decimal("8.50")
    )
    price_at = security.eligibility_price_as_of
    if price_at is None or price_at.replace(tzinfo=price_at.tzinfo or UTC) > utc_now():
        security.eligibility_price_as_of = datetime.combine(
            latest_completed_us_equity_session(utc_now()), time(20), tzinfo=UTC
        )
    try:
        _fundamentals(session, security)
    finally:
        security.market_data_as_of, security.eligibility_price, security.eligibility_price_as_of = (
            quote
        )
        session.commit()
    fundamental = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == security.id)
        .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.created_at.desc())
    )
    assert fundamental is not None
    security._fixture_cash_metrics = deepcopy(fundamental.metrics)
    from quant_research.services.sec_evidence_resolution import (
        authenticated_treasury_income_forecast,
    )

    security._fixture_treasury_assessment = authenticated_treasury_income_forecast(
        fundamental,
        {str(item.id): item for item in session.scalars(select(Document))},
        security.cik,
        utc_now(),
        object_store=_fixture_store(session),
    )
    assert security._fixture_treasury_assessment["status"] == "not_identified"


def _fixture_store(session: Session):
    from quant_research.storage import MemoryObjectStore

    return session.info.setdefault("cash_source_store", MemoryObjectStore())


def _workflow(session: Session, **kwargs):
    """Explicit retained-source injection; synthetic forecasts remain test assumptions."""
    from quant_research.services.research_workflow import ResearchWorkflow

    kwargs.setdefault("object_store", _fixture_store(session))
    return ResearchWorkflow(session, **kwargs)


def _valuation_assumptions(
    security: Security,
    *,
    base_value_per_share: Decimal = Decimal("14"),
    downside_value_per_share: Decimal = Decimal("7"),
    version: int = 1,
    catalyst: str = "Next 10-Q",
) -> dict[str, object]:
    as_of = utc_now()
    shares = Decimal("100000000")

    def metric(
        metric_id: str,
        name: str,
        value: Decimal,
        *,
        unit: MetricUnit = MetricUnit.CURRENCY,
        claim: CapitalClaim = CapitalClaim.NOT_APPLICABLE,
        leverage: LeverageStatus = LeverageStatus.NOT_APPLICABLE,
        status: MetricStatus = MetricStatus.REPORTED,
        sbc: SBCTreatment = SBCTreatment.NOT_APPLICABLE,
        share_definition: ShareCountDefinition | None = None,
    ) -> FinancialMetric:
        assumed = status == MetricStatus.ASSUMED
        return FinancialMetric(
            metric_id=metric_id,
            metric_name=name,
            value=value,
            unit=unit,
            currency="USD" if unit in (MetricUnit.CURRENCY, MetricUnit.PER_SHARE) else None,
            fiscal_period="fixture",
            period_type=PeriodType.FORECAST if assumed else PeriodType.INSTANT,
            as_of=as_of,
            status=status,
            gaap_status=GAAPStatus.NOT_APPLICABLE,
            capital_claim=claim,
            leverage=leverage,
            cash_status=CashStatus.CASH if unit == MetricUnit.CURRENCY else CashStatus.NON_CASH,
            sbc_treatment=sbc,
            treatments=CashFlowTreatments(),
            confidence=0.99 if not assumed else 0.80,
            share_count_definition=share_definition,
            assumption_label="Fixture valuation assumption" if assumed else None,
        )

    current_shares = metric(
        "fixture:current-shares",
        "selected_current_outstanding_shares",
        shares,
        unit=MetricUnit.SHARES,
        claim=CapitalClaim.EQUITY,
        sbc=SBCTreatment.DILUTION,
        share_definition=ShareCountDefinition.CURRENT_OUTSTANDING,
    )
    projected_shares = metric(
        "fixture:projected-shares",
        "projected_diluted_shares",
        shares,
        unit=MetricUnit.SHARES,
        claim=CapitalClaim.EQUITY,
        status=MetricStatus.ASSUMED,
        sbc=SBCTreatment.DILUTION,
        share_definition=ShareCountDefinition.PROJECTED_DILUTED,
    )
    scenario = ValuationScenario(
        scenario_id="fixture-target-price",
        version=version,
        as_of=as_of,
        reference_price=metric(
            "fixture:reference-price",
            "reference_price",
            Decimal(str(security.last_price)),
            unit=MetricUnit.PER_SHARE,
            claim=CapitalClaim.EQUITY,
        ),
        time_horizon="12-month review horizon",
        method=ValuationMethod.BASE_DOWNSIDE_SCENARIO,
        target=ValuationTarget.EQUITY_VALUE,
        selected_cash_flow=metric(
            "fixture:levered-cash-flow",
            "actual_levered_free_cash_flow",
            Decimal("100000000"),
            claim=CapitalClaim.EQUITY,
            leverage=LeverageStatus.LEVERED,
            status=MetricStatus.ASSUMED,
            sbc=SBCTreatment.DILUTION,
        ),
        share_schedule=ShareSchedule(
            current_shares=current_shares,
            projected_shares=projected_shares,
        ),
        capital_structure=CapitalStructure(
            gross_debt=metric(
                "fixture:gross-debt",
                "gross_debt",
                Decimal("200000000"),
                claim=CapitalClaim.ENTERPRISE,
            ),
            cash=metric(
                "fixture:cash",
                "cash",
                Decimal("100000000"),
                claim=CapitalClaim.ENTERPRISE,
            ),
            other_senior_claims=metric(
                "fixture:other-claims",
                "other_senior_claims",
                Decimal("0"),
                claim=CapitalClaim.ENTERPRISE,
            ),
            debt_definition=DebtDefinition.GROSS_DEBT,
        ),
        sbc_method=SBCMethod.CASH_AND_DILUTION,
        explicit_forecast_years=0,
        source_assumption_snapshot={
            "base": "Fixture reverse valuation and scenario bridge.",
            "downside": "Fixture downside cash-flow and equity bridge.",
        },
    )
    if hasattr(security, "_fixture_cash_metrics"):
        if not hasattr(security, "_fixture_treasury_assessment"):
            from sqlalchemy.orm import object_session

            from quant_research.services.sec_evidence_resolution import (
                authenticated_treasury_income_forecast,
            )

            fixture_session = object_session(security)
            assert fixture_session is not None
            fundamental = fixture_session.scalar(
                select(FundamentalSnapshot)
                .where(FundamentalSnapshot.security_id == security.id)
                .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.created_at.desc())
            )
            assert fundamental is not None
            security._fixture_treasury_assessment = authenticated_treasury_income_forecast(
                fundamental,
                {str(item.id): item for item in fixture_session.scalars(select(Document))},
                security.cik,
                as_of,
                object_store=_fixture_store(fixture_session),
            )
        from quant_research.processing.companyfacts.facts import (
            financial_component_source_metrics,
            financial_source_metric,
        )

        capex_payload = security._fixture_cash_metrics["capital_expenditure_ltm"]
        capex = financial_source_metric(capex_payload)
        leaves = financial_component_source_metrics(capex_payload, as_of)
        operating_payload = security._fixture_cash_metrics["operating_cash_flow_ltm"]
        operating = financial_source_metric(operating_payload)
        operating_leaves = financial_component_source_metrics(operating_payload, as_of)
        starting = scenario.selected_cash_flow.model_copy(
            update={
                "metric_id": "fixture:assumed-cash-before-capex",
                "value": scenario.selected_cash_flow.value + capex.value,
                "gaap_status": GAAPStatus.NON_GAAP,
                "source_metric_ids": (operating.metric_id, "fixture:forecast-cash-delta"),
                "assumption_label": (
                    "Synthetic forecast before sourced capex; not reported issuer cash"
                ),
            }
        )
        delta = starting.model_copy(
            update={
                "metric_id": "fixture:forecast-cash-delta",
                "value": starting.value - operating.value,
                "source_metric_ids": (),
                "assumption_label": "Explicit synthetic forecast difference from source OCF",
            }
        )
        forecast = CashFlowBridge(
            bridge_id="fixture:reported-ocf-to-assumed-forecast",
            starting_metric=operating,
            source_metrics=(operating, *operating_leaves, delta),
            adjustments=(
                CashFlowAdjustment(
                    adjustment_id="fixture:forecast-cash-delta",
                    label="Explicit synthetic forecast adjustment",
                    amount=delta.value,
                    source_metric_ids=(delta.metric_id,),
                    source_value_factors={delta.metric_id: Decimal("1")},
                    recurring=True,
                    disposition=TreatmentDisposition.ADDED_BACK,
                ),
            ),
            output_metric=starting,
        )
        scenario = scenario.model_copy(
            update={
                "selected_cash_flow": scenario.selected_cash_flow.model_copy(
                    update={
                        "source_metric_ids": (starting.metric_id, capex.metric_id),
                    }
                ),
            }
        )
        bridge = CashFlowBridge(
            bridge_id="fixture:sourced-capex-to-assumed-cash",
            starting_metric=starting,
            source_metrics=(starting, operating, *operating_leaves, delta, capex, *leaves),
            adjustments=(
                CashFlowAdjustment(
                    adjustment_id="fixture:capex",
                    label="Sourced capex deduction",
                    amount=-capex.value,
                    source_metric_ids=(capex.metric_id,),
                    source_value_factors={capex.metric_id: Decimal("-1")},
                    recurring=True,
                    disposition=TreatmentDisposition.DEDUCTED,
                ),
            ),
            output_metric=scenario.selected_cash_flow,
        )
        scenario = scenario.model_copy(
            update={
                "source_assumption_snapshot": scenario.source_assumption_snapshot
                | {
                    "treasury_income_assessment": json.dumps(
                        security._fixture_treasury_assessment, sort_keys=True
                    ),
                    "current_capital_reconciliation": json.dumps(
                        security._fixture_cash_metrics["current_capital_reconciliation"],
                        sort_keys=True,
                    ),
                    "economic_capex_metric": capex.metric_id,
                    "economic_capex_source": json.dumps(
                        {
                            "selected_metric": capex.model_dump(mode="json"),
                            "source_metrics": [leaf.model_dump(mode="json") for leaf in leaves],
                        },
                        sort_keys=True,
                    ),
                    "cash_flow_bridges": json.dumps(
                        [forecast.model_dump(mode="json"), bridge.model_dump(mode="json")],
                        sort_keys=True,
                    ),
                }
            }
        )
    contract = TargetPriceContract(
        scenario=scenario,
        base_equity_value=metric(
            "fixture:base-equity-value",
            "base_equity_value",
            base_value_per_share * shares,
            claim=CapitalClaim.EQUITY,
            status=MetricStatus.ASSUMED,
        ),
        downside_equity_value=metric(
            "fixture:downside-equity-value",
            "downside_equity_value",
            downside_value_per_share * shares,
            claim=CapitalClaim.EQUITY,
            status=MetricStatus.ASSUMED,
        ),
    )
    return {
        "valuation_role": "underwritten_target",
        "base_value_per_share": str(base_value_per_share),
        "downside_value_per_share": str(downside_value_per_share),
        "catalyst_or_evidence_window": catalyst,
        "valuation_contract": contract.model_dump(mode="json"),
        "falsifiers": underwritten_falsifiers(downside_value_per_share),
    }
