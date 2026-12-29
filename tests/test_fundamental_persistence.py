from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.db.models import CapitalStructureSnapshot, FundamentalSnapshot, Security
from quant_research.payload_hash import hash_payload
from quant_research.services.fundamentals import (
    CAPITAL_STRUCTURE_CALCULATION_VERSION,
    build_capital_structure,
    current_capital_bridge,
    persist_fundamentals,
)
from tests.share_basis_support import share_basis_metrics


@pytest.mark.parametrize(
    "change",
    [
        "missing_cash",
        "missing_debt",
        "cash",
        "debt",
        "legacy_facts",
        "legacy_capital",
        "zero",
        "matching",
    ],
)
def test_current_capital_reader_rejects_stale_claims_but_preserves_explicit_zero(session, change):
    from copy import deepcopy

    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from tests.trade_ready_support import _capital_structure, _security

    now = datetime.now(UTC)
    security = _security(session)
    _capital_structure(session, security)
    metrics = deepcopy(security._fixture_cash_metrics)
    fundamental = FundamentalSnapshot(
        metrics=metrics, calculation_version=COMPANYFACTS_CALCULATION_VERSION, as_of=now
    )
    capital = CapitalStructureSnapshot(
        current_shares=Decimal("100000000"),
        cash=Decimal(metrics["cash"]["value"]),
        debt=Decimal(metrics["debt_total"]["value"]),
        other_senior_claims=Decimal(0),
        calculation_version=CAPITAL_STRUCTURE_CALCULATION_VERSION,
    )
    if change.startswith("missing_"):
        del metrics["cash" if change == "missing_cash" else "debt_total"]
    elif change in {"cash", "debt"}:
        metrics["cash" if change == "cash" else "debt_total"]["value"] = "1"
    elif change == "legacy_facts":
        fundamental.calculation_version = "sec-companyfacts.v5"
    elif change == "legacy_capital":
        capital.calculation_version = "static-capital-claims.v5"
    elif change == "zero":
        # Controlled zero inputs exercise this compatibility primitive; they do
        # not claim that the unchanged source issuer reports zero cash or debt.
        metrics["cash"]["value"] = metrics["debt_total"]["value"] = "0"
        for key in ("cash", "debt_total"):
            metrics["current_capital_reconciliation"]["anchors"][key]["value"] = "0"
        capital.cash = capital.debt = Decimal(0)
    capital.source_document_ids = [
        "current_capital_sha256:" + hash_payload(metrics["current_capital_reconciliation"])
    ]
    result = current_capital_bridge(
        capital,
        Security(last_price=Decimal(10), market_data_as_of=now, security_type="common_stock"),
        fundamental,
    )
    assert (result is not None) == (change in {"zero", "matching"})
    if change == "zero":
        assert result.enterprise_value == result.market_cap == Decimal("1000000000")


def test_research_readiness_does_not_reuse_claims_after_new_filing_data_gap(session):
    from datetime import timedelta

    from quant_research.domain.enums import DetectorMaturity
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from tests.trade_ready_support import _finding, _security, _workflow

    security = _security(session)
    now = datetime.now(UTC)
    capital = CapitalStructureSnapshot(
        security_id=security.id,
        as_of=now - timedelta(days=1),
        price=security.last_price,
        current_shares=Decimal("100000000"),
        market_cap=Decimal("850000000"),
        cash=Decimal("100000000"),
        debt=Decimal("200000000"),
        enterprise_value=Decimal("950000000"),
        source_document_ids=["fixture:old-filing"],
        calculation_version=CAPITAL_STRUCTURE_CALCULATION_VERSION,
    )
    current = FundamentalSnapshot(
        security_id=security.id,
        as_of=now,
        fiscal_period="latest_available",
        metrics=share_basis_metrics(now) | {"share_count_quality": {"status": "ok"}},
        source_document_ids=["fixture:new-filing-with-untagged-claims"],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )
    session.add_all([capital, current])
    session.flush()
    assert build_capital_structure(session, security, current, now) is None
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    research = workflow.create_research_snapshot(candidate.id)
    assert (
        "missing_current_market_price_or_compatible_capital_inputs" in research.readiness_failures
    )


