from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select

from quant_research.db.models import (
    DeadLetter,
    FundamentalSnapshot,
    PortfolioPosition,
    PortfolioSnapshot,
    Security,
    WorkflowRun,
)
from quant_research.orchestration import fundamental_assets
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.services.research_recovery import research_session_from_context
from tests.test_fundamental_manifest_recovery import refresh as refresh
from tests.test_fundamental_manifest_recovery import (
    unavailable_public_clock as unavailable_public_clock,
)

TAG = "contextual/retry_fundamental_security_ids"


def _checkpoint(session, result):
    row = WorkflowRun(
        workflow_name="daily_fundamental_refresh",
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
        status="succeeded",
        metrics=result | {"research_session": research_session_from_context(object()).isoformat()},
    )
    session.add(row)
    session.commit()
    return row


def _sibling(session, base, ticker):
    security = Security(
        ticker=ticker,
        name=ticker,
        cik="0000123457",
        exchange=base.exchange,
        sector=base.sector,
        active_from=base.active_from,
        avg_daily_dollar_volume=base.avg_daily_dollar_volume,
        eligibility_price=base.eligibility_price,
        eligibility_price_as_of=base.eligibility_price_as_of,
        last_price=base.last_price,
        market_data_as_of=base.market_data_as_of,
    )
    session.add(security)
    session.commit()
    return security


@pytest.mark.parametrize("targeted_between", [False, True])
def test_background_budget_exhaustion_cannot_starve_fresh_or_retry_work(
    session, refresh, monkeypatch, targeted_between
):
    fresh = _sibling(session, refresh.security, "FRESH")
    retry = _sibling(session, refresh.security, "RETRY")
    retry.cik = "0000123458"
    fundamental_assets._record_fundamental_failure(session, retry, TimeoutError("retry"))
    session.commit()
    monkeypatch.setattr(
        fundamental_assets, "research_source_security_ids", lambda *a: {refresh.security.id}
    )
    refresh.needs_primary = False
    elapsed = [0]
    attempted = []
    monkeypatch.setattr(fundamental_assets, "monotonic", lambda: elapsed[0])
    original = fundamental_assets.SecCompanyFactsSource.get_companyfacts

    async def exhaust_budget(source, cik):
        attempted.append(cik)
        elapsed[0] = 751
        if cik == retry.cik:
            raise TimeoutError("slow retry consumes the pass budget")
        return await original(source, cik)

    monkeypatch.setattr(
        fundamental_assets.SecCompanyFactsSource, "get_companyfacts", exhaust_budget
    )
    ordinary = []
    for _ in range(4):
        elapsed[0] = 0
        result = refresh.run(bounded=True)
        ordinary.append(attempted[-1])
        _checkpoint(session, result)
        if targeted_between:
            elapsed[0] = 0
            targeted = refresh.run(bounded=True, tags={TAG: str(retry.id)})
            _checkpoint(session, targeted)

    assert ordinary == [refresh.security.cik, retry.cik, fresh.cik, retry.cik]
    assert refresh.persisted_tickers == ["TEST", "FRESH"]
    assert result["remaining_security_ids"] == []
    assert result["retry_security_ids"] == [str(retry.id)]


