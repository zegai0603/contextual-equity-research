"""Shared typed bridge for explicitly assumed, source-calibrated common earnings."""

import json
from datetime import datetime
from decimal import Decimal
from typing import Any

from quant_research.domain.financials import (
    CapitalClaim,
    CashFlowAdjustment,
    CashFlowBridge,
    CashStatus,
    FinancialMetric,
    GAAPStatus,
    LeverageStatus,
    MetricStatus,
    MetricUnit,
    NormalizationPeriod,
    ParentEarningsCapitalization,
    PeriodType,
    SBCTreatment,
    SourceReference,
    TreatmentDisposition,
)


def parent_earnings_forecast(
    *,
    issuer_cik: str,
    as_of: datetime,
    currency: str,
    contract: str,
    periods: list[dict[str, Any]],
    source_documents: list[dict[str, Any]],
    starting_value: Decimal,
    starting_assumption: str,
    reserves: list[dict[str, Any]],
    source_metrics: list[FinancialMetric],
    forecast_policy: dict[str, Any],
) -> dict[str, Any]:
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION

    proof = {
        "contract": contract,
        "calculation_version": COMPANYFACTS_CALCULATION_VERSION,
        "issuer_cik": issuer_cik,
        "periods": periods,
        "source_documents": source_documents,
        "forecast_policy": forecast_policy,
    }
    identity = f"{issuer_cik}:{contract}:{as_of.isoformat()}"
    source = SourceReference(
        document=source_documents[0]["provider_id"], location=json.dumps(proof, sort_keys=True)
    )
    starting = FinancialMetric(
        metric_id=identity,
        metric_name="modeled_common_earnings",
        value=starting_value,
        unit=MetricUnit.CURRENCY,
        currency=currency,
        fiscal_period="source_calibrated_future_annual",
        period_type=PeriodType.FORECAST,
        as_of=as_of,
        status=MetricStatus.ASSUMED,
        source=source,
        gaap_status=GAAPStatus.NON_GAAP,
        capital_claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.LEVERED,
        cash_status=CashStatus.NON_CASH,
        sbc_treatment=SBCTreatment.INCLUDED,
        confidence=0.75,
        source_metric_ids=tuple(metric.metric_id for metric in source_metrics),
        assumption_label=starting_assumption,
    )
    sources = list(source_metrics)
    adjustments = []
    for reserve in reserves:
        amount = Decimal(str(reserve["value"]))
        if not amount.is_finite() or amount < 0:
            raise ValueError("earnings forecast reserve must be finite and nonnegative")
        if not reserve["source_metric_ids"] or not set(reserve["source_metric_ids"]) <= {
            metric.metric_id for metric in source_metrics
        }:
            raise ValueError("earnings forecast reserve requires source operands")
        metric = starting.model_copy(
            update={
                "metric_id": f"{identity}:{reserve['name']}",
                "metric_name": reserve["name"],
                "value": amount,
                "source_metric_ids": tuple(reserve["source_metric_ids"]),
                "assumption_label": reserve["assumption"],
            }
        )
        sources.append(metric)
        adjustments.append(
            CashFlowAdjustment(
                adjustment_id=reserve["name"],
                label=reserve["assumption"],
                amount=-amount,
                source_metric_ids=(metric.metric_id,),
                source_value_factors={metric.metric_id: Decimal(-1)},
                recurring=False,
                disposition=TreatmentDisposition.DEDUCTED,
            )
        )
    output = starting.model_copy(
        update={
            "metric_id": f"{identity}:normalized",
            "metric_name": "normalized_common_earnings_forecast",
            "value": starting_value + sum((item.amount for item in adjustments), Decimal(0)),
            "normalization_period": NormalizationPeriod.NORMALIZED,
            "source_metric_ids": (starting.metric_id, *(metric.metric_id for metric in sources)),
            "assumption_label": (
                starting_assumption + "; source-calibrated gain and income reserves deducted"
            ),
        }
    )
    if not output.value.is_finite() or output.value <= 0:
        return {
            "status": "unsupported",
            "reason": "nonpositive_normalized_common_earnings",
            "forecast_policy": forecast_policy,
        }
    model = ParentEarningsCapitalization(
        earnings_bridge=CashFlowBridge(
            bridge_id=f"{identity}:normalization",
            starting_metric=starting,
            source_metrics=tuple(sources),
            adjustments=tuple(adjustments),
            output_metric=output,
        ),
        source_proof=source,
    )
    return {"status": "supported", "model": model.model_dump(mode="json")}
