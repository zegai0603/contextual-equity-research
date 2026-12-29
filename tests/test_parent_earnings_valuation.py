import json
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from quant_research.domain.financials import (
    CapitalClaim,
    CashFlowBridge,
    CashStatus,
    LeverageStatus,
    MetricStatus,
    ParentEarningsCapitalization,
    SBCMethod,
    SBCTreatment,
    SourceReference,
    TargetPriceContract,
    ValuationScenario,
    ValuationTarget,
)
from quant_research.processing.valuation import (
    assumption_difference_report,
    parent_earnings_equity_values,
)
from quant_research.services.autonomous_assumptions import _policy_equity_values
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_valuation import prepare_valuation_contract
from tests.financial_contract_support import _metric, _scenario
from tests.trade_ready_support import _fixture_store


def earnings_scenario() -> ValuationScenario:
    source = _metric(
        "available_common_earnings",
        Decimal("100"),
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.LEVERED,
        sbc=SBCTreatment.INCLUDED,
    ).model_copy(update={"cash_status": CashStatus.NON_CASH})
    earnings = source.model_copy(
        update={
            "metric_id": "normalized-common-earnings",
            "status": MetricStatus.DERIVED,
            "source_metric_ids": (source.metric_id,),
        }
    )
    model = ParentEarningsCapitalization(
        earnings_bridge=CashFlowBridge(
            bridge_id="earnings-normalization",
            starting_metric=source,
            source_metrics=(source,),
            adjustments=(),
            output_metric=earnings,
        ),
        source_proof=SourceReference(document="source", location="authentic-reader-required"),
    )
    cash = source.model_copy(update={"sbc_treatment": SBCTreatment.ECONOMIC_DEDUCTION})
    baseline = _scenario(
        cash, sbc_method=SBCMethod.OWNER_EARNINGS, target=ValuationTarget.EQUITY_VALUE
    )
    return ValuationScenario.model_validate(
        baseline.model_dump()
        | {
            "scenario_id": "parent-earnings:fixture",
            "method": "base_downside_scenario",
            "target": "equity_value",
            "selected_cash_flow": earnings,
            "discount_rate": None,
            "terminal_growth": None,
            "first_year_convention": None,
            "explicit_forecast_years": 0,
            "cash_flow_periods": None,
            "parent_earnings_capitalization": model,
        }
    )


def test_parent_earnings_is_noncash_and_does_not_subtract_debt_again() -> None:
    scenario = earnings_scenario()
    assert parent_earnings_equity_values(scenario) == (
        Decimal("1000"),
        Decimal("80") / Decimal("0.14"),
    )
    assert scenario.selected_cash_flow.cash_status == CashStatus.NON_CASH
    assert scenario.capital_structure.gross_debt.value == 300
    assert ValuationScenario.model_validate_json(scenario.model_dump_json()) == scenario


@pytest.mark.parametrize(
    "override",
    [
        {"method": "reverse_dcf"},
        {"target": "enterprise_value"},
        {"parent_earnings_capitalization": None},
        {"sbc_method": "cash_and_dilution"},
        {"cash_flow_periods": {}},
    ],
)
def test_generic_ni_or_cash_and_enterprise_paths_cannot_borrow_earnings_exception(override) -> None:
    with pytest.raises(ValueError):
        ValuationScenario.model_validate(earnings_scenario().model_dump() | override)


@pytest.mark.parametrize(
    "field,value",
    [
        ("base_multiple", "12"),
        ("downside_earnings_stress", "0"),
        ("downside_capitalization_rate", "0.10"),
    ],
)
def test_declared_model_assumptions_cannot_be_retuned(field, value) -> None:
    model = earnings_scenario().parent_earnings_capitalization
    assert model is not None
    with pytest.raises(ValueError, match="declared capitalization"):
        ParentEarningsCapitalization.model_validate(model.model_dump() | {field: value})


def test_earnings_input_and_history_changes_are_not_target_only_authority() -> None:
    original = earnings_scenario()
    payload = original.model_dump()
    payload["selected_cash_flow"]["value"] = Decimal("101")
    with pytest.raises(ValueError, match="exact noncash equity"):
        ValuationScenario.model_validate(payload)
    current = original.model_copy(
        update={"version": 2, "source_assumption_snapshot": {"new": "source"}}
    )
    report = assumption_difference_report(original, current)
    assert {c.field for c in report.changes} >= {"source_assumption_snapshot.new", "version"}