def test_routine_renewals_cannot_repeatedly_precede_unfinished_issuers(
    session, refresh, monkeypatch
):
    fresh = _sibling(session, refresh.security, "FRESH")
    renewal = _sibling(session, refresh.security, "RENEW")
    renewal.cik = "0000123458"
    session.add(
        FundamentalSnapshot(
            security_id=renewal.id,
            as_of=datetime.now(UTC),
            fiscal_period="Q2",
            metrics={},
            source_document_ids=[],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    _checkpoint(
        session,
        {
            "completed_security_ids": [str(renewal.id)],
            "remaining_security_ids": [str(refresh.security.id), str(fresh.id)],
            "backlog_remaining": True,
        },
    )
    monkeypatch.setattr(fundamental_assets, "research_source_security_ids", lambda *a: {renewal.id})
    monkeypatch.setattr(
        fundamental_assets, "research_filing_coverage_due_ids", lambda *a, **kw: {renewal.id}
    )
    refresh.needs_primary = False
    elapsed = [0]
    attempted = []
    monkeypatch.setattr(fundamental_assets, "monotonic", lambda: elapsed[0])
    original = fundamental_assets.SecCompanyFactsSource.get_companyfacts

    async def exhaust_budget(source, cik):
        attempted.append(cik)
        elapsed[0] = 751
        return await original(source, cik)

    monkeypatch.setattr(
        fundamental_assets.SecCompanyFactsSource, "get_companyfacts", exhaust_budget
    )
    for _ in range(3):
        elapsed[0] = 0
        _checkpoint(session, refresh.run(bounded=True))
    assert attempted == [refresh.security.cik, fresh.cik, renewal.cik]


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("prior_session", [False, True])
def test_obsolete_research_or_held_input_renews_ahead_of_saved_backlog(
    session, refresh, monkeypatch, held, prior_session
):
    renewal = _sibling(session, refresh.security, "RENEW")
    current = _sibling(session, refresh.security, "CURRENT")
    now = datetime.now(UTC)
    for security, version in (
        (renewal, "obsolete-companyfacts-version"),
        (current, COMPANYFACTS_CALCULATION_VERSION),
    ):
        session.add(
            FundamentalSnapshot(
                security_id=security.id,
                as_of=now,
                fiscal_period="Q2",
                metrics={},
                source_document_ids=[],
                calculation_version=version,
            )
        )
    # A future observation cannot confer current-version freshness.
    session.add(
        FundamentalSnapshot(
            security_id=renewal.id,
            as_of=now + timedelta(days=1),
            fiscal_period="Q2",
            metrics={},
            source_document_ids=[],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    if held:
        portfolio = PortfolioSnapshot(
            as_of=now,
            nav=Decimal("100"),
            cash=Decimal("90"),
            source_hash="b" * 64,
            source_metadata={"source": "alpaca_paper", "authoritative": True},
        )
        session.add(portfolio)
        session.flush()
        session.add(
            PortfolioPosition(
                portfolio_snapshot_id=portfolio.id,
                security_id=renewal.id,
                quantity=Decimal("1"),
                market_value=Decimal("10"),
            )
        )
    monkeypatch.setattr(
        fundamental_assets,
        "research_source_security_ids",
        lambda *a: {current.id} if held else {current.id, renewal.id},
    )
    monkeypatch.setattr(
        fundamental_assets, "research_filing_coverage_due_ids", lambda *a, **kw: set()
    )
    monkeypatch.setattr(fundamental_assets, "held_action_coverage_due_ids", lambda *a: set())
    checkpoint = _checkpoint(
        session,
        {
            "completed_security_ids": [str(renewal.id), str(current.id)],
            "remaining_security_ids": [str(refresh.security.id)],
            "backlog_remaining": True,
        },
    )
    if prior_session:
        checkpoint.metrics = checkpoint.metrics | {
            "research_session": (
                research_session_from_context(object()) - timedelta(days=1)
            ).isoformat()
        }
        session.commit()
    refresh.needs_primary = False
    result = refresh.run(bounded=True)
    assert refresh.persisted_tickers[:2] == [renewal.ticker, refresh.security.ticker]
    if not prior_session:
        assert current.ticker not in refresh.persisted_tickers
        assert str(current.id) in result["completed_security_ids"]


@pytest.mark.parametrize("prior_session", [False, True])
@pytest.mark.parametrize("priority_first", [False, True])
def test_slow_priority_and_ordinary_work_rotate_durably(
    session, refresh, monkeypatch, prior_session, priority_first
):
    ordinary = [refresh.security, _sibling(session, refresh.security, "ORDINARY")]
    priority = [_sibling(session, refresh.security, ticker) for ticker in ("P1", "P2")]
    for index, security in enumerate(ordinary + priority):
        security.cik = f"{123456 + index:010d}"
    monkeypatch.setattr(
        fundamental_assets, "research_source_security_ids", lambda *a: {s.id for s in priority}
    )
    checkpoint = _checkpoint(
        session,
        {
            "remaining_security_ids": [str(s.id) for s in ordinary + priority],
            "priority_first_next": priority_first,
            "backlog_remaining": True,
        },
    )
    if prior_session:
        checkpoint.metrics = checkpoint.metrics | {
            "research_session": (
                research_session_from_context(object()) - timedelta(days=1)
            ).isoformat()
        }
        session.commit()
    refresh.needs_primary = False
    elapsed = [0]
    monkeypatch.setattr(fundamental_assets, "monotonic", lambda: elapsed[0])
    original = fundamental_assets.SecCompanyFactsSource.get_companyfacts

    async def exhaust_budget(source, cik):
        elapsed[0] = 751
        return await original(source, cik)

    monkeypatch.setattr(
        fundamental_assets.SecCompanyFactsSource, "get_companyfacts", exhaust_budget
    )
    for _ in range(4):
        elapsed[0] = 0
        _checkpoint(session, refresh.run(bounded=True))
    lanes = (priority, ordinary) if priority_first else (ordinary, priority)
    assert refresh.persisted_tickers == [
        s.ticker for pair in zip(*lanes, strict=True) for s in pair
    ]


def test_priority_backlog_larger_than_capacity_preserves_ordinary_progress(
    session, refresh, monkeypatch
):
    ordinary = [refresh.security] + [
        _sibling(session, refresh.security, f"ORDINARY{i}") for i in range(24)
    ]
    priority = [_sibling(session, refresh.security, f"PRIORITY{i}") for i in range(41)]
    monkeypatch.setattr(
        fundamental_assets, "research_source_security_ids", lambda *a: {s.id for s in priority}
    )
    # Within each class, the saved order must beat current active-universe order.
    ordinary.reverse()
    priority.reverse()
    _checkpoint(
        session,
        {
            "remaining_security_ids": [str(s.id) for s in ordinary + priority],
            "backlog_remaining": True,
        },
    )
    refresh.needs_primary = False
    result = refresh.run(bounded=True)
    assert refresh.persisted_tickers == [
        s.ticker for pair in zip(priority[:20], ordinary[:20], strict=True) for s in pair
    ]
    remaining = result["remaining_security_ids"]
    for lane in (priority[20:], ordinary[20:]):
        expected = [str(s.id) for s in lane]
        assert [identity for identity in remaining if identity in expected] == expected


@pytest.mark.parametrize("prior_retry_first", [None, False, True])
def test_new_session_inherits_durable_leading_class(
    session, refresh, monkeypatch, prior_retry_first
):
    retry = _sibling(session, refresh.security, "RETRY")
    fundamental_assets._record_fundamental_failure(session, retry, TimeoutError("retry"))
    previous = _checkpoint(
        session,
        {
            "remaining_security_ids": [str(refresh.security.id)],
            "retry_security_ids": [str(retry.id)],
            **({"retry_first_next": prior_retry_first} if prior_retry_first is not None else {}),
            "backlog_remaining": True,
        },
    )
    previous.metrics = previous.metrics | {
        "research_session": (
            research_session_from_context(object()) - timedelta(days=1)
        ).isoformat()
    }
    session.commit()
    refresh.needs_primary = False
    elapsed = [0]
    attempted = []
    monkeypatch.setattr(fundamental_assets, "monotonic", lambda: elapsed[0])
    original = fundamental_assets.SecCompanyFactsSource.get_companyfacts

    async def exhaust_budget(source, cik):
        attempted.append(cik)
        elapsed[0] = 751
        if cik == retry.cik:
            raise TimeoutError("full pass budget")
        return await original(source, cik)

    monkeypatch.setattr(
        fundamental_assets.SecCompanyFactsSource, "get_companyfacts", exhaust_budget
    )
    refresh.run(bounded=True)
    assert attempted == [retry.cik if prior_retry_first else refresh.security.cik]


def test_targeted_retry_resolves_only_after_canonical_success_and_preserves_checkpoint(
    session, refresh, unavailable_public_clock
):
    sibling = _sibling(session, refresh.security, "HEALTHY")
    first = refresh.run(bounded=True)
    original = _checkpoint(session, first)
    saved_metrics = dict(original.metrics)
    failure = session.scalar(select(DeadLetter))
    original_id, created_at = failure.id, failure.created_at
    assert refresh.run(bounded=True)["facts"] == 0
    refresh.filings_by_cik[refresh.security.cik] = ()
    refresh.needs_primary = False
    second = refresh.run(bounded=True, tags={TAG: str(refresh.security.id)})
    assert second["facts"] == 1
    assert refresh.persisted_tickers == ["TEST", "HEALTHY", "TEST"]
    assert set(second["completed_security_ids"]) == {str(refresh.security.id), str(sibling.id)}
    assert second["requested_retry_security_ids"] == [str(refresh.security.id)]
    assert original.metrics == saved_metrics
    session.refresh(failure)
    assert failure.id == original_id and failure.created_at == created_at
    assert failure.resolved_at is not None


def test_requested_failure_remains_unresolved(session, refresh, unavailable_public_clock):
    first = refresh.run(bounded=True)
    _checkpoint(session, first)
    failure = session.scalar(select(DeadLetter))
    refresh.run(bounded=True, tags={TAG: str(refresh.security.id)})
    session.refresh(failure)
    assert failure.resolved_at is None
    assert failure.attempt_count == 2


def test_requested_only_run_preserves_unattempted_fresh_and_retry_work(
    session, refresh, monkeypatch
):
    retry = _sibling(session, refresh.security, "RETRY")
    fresh = _sibling(session, refresh.security, "FRESH")
    done = _sibling(session, refresh.security, "DONE")
    fresh.sector = None
    session.add(
        FundamentalSnapshot(
            security_id=done.id,
            as_of=datetime.now(UTC),
            fiscal_period="Q2",
            metrics={},
            source_document_ids=[],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    session.commit()
    checkpoint = {
        "completed_security_ids": [str(refresh.security.id), str(done.id)],
        "retry_security_ids": [str(retry.id)],
        "remaining_security_ids": [str(fresh.id)],
        "priority_first_next": False,
        "backlog_remaining": True,
    }
    _checkpoint(session, checkpoint)
    refreshed_caps = []
    monkeypatch.setattr(
        fundamental_assets,
        "refresh_cached_market_caps",
        lambda _session, securities, **kwargs: refreshed_caps.extend(s.id for s in securities) or 0,
    )
    result = refresh.run(bounded=True, tags={TAG: str(refresh.security.id)})
    assert result["facts"] == 1
    assert refresh.persisted_tickers == ["TEST"]
    assert refresh.submissions_calls == 1
    assert refreshed_caps == [refresh.security.id]
    assert result["retry_security_ids"] == [str(retry.id)]
    assert result["remaining_security_ids"] == [str(fresh.id)]
    assert result["priority_first_next"] is False
    assert set(result["completed_security_ids"]) == {str(done.id), str(refresh.security.id)}
    assert result["backlog_remaining"] is True


@pytest.mark.parametrize(
    "value",
    ["bad", "", str(UUID(int=1)), ",".join(str(UUID(int=index)) for index in range(1, 42))],
)
def test_invalid_request_rejected_before_infrastructure_or_provider_writes(
    refresh, monkeypatch, value
):
    writes = []
    monkeypatch.setattr(fundamental_assets, "ensure_infrastructure", lambda: writes.append(True))
    with pytest.raises(ValueError, match="targeted fundamental retry"):
        refresh.run(bounded=True, tags={TAG: value})
    assert writes == []
    assert refresh.facts_calls == refresh.submissions_calls == refresh.action_coverage_calls == 0
    assert refresh.persisted_tickers == []


@pytest.mark.parametrize("bounded,force", [(False, False), (True, True)])
def test_targeted_retry_requires_bounded_non_force_mode(refresh, bounded, force):
    with pytest.raises(ValueError, match="bounded non-force"):
        refresh.run(bounded=bounded, force=force, tags={TAG: str(refresh.security.id)})
    assert refresh.facts_calls == 0


def test_request_acquires_primary_proof_without_an_existing_incident(session, refresh):
    first = refresh.run(bounded=True)
    _checkpoint(session, first)
    refresh.needs_primary = False
    prior_calls = refresh.submissions_calls
    refresh.run(bounded=True, tags={TAG: str(refresh.security.id)})
    assert refresh.submissions_calls == prior_calls + 1
    assert refresh.persisted_manifests[-1]["complete"] is True


def test_ineligible_requested_id_rejected_before_writes(session, refresh, monkeypatch):
    refresh.security.active_to = datetime.now(UTC).date()
    session.commit()
    writes = []
    monkeypatch.setattr(fundamental_assets, "ensure_infrastructure", lambda: writes.append(True))
    with pytest.raises(ValueError, match="unknown or ineligible"):
        refresh.run(bounded=True, tags={TAG: str(refresh.security.id)})
    assert writes == []
    assert refresh.facts_calls == refresh.submissions_calls == 0
