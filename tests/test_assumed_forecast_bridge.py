"""Forecast bridge controls use fixture amounts, not an issuer approval claim."""

import json
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from quant_research.db.models import Security
from quant_research.domain.financials import (
    CashFlowAdjustment,
    CashFlowBridge,
    MetricStatus,
    PeriodType,
    TargetPriceContract,
    TreatmentDisposition,
)
from quant_research.processing.valuation import reconcile_cash_flow
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.event_underwriting import _ordinary_equity_value
from quant_research.services.research_valuation import _validate_assumed_cash_deduction
from tests.test_event_underwriting import _candidate, _event_text, _fundamentals
from tests.trade_ready_support import _fixture_store


async def test_assumed_forecast_is_a_recurring_deduction_and_survives_readback(session):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    _fundamentals(session, security)
    day = security.market_data_as_of
    candidate = await _candidate(
        session,
        "earnings_guidance",
        _event_text(
            "earnings_guidance",
            day.strftime("%B %-d, %Y"),
            (day + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    packet = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    scenario = TargetPriceContract.model_validate(packet["valuation_contract"]).scenario
    receipt = {
        "status": "assumed",
        "reserve_amount": "772000",
        "assumption_label": "Investment purchases plus residual forecast reserve; no sale credit.",
    }
    source = scenario.selected_cash_flow.model_copy(
        update={
            "metric_id": "forecast-reserve",
            "value": Decimal(receipt["reserve_amount"]),
            "status": MetricStatus.ASSUMED,
            "period_type": PeriodType.FORECAST,
            "assumption_label": receipt["assumption_label"],
            "source": scenario.selected_cash_flow.source.model_copy(update={"document": "source"}),
        }
    )
    selected = scenario.selected_cash_flow.model_copy(
        update={
            "metric_id": "cash-after-reserve",
            "value": scenario.selected_cash_flow.value - source.value,
            "status": MetricStatus.ASSUMED,
            "assumption_label": receipt["assumption_label"],
            "source_metric_ids": (scenario.selected_cash_flow.metric_id, source.metric_id),
        }
    )
    bridge = reconcile_cash_flow(
        bridge_id="fixture-reserve",
        starting_metric=scenario.selected_cash_flow,
        source_metrics=(source,),
        adjustments=(
            CashFlowAdjustment(
                adjustment_id="deduct-reserve",
                label=receipt["assumption_label"],
                amount=-source.value,
                source_metric_ids=(source.metric_id,),
                source_value_factors={source.metric_id: Decimal("-1")},
                recurring=True,
                disposition=TreatmentDisposition.DEDUCTED,
            ),
        ),
        output_metric=selected,
    )
    scenario = scenario.model_copy(
        update={
            "selected_cash_flow": selected,
            "source_assumption_snapshot": scenario.source_assumption_snapshot
            | {
                "forecast": json.dumps(receipt, sort_keys=True),
                "cash_flow_bridges": json.dumps([bridge.model_dump(mode="json")]),
            },
        }
    )

    def validate(item):
        return _validate_assumed_cash_deduction(
            item,
            receipt,
            snapshot_key="forecast",
            metric_id=source.metric_id,
            adjustment_id="deduct-reserve",
            value_key="reserve_amount",
            source_documents="source",
        )

    assert validate(scenario) == [CashFlowBridge.model_validate(bridge)]

    def value(cash):
        return _ordinary_equity_value(
            cash, cash=Decimal("0"), debt=Decimal("0"), senior_claims=Decimal("0")
        )

    assert value(selected.value) < value(bridge.starting_metric.value)
    for defect in (
        "dropped",
        "double",
        "restored",
        "reported",
        "historical",
        "wrong_source",
        "receipt",
    ):
        snapshot = deepcopy(scenario.source_assumption_snapshot)
        rows = json.loads(snapshot["cash_flow_bridges"])
        if defect == "dropped":
            rows[0]["adjustments"] = []
        elif defect == "double":
            rows[0]["adjustments"] *= 2
        elif defect == "restored":
            rows[0]["adjustments"][0]["amount"] = receipt["reserve_amount"]
        elif defect == "reported":
            rows[0]["source_metrics"][0]["status"] = "reported"
        elif defect == "historical":
            rows[0]["source_metrics"][0]["period_type"] = "ltm"
        elif defect == "wrong_source":
            rows[0]["source_metrics"][0]["source"]["document"] = "unrelated"
        else:
            snapshot["forecast"] = json.dumps(receipt | {"reserve_amount": "0"}, sort_keys=True)
        snapshot["cash_flow_bridges"] = json.dumps(rows)
        damaged = scenario.model_copy(update={"source_assumption_snapshot": snapshot})
        try:
            validate(damaged)
        except ValueError:
            continue
        raise AssertionError(f"Forecast corruption passed: {defect}")
