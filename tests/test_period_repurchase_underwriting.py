"""Contract integration controls; financial balances here are test fixtures."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import Candidate, Security
from quant_research.domain.enums import DetectorType
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.event_underwriting import _event_balance_delta
from quant_research.services.research_errors import ResearchReadinessError
from tests.test_completed_period_repurchase import _source
from tests.test_event_underwriting import _candidate, _fundamentals
from tests.trade_ready_support import _fixture_store, _workflow


@pytest.mark.parametrize(
    "defect",
    [None, "cash_date", "share_date", "future", "point_date", "basis", "cash", "shares"],
)
def test_period_total_requires_captured_balances_without_an_execution_date(
    defect: str | None,
) -> None:
    source = _source("XRAY")
    terms = (
        DeterministicModelProvider()
        ._underwriting_terms(source["text"], issuer=source["issuer"])
        .model_dump(mode="json")
    )
    period = date(2026, 6, 30)
    dates = {"cash_end": period, "debt_end": period, "share_end": period, "decision_date": period}
    if defect in {"cash_date", "share_date", "future"}:
        key = {"cash_date": "cash_end", "share_date": "share_end", "future": "decision_date"}[
            defect
        ]
        dates[key] -= timedelta(days=1)
    elif defect == "point_date":
        terms["effective_date"] = period.isoformat()
    elif defect == "basis":
        terms.pop("repurchase_period_basis")
    elif defect in {"cash", "shares"}:
        terms["repurchase_cash" if defect == "cash" else "repurchased_shares"]["value"] = "0"
    candidate = Candidate(detector_type=DetectorType.CAPITAL_ALLOCATION)
    if defect:
        with pytest.raises(ResearchReadinessError):
            _event_balance_delta(candidate, terms, current_debt=Decimal("1000000"), **dates)
    else:
        assert _event_balance_delta(candidate, terms, current_debt=Decimal("1000000"), **dates) == (
            0,
            0,
            0,
            {"cash": False, "debt": False, "shares": False},
        )


async def test_period_terms_reach_typed_valuation_through_normal_evidence_persistence(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    _fundamentals(session, security)
    source = _source("XRAY")
    # Use the disclosed wording with the test issuer, retaining fixture financials.
    text = "Test Systems (NASDAQ: TEST)\n" + source["text"].replace(source["issuer"], security.name)
    candidate = await _candidate(session, "period-repurchase", text)
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["sensitivities"]["repurchase_period_end"] == "2026-06-30"
    for key in ("cash_delta", "debt_delta", "share_delta"):
        assert Decimal(assumptions["sensitivities"][key]) == 0
    snapshot = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    assert snapshot.valuation_run_id is not None
