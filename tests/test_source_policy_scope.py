"""Fresh policy deferral is a scheduling decision, never financial coverage."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    DeadLetter,
    FeatureSnapshot,
    FundamentalSnapshot,
    PaperExecutionRecord,
    PortfolioSnapshot,
    WorkflowRun,
)
from quant_research.domain.enums import CandidateStatus
from quant_research.orchestration import fundamental_assets
from quant_research.services.research_recovery import research_session_from_context
from quant_research.storage import MemoryObjectStore
from tests.test_fundamental_manifest_recovery import refresh as refresh


def _candidate(session, state, status=CandidateStatus.DEFERRED):
    now, security, _, _ = state
    feature = FeatureSnapshot(
        security_id=security.id,
        as_of=now,
        features={},
        source_timestamps={},
        calculation_version="scope-test",
    )
    session.add(feature)
    session.flush()
    row = Candidate(
        security_id=security.id,
        feature_snapshot_id=feature.id,
        status=status,
        gross_score=0,
        penalty_score=0,
        final_score=0,
        bucket="test",
        score_components={},
        why_surfaced="fixture",
        first_rejection="fixture",
        created_at=now - timedelta(days=1),
        expires_at=now + timedelta(days=1),
    )
    session.add(row)
    session.flush()
    return row


def _intent(session, state):
    now, security, _, _ = state
    row = ApprovedTradeIntentRecord(
        id=uuid4(),
        approval_id=uuid4(),
        security_id=security.id,
        maximum_notional=100,
        entry_ceiling=10,
        expires_at=now + timedelta(hours=1),
        price_timestamp=now - timedelta(seconds=1),
        risk_constraints={},
        created_at=now - timedelta(days=1),
    )
    session.add(row)
    return row


def _execution(session, state, authority, status):
    now = state[0]
    row = PaperExecutionRecord(
        trade_intent_id=authority.id,
        client_order_id=str(uuid4()),
        symbol="TEST",
        side="buy",
        quantity=1,
        limit_price=10,
        worst_case_notional=10,
        request_hash="a" * 64,
        status=status,
        filled_quantity=1 if status == "filled" else 0,
        created_at=now - timedelta(hours=1),
    )
    session.add(row)
    session.flush()
    return row


@pytest.fixture
def policy_source(session, refresh, monkeypatch):
    refresh.security.sector = "Financials"
    now = datetime.now(UTC)
    portfolio = PortfolioSnapshot(
        as_of=now - timedelta(seconds=1),
        created_at=now - timedelta(seconds=1),
        nav=10000,
        cash=10000,
        source_hash="policy-scope",
        source_metadata={"source": "alpaca_paper", "environment": "paper", "authoritative": True},
    )
    session.add(portfolio)
    session.commit()
    refresh.submissions = {"cik": refresh.security.cik, "sic": "6021", "sicDescription": "Banks"}
    refresh.portfolio = portfolio
    refresh.store = MemoryObjectStore()
    monkeypatch.setattr(fundamental_assets, "ensure_infrastructure", lambda: refresh.store)

    async def submissions(source, cik):
        refresh.submissions_calls += 1
        return refresh.submissions

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_submissions", submissions)
    return refresh


def checkpoint(session, result):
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


def test_fresh_policy_skip_does_not_publish_financial_coverage(session, policy_source):
    result = policy_source.run(bounded=True)
    assert result["facts"] == 0
    assert result["policy_deferred"] == 1
    assert result["backlog_remaining"] is False
    assert result["completed_security_ids"] == [str(policy_source.security.id)]
    assert session.scalar(select(FundamentalSnapshot.id)) is None
    assert session.scalar(select(DeadLetter.id)) is None
    checkpoint(session, result)
    policy_source.run(bounded=True)
    assert policy_source.submissions_calls == 1


def receipt(session, state):
    result = state.run(bounded=True)
    assert result["policy_deferred"] == 1
    row = checkpoint(session, result)
    return result["policy_deferred_receipts"], row


@pytest.mark.parametrize("mode", ["force", "explicit"])
def test_explicit_requests_keep_full_acquisition(session, policy_source, mode):
    receipt(session, policy_source)
    result = policy_source.run(
        bounded=True,
        force=mode == "force",
        tags={"contextual/retry_fundamental_security_ids": str(policy_source.security.id)}
        if mode == "explicit"
        else None,
    )
    assert result["facts"] == 1 and result["policy_deferred"] == 0
    assert policy_source.submissions_calls == 2


@pytest.mark.parametrize(
    "patch",
    [
        {"sic": None},
        {"sic": True},
        {"sic": "not-a-code"},
        {"sic": 0},
        {"cik": "9999999999"},
        {"cik": None},
        {"sicDescription": []},
        {"sic": "7372", "sicDescription": "Software"},
    ],
)
def test_stored_sector_does_not_replace_fresh_source(session, policy_source, patch):
    policy_source.submissions.update(patch)
    result = policy_source.run(bounded=True)
    assert result["facts"] == 1 and result["policy_deferred"] == 0


def test_bootstrap_reuses_same_fresh_response(session, policy_source):
    policy_source.security.sector = None
    result = policy_source.run(bounded=True)
    assert result["facts"] == 0 and result["policy_deferred"] == 1
    assert policy_source.submissions_calls == 1


@pytest.mark.parametrize(
    "variant",
    [
        "sector",
        "exchange",
        "security_type",
        "identity",
        "version",
        "next_day",
        "future",
        "naive",
        "wrong_key",
        "wrong_digest",
        "wrong_url",
        "bad_sic",
        "checkpoint_future",
        "receipt_after_checkpoint",
        "malformed",
        "prior_session",
    ],
)
def test_receipt_reuse_reopens_on_changed_or_uncertain_scope(session, policy_source, variant):
    from copy import deepcopy

    from quant_research.services.research_recovery import policy_deferred_receipts

    records, row = receipt(session, policy_source)
    records = deepcopy(records)
    item = records[str(policy_source.security.id)]
    now = datetime.now(UTC)
    expected = False
    if variant in {"sector", "exchange", "security_type", "identity"}:
        setattr(policy_source.security, {"identity": "cik"}.get(variant, variant), "changed")
    elif variant == "version":
        item["calculation_version"] = "old"
    elif variant == "next_day":
        item["observed_at"] = (now - timedelta(days=1)).isoformat()
    elif variant == "future":
        item["observed_at"] = (now + timedelta(seconds=1)).isoformat()
    elif variant == "naive":
        item["observed_at"] = now.replace(tzinfo=None).isoformat()
    elif variant == "wrong_key":
        item["object_key"] = item["object_key"].replace("sec_submissions", "sec_edgar")
    elif variant == "wrong_digest":
        item["sha256"] = "0" * 64
    elif variant == "wrong_url":
        item["source_url"] += "x"
    elif variant == "bad_sic":
        item["sic"] = "unknown"
    elif variant == "checkpoint_future":
        row.finished_at = now + timedelta(seconds=1)
    elif variant == "receipt_after_checkpoint":
        item["observed_at"] = now.isoformat()
    elif variant == "malformed":
        records = []
    elif variant == "prior_session":
        # Research session is not the SEC observation day: a valid same-day source stays reusable.
        row.metrics = row.metrics | {"research_session": "2000-01-01"}
        expected = True
    row.metrics = row.metrics | {"policy_deferred_receipts": records}
    session.commit()
    assert bool(policy_deferred_receipts(session, now)) is expected


@pytest.mark.parametrize(
    "variant",
    [
        "candidate",
        "legacy",
        "same_cik",
        "intent",
        "working_order",
        "held",
        "missing_portfolio",
        "stale_portfolio",
        "future_portfolio",
        "nonpaper",
        "numeric_authority",
        "text_authority",
    ],
)
def test_current_consumers_and_uncertain_holdings_reopen(session, policy_source, variant):
    from quant_research.db.models import MarketEvent, PortfolioPosition, Security
    from quant_research.domain.enums import EventArchetype
    from quant_research.services.research_recovery import policy_deferred_receipts

    _, row = receipt(session, policy_source)
    now = datetime.now(UTC)
    state = [now, policy_source.security, policy_source.portfolio, None]
    if variant in {"candidate", "legacy", "same_cik"}:
        if variant == "same_cik":
            alias = Security(
                ticker="ALIAS",
                name="alias",
                cik=policy_source.security.cik,
                exchange="OTC",
                active_from=now.date(),
                created_at=now,
            )
            session.add(alias)
            session.flush()
            state[1] = alias
        c = _candidate(session, state)
        if variant == "legacy":
            from uuid import uuid4

            event = MarketEvent(
                event_cluster_id=uuid4(),
                security_id=state[1].id,
                archetype=EventArchetype.EARNINGS_GUIDANCE,
                subtype="fixture",
                headline="legacy",
                summary="fixture",
                confidence=1,
                entity_confidence=1,
                published_at=now,
            )
            session.add(event)
            session.flush()
            c.security_id = None
            c.market_event_id = event.id
    elif variant in {"intent", "working_order"}:
        authority = _intent(session, state)
        if variant == "working_order":
            authority.expires_at = now - timedelta(seconds=1)
            session.flush()
            _execution(session, state, authority, "accepted")
    elif variant == "held":
        session.add(
            PortfolioPosition(
                portfolio_snapshot_id=policy_source.portfolio.id,
                security_id=policy_source.security.id,
                quantity=1,
                market_value=10,
            )
        )
    elif variant == "missing_portfolio":
        session.execute(delete(PortfolioSnapshot))
    elif variant == "stale_portfolio":
        session.execute(update(PortfolioSnapshot).values(as_of=now - timedelta(minutes=6)))
    elif variant == "future_portfolio":
        session.execute(update(PortfolioSnapshot).values(as_of=now + timedelta(seconds=1)))
    else:
        metadata = policy_source.portfolio.source_metadata | {
            "environment" if variant == "nonpaper" else "authoritative": "live"
            if variant == "nonpaper"
            else 1
            if variant == "numeric_authority"
            else "invalid"
        }
        session.execute(update(PortfolioSnapshot).values(source_metadata=metadata))
    session.commit()
    assert policy_deferred_receipts(session, datetime.now(UTC)) == {}


def test_incomplete_retry_is_pruned_but_incident_preserved(session, policy_source):
    now = datetime.now(UTC)
    failure = DeadLetter(
        job_name="daily_companyfacts_filing_manifest",
        external_id=str(policy_source.security.id),
        exception_type="SecCurrentFilingsError",
        exception_message="filing_acquisition_pending:old",
        payload={},
        created_at=now,
    )
    session.add(failure)
    session.commit()
    result = policy_source.run(bounded=True)
    assert result["facts"] == 0 and result["policy_deferred"] == 1
    checkpoint(
        session,
        result
        | {
            "retry_security_ids": [str(policy_source.security.id)],
            "remaining_security_ids": [str(policy_source.security.id)],
        },
    )
    result = policy_source.run(bounded=True)
    assert result["retry_security_ids"] == [] and result["remaining_security_ids"] == []
    assert failure.resolved_at is None
    assert policy_source.submissions_calls == 1


def test_new_filing_recovery_uses_same_scope_and_reopens_for_consumer(session, policy_source):
    from quant_research.services.research_recovery import new_primary_filing_due_ids
    from tests.test_research_recovery import _new_sec_filing

    receipt(session, policy_source)
    now = datetime.now(UTC)
    security, _, _ = _new_sec_filing(session, now=now, variant="new")
    assert new_primary_filing_due_ids(session, now) == set()
    _candidate(session, [now, security, policy_source.portfolio, None])
    session.commit()
    assert new_primary_filing_due_ids(session, datetime.now(UTC)) == {security.id}


def test_commit_recheck_reopens_concurrent_new_consumer(session, policy_source, monkeypatch):

    original = fundamental_assets.valid_policy_deferrals
    checks = 0

    def concurrent_consumer(*args, **kwargs):
        nonlocal checks
        checks += 1
        if checks == 2:
            _candidate(
                session, [datetime.now(UTC), policy_source.security, policy_source.portfolio, None]
            )
        return original(*args, **kwargs)

    monkeypatch.setattr(fundamental_assets, "valid_policy_deferrals", concurrent_consumer)
    result = policy_source.run(bounded=True)
    assert result["facts"] == 1 and result["policy_deferred"] == 0
    assert policy_source.submissions_calls == 2


def test_changed_sector_reopens_canonical_classification(session, policy_source):
    receipt(session, policy_source)
    policy_source.security.sector = None
    policy_source.submissions.update(sic="7372", sicDescription="Computer software")
    result = policy_source.run(bounded=True)
    assert result["facts"] == 1 and result["policy_deferred"] == 0
    assert policy_source.security.sector == "Technology"
    assert result["inputs_changed"] is True


def test_running_checkpoint_does_not_erase_previous_scope_on_start(session, policy_source):
    from uuid import uuid4

    receipt(session, policy_source)
    run_id = str(uuid4())
    running = WorkflowRun(
        workflow_name="daily_fundamental_refresh",
        status="running",
        started_at=datetime.now(UTC),
        orchestrator_run_id=run_id,
        metrics={},
    )
    session.add(running)
    session.commit()
    result = policy_source.run(bounded=True, run_id=run_id)
    assert result["facts"] == 0 and result["policy_deferred"] == 1
    assert policy_source.submissions_calls == 1


def test_next_utc_day_fetches_new_source_without_reusing_old_completion(
    session, policy_source, monkeypatch
):
    from quant_research.services.research_recovery import policy_deferred_receipts

    receipt(session, policy_source)
    tomorrow = datetime.now(UTC) + timedelta(days=1)

    class Tomorrow(datetime):
        @classmethod
        def now(cls, tz=None):
            return tomorrow.astimezone(tz) if tz else tomorrow.replace(tzinfo=None)

    monkeypatch.setattr(fundamental_assets, "datetime", Tomorrow)
    session.execute(update(PortfolioSnapshot).values(as_of=tomorrow - timedelta(seconds=1)))
    session.commit()
    assert policy_deferred_receipts(session, tomorrow) == {}
    result = policy_source.run(bounded=True)
    assert result["facts"] == 0 and result["policy_deferred"] == 1
    assert policy_source.submissions_calls == 2
    current = result["policy_deferred_receipts"][str(policy_source.security.id)]
    assert datetime.fromisoformat(current["observed_at"]).date() == tomorrow.date()


def test_old_incomplete_snapshot_and_retry_do_not_destroy_fresh_scope(session, policy_source):
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.services.research_recovery import policy_deferred_receipts

    now = datetime.now(UTC)
    source_manifest = {
        "complete": False,
        "incomplete_reason": "unresolved_filings:old",
        "documents": [{"accession": "old", "status": "pending"}],
    }
    fundamental = FundamentalSnapshot(
        security_id=policy_source.security.id,
        as_of=now,
        fiscal_period="Q2",
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        metrics={"sec_filing_evidence_manifest": source_manifest},
        source_document_ids=[],
    )
    session.add(fundamental)
    session.commit()
    result = policy_source.run(bounded=True)
    checkpoint(
        session,
        result
        | {
            "retry_security_ids": [str(policy_source.security.id)],
            "remaining_security_ids": [str(policy_source.security.id)],
        },
    )
    result = policy_source.run(bounded=True)
    assert result["facts"] == 0 and result["retry_security_ids"] == []
    assert result["eligible_for_fundamentals"] == 0 and result["source_candidate_count"] == 1
    assert policy_deferred_receipts(session, datetime.now(UTC))
    assert fundamental.metrics["sec_filing_evidence_manifest"] == source_manifest
    assert len(list(session.scalars(select(FundamentalSnapshot.id)))) == 1


def test_unrelated_legacy_consumer_does_not_mask_excluded_issuer(session, policy_source):
    from uuid import uuid4

    from quant_research.db.models import MarketEvent, Security
    from quant_research.domain.enums import EventArchetype
    from quant_research.services.research_recovery import policy_deferred_receipts

    receipt(session, policy_source)
    now = datetime.now(UTC)
    other = Security(
        ticker="OTHER",
        name="another issuer",
        cik="0000999999",
        exchange="NASDAQ",
        active_from=now.date(),
        created_at=now,
    )
    session.add(other)
    session.flush()
    market_event = MarketEvent(
        event_cluster_id=uuid4(),
        security_id=other.id,
        archetype=EventArchetype.EARNINGS_GUIDANCE,
        subtype="test",
        headline="current",
        summary="current",
        confidence=1,
        entity_confidence=1,
        published_at=now,
    )
    session.add(market_event)
    session.flush()
    row = _candidate(session, [now, other, policy_source.portfolio, None])
    row.security_id = None
    row.market_event_id = market_event.id
    session.commit()
    assert policy_deferred_receipts(session, datetime.now(UTC))


def test_scope_receipt_binds_real_immutable_submissions_bytes(session, policy_source):
    import json
    from hashlib import sha256

    records, _ = receipt(session, policy_source)
    item = records[str(policy_source.security.id)]
    original = policy_source.store.get_immutable(item["object_key"])
    assert sha256(original).hexdigest() == item["sha256"]
    assert json.loads(original) == policy_source.submissions
    assert item["source_url"].endswith(f"CIK{policy_source.security.cik}.json")


def test_scope_denominator_excludes_receipts_outside_current_source_universe(
    session, policy_source
):
    from quant_research.db.models import Security

    receipt(session, policy_source)
    policy_source.security.eligibility_price = 1
    session.add(
        Security(
            ticker="OTHER",
            name="other",
            cik="0000999999",
            exchange="NASDAQ",
            sector="Technology",
            active_from=datetime.now(UTC).date(),
            eligibility_price=10,
            avg_daily_dollar_volume=10_000_000,
        )
    )
    session.commit()
    result = policy_source.run(bounded=True)
    assert result["source_candidate_count"] == result["eligible_for_fundamentals"] == 1
    assert result["policy_deferred"] == 0
