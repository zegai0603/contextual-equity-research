"""Native action receipts exercise writer identity, not investment qualification."""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from quant_research.db.models import FilingCoverageObservation, FundamentalSnapshot, Security
from quant_research.services import fundamentals as writer
from quant_research.services.filing_coverage import coverage_cutoff, filing_coverage_observation
from tests.test_filing_coverage_observations import _renew

NATIVE = json.loads(
    (Path(__file__).parent / "fixtures/share_action_reuse/native-clock-renewal.json").read_text()
)["rows"]


def _setup(session, monkeypatch, ticker="AGCO", change_old=None):
    raw = next(row for row in NATIVE if row["ticker"] == ticker)
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    basis = raw["share_basis"]
    security.ticker = ticker
    security.eligibility_price_as_of = datetime.fromisoformat(basis["price_as_of"])
    initial = datetime.fromisoformat(raw["as_of"])
    coverage = deepcopy(raw["share_actions_coverage"])
    if change_old:
        change_old(coverage)
    metric = {
        "current_shares": {
            "value": basis["reported_shares"],
            "end": basis["share_period_end"],
            "filed": basis["source_published_at"],
            "accession": basis["source_accession"],
            "unit": "shares",
        },
        # Controlled capital mechanics; these are not authentic issuer cash/debt claims.
        "cash": {"value": "100", "unit": "USD"},
        "debt_total": {"value": "20", "unit": "USD"},
        "share_count_quality": {"status": "ok"},
        "current_capital_reconciliation": {"component_status": {"current_shares": "supported"}},
    }
    monkeypatch.setattr(writer, "_normalize_companyfacts", lambda *a, **kw: deepcopy(metric))
    manifest = _renew(
        {
            "schema_version": "sec-issuer-filing-manifest.v2",
            "issuer_cik": security.cik,
            "issuer_security_id": str(security.id),
            "complete": True,
            "window_start": "2026-07-30T12:00:00+00:00",
            "listed_accessions": [basis["source_accession"]],
            "documents": [{"accession": basis["source_accession"], "sha256": "a" * 64}],
        },
        initial,
    )
    fund = writer.persist_fundamentals(
        session,
        security,
        {},
        initial,
        filing_evidence_manifest=manifest,
        share_actions_coverage=coverage,
    )
    session.commit()
    later = initial + timedelta(hours=2)
    renewed = deepcopy(coverage)
    renewed["observed_at"] = later.isoformat()
    for action in renewed["actions"]:
        action["retrieved_at"] = (later - timedelta(minutes=1)).isoformat()
    return SimpleNamespace(
        session=session,
        security=security,
        fund=fund,
        metrics=metric,
        manifest=manifest,
        initial=initial,
        later=later,
        coverage=renewed,
    )


def _persist(state):
    return writer.persist_fundamentals(
        state.session,
        state.security,
        {},
        state.later,
        filing_evidence_manifest=_renew(state.manifest, state.later),
        share_actions_coverage=state.coverage,
    )


@pytest.mark.parametrize("ticker", ["AGCO", "YELP"])
def test_native_clock_only_renewal_preserves_financial_capital_and_historical_authority(
    session, monkeypatch, ticker
):
    state = _setup(session, monkeypatch, ticker)
    original = deepcopy(state.fund.metrics)
    capital = writer.build_capital_structure(session, state.security, state.fund, state.initial)
    assert capital is not None
    result = _persist(state)
    session.commit()
    assert result.id == state.fund.id
    assert result.metrics == original and result.as_of == state.initial
    assert (
        writer.build_capital_structure(session, state.security, result, state.later).id
        == capital.id
    )
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 1
    proof = deepcopy(filing_coverage_observation(result, state.later))
    assert coverage_cutoff(result, state.later) == state.later
    assert coverage_cutoff(result, state.later - timedelta(seconds=1)) == state.initial
    state.later += timedelta(minutes=30)
    state.coverage["observed_at"] = state.later.isoformat()
    assert _persist(state).id == result.id
    assert filing_coverage_observation(result, state.later, receipt=proof, current=False) == proof
    assert result.metrics == original


