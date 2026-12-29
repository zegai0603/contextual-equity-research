from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from quant_research.adapters.http import ProviderHostResolutionError
from quant_research.db.models import DeadLetter, FundamentalSnapshot, Security, WorkflowRun
from quant_research.orchestration import fundamental_assets
from quant_research.services.research_recovery import research_session_from_context
from tests.test_fundamental_manifest_recovery import refresh as refresh


def _siblings(session, base, count, *, sector="Technology"):
    rows = [
        Security(
            ticker=f"OUT{i}",
            name=f"Outage control {i}",
            cik=str(700 + i).zfill(10),
            exchange=base.exchange,
            security_type="common_stock",
            sector=sector,
            active_from=base.active_from,
            eligibility_price=base.eligibility_price,
            eligibility_price_as_of=base.eligibility_price_as_of,
            last_price=base.last_price,
            avg_daily_dollar_volume=base.avg_daily_dollar_volume,
        )
        for i in range(count)
    ]
    session.add_all(rows)
    session.commit()
    return [base, *rows]


def _checkpoint(session, metrics):
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            status="blocked",
            metrics=metrics
            | {"research_session": research_session_from_context(object()).isoformat()},
        )
    )
    session.commit()


@pytest.mark.parametrize("prior_successes", [0, 2])
@pytest.mark.parametrize("targeted", [False, True])
def test_data_host_outage_keeps_unattempted_work_and_resumes_after_real_recovery(
    session, refresh, monkeypatch, prior_successes, targeted
):
    securities = _siblings(session, refresh.security, 7)
    refresh.needs_primary = False
    original = fundamental_assets.SecCompanyFactsSource.get_companyfacts
    attempts = []

    async def unavailable(source, cik):
        attempts.append(cik)
        if len(attempts) <= prior_successes:
            return await original(source, cik)
        raise ProviderHostResolutionError("provider host could not be resolved")

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_companyfacts", unavailable)
    tags = (
        {"contextual/retry_fundamental_security_ids": ",".join(str(s.id) for s in securities)}
        if targeted
        else None
    )
    result = refresh.run(bounded=True, tags=tags)
    assert len(attempts) == prior_successes + 1
    assert result["source_host_unavailable"] == "data.sec.gov"
    assert result["facts"] == prior_successes
    assert result["source_fetch_failures"] == 1
    failed = session.scalar(select(DeadLetter))
    assert failed.external_id == attempts[-1]
    assert failed.exception_type == "ProviderHostResolutionError"
    assert failed.attempt_count == 1
    assert len(list(session.scalars(select(DeadLetter)))) == 1
    attempted_ids = {str(s.id) for s in securities if s.cik in attempts}
    assert set(result["remaining_security_ids"]) == {str(s.id) for s in securities} - attempted_ids
    assert len(result["retry_security_ids"]) == 1
    assert len(result["completed_security_ids"]) == prior_successes
    committed = {f.id: f.metrics for f in session.scalars(select(FundamentalSnapshot))}
    _checkpoint(session, result)

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_companyfacts", original)
    recovered = refresh.run(bounded=True)
    assert recovered["facts"] == len(securities) - prior_successes
    assert recovered["source_host_unavailable"] is None
    assert recovered["remaining_security_ids"] == recovered["retry_security_ids"] == []
    assert set(recovered["completed_security_ids"]) == {str(s.id) for s in securities}
    assert failed.resolved_at is not None
    assert failed.attempt_count == 1
    assert all(
        session.get(FundamentalSnapshot, identity).metrics == metrics
        for identity, metrics in committed.items()
    )


@pytest.mark.parametrize("error", [TimeoutError("issuer timeout"), ValueError("malformed issuer")])
def test_non_dns_companyfacts_failure_does_not_stop_independent_issuers(
    session, refresh, monkeypatch, error
):
    securities = _siblings(session, refresh.security, 3)
    attempts = []

    async def unavailable(source, cik):
        attempts.append(cik)
        raise error

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_companyfacts", unavailable)
    result = refresh.run(bounded=True)
    assert len(attempts) == len(securities)
    assert result["source_host_unavailable"] is None
    assert result["remaining_security_ids"] == []
    assert len(result["retry_security_ids"]) == len(securities)


def test_whole_classification_batch_dns_failure_defers_same_host_without_issuer_failures(
    session, refresh, monkeypatch
):
    securities = _siblings(session, refresh.security, 45, sector=None)
    refresh.needs_primary = False
    classifications = []

    async def unavailable(source, cik):
        classifications.append(cik)
        raise ProviderHostResolutionError("provider host could not be resolved")

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_submissions", unavailable)
    result = refresh.run(bounded=True)
    assert len(classifications) == 40
    assert refresh.facts_calls == 0
    assert result["source_host_unavailable"] == "data.sec.gov"
    assert result["source_fetch_failures"] == 40  # Preserve every actual concurrent attempt.
    assert set(result["remaining_security_ids"]) == {str(s.id) for s in securities}
    assert result["retry_security_ids"] == []
    assert list(session.scalars(select(DeadLetter))) == []
    assert result["priority_first_next"] is True
    assert result["retry_first_next"] is False
    _checkpoint(session, result)

    async def recovered(source, cik):
        return {"sic": "3571"}

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_submissions", recovered)
    resumed = refresh.run(bounded=True)
    assert resumed["source_host_unavailable"] is None
    assert resumed["facts"] == 40
    assert len(resumed["remaining_security_ids"]) == 6


@pytest.mark.parametrize("mixed_success", [False, True])
def test_other_or_mixed_classification_failures_do_not_declare_shared_host_outage(
    session, refresh, monkeypatch, mixed_success
):
    securities = _siblings(session, refresh.security, 3, sector=None)
    refresh.needs_primary = False
    classifications = []

    async def classify(source, cik):
        classifications.append(cik)
        if mixed_success and cik != securities[1].cik:
            return {"sic": "3571"}
        if mixed_success:
            raise ProviderHostResolutionError("provider host could not be resolved")
        raise ValueError("malformed submission")

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_submissions", classify)
    result = refresh.run(bounded=True)
    assert len(classifications) == 3
    assert result["source_host_unavailable"] is None
    assert result["facts"] == 4
    assert refresh.facts_calls == 4


def test_filing_host_failure_does_not_stop_available_companyfacts(session, refresh):
    _siblings(session, refresh.security, 3)
    refresh.source_error = ProviderHostResolutionError("filing source host could not be resolved")
    result = refresh.run(bounded=True)
    assert result["source_host_unavailable"] is None
    assert result["facts"] == 4
    assert refresh.facts_calls == 4
    assert len(result["retry_security_ids"]) == 4
