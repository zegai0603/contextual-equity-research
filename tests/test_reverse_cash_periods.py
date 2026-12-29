from quant_research.processing.reverse_cash_flows import select_cash_flows


def test_reverse_cash_bridge_requires_coperiod_capex_and_never_falls_back_sbc() -> None:
    metrics: dict[str, object] = {
        "operating_cash_flow_ltm": {"value": "120", "unit": "USD", "end": "2026-06-30"},
        "capital_expenditure": {"value": "10", "unit": "USD", "end": "2025-12-31"},
        "stock_based_compensation": {"value": "5", "unit": "USD", "end": "2025-12-31"},
        "interest_paid": {"value": "2", "unit": "USD", "end": "2025-12-31"},
    }
    assert select_cash_flows(metrics) is None
    metrics["capital_expenditure_ltm"] = {"value": "20", "unit": "USD", "end": "2026-06-30"}
    flows = select_cash_flows(metrics)
    assert flows is not None and flows.sbc_value is None and flows.interest_paid_value is None
    metrics["stock_based_compensation_ltm"] = {"value": "7", "unit": "USD", "end": "2026-03-31"}
    assert select_cash_flows(metrics).sbc_value is None
    metrics["capital_expenditure_ltm"] = {"value": "20", "unit": "USD", "end": "2026-03-31"}
    assert select_cash_flows(metrics) is None


def test_reverse_scan_blocks_legacy_or_unreconciled_capital_inputs() -> None:
    from datetime import UTC, datetime
    from decimal import Decimal
    from uuid import uuid4

    from quant_research.db.models import CapitalStructureSnapshot, FundamentalSnapshot, Security
    from quant_research.domain.enums import DetectorMaturity
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.services.fundamentals import CAPITAL_STRUCTURE_CALCULATION_VERSION
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
    from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding

    security = Security(id=uuid4(), ticker="TEST")
    now = datetime.now(UTC)
    fundamentals = FundamentalSnapshot(
        calculation_version="sec-companyfacts.v4", metrics={}, as_of=now
    )
    capital = CapitalStructureSnapshot(
        calculation_version=CAPITAL_STRUCTURE_CALCULATION_VERSION, cash=Decimal(0), debt=Decimal(0)
    )
    inputs = ReverseExpectationsInputs(
        fundamentals=fundamentals,
        capital=capital,
        price=(Decimal(10), now, None),
        maturity=DetectorMaturity.EXPERIMENTAL,
        filing_documents_by_id={},
    )
    # Explicit inputs make this validation independent of database reads.
    assert build_reverse_expectations_finding(None, security, now, inputs=inputs) is None
    fundamentals.calculation_version = COMPANYFACTS_CALCULATION_VERSION
    capital.calculation_version = "static-capital-claims.v4"
    assert build_reverse_expectations_finding(None, security, now, inputs=inputs) is None
    capital.calculation_version = CAPITAL_STRUCTURE_CALCULATION_VERSION
    assert build_reverse_expectations_finding(None, security, now, inputs=inputs) is None