@pytest.mark.parametrize(
    "change",
    [
        "action",
        "action_source",
        "source",
        "window",
        "scope",
        "scope_missing",
        "incomplete",
        "query_basis",
        "availability",
        "ordering",
        "price",
        "shares",
        "cash",
        "currency_proof",
    ],
)
def test_nonclock_action_or_financial_change_cannot_reuse(session, monkeypatch, change):
    state = _setup(session, monkeypatch)
    coverage = state.coverage
    if change == "action":
        coverage["actions"][0]["cash"] = "0.30"
    elif change == "action_source":
        coverage["actions"][0]["source_reference"] += "-changed"
    elif change == "source":
        coverage["source_reference"] = coverage["source_reference"].replace("390f", "390e")
    elif change == "window":
        coverage["start"] = "2024-10-11"
    elif change == "scope":
        coverage["coverage_scope"] = "unknown"
    elif change == "scope_missing":
        del coverage["coverage_scope"]
    elif change == "incomplete":
        coverage["complete"] = False
    elif change == "query_basis":
        coverage["query_date_basis"] = "effective_date"
    elif change == "availability":
        coverage["availability_basis"] = "historical_public_source"
    elif change == "ordering":
        coverage["actions"].reverse()
    elif change == "price":
        state.security.eligibility_price_as_of += timedelta(seconds=1)
    elif change == "shares":
        state.metrics["current_shares"]["value"] = "70031730"
    elif change == "cash":
        state.metrics["cash"]["value"] = "101"
    elif change == "currency_proof":
        # A new field cannot be treated as delivery-only metadata.
        coverage["actions"][0]["source_currency"] = "USD"
    assert _persist(state).id != state.fund.id
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 0


@pytest.mark.parametrize("field", ["observation", "action"])
@pytest.mark.parametrize("side", ["old", "new"])
@pytest.mark.parametrize("damage", ["future", "missing", "malformed", "naive", "reversed"])
def test_invalid_old_or_new_action_clock_cannot_reuse(session, monkeypatch, field, side, damage):
    def mutate(coverage):
        target, key = (
            (coverage, "observed_at")
            if field == "observation"
            else (coverage["actions"][0], "retrieved_at")
        )
        value = datetime.fromisoformat(target[key])
        if damage == "future":
            target[key] = (value + timedelta(days=1)).isoformat()
        elif damage == "missing":
            del target[key]
        elif damage == "malformed":
            target[key] = "unknown"
        elif damage == "naive":
            target[key] = value.replace(tzinfo=None).isoformat()
        elif side == "old":
            # Old action exceeds its observation (or old observation predates the action).
            target[key] = (value + timedelta(minutes=20 if field == "action" else -20)).isoformat()
        else:
            target[key] = "2026-10-12T15:00:00+00:00"

    state = _setup(session, monkeypatch, change_old=mutate if side == "old" else None)
    if side == "new":
        mutate(state.coverage)
    assert _persist(state).id != state.fund.id
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 0


def test_next_day_fresh_observation_does_not_renew_retained_action_clocks(session, monkeypatch):
    state = _setup(session, monkeypatch)
    state.later += timedelta(days=1)
    state.coverage["observed_at"] = state.later.isoformat()
    for action in state.coverage["actions"]:
        action["retrieved_at"] = state.later.isoformat()
    assert _persist(state).id != state.fund.id
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 0


def test_same_unknown_source_scope_is_not_a_clock_only_authority(session, monkeypatch):
    state = _setup(session, monkeypatch, change_old=lambda c: c.pop("coverage_scope"))
    assert _persist(state).id != state.fund.id


def test_same_noncanonical_reference_is_not_a_clock_only_authority(session, monkeypatch):
    def change(coverage):
        coverage["source_reference"] = "fixture:unproven"

    state = _setup(session, monkeypatch, change_old=change)
    assert _persist(state).id != state.fund.id


@pytest.mark.parametrize("damage", ["duplicate", "unavailable_basis", "future_window"])
def test_unchanged_invalid_action_context_cannot_reuse(session, monkeypatch, damage):
    def change(coverage):
        if damage == "duplicate":
            coverage["actions"].append(deepcopy(coverage["actions"][0]))
        elif damage == "unavailable_basis":
            coverage["actions"][0].update(
                type="unknown_stock_conversion", effective_date="2026-09-01"
            )
        else:
            coverage["end"] = "2026-10-13"
            coverage["source_reference"] = coverage["source_reference"].replace(
                ":2026-10-12", ":2026-10-13"
            )
            for action in coverage["actions"]:
                action["source_reference"] = f"{coverage['source_reference']}#{action['id']}"

    state = _setup(session, monkeypatch, change_old=change)
    assert _persist(state).id != state.fund.id