def test_companyfacts_snapshot_uses_persistent_digest_not_prunable_cache_key(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    digest = "d" * 64
    snapshot = persist_fundamentals(
        session,
        security,
        {"facts": {}},
        datetime(2026, 8, 5, tzinfo=UTC),
        raw_object_key=f"sec_companyfacts/dd/{digest}-0000123456",
    )
    assert snapshot.source_document_ids == [f"companyfacts_sha256:{digest}"]
    replay = persist_fundamentals(
        session,
        security,
        {"facts": {}},
        datetime(2026, 8, 6, tzinfo=UTC),
        raw_object_key=f"sec_companyfacts/ee/{'e' * 64}-0000123456",
    )
    assert replay.id == snapshot.id
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 1


def _payo_bounded_fundamentals():
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.processing.companyfacts.normalization import normalize_companyfacts
    from tests.test_primary_financial_presentations import CUTOFF, _documents, _facts

    metrics = normalize_companyfacts(_facts("PAYO"), CUTOFF, primary_documents=_documents("PAYO"))
    metrics.update(share_basis_metrics(CUTOFF, shares="338723544"))
    metrics["share_count_quality"] = {"status": "ok"}
    return FundamentalSnapshot(
        as_of=CUTOFF,
        fiscal_period="latest_available",
        metrics=metrics,
        source_document_ids=[metrics["cash"]["accession"]],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )


def test_primary_liability_bound_builds_explicit_immutable_capital_assumption(session):
    from copy import deepcopy
    from datetime import timedelta

    from quant_research.services.fundamentals import (
        BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION,
        capital_debt_assumption,
        capital_inputs_are_compatible,
    )

    fundamental = _payo_bounded_fundamentals()
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    security.eligibility_price_as_of = fundamental.as_of
    fundamental.security_id = security.id
    capital = build_capital_structure(session, security, fundamental, fundamental.as_of)
    assert capital is not None
    assert capital.calculation_version == BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION
    assert capital.debt == Decimal("8905000")
    assert capital.other_senior_claims == 0  # Acquisition deferred payments already inside bound.
    assert "debt_total" not in fundamental.metrics
    assumption = capital_debt_assumption(fundamental)
    assert assumption["lower_bound"] == "0"
    assert assumption["status"] == "assumed"
    assert "not reported debt" in assumption["assumption_label"]
    assert f"debt_upper_bound_sha256:{assumption['evidence_hash']}" in capital.source_document_ids
    assert capital_inputs_are_compatible(capital, fundamental)
    assert (
        build_capital_structure(session, security, fundamental, fundamental.as_of).id == capital.id
    )

    # Equal economics from changed source bytes must create fresh immutable lineage.
    changed = deepcopy(fundamental.metrics)
    for name in ("debt_upper_bound", "debt_balance_sheet_coverage"):
        changed[name]["primary_reconciliation"]["raw_sha256"] = "a" * 64
    fundamental.metrics = changed
    assert not capital_inputs_are_compatible(capital, fundamental)
    replacement = build_capital_structure(
        session, security, fundamental, fundamental.as_of + timedelta(seconds=1)
    )
    assert replacement.id != capital.id
    assert replacement.debt == capital.debt
    assert capital_inputs_are_compatible(replacement, fundamental)

    # A later exact debt metric takes precedence and cannot reuse the assumed snapshot.
    fundamental.metrics = changed | {"debt_total": {"value": "1000000", "unit": "USD"}}
    assert capital_debt_assumption(fundamental) is None
    assert not capital_inputs_are_compatible(replacement, fundamental)
    exact = build_capital_structure(
        session, security, fundamental, fundamental.as_of + timedelta(seconds=2)
    )
    assert exact.calculation_version == CAPITAL_STRUCTURE_CALCULATION_VERSION
    assert exact.debt == Decimal("1000000")


@pytest.mark.parametrize(
    "change",
    ["sum", "nan", "negative", "period", "currency", "issuer_source", "future", "proof", "total"],
)
def test_capital_bound_rejects_unreconciled_or_unavailable_evidence(change):
    from quant_research.services.fundamentals import capital_debt_assumption

    fundamental = _payo_bounded_fundamentals()
    bound = fundamental.metrics["debt_upper_bound"]
    proof = bound["primary_reconciliation"]
    if change in {"sum", "nan", "negative"}:
        bound["upper_bound"] = {"sum": "8905001", "nan": "NaN", "negative": "-1"}[change]
    elif change == "period":
        bound["period_end"] = "2026-03-31"
    elif change == "currency":
        bound["currency"] = "EUR"
    elif change == "issuer_source":
        proof["source_url"] = "https://example.com/filing.htm"
    elif change == "future":
        proof["accepted_at"] = "2026-09-10T00:00:00+00:00"
    elif change == "proof":
        proof.pop("raw_sha256")
    else:
        fundamental.metrics["debt_balance_sheet_coverage"]["total_liabilities"] = "1"
    assert capital_debt_assumption(fundamental) is None


def test_capital_bound_cannot_revive_reported_zero_or_double_count_acquisitions():
    from quant_research.services.fundamentals import (
        BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION,
        capital_debt_assumption,
        capital_inputs_are_compatible,
    )

    fundamental = _payo_bounded_fundamentals()
    assumption = capital_debt_assumption(fundamental)
    capital = CapitalStructureSnapshot(
        cash=Decimal(fundamental.metrics["cash"]["value"]),
        debt=Decimal("0"),
        other_senior_claims=Decimal("0"),
        calculation_version=CAPITAL_STRUCTURE_CALCULATION_VERSION,
        source_document_ids=[],
    )
    assert not capital_inputs_are_compatible(capital, fundamental)
    capital.calculation_version = BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION
    capital.debt = Decimal(assumption["value"])
    assert not capital_inputs_are_compatible(capital, fundamental)
    capital.source_document_ids = [
        assumption["accession"],
        f"debt_upper_bound_sha256:{assumption['evidence_hash']}",
        "current_capital_sha256:"
        + hash_payload(fundamental.metrics["current_capital_reconciliation"]),
    ]
    assert capital_inputs_are_compatible(capital, fundamental)
    capital.other_senior_claims = Decimal("7720000")
    assert not capital_inputs_are_compatible(capital, fundamental)


@pytest.mark.parametrize(
    "change",
    [
        None,
        "reported",
        "hash",
        "source",
        "endpoints",
        "downside",
        "unsupported_event",
        "equity_target",
    ],
)
def test_shared_target_reader_requires_explicit_bound_lineage_and_reproduced_endpoints(
    session, change
):
    import json

    from quant_research.processing.valuation import reward_risk_entry_ceiling
    from quant_research.services.fundamentals import (
        BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION,
        capital_bridge_at_price,
        capital_debt_assumption,
    )
    from quant_research.services.research_valuation import prepare_valuation_contract
    from tests.test_event_underwriting import _bounded_test_fundamentals
    from tests.trade_ready_support import (
        _fixture_store,
        _security,
        _valuation_assumptions,
    )

    security = _security(session)
    # Synthetic bound arithmetic uses the same authenticated cash prerequisites;
    # these mechanism controls do not establish a combined authentic issuer packet.
    fundamental = _bounded_test_fundamentals(session, security)
    security._fixture_cash_metrics = fundamental.metrics
    bound = capital_debt_assumption(fundamental)
    price = Decimal("8.50")
    assumptions = _valuation_assumptions(security)
    contract = assumptions["valuation_contract"]
    scenario = contract["scenario"]
    selected_id = scenario["selected_cash_flow"]["metric_id"]
    scenario["target"] = "enterprise_value"
    scenario["selected_cash_flow"].update(
        metric_id="fixture:unlevered-cash-flow",
        metric_name="unlevered_free_cash_flow",
        capital_claim="enterprise_level",
        leverage="unlevered",
    )
    gross_debt = scenario["capital_structure"]["gross_debt"]
    gross_debt.update(
        value=bound["value"],
        status="assumed",
        assumption_label=bound["assumption_label"],
        source={"document": bound["accession"]},
        source_metric_ids=["debt_upper_bound"],
    )
    cash = Decimal(fundamental.metrics["cash"]["value"])
    scenario["capital_structure"]["cash"]["value"] = str(cash)
    shares = Decimal("100000000")
    upper = Decimal(bound["upper_bound"])
    endpoints = []
    for name in ("lower_bound", "upper_bound"):
        debt = Decimal(bound[name])
        base = Decimal(contract["base_equity_value"]["value"])
        downside = Decimal(contract["downside_equity_value"]["value"]) + upper - debt
        ceiling = reward_risk_entry_ceiling(base / shares, downside / shares)
        endpoints.append(
            {
                "endpoint": name,
                "debt": str(debt),
                "base_equity_value": str(base),
                "downside_equity_value": str(downside),
                "base_value_per_share": str(base / shares),
                "downside_value_per_share": str(downside / shares),
                "derived_entry_ceiling": str(ceiling),
                "crosses_entry_ceiling": price > ceiling,
            }
        )
    lineage = scenario["source_assumption_snapshot"]
    lineage.update(
        capital_debt_evidence_hash=bound["evidence_hash"],
        capital_debt_endpoints=json.dumps(endpoints),
        bounded_capital_event_contract="cash_merger_issuer_target.v1",
    )
    capital = CapitalStructureSnapshot(
        debt=upper,
        cash=cash,
        current_shares=shares,
        other_senior_claims=Decimal(0),
        calculation_version=BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION,
        source_document_ids=[
            bound["accession"],
            f"debt_upper_bound_sha256:{bound['evidence_hash']}",
            "current_capital_sha256:"
            + hash_payload(fundamental.metrics["current_capital_reconciliation"]),
        ],
    )
    if change == "reported":
        gross_debt["status"] = "reported"
    elif change == "hash":
        lineage["capital_debt_evidence_hash"] = "stale"
    elif change == "source":
        gross_debt["source"]["document"] = "wrong filing"
    elif change == "endpoints":
        lineage["capital_debt_endpoints"] = json.dumps(endpoints[:1])
    elif change == "downside":
        endpoints[0]["downside_equity_value"] = "1000000000"
        lineage["capital_debt_endpoints"] = json.dumps(endpoints)
    elif change == "unsupported_event":
        lineage.pop("bounded_capital_event_contract")
    elif change == "equity_target":
        scenario["target"] = "equity_value"
        scenario["selected_cash_flow"].update(
            metric_id="fixture:levered-cash-flow",
            metric_name="levered_free_cash_flow",
            capital_claim="equity_level",
            leverage="levered",
        )
    bridges = json.loads(lineage["cash_flow_bridges"])
    selected = scenario["selected_cash_flow"]
    for bridge in bridges:
        if bridge["output_metric"]["metric_id"] == selected_id:
            bridge["output_metric"] = selected
        for metric in (
            bridge["starting_metric"],
            *bridge["source_metrics"],
            bridge["output_metric"],
        ):
            if metric["metric_id"] == "fixture:assumed-cash-before-capex":
                metric["capital_claim"] = selected["capital_claim"]
                metric["leverage"] = selected["leverage"]
    lineage["cash_flow_bridges"] = json.dumps(bridges)
    kwargs = {
        "current_price": price,
        "capital_structure": capital,
        "current_capital": capital_bridge_at_price(capital, price),
        "fundamental_snapshot": fundamental,
        "readiness": [],
        "session": session,
        "object_store": _fixture_store(session),
    }
    if change is None:
        target, base, downside = prepare_valuation_contract(assumptions, **kwargs)
        assert target is not None
        assert (base, downside) == (Decimal(14), Decimal(7))
    else:
        with pytest.raises(ValueError, match="bounded capital"):
            prepare_valuation_contract(assumptions, **kwargs)


def test_capital_structure_uses_total_debt_and_rejects_currency_mismatch(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    observed = datetime(2026, 8, 5, tzinfo=UTC)
    security.eligibility_price_as_of = observed
    security.market_data_as_of = observed
    base_metrics = {
        **share_basis_metrics(observed),
        "share_count_quality": {"status": "ok"},
        "cash": {"value": "100000000", "unit": "USD"},
        "debt_total": {"value": "300000000", "unit": "USD"},
        "debt_current": {"value": "50000000", "unit": "USD"},
        "operating_cash_flow": {"value": "120000000", "unit": "USD"},
        "capital_expenditure": {"value": "20000000", "unit": "USD"},
    }
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=datetime(2026, 8, 5, tzinfo=UTC),
        fiscal_period="latest_available",
        metrics=base_metrics,
        source_document_ids=["fixture"],
        calculation_version="fixture.v1",
    )
    session.add(fundamentals)
    session.flush()
    capital = build_capital_structure(
        session, security, fundamentals, datetime(2026, 8, 5, tzinfo=UTC)
    )
    assert capital is not None
    assert capital.debt == Decimal("300000000")
    session.flush()

    security.last_price = Decimal("9.50")
    replayed_capital = build_capital_structure(
        session, security, fundamentals, datetime(2026, 8, 6, tzinfo=UTC)
    )
    assert replayed_capital is not None and replayed_capital.id == capital.id
    assert session.scalar(select(func.count()).select_from(CapitalStructureSnapshot)) == 1
    current = current_capital_bridge(capital, security, fundamentals)
    assert current is not None
    assert current.market_cap == Decimal("950000000")

    mismatched = FundamentalSnapshot(
        security_id=security.id,
        as_of=datetime(2026, 8, 6, tzinfo=UTC),
        fiscal_period="latest_available",
        metrics={
            **base_metrics,
            "operating_cash_flow": {"value": "120000000", "unit": "CNY"},
        },
        source_document_ids=["fixture"],
        calculation_version="fixture.v1",
    )
    assert (
        build_capital_structure(session, security, mismatched, datetime(2026, 8, 6, tzinfo=UTC))
        is None
    )


def test_capital_structure_does_not_invent_missing_cash_or_debt(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    observed = datetime(2026, 8, 5, tzinfo=UTC)
    security.eligibility_price_as_of = observed
    metrics = {
        **share_basis_metrics(observed),
        "share_count_quality": {"status": "ok"},
        "cash": {"value": "100", "unit": "USD"},
        "debt_total": {"value": "0", "unit": "USD"},
    }
    for missing in ("cash", "debt_total"):
        fundamentals = FundamentalSnapshot(
            security_id=security.id,
            as_of=datetime(2026, 8, 5, tzinfo=UTC),
            fiscal_period="latest_available",
            metrics={key: value for key, value in metrics.items() if key != missing},
            source_document_ids=["fixture"],
            calculation_version="fixture.v1",
        )
        assert build_capital_structure(session, security, fundamentals, fundamentals.as_of) is None
    fundamentals.metrics = metrics
    capital = build_capital_structure(session, security, fundamentals, fundamentals.as_of)
    assert capital is not None and capital.debt == 0


def test_normal_refresh_upgrades_unchanged_legacy_fundamentals(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.processing.companyfacts.normalization import normalize_companyfacts

    old = FundamentalSnapshot(
        security_id=security.id,
        as_of=datetime(2026, 8, 5, tzinfo=UTC),
        fiscal_period="latest_available",
        metrics=normalize_companyfacts({"facts": {}}, datetime(2026, 8, 5, tzinfo=UTC)),
        source_document_ids=[],
        calculation_version="sec-companyfacts.v4",
    )
    session.add(old)
    session.flush()
    current = persist_fundamentals(
        session, security, {"facts": {}}, datetime(2026, 8, 6, tzinfo=UTC)
    )
    assert current.id != old.id
    assert current.calculation_version == COMPANYFACTS_CALCULATION_VERSION
    assert old.calculation_version == "sec-companyfacts.v4"


@pytest.mark.parametrize(
    "change",
    [
        "observation",
        "complete",
        "accession",
        "body_hash",
        "value",
        "window_start",
        "accepted_at",
        "public_available_at",
        "clock_header_hash",
        "failure_reason",
        "period_end",
    ],
)
def test_manifest_observation_keeps_full_provenance_without_invalidating_decision_inputs(
    session, monkeypatch, change
):
    from copy import deepcopy
    from datetime import timedelta

    from quant_research.services import fundamentals

    observed = datetime.now(UTC)
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    metrics = {"cash": {"value": "100", "end": "2026-06-30", "accession": "filing-one"}}
    manifest = {
        "cutoff": observed.isoformat(),
        "manifest_hash": "old-derived-hash",
        "complete": True,
        "incomplete_reason": None,
        "window_start": "2026-07-01T00:00:00Z",
        "listed_accessions": ["filing-one"],
        "documents": [
            {
                "accession": "filing-one",
                "sha256": "a" * 64,
                "accepted_at": "2026-07-01T00:00:00Z",
                "public_available_at": "2026-07-01T00:00:00Z",
            }
        ],
        "clock_sources": {"filing-one": {"sha256": "b" * 64}},
    }
    events = []
    monkeypatch.setattr(
        fundamentals, "_normalize_companyfacts", lambda *args, **kwargs: deepcopy(metrics)
    )
    monkeypatch.setattr(
        fundamentals, "_record_decision_input_change", lambda *args, **kwargs: events.append(kwargs)
    )
    original_manifest = deepcopy(manifest)
    first = persist_fundamentals(
        session, security, {}, observed, filing_evidence_manifest=deepcopy(manifest)
    )
    later = observed + timedelta(minutes=1)
    manifest.update(cutoff=later.isoformat(), manifest_hash="new-derived-hash")
    if change == "complete":
        manifest["complete"] = False
    elif change == "accession":
        manifest["listed_accessions"] = ["filing-two"]
    elif change == "body_hash":
        manifest["documents"][0]["sha256"] = "c" * 64
    elif change == "value":
        metrics["cash"]["value"] = "101"
    elif change == "window_start":
        manifest["window_start"] = "2026-07-02T00:00:00Z"
    elif change in {"accepted_at", "public_available_at"}:
        manifest["documents"][0][change] = "2026-07-02T00:00:00Z"
    elif change == "clock_header_hash":
        manifest["clock_sources"]["filing-one"]["sha256"] = "d" * 64
    elif change == "failure_reason":
        manifest["incomplete_reason"] = "new_source_gap"
    elif change == "period_end":
        metrics["cash"]["end"] = "2026-03-31"
    second = persist_fundamentals(
        session, security, {}, later, filing_evidence_manifest=deepcopy(manifest)
    )
    assert second.id != first.id
    assert first.metrics["sec_filing_evidence_manifest"] == original_manifest
    assert second.metrics["sec_filing_evidence_manifest"] == manifest
    assert len(events) == (0 if change == "observation" else 1)
    assert (
        fundamentals.fundamental_decision_metrics(first.metrics)
        == fundamentals.fundamental_decision_metrics(second.metrics)
    ) == (change == "observation")
    # Exact repeated observation reuses its row; no comparison mutates retained provenance.
    replay = persist_fundamentals(
        session, security, {}, later, filing_evidence_manifest=deepcopy(manifest)
    )
    assert replay.id == second.id
    assert second.metrics["sec_filing_evidence_manifest"] == manifest


@pytest.mark.parametrize(
    "change",
    [
        "retry",
        "ledger_observation",
        "delivery_refetch",
        "failure_reason",
        "completed",
        "value",
        "ledger_end",
        "delivery_variation",
    ],
)
def test_incomplete_manifest_retry_reuses_snapshot_until_something_real_changes(
    session, monkeypatch, change
):
    from copy import deepcopy
    from datetime import timedelta

    from quant_research.services import fundamentals

    observed = datetime.now(UTC)
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    metrics = {
        "cash": {"value": "100", "end": "2026-06-30", "accession": "filing-one"},
        "share_actions_coverage": {
            "end": "2026-11-03",
            "observed_at": observed.isoformat(),
            "source_reference": "alpaca_corporate_actions/3f/3f-first",
            "actions": [],
        },
    }
    manifest = {
        "cutoff": observed.isoformat(),
        "manifest_hash": "first-derived-hash",
        "complete": False,
        "incomplete_reason": "unresolved_filings:0001193125-26-173312",
        "window_start": "2026-07-01T00:00:00Z",
        "listed_accessions": ["filing-one"],
        "documents": [
            {
                "accession": "filing-one",
                "sha256": "a" * 64,
                "delivery_variation": {
                    "kind": "header_mismatch",
                    "first_seen_at": observed.isoformat(),
                    "retrieved_at": observed.isoformat(),
                },
            }
        ],
        "clock_sources": {},
    }
    monkeypatch.setattr(
        fundamentals, "_normalize_companyfacts", lambda *args, **kwargs: deepcopy(metrics)
    )
    monkeypatch.setattr(fundamentals, "_record_decision_input_change", lambda *a, **k: None)
    first = persist_fundamentals(
        session, security, {}, observed, filing_evidence_manifest=deepcopy(manifest)
    )
    original_manifest = deepcopy(manifest)
    later = observed + timedelta(hours=1)
    # Every hourly retry restamps the cutoff and therefore the derived hash.
    manifest.update(cutoff=later.isoformat(), manifest_hash="retry-derived-hash")
    if change == "failure_reason":
        manifest["incomplete_reason"] = "periodic_financial_history_unavailable"
    elif change == "completed":
        manifest.update(complete=True, incomplete_reason=None)
    elif change == "value":
        metrics["cash"]["value"] = "101"
    elif change == "ledger_observation":
        # Each pass also observes the corporate-action ledger afresh.
        metrics["share_actions_coverage"].update(
            observed_at=later.isoformat(), source_reference="alpaca_corporate_actions/1b/1b-retry"
        )
    elif change == "ledger_end":
        metrics["share_actions_coverage"]["end"] = "2026-11-04"
    elif change == "delivery_refetch":
        # A refetched document restamps its delivery clocks on every retry.
        manifest["documents"][0]["delivery_variation"].update(
            first_seen_at=later.isoformat(), retrieved_at=later.isoformat()
        )
    elif change == "delivery_variation":
        manifest["documents"][0]["delivery_variation"]["kind"] = "body_mismatch"
    second = persist_fundamentals(
        session, security, {}, later, filing_evidence_manifest=deepcopy(manifest)
    )
    reused = change in {"retry", "ledger_observation", "delivery_refetch"}
    assert (second.id == first.id) == reused
    assert first.metrics["sec_filing_evidence_manifest"] == original_manifest
    rows = session.scalar(
        select(func.count())
        .select_from(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == security.id)
    )
    assert rows == (1 if reused else 2)
