"""Unrelated provider corrections cannot replace unchanged issuer authority."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from quant_research.db.models import FilingCoverageObservation, FundamentalSnapshot
from quant_research.processing.share_basis import reconcile_share_basis
from quant_research.services.fundamentals import _same_financial_inputs
from tests.test_filing_inventory_renewal import inventory as inventory
from tests.test_filing_inventory_renewal import inventory_clock as inventory_clock
from tests.test_filing_inventory_renewal import refresh as refresh
from tests.test_filing_inventory_renewal import renew


@pytest.fixture
def renewed_actions(inventory):
    case = inventory
    original = deepcopy(case.action)
    reference = original["source_reference"]
    reference = reference.replace("/aa/" + "a" * 64, "/bb/" + "b" * 64)
    case.action = deepcopy(original) | {
        "source_reference": reference,
        "observed_at": case.at.isoformat(),
    }
    return case


def test_global_packet_change_renews_only_sec_inventory(session, renewed_actions):
    case = renewed_actions
    before = deepcopy(case.fund.metrics)
    result = renew(session, case)
    assert result is not None
    from quant_research.services.filing_coverage import persist_filing_coverage

    assert persist_filing_coverage(session, case.fund, result, case.at + timedelta(hours=1))
    assert case.fund.metrics == before
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 1


@pytest.mark.parametrize(
    "change",
    [
        "unchanged",
        "money",
        "process_date",
        "currency_proof",
        "row_reference",
        "packet_prefix",
        "future",
        "next_day",
        "incomplete",
        "missing_action",
        "forged_basis",
    ],
)
def test_exact_issuer_and_authority_required_for_reuse(renewed_actions, change):
    case = renewed_actions
    old = deepcopy(case.fund.metrics)
    previous = old["share_actions_coverage"]
    row = {
        "id": "unchanged-split",
        "type": "forward_splits",
        "effective_date": (case.at.date() - timedelta(days=1)).isoformat(),
        "process_date": (case.at.date() - timedelta(days=1)).isoformat(),
        "new_rate": "2",
        "old_rate": "1",
        "cash": "0",
        "currency": None,
        "retrieved_at": previous["observed_at"],
        "source_reference": f"{previous['source_reference']}#unchanged-split",
    }
    previous["actions"] = [row]
    old["share_basis"] = reconcile_share_basis(
        old["current_shares"],
        previous,
        price_as_of=case.security.eligibility_price_as_of,
        as_of=case.at,
    )
    assert old["share_basis"]["status"] == "ok" and old["share_basis"]["factor"] == "2"
    case.fund = SimpleNamespace(as_of=case.fund.as_of, metrics=old)
    coverage = deepcopy(case.action)
    coverage["actions"] = [
        row
        | {
            "source_reference": f"{coverage['source_reference']}#unchanged-split",
            "retrieved_at": coverage["observed_at"],
        }
    ]
    cutoff = case.at + timedelta(hours=1)
    if change == "money":
        coverage["actions"][0]["cash"] = "1"
    elif change == "process_date":
        coverage["actions"][0]["process_date"] = case.at.date().isoformat()
    elif change == "currency_proof":
        coverage["actions"][0]["currency_resolution"] = {"status": "conflict"}
    elif change == "row_reference":
        coverage["actions"][0]["source_reference"] = "unbound"
    elif change == "packet_prefix":
        coverage["source_reference"] = coverage["source_reference"].replace("/bb/", "/cc/")
    elif change == "future":
        coverage["observed_at"] = (cutoff + timedelta(seconds=1)).isoformat()
    elif change == "next_day":
        cutoff += timedelta(days=1)
        coverage["observed_at"] = cutoff.isoformat()
    elif change == "incomplete":
        coverage["complete"] = False
    elif change == "missing_action":
        coverage["actions"] = []
    basis = reconcile_share_basis(
        case.fund.metrics["current_shares"],
        coverage,
        price_as_of=case.security.eligibility_price_as_of,
        as_of=cutoff,
    )
    if change == "forged_basis":
        basis["shares"] = "999"
    incoming = case.fund.metrics | {"share_actions_coverage": coverage, "share_basis": basis}
    assert _same_financial_inputs(
        case.fund,
        incoming,
        price_as_of=case.security.eligibility_price_as_of,
        as_of=cutoff,
    ) is (change == "unchanged")


def test_ordinary_refresh_reuses_unchanged_issuer_across_global_correction(
    session,
    refresh,
    renewed_actions,
    monkeypatch,
):
    from quant_research.orchestration import fundamental_assets as assets

    case = renewed_actions
    before = deepcopy(case.fund.metrics)

    async def submissions(*args):
        return case.submissions

    async def actions(*args, **kwargs):
        return case.action, {case.security.ticker: case.action["actions"]}

    monkeypatch.setattr(assets.SecCompanyFactsSource, "get_submissions", submissions)
    monkeypatch.setattr(assets, "ensure_infrastructure", lambda: case.store)
    monkeypatch.setattr(assets, "fetch_share_action_coverage", actions)
    monkeypatch.setattr(assets, "retained_share_action_coverage", lambda *a, **kw: None)

    def forbidden(*args, **kwargs):
        raise AssertionError("unchanged issuer must not repeat financial normalization")

    monkeypatch.setattr(assets, "persist_fundamentals", forbidden)
    result = refresh.run(
        bounded=True,
        tags={"contextual/retry_fundamental_security_ids": str(case.security.id)},
    )
    assert result["facts"] == 1 and result["unchanged_filing_inventory_renewals"] == 1
    assert not result["retry_security_ids"]
    assert case.fund.metrics == before
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 1