@pytest.mark.parametrize("claims", [Decimal(80) / Decimal(".14"), Decimal(600), Decimal(1000)])
def test_finite_zero_and_negative_values_are_economic_rejections_without_a_target(claims):
    scenario = earnings_scenario()
    senior = scenario.capital_structure.other_senior_claims.model_copy(update={"value": claims})
    scenario = scenario.model_copy(
        update={
            "capital_structure": scenario.capital_structure.model_copy(
                update={"other_senior_claims": senior}
            )
        }
    )
    base, downside = parent_earnings_equity_values(scenario)
    assert base == Decimal(1000) - claims
    assert downside == Decimal(80) / Decimal(".14") - claims
    with pytest.raises(ResearchReadinessError, match="positive common-equity downside"):
        _policy_equity_values(
            scenario,
            SimpleNamespace(last_price=Decimal(1), market_data_as_of=scenario.as_of),
        )
    payload = {
        "scenario": scenario.model_dump(mode="json"),
        "base_equity_value": scenario.selected_cash_flow.model_copy(
            update={"value": base}
        ).model_dump(mode="json"),
        "downside_equity_value": scenario.selected_cash_flow.model_copy(
            update={"value": downside}
        ).model_dump(mode="json"),
    }
    with pytest.raises(ValueError, match="must be positive"):
        TargetPriceContract.model_validate(payload)
    with pytest.raises(ValueError, match="must be positive"):
        TargetPriceContract.model_validate_json(json.dumps(payload))
    with pytest.raises(ValueError, match="must be positive"):
        prepare_valuation_contract(
            {"valuation_contract": payload},
            current_price=Decimal(1),
            capital_structure=None,
            current_capital=None,
            readiness=[],
        )


@pytest.mark.parametrize("damage", ["missing_model", "nonfinite_claim"])
def test_invalid_earnings_contract_is_not_reclassified_as_economic_readiness(damage):
    scenario = earnings_scenario()
    if damage == "missing_model":
        scenario = scenario.model_copy(update={"parent_earnings_capitalization": None})
    else:
        scenario = scenario.model_copy(
            update={
                "capital_structure": scenario.capital_structure.model_copy(
                    update={
                        "other_senior_claims": (
                            scenario.capital_structure.other_senior_claims.model_copy(
                                update={"value": Decimal("NaN")}
                            )
                        )
                    }
                )
            }
        )
    with pytest.raises(ValueError):
        parent_earnings_equity_values(scenario)


def test_ordinary_preparation_reports_insufficient_earnings_downside_as_eligibility(
    session, monkeypatch
):
    from sqlalchemy import func, select

    from quant_research.db.models import Candidate, ResearchSnapshot, ValuationRun
    from quant_research.services.autonomous_policy_contract import PREPARATION_CATEGORY_ELIGIBILITY
    from quant_research.services.autonomous_research import AutonomousResearchPolicy
    from tests.trade_ready_support import _security

    security = _security(session)
    candidate = Candidate(id=uuid4(), security_id=security.id)
    scenario = earnings_scenario()
    senior = scenario.capital_structure.other_senior_claims.model_copy(
        update={"value": Decimal(600)}
    )
    scenario = scenario.model_copy(
        update={
            "capital_structure": scenario.capital_structure.model_copy(
                update={"other_senior_claims": senior}
            )
        }
    )

    def unit_economic_rejection(*_, **_kwargs):
        return _policy_equity_values(
            scenario, SimpleNamespace(last_price=Decimal(1), market_data_as_of=scenario.as_of)
        )

    monkeypatch.setattr(
        "quant_research.services.autonomous_research.lineage_aware_research_assumptions",
        unit_economic_rejection,
    )
    policy = AutonomousResearchPolicy(session, None, None, object_store=_fixture_store(session))
    prepared, blocked = [], []
    policy._prepare_candidate(
        candidate, None, None, prepared, blocked
    )  # Writer must stop before accessing portfolio/workflow or producing a target.
    assert prepared == []
    assert blocked[0]["category"] == PREPARATION_CATEGORY_ELIGIBILITY
    assert "positive common-equity downside" in blocked[0]["reason"]
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 0
    assert session.scalar(select(func.count()).select_from(ValuationRun)) == 0
