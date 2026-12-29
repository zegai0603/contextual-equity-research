from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from quant_research.adapters.sec import (
    SecCurrentFilingsError,
    SecIssuerFiling,
    SecIssuerFilingManifest,
)
from quant_research.db.models import DeadLetter, FundamentalSnapshot, Security
from quant_research.orchestration import fundamental_assets
from quant_research.orchestration.source_assets import pending_fundamental_securities
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.services.sec_filing_evidence import persist_issuer_filing_manifest
from tests.share_basis_support import share_basis_metrics


@pytest.fixture
def refresh(session, monkeypatch):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    observed = datetime.now(UTC)
    security.eligibility_price_as_of = observed
    session.commit()
    state = SimpleNamespace(
        source_error=None,
        persist_error=None,
        capital_error=None,
        needs_primary=True,
        complete=True,
        facts_calls=0,
        submissions_calls=0,
        persisted_manifests=[],
        metadata=[],
        submission_errors=[],
        persisted_tickers=[],
        filings_by_cik={},
        header_errors={},
        source_options=[],
        action_coverage_calls=0,
    )

    class Source:
        def __init__(self, *args, **kwargs):
            self.client = self
            state.source_options.append(kwargs)

        async def close(self):
            pass

        async def get_companyfacts(self, cik):
            state.facts_calls += 1
            return {}

        async def get_filing_index_header(self, cik, filing):
            raise state.header_errors[filing.accession]

        async def get_submissions(self, cik):
            state.submissions_calls += 1
            if state.submission_errors:
                error = state.submission_errors.pop(0)
                if error is not None:
                    raise error
            if state.source_error:
                raise state.source_error
            return {}

    async def coverage(*args, **kwargs):
        state.action_coverage_calls += 1
        return share_basis_metrics(observed)["share_actions_coverage"], {}

    def persist_manifest(*args, **kwargs):
        if state.persist_error:
            raise state.persist_error
        if not args[3].metadata_complete:
            return persist_issuer_filing_manifest(*args, **kwargs)
        return {
            "complete": state.complete,
            "cutoff": datetime.now(UTC).isoformat(),
            "incomplete_reason": None if state.complete else "missing_periodic_filing",
        }

    def persist_fundamentals(session, security, companyfacts, as_of, **kwargs):
        state.persisted_manifests.append(kwargs["filing_evidence_manifest"])
        state.persisted_tickers.append(security.ticker)
        snapshot = FundamentalSnapshot(
            security_id=security.id,
            as_of=as_of,
            period_end=observed.date(),
            fiscal_period="Q2",
            metrics=share_basis_metrics(observed)
            | {"sec_filing_evidence_manifest": kwargs["filing_evidence_manifest"]},
            source_document_ids=["fixture:complete-action-ledger"],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
        session.add(snapshot)
        session.flush()
        return snapshot

    def capital_structure(*args):
        if state.capital_error:
            raise state.capital_error

    monkeypatch.setattr(
        fundamental_assets,
        "get_settings",
        lambda: SimpleNamespace(
            sec_user_agent="fixture",
            sec_requests_per_second=1,
            market_data_keys=("fixture", "fixture"),
            sources_config_path="fixture",
        ),
    )
    monkeypatch.setattr(fundamental_assets, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(
        fundamental_assets,
        "ensure_infrastructure",
        lambda: SimpleNamespace(put_immutable=lambda *args: "fixture:immutable"),
    )
    monkeypatch.setattr(fundamental_assets, "load_source_registry", lambda *args: {})
    monkeypatch.setattr(fundamental_assets, "SecCompanyFactsSource", Source)
    monkeypatch.setattr(fundamental_assets, "AlpacaMarketDataSource", Source)
    monkeypatch.setattr(fundamental_assets, "fetch_share_action_coverage", coverage)
    monkeypatch.setattr(
        fundamental_assets,
        "primary_debt_reconciliation_candidate",
        lambda *args: state.needs_primary,
    )
    monkeypatch.setattr(
        fundamental_assets, "primary_cash_reconciliation_candidate", lambda *args: False
    )
    monkeypatch.setattr(
        fundamental_assets, "primary_cash_reconciliation_accession", lambda *args: None
    )
    monkeypatch.setattr(
        fundamental_assets,
        "issuer_filing_manifest",
        lambda *args, **kwargs: SecIssuerFilingManifest(
            args[1], observed, None, None, state.filings_by_cik.get(args[1], ()), True
        ),
    )
    monkeypatch.setattr(fundamental_assets, "persist_issuer_filing_manifest", persist_manifest)
    monkeypatch.setattr(fundamental_assets, "persist_fundamentals", persist_fundamentals)
    monkeypatch.setattr(fundamental_assets, "build_capital_structure", capital_structure)
    monkeypatch.setattr(fundamental_assets, "daily_research_result", lambda context, result: result)
    compute = (
        fundamental_assets.daily_fundamental_refresh.node_def.compute_fn.decorated_fn.__wrapped__
    )

    def run(force=False, bounded=False, tags=None, run_id=None):
        context = SimpleNamespace(
            run=SimpleNamespace(
                run_id=run_id,
                tags={
                    **(tags or {}),
                    **({"contextual/force_fundamental_refresh": "true"} if force else {}),
                    **({"contextual/bounded_fundamental_refresh": "true"} if bounded else {}),
                },
            ),
            add_output_metadata=state.metadata.append,
        )
        return compute(context)

    state.run = run
    state.security = security
    state.today = observed.date()
    return state


def test_manifest_failure_survives_successful_facts_and_retries_same_day(session, refresh):
    refresh.source_error = RuntimeError("SEC index header clock unresolved: fixture-accession")
    for attempt in (1, 2):
        with pytest.raises(RuntimeError, match="recovery sensor will retry 1 failed fetches"):
            refresh.run()
        failures = list(session.scalars(select(DeadLetter)))
        assert len(failures) == 1
        failure = failures[0]
        assert failure.job_name == "daily_companyfacts_filing_manifest"
        assert failure.external_id == str(refresh.security.id)
        assert failure.payload == {"ticker": "TEST", "cik": refresh.security.cik}
        assert failure.exception_type == "RuntimeError"
        assert failure.exception_message == str(refresh.source_error)
        assert failure.attempt_count == attempt
        assert failure.resolved_at is None
        assert refresh.persisted_manifests[-1] is None
        assert pending_fundamental_securities(session, [refresh.security], today=refresh.today) == [
            refresh.security
        ]
    refresh.source_error = None
    refresh.needs_primary = False  # The unresolved work must still request its manifest.
    result = refresh.run()
    assert result["filing_manifest_retries_at_start"] == 1
    assert refresh.submissions_calls == 3
    session.refresh(failure)
    assert failure.resolved_at is not None
    assert pending_fundamental_securities(session, [refresh.security], today=refresh.today) == []


def test_incomplete_manifest_does_not_resolve_retry_or_claim_source_failure(session, refresh):
    refresh.source_error = RuntimeError("SEC clock unresolved")
    with pytest.raises(RuntimeError):
        refresh.run()
    refresh.source_error = None
    refresh.complete = False
    result = refresh.run()
    assert result["status"] == "ok"
    assert result["source_fetch_failures"] == 0
    assert result["filing_evidence_incomplete"] == 1
    assert refresh.persisted_manifests[-1]["complete"] is False

    assert session.scalar(select(DeadLetter)).resolved_at is None
    assert pending_fundamental_securities(session, [refresh.security], today=refresh.today) == [
        refresh.security
    ]


@pytest.mark.parametrize("failure_stage", ["persist_error", "capital_error"])
def test_manifest_transaction_failure_remains_retryable(session, refresh, failure_stage):
    setattr(refresh, failure_stage, RuntimeError("manifest transaction failed"))
    with pytest.raises(RuntimeError, match="recovery sensor will retry 1 failed fetches"):
        refresh.run()
    failure = session.scalar(
        select(DeadLetter).where(DeadLetter.job_name == "daily_companyfacts_filing_manifest")
    )
    assert failure.exception_message == "manifest transaction failed"
    assert failure.resolved_at is None
    setattr(refresh, failure_stage, None)
    refresh.run()
    session.refresh(failure)
    assert failure.resolved_at is not None


def test_force_refresh_backfills_successful_snapshots_without_forcing_primary_evidence(refresh):
    refresh.needs_primary = False
    refresh.run()
    assert refresh.run()["facts"] == 0
    result = refresh.run(force=True)
    assert result["facts"] == 1
    assert result["forced_fundamental_refresh"] is True
    assert refresh.submissions_calls == 0
    refresh.needs_primary = True  # Lost failures retain their ordinary primary-evidence predicate.
    result = refresh.run(force=True)
    assert result["facts"] == 1
    assert refresh.submissions_calls == 1
    assert refresh.persisted_manifests[-1]["complete"] is True


def test_shared_cik_share_class_success_does_not_clear_sibling_failure(session, refresh):
    first = refresh.security
    sibling = Security(
        ticker="TESTB",
        name="Test Systems Class B",
        cik=first.cik,
        exchange=first.exchange,
        sector=first.sector,
        active_from=first.active_from,
        market_cap=first.market_cap,
        avg_daily_dollar_volume=first.avg_daily_dollar_volume,
        last_price=first.last_price,
        eligibility_price=first.eligibility_price,
        eligibility_price_as_of=first.eligibility_price_as_of,
        market_data_as_of=first.market_data_as_of,
    )
    session.add(sibling)
    session.commit()
    # The two requests share a CIK but checkpoint independent security snapshots.
    refresh.submission_errors = [RuntimeError("first share class manifest failed"), None]
    with pytest.raises(RuntimeError, match="recovery sensor will retry 1 failed fetches"):
        refresh.run()
    assert refresh.persisted_tickers == ["TEST", "TESTB"]
    assert refresh.persisted_manifests[0] is None
    assert refresh.persisted_manifests[1] == {
        "complete": True,
        "incomplete_reason": None,
        "cutoff": refresh.persisted_manifests[1]["cutoff"],
    }
    failure = session.scalar(select(DeadLetter))
    assert failure.external_id == str(first.id)
    assert failure.payload == {"ticker": "TEST", "cik": first.cik}
    assert failure.resolved_at is None
    assert pending_fundamental_securities(session, [first, sibling], today=refresh.today) == [first]

    refresh.needs_primary = False
    result = refresh.run()
    assert result["facts"] == 1
    assert result["filing_manifest_retries_at_start"] == 1
    assert refresh.submissions_calls == 3
    assert refresh.persisted_tickers == ["TEST", "TESTB", "TEST"]
    session.refresh(failure)
    assert failure.resolved_at is not None
    assert pending_fundamental_securities(session, [first, sibling], today=refresh.today) == []


@pytest.fixture
def unavailable_public_clock(refresh):
    filing = SecIssuerFiling(
        accession="0000123456-26-000007",
        form="UPLOAD",
        accepted_at=datetime.now(UTC),
        primary_document="filename1.pdf",
        api_accepted_at=datetime.now(UTC).isoformat(),
    )
    refresh.filings_by_cik[refresh.security.cik] = (filing,)
    refresh.header_errors[filing.accession] = SecCurrentFilingsError(
        "filing_public_availability_unresolved",
        f"authenticated private-to-public UPLOAD lacks public clock: {filing.accession}",
    )
    return filing


@pytest.mark.parametrize("bounded", [False, True])
def test_unavailable_public_clock_is_persisted_incomplete_without_blocking_sibling(
    session, refresh, unavailable_public_clock, bounded
):
    first = refresh.security
    sibling = Security(
        ticker="HEALTHY",
        name="Healthy Systems",
        cik="0000123457",
        exchange=first.exchange,
        sector=first.sector,
        active_from=first.active_from,
        avg_daily_dollar_volume=first.avg_daily_dollar_volume,
        last_price=first.last_price,
        eligibility_price=first.eligibility_price,
        eligibility_price_as_of=first.eligibility_price_as_of,
        market_data_as_of=first.market_data_as_of,
    )
    session.add(sibling)
    session.commit()
    result = refresh.run(bounded=bounded)
    assert result["status"] == "ok"
    assert result["facts"] == 2
    assert result["source_fetch_failures"] == 0
    assert result["filing_evidence_incomplete"] == 1
    assert refresh.persisted_tickers == ["TEST", "HEALTHY"]
    manifest = refresh.persisted_manifests[0]
    assert manifest["complete"] is False
    assert manifest["listed_accessions"] == [unavailable_public_clock.accession]
    assert manifest["incomplete_reason"] == (
        f"filing_public_availability_unresolved:{unavailable_public_clock.accession}:UPLOAD"
    )
    document = manifest["documents"][0]
    assert document["accession"] == unavailable_public_clock.accession
    assert document["form"] == "UPLOAD"
    assert document["status"] == "unresolved"
    assert document["document_id"] is None
    assert manifest["clock_sources"] == {}
    snapshot = session.scalar(
        select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == first.id)
    )
    assert snapshot.metrics["sec_filing_evidence_manifest"] == manifest
    failure = session.scalar(select(DeadLetter))
    assert failure.external_id == str(first.id)
    assert failure.resolved_at is None
    assert "filing_public_availability_unresolved" in failure.exception_message
    assert pending_fundamental_securities(session, [first, sibling], today=refresh.today) == [first]
    refresh.needs_primary = False
    assert refresh.run(bounded=bounded)["facts"] == 1
    session.refresh(failure)
    assert failure.attempt_count == 2
    assert failure.resolved_at is None


@pytest.mark.parametrize("failure_stage", ["persist_error", "capital_error"])
def test_unavailable_clock_persistence_failure_still_blocks_refresh(
    session, refresh, unavailable_public_clock, failure_stage
):
    setattr(refresh, failure_stage, RuntimeError("canonical evidence transaction failed"))
    with pytest.raises(RuntimeError, match="recovery sensor will retry 1 failed fetches"):
        refresh.run()
    assert session.scalar(select(FundamentalSnapshot)) is None
    failure = session.scalar(
        select(DeadLetter).where(DeadLetter.job_name == "daily_companyfacts_filing_manifest")
    )
    assert failure.resolved_at is None
    assert failure.exception_message == "canonical evidence transaction failed"


@pytest.mark.parametrize("mixed", [False, True])
def test_other_header_failures_remain_actionable(session, refresh, unavailable_public_clock, mixed):
    failed_filing = SecIssuerFiling(
        accession="0000123456-26-000008",
        form="10-Q",
        accepted_at=datetime.now(UTC),
        primary_document="report.htm",
        api_accepted_at=datetime.now(UTC).isoformat(),
    )
    refresh.filings_by_cik[refresh.security.cik] = (
        (unavailable_public_clock, failed_filing) if mixed else (failed_filing,)
    )
    refresh.header_errors[failed_filing.accession] = SecCurrentFilingsError(
        "filing_identity_unresolved", "header identity authentication failed"
    )
    with pytest.raises(RuntimeError, match="recovery sensor will retry 1 failed fetches"):
        refresh.run()
    assert refresh.persisted_manifests[-1]["complete"] is False
    failure = session.scalar(select(DeadLetter))
    assert failure.resolved_at is None
    assert failure.exception_type == "SecCurrentFilingsError"
    assert "filing_identity_unresolved" in failure.exception_message


def test_held_security_refreshes_primary_evidence_even_with_current_fundamentals(session, refresh):
    from decimal import Decimal

    from quant_research.db.models import PortfolioPosition, PortfolioSnapshot

    refresh.needs_primary = False
    refresh.run()
    assert refresh.submissions_calls == 0
    assert pending_fundamental_securities(session, [refresh.security], today=refresh.today) == []
    portfolio = PortfolioSnapshot(
        as_of=datetime.now(UTC),
        nav=Decimal("100"),
        cash=Decimal("90"),
        source_hash="a" * 64,
        source_metadata={"source": "alpaca_paper", "authoritative": True},
    )
    session.add(portfolio)
    session.flush()
    session.add(
        PortfolioPosition(
            portfolio_snapshot_id=portfolio.id,
            security_id=refresh.security.id,
            quantity=Decimal("1"),
            market_value=Decimal("10"),
        )
    )
    session.commit()
    refresh.run()
    assert refresh.submissions_calls == 1
    assert refresh.persisted_tickers == ["TEST", "TEST"]


def test_header_fetch_failure_retains_original_exception(
    session, refresh, unavailable_public_clock
):
    refresh.header_errors[unavailable_public_clock.accession] = TimeoutError(
        "provider request timed out"
    )
    with pytest.raises(RuntimeError, match="recovery sensor will retry 1 failed fetches"):
        refresh.run()
    failure = session.scalar(select(DeadLetter))
    assert failure.exception_type == "TimeoutError"
    assert failure.exception_message == "provider request timed out"
    assert failure.resolved_at is None
    assert refresh.persisted_manifests[-1]["complete"] is False


@pytest.mark.parametrize("stage", ["companyfacts", "submissions"])
@pytest.mark.parametrize("interrupt", ["asyncio", "dagster"])
@pytest.mark.parametrize("bounded", [False, True])
def test_refresh_cancellation_propagates_without_checkpointing_failure(
    session, refresh, monkeypatch, stage, interrupt, bounded
):
    import asyncio

    from dagster._core.errors import DagsterExecutionInterruptedError

    error_type = (
        asyncio.CancelledError if interrupt == "asyncio" else DagsterExecutionInterruptedError
    )

    async def canceled(*args):
        raise error_type("refresh canceled")

    monkeypatch.setattr(
        fundamental_assets.SecCompanyFactsSource,
        "get_companyfacts" if stage == "companyfacts" else "get_submissions",
        canceled,
    )
    with pytest.raises(error_type, match="refresh canceled"):
        refresh.run(bounded=bounded)
    assert refresh.persisted_manifests == []
    assert session.scalar(select(DeadLetter)) is None


def test_refresh_releases_completed_batch_before_fetching_next_issuer(
    session, refresh, monkeypatch
):
    import weakref

    class Facts(dict):
        pass

    first = refresh.security
    for index in range(8):
        session.add(
            Security(
                ticker=f"BATCH{index}",
                name=f"Batch issuer {index}",
                cik=f"{123457 + index:010d}",
                exchange=first.exchange,
                sector=first.sector,
                active_from=first.active_from,
                avg_daily_dollar_volume=first.avg_daily_dollar_volume,
                last_price=first.last_price,
                eligibility_price=first.eligibility_price,
                eligibility_price_as_of=first.eligibility_price_as_of,
                market_data_as_of=first.market_data_as_of,
            )
        )
    session.commit()
    refresh.needs_primary = False
    references = []
    requested = []

    async def companyfacts(source, cik):
        if len(requested) == 8:
            # Loop locals may retain the last issuer; the completed batch must
            # release every other payload before allocating the next batch.
            assert all(reference() is None for reference in references[:-1])
            assert len(refresh.persisted_tickers) == 8
        requested.append(cik)
        payload = Facts()
        references.append(weakref.ref(payload))
        return payload

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_companyfacts", companyfacts)
    result = refresh.run()
    assert result["facts"] == 9
    assert len(requested) == len(set(requested)) == 9
    assert len(refresh.persisted_tickers) == len(set(refresh.persisted_tickers)) == 9
    assert all(reference() is None for reference in references)
    assert session.scalar(select(DeadLetter)) is None


def test_live_refresh_expands_only_filing_body_budget(refresh):
    refresh.run()
    assert refresh.source_options[0]["filing_body_maximum_response_bytes"] == 100_000_000
    assert refresh.source_options[0]["complete_submission_maximum_response_bytes"] == 200_000_000
    assert all(
        "filing_body_maximum_response_bytes" not in options
        for options in refresh.source_options[1:]
    )
    assert all("maximum_response_bytes" not in options for options in refresh.source_options)
    assert all(
        "complete_submission_maximum_response_bytes" not in options
        for options in refresh.source_options[1:]
    )


def test_bounded_refresh_advances_past_failures_then_retries_without_skipping_issuers(
    session, refresh
):
    from datetime import timedelta

    from quant_research.db.models import WorkflowRun
    from quant_research.services.research_recovery import research_session_from_context

    first = refresh.security
    for index in range(41):
        session.add(
            Security(
                ticker=f"BATCH{index}",
                name="Batch fixture",
                cik=f"{123457 + index:010d}",
                exchange=first.exchange,
                sector=first.sector,
                active_from=first.active_from,
                avg_daily_dollar_volume=first.avg_daily_dollar_volume,
                last_price=first.last_price,
                eligibility_price=first.eligibility_price,
                eligibility_price_as_of=first.eligibility_price_as_of,
                market_data_as_of=first.market_data_as_of,
            )
        )
    session.commit()

    def checkpoint(result):
        now = datetime.now(UTC)
        session.add(
            WorkflowRun(
                workflow_name="daily_fundamental_refresh",
                started_at=now - timedelta(seconds=1),
                finished_at=now,
                status="blocked" if result["backlog_remaining"] else "succeeded",
                metrics=result
                | {"research_session": research_session_from_context(object()).isoformat()},
            )
        )
        session.commit()

    refresh.submission_errors = [TimeoutError("first issuer unavailable")]
    first_batch = refresh.run(bounded=True)
    assert first_batch["facts"] == 40
    assert first_batch["status"] == "blocked_fundamental_backlog"
    assert len(first_batch["remaining_security_ids"]) == 2
    assert first_batch["retry_security_ids"] == [str(first.id)]
    assert refresh.persisted_manifests[0] is None
    assert all(manifest["complete"] for manifest in refresh.persisted_manifests[1:])
    checkpoint(first_batch)

    refresh.submission_errors = [TimeoutError("first issuer still unavailable")]
    second_batch = refresh.run(bounded=True)
    assert second_batch["facts"] == 3
    assert second_batch["remaining_security_ids"] == []
    assert second_batch["retry_security_ids"] == [str(first.id)]
    assert second_batch["backlog_remaining"] is True
    assert len(set(refresh.persisted_tickers)) == 42
    checkpoint(second_batch)

    recovered = refresh.run(bounded=True)
    assert recovered["facts"] == 1
    assert recovered["status"] == "ok"
    assert recovered["backlog_remaining"] is False
    assert recovered["remaining_security_ids"] == recovered["retry_security_ids"] == []
    assert refresh.persisted_tickers.count("TEST") == 3
    assert session.scalar(select(DeadLetter)).resolved_at is not None


def test_registered_research_chain_publishes_while_refresh_remains_incomplete(
    session, refresh, monkeypatch, tmp_path
):
    from dagster import AssetSpec, materialize
    from quant_research.db.models import WorkflowRun
    from quant_research.orchestration import research_cycle_assets as cycle
    from quant_research.services import operations

    calls = []
    refresh.source_error = TimeoutError("issuer unavailable")
    monkeypatch.setattr(operations, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(cycle, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(cycle, "assert_database_schema_current", lambda: None)
    monkeypatch.setattr(
        cycle, "run_resumable_universe_scans", lambda *args, **kwargs: calls.append("scan") or {}
    )
    monkeypatch.setattr(
        cycle,
        "ResearchPipeline",
        lambda *args, **kwargs: SimpleNamespace(
            publish_daily_queue=lambda **kwargs: calls.append("publish") or []
        ),
    )
    monkeypatch.setattr(cycle, "ObjectStore", lambda *args: None)
    monkeypatch.setattr(cycle, "DeterministicModelProvider", lambda: None)
    monkeypatch.setattr(
        cycle,
        "get_settings",
        lambda: SimpleNamespace(daily_queue_limit=5),
    )
    result = materialize(
        [
            AssetSpec("after_close_market_refresh"),
            fundamental_assets.daily_fundamental_refresh,
            cycle.after_close_universe_scans,
            cycle.publish_daily_queue,
            cycle.nightly_reconciliation,
        ],
        tags={"contextual/bounded_fundamental_refresh": "true"},
    )
    assert result.success
    assert calls == ["scan", "publish"]
    statuses = dict(session.execute(select(WorkflowRun.workflow_name, WorkflowRun.status)).all())
    assert statuses == {
        "daily_fundamental_refresh": "blocked",
        "after_close_universe_scans": "succeeded",
        "publish_daily_queue": "succeeded",
        "nightly_reconciliation": "succeeded",
    }


@pytest.mark.parametrize("status_code", [404, 503])
def test_companyfacts_failure_deduplicates_preserves_identity_then_resolves_exact_stage(
    session, refresh, monkeypatch, status_code
):
    import httpx

    security = refresh.security
    session.add(
        DeadLetter(
            job_name="daily_companyfacts",
            external_id="0000000999",
            exception_type="TimeoutError",
            exception_message="other issuer",
            payload={},
        )
    )
    session.add(
        DeadLetter(
            job_name="other_stage",
            external_id=security.cik,
            exception_type="TimeoutError",
            exception_message="unrelated stage",
            payload={},
        )
    )
    session.commit()
    original = fundamental_assets.SecCompanyFactsSource.get_companyfacts

    async def unavailable(*args):
        request = httpx.Request(
            "GET", "https://data.sec.gov/api/xbrl/companyfacts/CIK0000123456.json"
        )
        raise httpx.HTTPStatusError(
            "provider unavailable",
            request=request,
            response=httpx.Response(status_code, request=request),
        )

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_companyfacts", unavailable)
    for attempt in (1, 2):
        result = refresh.run(bounded=True)
        assert result["retry_security_ids"] == ([] if status_code == 404 else [str(security.id)])
        assert result["unavailable_companyfacts_security_ids"] == (
            [str(security.id)] if status_code == 404 else []
        )
        assert security.security_type == "common_stock"
        rows = list(
            session.scalars(
                select(DeadLetter).where(
                    DeadLetter.job_name == "daily_companyfacts",
                    DeadLetter.external_id == security.cik,
                )
            )
        )
        assert len(rows) == 1 and rows[0].attempt_count == attempt
        assert rows[0].resolved_at is None
    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_companyfacts", original)
    refresh.run(bounded=True)
    session.refresh(rows[0])
    assert rows[0].resolved_at is not None
    assert (
        len(list(session.scalars(select(DeadLetter).where(DeadLetter.resolved_at.is_(None))))) == 2
    )


def test_processing_success_does_not_clear_unrecovered_manifest_transaction(session, refresh):
    refresh.persist_error = RuntimeError("manifest transaction failed")
    refresh.run(bounded=True)
    processing = session.scalar(
        select(DeadLetter).where(DeadLetter.job_name == "daily_companyfacts_processing")
    )
    refresh.persist_error = None
    refresh.source_error = TimeoutError("manifest still unavailable")
    refresh.run(bounded=True)
    session.refresh(processing)
    assert processing.resolved_at is None
    refresh.source_error = None
    refresh.run(bounded=True)
    session.refresh(processing)
    assert processing.resolved_at is not None


def test_bounded_retry_checkpoint_admits_new_due_issuers(session, refresh, monkeypatch):
    from datetime import timedelta

    from quant_research.db.models import WorkflowRun
    from quant_research.services.research_recovery import research_session_from_context

    first = refresh.security
    now = datetime.now(UTC)
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=now - timedelta(minutes=1),
            finished_at=now,
            status="blocked",
            metrics={
                "research_session": research_session_from_context(object()).isoformat(),
                "backlog_remaining": True,
                "remaining_security_ids": [],
                "retry_security_ids": [str(first.id)],
            },
        )
    )
    session.add(
        Security(
            ticker="NEW",
            name="New due issuer",
            cik="0000123457",
            exchange=first.exchange,
            sector=first.sector,
            active_from=first.active_from,
            avg_daily_dollar_volume=first.avg_daily_dollar_volume,
            last_price=first.last_price,
            eligibility_price=first.eligibility_price,
            eligibility_price_as_of=first.eligibility_price_as_of,
            market_data_as_of=first.market_data_as_of,
        )
    )
    session.commit()
    result = refresh.run(bounded=True)
    assert refresh.persisted_tickers == ["NEW", "TEST"]
    assert result["retry_security_ids"] == []
    assert result["remaining_security_ids"] == []
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=now,
            finished_at=now,
            status="blocked",
            metrics=result
            | {
                "research_session": research_session_from_context(object()).isoformat(),
            },
        )
    )
    session.commit()
    next_session = research_session_from_context(object()) + timedelta(days=1)
    monkeypatch.setattr(fundamental_assets, "research_session_from_context", lambda _: next_session)
    # A new session owns a new batch even though the prior session retained a retry.
    next_result = refresh.run(force=True, bounded=True)
    assert next_result["facts"] == 2
    assert next_result["retry_security_ids"] == []


@pytest.mark.parametrize("new_filings", [False, True])
def test_bounded_refresh_shares_slots_and_rotates_manifest_retries_outside_pending(
    session, refresh, monkeypatch, new_filings
):
    from quant_research.db.models import WorkflowRun
    from quant_research.services.research_recovery import research_session_from_context

    first = refresh.security
    securities = [first]
    for index in range(59):
        security = Security(
            ticker=f"FAIR{index}",
            name="Queue fixture",
            cik=f"{123457 + index:010d}",
            exchange=first.exchange,
            sector=first.sector,
            active_from=first.active_from,
            avg_daily_dollar_volume=first.avg_daily_dollar_volume,
            last_price=first.last_price,
            eligibility_price=first.eligibility_price,
            eligibility_price_as_of=first.eligibility_price_as_of,
            market_data_as_of=first.market_data_as_of,
        )
        session.add(security)
        securities.append(security)
    session.flush()
    retries = sorted(securities[:10], key=lambda security: str(security.id))
    fresh = securities[10:]
    if new_filings:
        monkeypatch.setattr(
            fundamental_assets,
            "new_primary_filing_due_ids",
            lambda *args: {
                row.id for row in fresh[-2:] if row.ticker not in refresh.persisted_tickers
            },
        )
    retry_ids = [str(security.id) for security in retries]
    retry_ciks = {security.cik for security in retries}
    for security in retries:
        fundamental_assets._record_fundamental_failure(session, security, TimeoutError("retry"))

    def checkpoint(metrics):
        session.add(
            WorkflowRun(
                workflow_name="daily_fundamental_refresh",
                started_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
                status="blocked",
                metrics=metrics
                | {
                    "research_session": research_session_from_context(object()).isoformat(),
                },
            )
        )
        session.commit()

    # These sources were previously completed, but new manifest incidents must
    # re-enter independently of the pending snapshot list. A completed success stays out.
    session.add(
        FundamentalSnapshot(
            security_id=fresh[-1].id,
            as_of=datetime.now(UTC),
            fiscal_period="latest_available",
            metrics={},
            source_document_ids=[],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    checkpoint(
        {
            "backlog_remaining": True,
            "retry_security_ids": [],
            "completed_security_ids": retry_ids + [str(fresh[-1].id)],
            "remaining_security_ids": [str(security.id) for security in reversed(fresh[:3])],
        }
    )
    original = fundamental_assets.SecCompanyFactsSource.get_submissions

    async def submissions(source, cik):
        if cik in retry_ciks:
            raise TimeoutError("retry remains unavailable")
        return await original(source, cik)

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_submissions", submissions)
    monkeypatch.setattr(fundamental_assets, "pending_fundamental_securities", lambda *a, **k: fresh)
    result = refresh.run(force=True, bounded=True)
    assert result["facts"] == 40
    retry_tickers = {security.ticker for security in retries}
    assert [t for t in refresh.persisted_tickers if t in retry_tickers] == [
        security.ticker for security in retries[:8]
    ]
    fresh_tickers = [t for t in refresh.persisted_tickers if t not in retry_tickers]
    assert refresh.persisted_tickers[0] == fresh_tickers[0]
    if new_filings:
        assert fresh_tickers[:4:2] == [row.ticker for row in fresh[-2:]]
    ordinary_tickers = [t for t in fresh_tickers if t not in {row.ticker for row in fresh[-2:]}]
    assert ordinary_tickers[:3] == [security.ticker for security in reversed(fresh[:3])]
    assert (fresh[-1].ticker in refresh.persisted_tickers) is new_filings
    assert result["retry_security_ids"] == retry_ids[8:] + retry_ids[:8]
    assert len(result["remaining_security_ids"]) == 17 + new_filings
    checkpoint(result)
    second = refresh.run(force=True, bounded=True)
    assert refresh.persisted_tickers[40] == retries[8].ticker
    assert [t for t in refresh.persisted_tickers[40:] if t in retry_tickers][:2] == [
        security.ticker for security in retries[8:]
    ]
    assert second["facts"] == 25 + new_filings
    assert second["remaining_security_ids"] == []
    successful = [ticker for ticker in refresh.persisted_tickers if ticker not in retry_tickers]
    assert len(successful) == len(set(successful)) == 49 + new_filings


def test_explicit_forced_refresh_restarts_a_completed_same_session_checkpoint(session, refresh):
    from quant_research.db.models import WorkflowRun
    from quant_research.services.research_recovery import research_session_from_context

    first = refresh.run(bounded=True)
    assert first["backlog_remaining"] is False
    assert first["completed_security_ids"] == [str(refresh.security.id)]
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            status="succeeded",
            metrics=first
            | {
                "research_session": research_session_from_context(object()).isoformat(),
            },
        )
    )
    session.commit()
    second = refresh.run(force=True, bounded=True)
    assert second["forced_fundamental_refresh"] is True
    assert second["facts"] == 1
    assert refresh.persisted_tickers == ["TEST", "TEST"]


@pytest.mark.parametrize(
    "mode", ["unchanged", "forced", "next_session", "new_incident", "transient"]
)
def test_completed_public_clock_limitation_defers_only_same_session_incident(
    session, refresh, unavailable_public_clock, monkeypatch, mode
):
    from datetime import timedelta

    from quant_research.db.models import WorkflowRun
    from quant_research.services.research_recovery import research_session_from_context

    first = refresh.run(bounded=True)
    assert first["backlog_remaining"] is False
    current_session = research_session_from_context(object())
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            status="succeeded",
            metrics=first | {"research_session": current_session.isoformat()},
        )
    )
    session.commit()
    failure = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    if mode == "next_session":
        monkeypatch.setattr(
            fundamental_assets,
            "research_session_from_context",
            lambda _: current_session + timedelta(days=1),
        )
    elif mode == "new_incident":
        failure.resolved_at = datetime.now(UTC)
        session.commit()
        fundamental_assets._record_fundamental_failure(
            session,
            refresh.security,
            SecCurrentFilingsError("filing_public_availability_unresolved", "new source gap"),
        )
        session.commit()
    elif mode == "transient":
        failure.exception_type = "TimeoutError"
        failure.exception_message = "new transient provider failure"
        session.commit()
    second = refresh.run(bounded=True, force=mode == "forced")
    assert second["facts"] == (0 if mode == "unchanged" else 1)
    assert second["filing_public_clock_limitations_deferred"] == (1 if mode == "unchanged" else 0)
    active_failure = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    assert active_failure is not None
    assert refresh.persisted_manifests[-1]["complete"] is False
    if mode == "unchanged":
        assert active_failure.attempt_count == 1
        assert second["backlog_remaining"] is False


def test_unknown_clock_candidate_outside_selected_filings_keeps_identity_and_coverage_block(
    session, refresh, unavailable_public_clock, monkeypatch
):
    monkeypatch.setattr(
        fundamental_assets,
        "issuer_filing_manifest",
        lambda *args, **kwargs: SecIssuerFilingManifest(
            args[1],
            datetime.now(UTC),
            datetime.now(UTC),
            "0000123456-26-000008",
            (),
            True,
            clock_candidates=(unavailable_public_clock,),
        ),
    )
    result = refresh.run(bounded=True)
    expected = f"filing_public_availability_unresolved:{unavailable_public_clock.accession}:UPLOAD"
    assert result["filing_evidence_incomplete_samples"] == [f"TEST:{expected}"]
    assert refresh.persisted_manifests[-1]["complete"] is False
    failure = session.scalar(select(DeadLetter))
    assert failure.resolved_at is None
    assert unavailable_public_clock.accession in failure.exception_message
    assert "UPLOAD" in failure.exception_message


@pytest.mark.parametrize("change", ["observation", "complete", "body_hash", "value"])
def test_refresh_reports_semantic_inputs_not_new_observation_snapshot_ids(
    session, refresh, monkeypatch, change
):
    from copy import deepcopy

    manifest = {
        "cutoff": "2026-09-14T00:00:00Z",
        "manifest_hash": "old-hash",
        "complete": True,
        "documents": [{"accession": "filing-one", "sha256": "a" * 64}],
    }
    cash = "100"

    def persist(session, security, companyfacts, as_of, **kwargs):
        snapshot = FundamentalSnapshot(
            security_id=security.id,
            as_of=as_of,
            period_end=refresh.today,
            fiscal_period="Q2",
            metrics=share_basis_metrics(security.eligibility_price_as_of)
            | {
                "sec_filing_evidence_manifest": deepcopy(manifest),
                "cash": {"value": cash},
            },
            source_document_ids=["fixture:complete-action-ledger"],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
        session.add(snapshot)
        session.flush()
        return snapshot

    monkeypatch.setattr(fundamental_assets, "persist_fundamentals", persist)
    first = refresh.run(bounded=True)
    assert first["changed_fundamental_snapshots"] == 1
    first_snapshot = session.scalar(select(FundamentalSnapshot))
    manifest.update(cutoff="2026-09-14T00:05:00Z", manifest_hash="new-hash")
    if change == "complete":
        manifest["complete"] = False
    elif change == "body_hash":
        manifest["documents"][0]["sha256"] = "b" * 64
    elif change == "value":
        cash = "101"
    second = refresh.run(force=True, bounded=True)
    latest = session.scalar(select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc()))
    assert latest.id != first_snapshot.id
    assert second["facts"] == 1
    assert second["changed_fundamental_snapshots"] == (0 if change == "observation" else 1)
    assert second["inputs_changed"] == (change != "observation")
    assert latest.metrics["sec_filing_evidence_manifest"] == manifest


@pytest.fixture
def selected_body_refresh(refresh, monkeypatch):
    from datetime import timedelta

    from httpx import Response

    from quant_research.adapters.sec import SecCompanyFactsSource, issuer_filing_manifest
    from quant_research.storage import MemoryObjectStore
    from tests.test_sec_filing_evidence import _clock_headers, _submissions

    observed = datetime.now(UTC).replace(microsecond=0)
    submissions = _submissions(observed)
    recent = submissions["filings"]["recent"]
    unknown = "0000123456-26-000007"
    for column, value in {
        "accessionNumber": unknown,
        "form": "UPLOAD",
        "acceptanceDateTime": (observed - timedelta(days=100)).isoformat(),
        "primaryDocument": "private.pdf",
    }.items():
        recent[column].append(value)
    manifest = issuer_filing_manifest(submissions, refresh.security.cik, observed)
    state = SimpleNamespace(
        submissions=submissions,
        observed=observed,
        unknown=unknown,
        headers=_clock_headers(refresh.security, manifest, observed),
        header_calls=[],
        body_calls=[],
        body_errors={},
        body_metadata={},
        body_contents={},
        supplementary_calls=[],
        supplementary_error=None,
        store=MemoryObjectStore(),
    )
    source_class = fundamental_assets.SecCompanyFactsSource

    async def submissions_fetch(self, cik):
        return submissions

    async def header_fetch(self, cik, filing):
        state.header_calls.append(filing.accession)
        if filing.accession == unknown:
            raise SecCurrentFilingsError("filing_public_availability_unresolved", "private clock")
        return state.headers[filing.accession]

    async def body_fetch(self, cik, filing):
        state.body_calls.append(filing)
        if filing.accession in state.body_errors:
            raise state.body_errors[filing.accession]

        async def get(url, **kwargs):
            return Response(
                200,
                headers={"Content-Type": "text/html"},
                text=state.body_contents.get(
                    filing.accession, f"<html><p>Routine filing {filing.accession}.</p></html>"
                ),
            )

        raw = await SecCompanyFactsSource.get_primary_filing(
            SimpleNamespace(
                client=SimpleNamespace(get=get), _filing_body_maximum_response_bytes=10000
            ),
            cik,
            filing,
        )
        return raw.model_copy(
            update={"provider_metadata": raw.provider_metadata | state.body_metadata}
        )

    async def supplementary_fetch(self, filing):
        state.supplementary_calls.append(filing.accession)
        if state.supplementary_error:
            raise state.supplementary_error

        async def get(url, **kwargs):
            return Response(
                200,
                content=state.headers[filing.accession].raw_bytes
                + b"<DOCUMENT><TYPE>10-K\n<TEXT>Cash note.</TEXT></DOCUMENT>",
            )

        return await SecCompanyFactsSource.get_indexed_filing(
            SimpleNamespace(
                client=SimpleNamespace(get=get), _complete_submission_maximum_response_bytes=10000
            ),
            filing,
        )

    async def component_fetch(self, cik, filing, destination):
        if state.supplementary_error:
            raise state.supplementary_error
        raise AssertionError("fixture did not configure indexed components")

    monkeypatch.setattr(source_class, "get_filing_components", component_fetch, raising=False)
    monkeypatch.setattr(source_class, "get_submissions", submissions_fetch)
    monkeypatch.setattr(source_class, "get_filing_index_header", header_fetch)
    monkeypatch.setattr(source_class, "get_primary_filing", body_fetch, raising=False)
    monkeypatch.setattr(source_class, "get_indexed_filing", supplementary_fetch, raising=False)
    monkeypatch.setattr(fundamental_assets, "issuer_filing_manifest", issuer_filing_manifest)
    monkeypatch.setattr(
        fundamental_assets, "persist_issuer_filing_manifest", persist_issuer_filing_manifest
    )
    monkeypatch.setattr(fundamental_assets, "ensure_infrastructure", lambda: state.store)
    return state


@pytest.mark.parametrize("unknown_in_window", [False, True])
def test_selected_known_bodies_persist_without_certifying_unknown_coverage(
    session, refresh, selected_body_refresh, unknown_in_window
):
    from hashlib import sha256

    from quant_research.services.coverage_authentication import claims_coverage_screen
    from tests.test_sec_filing_evidence import _documents_by_id

    state = selected_body_refresh
    if unknown_in_window:
        state.submissions["filings"]["recent"]["acceptanceDateTime"][-1] = (
            state.observed.isoformat()
        )
    result = refresh.run(bounded=True)
    payload = session.scalar(select(FundamentalSnapshot)).metrics["sec_filing_evidence_manifest"]
    documents = _documents_by_id(session)
    assert result["source_fetch_failures"] == 0
    assert result["completed_security_ids"] == [str(refresh.security.id)]
    assert result["changed_fundamental_snapshots"] == 1
    assert len(state.body_calls) == 2
    assert state.unknown not in {filing.accession for filing in state.body_calls}
    assert state.header_calls.count(state.unknown) == 1
    assert len(state.header_calls) == 3
    assert payload["complete"] is False
    assert state.unknown + ":UPLOAD" in payload["incomplete_reason"]
    assert set(payload["clock_sources"]) == set(state.headers)
    for entry in payload["documents"]:
        if entry["accession"] == state.unknown:
            assert unknown_in_window
            assert entry["status"] == "unresolved"
            assert entry["document_id"] is None
            continue
        assert entry["status"] == "persisted"
        document = documents[entry["document_id"]]
        expected = f"<html><p>Routine filing {entry['accession']}.</p></html>".encode()
        assert entry["sha256"] == sha256(expected).hexdigest()
        assert document.object_key == entry["object_key"]
        assert state.store.get_immutable(entry["object_key"]) == expected
        assert entry["accepted_at"] == payload["clock_sources"][entry["accession"]]["accepted_at"]
    snapshot = session.scalar(select(FundamentalSnapshot))
    screen, review_required = claims_coverage_screen(
        refresh.security, snapshot, datetime.now(UTC), documents
    )
    assert screen["coverage_status"] == "incomplete"
    assert review_required is True
    assert session.scalar(select(DeadLetter)).resolved_at is None
    replay = refresh.run(force=True, bounded=True)
    assert replay["inputs_changed"] is False
    assert replay["changed_fundamental_snapshots"] == 0


@pytest.mark.parametrize("historical_failure", ["slow_clock", "timeout", "identity"])
def test_current_evidence_survives_historical_clock_recovery(
    session, refresh, selected_body_refresh, monkeypatch, historical_failure
):
    from quant_research.services import sec_filing_evidence

    state = selected_body_refresh
    source = fundamental_assets.SecCompanyFactsSource
    original = source.get_filing_index_header
    expired = False

    async def header(self, cik, filing):
        nonlocal expired
        if filing.accession == state.unknown:
            if historical_failure == "slow_clock":
                expired = True
            elif historical_failure == "timeout":
                raise TimeoutError("historical header timed out")
            else:
                raise SecCurrentFilingsError("filing_identity_unresolved", "historical identity")
        return await original(self, cik, filing)

    monkeypatch.setattr(source, "get_filing_index_header", header)
    monkeypatch.setattr(fundamental_assets, "monotonic", lambda: 750 if expired else 0)
    monkeypatch.setattr(sec_filing_evidence, "monotonic", fundamental_assets.monotonic)
    first = refresh.run(bounded=True)
    payload = session.scalar(select(FundamentalSnapshot)).metrics["sec_filing_evidence_manifest"]
    assert payload is not None
    assert payload["complete"] is False
    assert sum(row["status"] == "persisted" for row in payload["documents"]) == 2
    assert len(state.body_calls) == 2
    original_receipts = {row["accession"]: row["sha256"] for row in payload["documents"]}
    assert first["source_fetch_failures"] == (historical_failure != "slow_clock")
    assert session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None))) is not None

    expired = False
    monkeypatch.setattr(source, "get_filing_index_header", original)
    recovered = refresh.run(bounded=True)
    assert recovered["source_fetch_failures"] == 0
    assert recovered["retry_security_ids"] == []
    assert len(state.body_calls) == 2  # Exact authenticated current bodies are reused.
    payload = refresh.persisted_manifests[-1]
    assert payload["complete"] is False
    assert state.unknown in payload["incomplete_reason"]
    assert {row["accession"]: row["sha256"] for row in payload["documents"]} == original_receipts


def test_selected_body_failure_remains_retryable_alongside_unknown_clock(
    session, refresh, selected_body_refresh
):
    state = selected_body_refresh
    accession = next(iter(state.headers))
    state.body_errors[accession] = TimeoutError("known body timeout")
    first = refresh.run(bounded=True)
    assert first["source_fetch_failures"] == 1
    assert first["retry_security_ids"] == [str(refresh.security.id)]
    assert first["completed_security_ids"] == []
    failure = session.scalar(
        select(DeadLetter).where(DeadLetter.job_name == "daily_companyfacts_filing_manifest")
    )
    assert failure.exception_type == "TimeoutError"
    payload = session.scalar(select(FundamentalSnapshot)).metrics["sec_filing_evidence_manifest"]
    assert any(row["status"] == "persisted" for row in payload["documents"])
    assert state.unknown in payload["incomplete_reason"]
    state.body_errors.clear()
    second = refresh.run(bounded=True)
    assert second["source_fetch_failures"] == 0
    assert second["inputs_changed"] is True  # An actual newly retained body changes evidence.
    assert second["retry_security_ids"] == []
    session.refresh(failure)
    assert failure.exception_type == "SecCurrentFilingsError"
    assert "filing_public_availability_unresolved" in failure.exception_message
    assert failure.resolved_at is None
    from quant_research.db.models import WorkflowRun
    from quant_research.services.research_recovery import research_session_from_context

    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            status="succeeded",
            metrics=second
            | {"research_session": research_session_from_context(object()).isoformat()},
        )
    )
    session.commit()
    deferred = refresh.run(bounded=True)
    assert deferred["facts"] == 0
    assert deferred["filing_public_clock_limitations_deferred"] == 1


@pytest.mark.parametrize(
    "reason",
    [
        "misaligned_recent_filing_manifest",
        "latest_periodic_filing_not_in_recent_manifest",
        "filing_manifest_exceeds_budget:151>150",
    ],
)
def test_selected_body_acquisition_does_not_bypass_structural_manifest_failures(
    session, refresh, selected_body_refresh, monkeypatch, reason
):
    monkeypatch.setattr(
        fundamental_assets,
        "issuer_filing_manifest",
        lambda *args, **kwargs: SecIssuerFilingManifest(
            args[1], selected_body_refresh.observed, None, None, (), False, reason
        ),
    )
    result = refresh.run(bounded=True)
    assert result["filing_evidence_incomplete"] == 1
    assert result["source_fetch_failures"] == 1
    assert refresh.persisted_manifests[-1]["incomplete_reason"] == reason
    failure = session.scalar(select(DeadLetter))
    assert failure.exception_type == "SecCurrentFilingsError"
    assert failure.exception_message.split(":", 1)[0] == reason.split(":", 1)[0]
    assert failure.resolved_at is None
    assert result["completed_security_ids"] == []
    assert result["retry_security_ids"] == [str(refresh.security.id)]
    assert selected_body_refresh.header_calls == []
    assert selected_body_refresh.body_calls == []


@pytest.mark.parametrize(
    "metadata",
    [{"issuer_cik": "0000999999"}, {"accession": "0000123456-26-999999"}, {"form": "10-K"}],
)
def test_selected_body_authentication_remains_strict_with_unknown_clock(
    session, refresh, selected_body_refresh, metadata
):
    selected_body_refresh.body_metadata = metadata
    result = refresh.run(bounded=True)
    assert result["source_fetch_failures"] == 1
    assert result["completed_security_ids"] == []
    assert result["retry_security_ids"] == [str(refresh.security.id)]
    failure = session.scalar(
        select(DeadLetter).where(DeadLetter.job_name == "daily_companyfacts_filing_manifest")
    )
    assert "filing_body_authentication" in failure.exception_message
    payload = session.scalar(select(FundamentalSnapshot)).metrics["sec_filing_evidence_manifest"]
    assert payload["complete"] is False
    assert all(
        row["status"] == "unresolved" and row["document_id"] is None for row in payload["documents"]
    )
    selected_body_refresh.body_metadata = {}
    recovered = refresh.run(bounded=True)
    assert recovered["source_fetch_failures"] == 0
    assert recovered["inputs_changed"] is True
    assert recovered["retry_security_ids"] == []
    session.refresh(failure)
    assert "filing_public_availability_unresolved" in failure.exception_message
    assert failure.resolved_at is None


def test_selected_body_complete_manifest_still_fetches_every_body_once(
    refresh, selected_body_refresh
):
    state = selected_body_refresh
    for column in state.submissions["filings"]["recent"].values():
        column.pop()
    result = refresh.run(bounded=True)
    assert result["filing_evidence_incomplete"] == 0
    assert result["source_fetch_failures"] == 0
    assert len(state.header_calls) == len(state.body_calls) == 2


def test_selected_body_clocks_converge_before_fetching_changed_window(
    refresh, selected_body_refresh
):
    from dataclasses import replace
    from datetime import timedelta

    from quant_research.adapters.sec import issuer_filing_manifest
    from tests.test_sec_filing_evidence import _clock_headers

    state = selected_body_refresh
    recent = state.submissions["filings"]["recent"]
    extra = "0000123456-26-000003"
    extra_at = state.observed - timedelta(days=12)
    for column, value in {
        "accessionNumber": extra,
        "form": "8-K",
        "acceptanceDateTime": extra_at.isoformat(),
        "primaryDocument": "earlier.htm",
    }.items():
        recent[column].append(value)
    initial = issuer_filing_manifest(state.submissions, refresh.security.cik, state.observed)
    assert extra not in {row.accession for row in initial.filings}
    periodic = next(row for row in initial.filings if row.form == "10-Q")
    event = next(row for row in initial.filings if row.form == "8-K")
    corrected_periodic = replace(periodic, accepted_at=state.observed - timedelta(days=15))
    corrected_event = replace(event, accepted_at=state.observed + timedelta(days=1))
    extra_filing = SecIssuerFiling(extra, "8-K", extra_at, "earlier.htm", extra_at.isoformat())
    state.headers = _clock_headers(
        refresh.security,
        replace(initial, filings=(corrected_periodic, corrected_event, extra_filing)),
        state.observed,
    )
    result = refresh.run(bounded=True)
    assert result["source_fetch_failures"] == 0
    assert len(state.header_calls) == 4
    assert state.header_calls.count(extra) == state.header_calls.count(state.unknown) == 1
    assert {row.accession for row in state.body_calls} == {periodic.accession, extra}
    assert (
        next(row for row in state.body_calls if row.accession == periodic.accession).accepted_at
        == corrected_periodic.accepted_at
    )
    payload = refresh.persisted_manifests[-1]
    assert payload["complete"] is False
    assert payload["window_start"] == corrected_periodic.accepted_at.isoformat()
    assert event.accession not in payload["listed_accessions"]


@pytest.mark.parametrize("mode", ["cash", "cash_failure", "unknown_cash", "referenced_event"])
@pytest.mark.parametrize("event_form", ["8-K", "6-K/A"])
def test_selected_body_supplementary_path_keeps_authenticated_subset_and_failures(
    refresh, selected_body_refresh, monkeypatch, mode, event_form
):
    from quant_research.adapters.sec import issuer_filing_manifest
    from tests.test_sec_filing_evidence import _clock_headers

    state = selected_body_refresh
    recent = state.submissions["filings"]["recent"]
    recent["form"][0] = event_form
    recent["form"][1] = "10-K"
    manifest = issuer_filing_manifest(state.submissions, refresh.security.cik, state.observed)
    state.headers = _clock_headers(refresh.security, manifest, state.observed)
    annual = next(row for row in manifest.filings if row.form == "10-K")
    event = next(row for row in manifest.filings if row.form == event_form)
    monkeypatch.setattr(
        fundamental_assets,
        "primary_cash_reconciliation_accession",
        lambda *args: state.unknown if mode == "unknown_cash" else annual.accession,
    )
    if mode == "referenced_event":
        monkeypatch.setattr(
            fundamental_assets, "primary_cash_reconciliation_accession", lambda *args: None
        )
        monkeypatch.setattr(fundamental_assets, "referenced_event_filings", lambda *args: (event,))
    if mode == "cash_failure":
        state.supplementary_error = TimeoutError("supplementary source timeout")
    result = refresh.run(bounded=True)
    assert state.unknown not in state.supplementary_calls
    expected = (
        [event.accession]
        if mode in {"unknown_cash", "referenced_event"}
        else [annual.accession, event.accession]
    )
    assert state.supplementary_calls == expected
    assert result["source_fetch_failures"] == (len(expected) if mode == "cash_failure" else 0)
    assert bool(result["retry_security_ids"]) == (mode == "cash_failure")
    assert refresh.persisted_manifests[-1]["complete"] is False


def test_supplementary_body_has_one_object_for_document_and_financial_receipt(
    session, refresh, selected_body_refresh
):
    from quant_research.db.models import Document

    state = selected_body_refresh
    refresh.run(bounded=True)
    document = session.scalar(
        select(Document).where(Document.provider_id.endswith(":complete-submission"))
    )
    assert document is not None
    assert document.provider_metadata["complete_submission"] is True
    assert document.provider_metadata["supplementary_object_key"] == document.object_key
    body = state.store.get_immutable(document.object_key)
    assert [key for key, content in state.store.objects.items() if content == body] == [
        document.object_key
    ]
    before = dict(state.store.objects)
    refresh.run(bounded=True)
    assert state.store.objects == before


@pytest.mark.parametrize("changed", [None, "issuer", "hash", "clock", "path", "expired", "forced"])
def test_supplementary_recovery_reuses_only_authenticated_retained_content(
    session, refresh, selected_body_refresh, changed
):
    from quant_research.db.models import Document

    state = selected_body_refresh
    refresh.run(bounded=True)
    assert len(state.supplementary_calls) == 1
    stored = session.scalar(
        select(Document).where(Document.provider_id.endswith(":complete-submission"))
    )
    if changed == "issuer":
        stored.provider_metadata = stored.provider_metadata | {"issuer_cik": "0000999999"}
    elif changed == "hash":
        stored.sha256 = "0" * 64
    elif changed == "clock":
        stored.published_at += timedelta(seconds=1)
    elif changed == "path":
        stored.provider_metadata = stored.provider_metadata | {"archive_path": "wrong"}
    elif changed == "expired":
        stored.object_key = "expired:" + stored.object_key
    session.flush()
    original = (stored.sha256, stored.first_seen_at, stored.retrieved_at, stored.effective_at)
    refresh.run(bounded=True, force=changed == "forced")
    assert len(state.supplementary_calls) == (2 if changed else 1)
    assert (
        stored.sha256,
        stored.first_seen_at,
        stored.retrieved_at,
        stored.effective_at,
    ) == original


@pytest.mark.parametrize("current_checkpoint", [False, True])
@pytest.mark.parametrize("force", [False, True])
def test_rollover_preserves_unfinished_order_without_prior_completion(
    session, refresh, monkeypatch, current_checkpoint, force
):
    from datetime import timedelta
    from decimal import Decimal

    from quant_research.db.models import PortfolioPosition, PortfolioSnapshot, WorkflowRun
    from quant_research.services.research_recovery import research_session_from_context

    first = refresh.security
    securities = [first]
    for index in range(59):
        security = Security(
            ticker=f"ROLL{index}",
            name="Rollover fixture",
            cik=f"{123457 + index:010d}",
            exchange=first.exchange,
            sector=first.sector,
            active_from=first.active_from,
            avg_daily_dollar_volume=first.avg_daily_dollar_volume,
            last_price=first.last_price,
            eligibility_price=first.eligibility_price,
            eligibility_price_as_of=first.eligibility_price_as_of,
            market_data_as_of=first.market_data_as_of,
        )
        session.add(security)
        securities.append(security)
    session.flush()
    now = datetime.now(UTC)
    target = research_session_from_context(object())
    old_remaining = list(reversed(securities[30:]))
    retries = sorted(securities[10:20], key=lambda row: str(row.id))
    retry_order = list(reversed(retries)) if current_checkpoint else retries
    completed = [first, securities[49]] if current_checkpoint else []
    session.add_all(
        FundamentalSnapshot(
            security_id=row.id,
            as_of=now - timedelta(minutes=21),
            fiscal_period="latest_available",
            metrics={},
            source_document_ids=[],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
        for row in completed
    )
    remaining = list(reversed(securities[:30])) + securities[30:58]
    not_due, ineligible = securities[-2:]
    ineligible.eligibility_price = Decimal("1")
    due = [row for row in securities if row != not_due]
    targeted, held = securities[4:6]
    monkeypatch.setattr(fundamental_assets, "research_source_security_ids", lambda _: {targeted.id})
    monkeypatch.setattr(
        fundamental_assets,
        "pending_fundamental_securities",
        lambda *a, **kwargs: securities if kwargs.get("force") else due,
    )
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
            security_id=held.id,
            quantity=Decimal("1"),
            market_value=Decimal("10"),
        )
    )

    def checkpoint(day, minutes, metrics):
        session.add(
            WorkflowRun(
                workflow_name="daily_fundamental_refresh",
                started_at=now - timedelta(minutes=minutes),
                finished_at=now - timedelta(minutes=minutes - 1),
                status="blocked",
                metrics=metrics | ({"research_session": day.isoformat()} if day else {}),
            )
        )

    checkpoint(
        target - timedelta(days=1),
        180,
        {
            "remaining_security_ids": [str(row.id) for row in old_remaining],
            "completed_security_ids": [str(row.id) for row in securities[:30]],
            "retry_security_ids": [str(row.id) for row in reversed(retries)],
            "backlog_remaining": True,
        },
    )
    # Later outcomes without a valid queue must not replace the usable prior checkpoint.
    checkpoint(target - timedelta(days=1), 60, {})
    checkpoint(None, 30, {})
    if current_checkpoint:
        checkpoint(
            target,
            20,
            {
                "remaining_security_ids": [str(row.id) for row in remaining],
                "completed_security_ids": [str(row.id) for row in completed],
                "retry_security_ids": [str(row.id) for row in retry_order],
                "backlog_remaining": True,
            },
        )
    for security in retries:
        fundamental_assets._record_fundamental_failure(session, security, TimeoutError("retry"))
    session.commit()
    original = fundamental_assets.SecCompanyFactsSource.get_submissions
    retry_ciks = {row.cik for row in retries}

    async def submissions(source, cik):
        if cik in retry_ciks:
            raise TimeoutError("still retryable")
        return await original(source, cik)

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_submissions", submissions)
    result = refresh.run(bounded=True, force=force)
    assert result["facts"] == 40
    retry_tickers = {row.ticker for row in retries}
    assert [t for t in refresh.persisted_tickers if t in retry_tickers] == [
        row.ticker for row in retry_order[:8]
    ]
    assert result["retry_security_ids"] == [
        str(row.id) for row in retry_order[8:] + retry_order[:8]
    ]
    fresh = [t for t in refresh.persisted_tickers if t not in retry_tickers]
    assert refresh.persisted_tickers[0] == fresh[0]
    priority = {targeted.ticker, held.ticker}
    ordinary = [ticker for ticker in fresh if ticker not in priority]
    if current_checkpoint:
        # Checkpoint order survives within each class, including forced continuation.
        expected = [
            row
            for row in remaining
            if row not in retries + completed and row.ticker not in priority
        ][:30]
        assert ordinary == [row.ticker for row in expected]
        assert fresh[:4:2] == [held.ticker, targeted.ticker]
    elif not force:
        expected = [
            row
            for row in old_remaining
            if row in due and row != ineligible and row not in completed
        ]
        assert ordinary[: len(expected)] == [row.ticker for row in expected]
        assert fresh[:4:2] == [targeted.ticker, held.ticker]
    else:
        assert fresh[:4] == [targeted.ticker, first.ticker, held.ticker, securities[1].ticker]
    if not force:
        assert str(not_due.id) not in result["remaining_security_ids"]
        assert not_due.ticker not in refresh.persisted_tickers
    assert ineligible.ticker not in refresh.persisted_tickers
    assert str(ineligible.id) not in result["remaining_security_ids"]
    assert (first.ticker in refresh.persisted_tickers) is (not current_checkpoint)
    if current_checkpoint:
        assert securities[49].ticker not in refresh.persisted_tickers
    assert {str(row.id) for row in completed} <= set(result["completed_security_ids"])
    assert not (set(result["completed_security_ids"]) & set(result["remaining_security_ids"]))


@pytest.mark.parametrize("unknown_clock", [False, True])
@pytest.mark.parametrize("mode", ["unchanged", "forced", "forced_with_backlog", "next_session"])
def test_authenticated_empty_text_retains_raw_and_defers_only_same_session(
    session, refresh, selected_body_refresh, monkeypatch, unknown_clock, mode
):
    from datetime import timedelta
    from hashlib import sha256

    from quant_research.db.models import Document, WorkflowRun
    from quant_research.services.coverage_authentication import claims_coverage_screen
    from quant_research.services.research_recovery import research_session_from_context
    from tests.test_sec_filing_evidence import _documents_by_id

    state = selected_body_refresh
    if not unknown_clock:
        for values in state.submissions["filings"]["recent"].values():
            values.pop()
    accession = next(iter(state.headers))
    body = '<html><body><img src="annual-report.jpg"></body></html>'
    state.body_contents[accession] = body
    first = refresh.run(bounded=True)
    assert first["source_fetch_failures"] == 0
    assert first["filing_text_extraction_limitations"] == 1
    assert first["completed_security_ids"] == [str(refresh.security.id)]
    assert first["retry_security_ids"] == []
    assert first["backlog_remaining"] is False
    snapshot = session.scalar(select(FundamentalSnapshot))
    payload = snapshot.metrics["sec_filing_evidence_manifest"]
    assert payload["complete"] is False
    entry = next(row for row in payload["documents"] if row["accession"] == accession)
    assert entry["status"] == "unresolved"
    assert entry["document_id"] is None
    assert entry["sha256"] is None
    assert "fetch_provenance" not in entry
    receipt = entry["rejected_receipt"]
    assert state.store.get_immutable(receipt["object_key"]) == body.encode()
    assert receipt["sha256"] == sha256(body.encode()).hexdigest()
    assert receipt["source"]["content_type"] == "text/html"
    assert receipt["source"]["provider_id"] == accession
    assert session.scalar(select(Document).where(Document.provider_id == accession)) is None
    screen, review_required = claims_coverage_screen(
        refresh.security, snapshot, datetime.now(UTC), _documents_by_id(session)
    )
    assert screen["coverage_status"] == "incomplete"
    assert review_required is True
    incident = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    assert incident.exception_message.startswith("filing_text_extraction_unavailable:")
    assert accession in incident.exception_message
    current_session = research_session_from_context(object())
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            status="succeeded",
            metrics=first
            | {
                "research_session": current_session.isoformat(),
                "backlog_remaining": mode == "forced_with_backlog",
            },
        )
    )
    session.commit()
    if mode == "next_session":
        monkeypatch.setattr(
            fundamental_assets,
            "research_session_from_context",
            lambda _: current_session + timedelta(days=1),
        )
    before = len(state.body_calls)
    second = refresh.run(bounded=True, force=mode.startswith("forced"))
    assert second["facts"] == (0 if mode == "unchanged" else 1)
    assert second["filing_text_extraction_limitations_deferred"] == (
        1 if mode == "unchanged" else 0
    )
    # A new session reacquires the unresolved body and reuses the authenticated peer.
    assert len(state.body_calls) - before == (
        0 if mode == "unchanged" else 1 if mode == "next_session" else 2
    )
    assert second["filing_public_clock_limitations_deferred"] == 0
    assert second["changed_fundamental_snapshots"] == 0
    assert second["inputs_changed"] is False
    if mode != "unchanged":
        latest = session.scalar(
            select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc())
        )
        assert latest.id != snapshot.id
        new_entry = next(
            row
            for row in latest.metrics["sec_filing_evidence_manifest"]["documents"]
            if row["accession"] == accession
        )
        assert (
            new_entry["rejected_receipt"]["source"]["retrieved_at"]
            != (receipt["source"]["retrieved_at"])
        )
    session.refresh(incident)
    assert incident.resolved_at is None


@pytest.mark.parametrize(
    "failure",
    [
        "body_fetch",
        "metadata",
        "processing",
        "supplementary",
        "missing_receipt",
        "receipt_write",
        "receipt_read",
        "receipt_corrupt",
        "receipt_empty_key",
    ],
)
def test_empty_text_with_other_failure_or_missing_receipt_remains_retryable(
    session, refresh, selected_body_refresh, monkeypatch, failure
):
    from quant_research.adapters.sec import issuer_filing_manifest

    state = selected_body_refresh
    accession, other_accession = state.headers
    state.body_contents[accession] = '<html><img src="report.jpg"></html>'
    if failure == "body_fetch":
        state.body_errors[other_accession] = TimeoutError("other body timed out")
    elif failure == "metadata":
        state.body_metadata = {"issuer_cik": "0000000001"}
    elif failure == "processing":
        refresh.capital_error = ValueError("capital processing failed")
    elif failure == "supplementary":
        manifest = issuer_filing_manifest(state.submissions, refresh.security.cik, state.observed)
        event = next(row for row in manifest.filings if row.form == "8-K")
        monkeypatch.setattr(fundamental_assets, "referenced_event_filings", lambda *args: (event,))
        state.supplementary_error = TimeoutError("supplementary source timed out")
    elif failure == "missing_receipt":

        def omit_receipt(*args, **kwargs):
            payload = persist_issuer_filing_manifest(*args, **kwargs)
            for row in payload["documents"]:
                row.pop("rejected_receipt", None)
            return payload

        monkeypatch.setattr(fundamental_assets, "persist_issuer_filing_manifest", omit_receipt)
    elif failure in {"receipt_write", "receipt_empty_key"}:
        put = state.store.put_immutable

        def put_receipt(source, provider, content):
            if source == "sec_rejected_filing":
                if failure == "receipt_empty_key":
                    return ""
                raise OSError("raw receipt write failed")
            return put(source, provider, content)

        monkeypatch.setattr(state.store, "put_immutable", put_receipt)
    else:

        def get_receipt(key):
            if failure == "receipt_corrupt":
                return b"different retained bytes"
            raise OSError("raw receipt missing on readback")

        monkeypatch.setattr(state.store, "get_immutable", get_receipt)
    first = refresh.run(bounded=True)
    assert first["completed_security_ids"] == []
    assert first["retry_security_ids"] == [str(refresh.security.id)]
    assert first["backlog_remaining"] is True
    assert first["source_fetch_failures"] > 0
    assert first["filing_text_extraction_limitations"] == 0
    incident = session.scalar(
        select(DeadLetter).where(
            DeadLetter.job_name == "daily_companyfacts_filing_manifest",
            DeadLetter.resolved_at.is_(None),
        )
    )
    assert not incident.exception_message.startswith("filing_text_extraction_unavailable:")
    if failure in {"body_fetch", "supplementary"}:
        assert incident.exception_type == "TimeoutError"
        assert "timed out" in incident.exception_message


@pytest.mark.parametrize(
    "change", ["observation", "hash", "reason", "identity", "type", "published", "effective"]
)
def test_rejected_receipt_comparison_preserves_evidence_semantics(change):
    from copy import deepcopy

    from quant_research.services.fundamentals import fundamental_decision_metrics

    receipt = {
        "object_key": "immutable-source",
        "sha256": "a" * 64,
        "reason": "filing_authentication_failed:empty_normalized_text",
        "source": {
            "provider_id": "issuer-filing",
            "content_type": "text/html",
            "first_seen_at": "2026-09-15T01:00:00Z",
            "retrieved_at": "2026-09-15T01:00:00Z",
            "published_at": "2026-09-14T01:00:00Z",
            "effective_at": "2026-09-14T01:00:00Z",
        },
    }
    original = {"sec_filing_evidence_manifest": {"documents": [{"rejected_receipt": receipt}]}}
    newer = deepcopy(original)
    updated = newer["sec_filing_evidence_manifest"]["documents"][0]["rejected_receipt"]
    updated["source"].update(
        first_seen_at="2026-09-16T01:00:00Z", retrieved_at="2026-09-16T01:00:00Z"
    )
    if change == "hash":
        updated["sha256"] = "b" * 64
    elif change == "reason":
        updated["reason"] = "different_failure"
    elif change != "observation":
        field = {
            "identity": "provider_id",
            "type": "content_type",
            "published": "published_at",
            "effective": "effective_at",
        }[change]
        updated["source"][field] = "changed-evidence"
    before = deepcopy(newer)
    assert (fundamental_decision_metrics(original) == fundamental_decision_metrics(newer)) == (
        change == "observation"
    )
    assert newer == before


@pytest.fixture
def companyfacts_failure(refresh, monkeypatch):
    import httpx

    state = SimpleNamespace(status=404, method="GET", url=None, network=False, calls=0)

    async def fail(self, cik):
        state.calls += 1
        if state.network:
            raise TimeoutError("companyfacts timed out")
        request = httpx.Request(
            state.method,
            state.url or f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik.zfill(10)}.json",
        )
        httpx.Response(state.status, request=request).raise_for_status()

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_companyfacts", fail)
    return state


@pytest.mark.parametrize("mode", ["same_session", "force", "next_session", "snapshot_added"])
def test_companyfacts_unavailable_without_snapshot_defers_only_session_attempt(
    session, refresh, companyfacts_failure, monkeypatch, mode
):
    from datetime import timedelta

    from quant_research.db.models import WorkflowRun
    from quant_research.services.research_recovery import research_session_from_context
    from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding

    first = refresh.run(bounded=True)
    identity = str(refresh.security.id)
    assert first["unavailable_companyfacts_security_ids"] == [identity]
    assert first["companyfacts_unavailable"] == 1
    assert first["completed_security_ids"] == []
    assert first["facts"] == first["changed_fundamental_snapshots"] == 0
    assert first["retry_security_ids"] == []
    assert first["backlog_remaining"] is False
    assert first["inputs_changed"] is False
    assert session.scalar(select(FundamentalSnapshot)) is None
    reasons = []
    assert (
        build_reverse_expectations_finding(
            session, refresh.security, datetime.now(UTC), unavailable_input_reasons=reasons
        )
        is None
    )
    assert "missing_fundamentals" in reasons
    incident = session.scalar(select(DeadLetter))
    assert incident.exception_type == "HTTPStatusError"
    assert "404 Not Found" in incident.exception_message
    current = research_session_from_context(object())
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            status="succeeded",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            metrics=first | {"research_session": current.isoformat()},
        )
    )
    session.commit()
    old = None
    if mode == "next_session":
        monkeypatch.setattr(
            fundamental_assets,
            "research_session_from_context",
            lambda _: current + timedelta(days=1),
        )
    elif mode == "snapshot_added":
        old = FundamentalSnapshot(
            security_id=refresh.security.id,
            as_of=datetime.now(UTC) - timedelta(days=2),
            fiscal_period="Q2",
            metrics={},
            source_document_ids=[],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
        session.add(old)
        session.commit()
        old_id, old_as_of = old.id, old.as_of
    second = refresh.run(bounded=True, force=mode == "force")
    assert companyfacts_failure.calls == (1 if mode == "same_session" else 2)
    assert second["facts"] == second["changed_fundamental_snapshots"] == 0
    assert second["completed_security_ids"] == []
    assert second["unavailable_companyfacts_security_ids"] == ([] if old else [identity])
    assert second["backlog_remaining"] is (old is not None)
    assert second["retry_security_ids"] == ([identity] if old else [])
    session.refresh(incident)
    assert incident.resolved_at is None
    if old is not None:
        session.refresh(old)
        assert old.id == old_id
        assert old.as_of.replace(tzinfo=UTC) == old_as_of.replace(tzinfo=UTC)


@pytest.mark.parametrize(
    "failure",
    [
        "403",
        "429",
        "503",
        "wrong_origin",
        "wrong_issuer",
        "wrong_path",
        "post",
        "network",
        "old_snapshot",
    ],
)
def test_companyfacts_unavailability_requires_exact_source_and_absent_snapshot(
    session, refresh, companyfacts_failure, failure
):
    from datetime import timedelta

    state = companyfacts_failure
    if failure.isdigit():
        state.status = int(failure)
    elif failure == "wrong_origin":
        state.url = f"https://other.example/api/xbrl/companyfacts/CIK{refresh.security.cik}.json"
    elif failure == "wrong_issuer":
        state.url = "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000001.json"
    elif failure == "wrong_path":
        state.url = f"https://data.sec.gov/submissions/CIK{refresh.security.cik}.json"
    elif failure == "post":
        state.method = "POST"
    elif failure == "network":
        state.network = True
    else:
        session.add(
            FundamentalSnapshot(
                security_id=refresh.security.id,
                as_of=datetime.now(UTC) - timedelta(days=2),
                fiscal_period="Q2",
                metrics={},
                source_document_ids=[],
                calculation_version=COMPANYFACTS_CALCULATION_VERSION,
            )
        )
        session.commit()
    result = refresh.run(bounded=True)
    assert result["unavailable_companyfacts_security_ids"] == []
    assert result["companyfacts_unavailable"] == 0
    assert result["completed_security_ids"] == []
    assert result["retry_security_ids"] == [str(refresh.security.id)]
    assert result["backlog_remaining"] is True
    assert result["facts"] == result["changed_fundamental_snapshots"] == 0
    assert session.scalar(select(DeadLetter)).resolved_at is None


@pytest.mark.parametrize("failure", ["absent_404", "old_snapshot", "503"])
def test_preopen_refresh_reports_unavailability_but_retains_real_failures(
    session, refresh, companyfacts_failure, failure
):
    from datetime import timedelta

    if failure == "old_snapshot":
        session.add(
            FundamentalSnapshot(
                security_id=refresh.security.id,
                as_of=datetime.now(UTC) - timedelta(days=2),
                fiscal_period="Q2",
                metrics={},
                source_document_ids=[],
                calculation_version=COMPANYFACTS_CALCULATION_VERSION,
            )
        )
        session.commit()
    elif failure == "503":
        companyfacts_failure.status = 503
    if failure == "absent_404":
        result = refresh.run()
        assert result["companyfacts_unavailable"] == 1
        assert result["unavailable_companyfacts_security_ids"] == [str(refresh.security.id)]
        assert result["facts"] == result["changed_fundamental_snapshots"] == 0
        assert result["source_fetch_failures"] == 0
    else:
        with pytest.raises(RuntimeError, match="recovery sensor will retry 1 failed fetches"):
            refresh.run()
    assert companyfacts_failure.calls == 1
    assert session.scalar(select(DeadLetter)).resolved_at is None


@pytest.mark.parametrize("failed_fetch", [False, True])
def test_held_utc_rollover_readmits_only_due_position_from_completed_session(
    session, refresh, monkeypatch, failed_fetch
):
    from datetime import timedelta
    from decimal import Decimal

    from quant_research.db.models import PortfolioPosition, PortfolioSnapshot, WorkflowRun
    from quant_research.services.research_recovery import (
        held_action_coverage_due_ids,
        research_session_from_context,
    )

    held = refresh.security
    other = Security(
        ticker="OTHER",
        name="Other issuer",
        cik="0000000999",
        exchange=held.exchange,
        sector=held.sector,
        active_from=held.active_from,
        eligibility_price=held.eligibility_price,
        eligibility_price_as_of=held.eligibility_price_as_of,
        avg_daily_dollar_volume=held.avg_daily_dollar_volume,
        last_price=held.last_price,
    )
    session.add(other)
    session.commit()
    first = {
        "completed_security_ids": sorted([str(held.id), str(other.id)]),
        "remaining_security_ids": [],
        "retry_security_ids": [],
        "backlog_remaining": False,
    }
    yesterday = datetime.now(UTC) - timedelta(days=1)
    for security in (held, other):
        session.add(
            FundamentalSnapshot(
                security_id=security.id,
                as_of=yesterday,
                fiscal_period="Q2",
                metrics=share_basis_metrics(yesterday),
                source_document_ids=[],
                calculation_version=COMPANYFACTS_CALCULATION_VERSION,
            )
        )
    portfolio = PortfolioSnapshot(
        as_of=datetime.now(UTC),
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
            security_id=held.id,
            quantity=Decimal("1"),
            market_value=Decimal("10"),
        )
    )
    target = research_session_from_context(object()).isoformat()
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=yesterday,
            finished_at=yesterday,
            status="succeeded",
            metrics=first | {"research_session": target},
        )
    )
    session.commit()
    assert held_action_coverage_due_ids(session, datetime.now(UTC)) == {held.id}
    if failed_fetch:

        async def fail(*args):
            raise TimeoutError("held companyfacts temporarily unavailable")

        monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_companyfacts", fail)
    refresh.persisted_tickers.clear()
    second = refresh.run(bounded=True)
    assert str(other.id) in second["completed_security_ids"]
    assert refresh.persisted_tickers == ([] if failed_fetch else [held.ticker])
    assert second["facts"] == (0 if failed_fetch else 1)
    assert second["retry_security_ids"] == ([str(held.id)] if failed_fetch else [])
    assert second["backlog_remaining"] is failed_fetch
    assert held_action_coverage_due_ids(session, datetime.now(UTC)) == (
        {held.id} if failed_fetch else set()
    )
    if not failed_fetch:
        session.add(
            WorkflowRun(
                workflow_name="daily_fundamental_refresh",
                started_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
                status="succeeded",
                metrics=second | {"research_session": target},
            )
        )
        session.commit()
        assert refresh.run(bounded=True)["facts"] == 0


@pytest.mark.parametrize(
    "mode",
    [
        "same_session",
        "next_session",
        "force",
        "new_incident",
        "normalizer_upgrade",
        "normalizer_tie",
        "future_snapshot",
    ],
)
def test_preopen_job_reuses_checkpoint_but_refreshes_ledger_and_due_work(
    session, refresh, monkeypatch, mode
):
    from datetime import timedelta

    from quant_research.db.models import WorkflowRun
    from quant_research.orchestration.scheduling import preopen_fundamental_job
    from quant_research.services.research_recovery import research_session_from_context

    target = research_session_from_context(object())
    first = refresh.run(bounded=True)
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            status="succeeded",
            metrics=first | {"research_session": target.isoformat()},
        )
    )
    # Change-only snapshot persistence can leave an issuer in pending selection;
    # the shared session checkpoint must still own its completed acquisition.
    monkeypatch.setattr(
        fundamental_assets, "pending_fundamental_securities", lambda *a, **kw: [refresh.security]
    )
    tags = dict(preopen_fundamental_job.tags)
    if mode in {"normalizer_upgrade", "normalizer_tie", "future_snapshot"}:
        from uuid import UUID

        latest = session.scalar(
            select(FundamentalSnapshot)
            .where(FundamentalSnapshot.security_id == refresh.security.id)
            .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
            .limit(1)
        )
        session.add(
            FundamentalSnapshot(
                id=UUID(int=2**128 - 1),
                security_id=latest.security_id,
                as_of=latest.as_of
                if mode == "normalizer_tie"
                else datetime.now(UTC) + timedelta(days=1)
                if mode == "future_snapshot"
                else datetime.now(UTC),
                fiscal_period=latest.fiscal_period + "_updated",
                metrics=latest.metrics,
                source_document_ids=latest.source_document_ids,
                calculation_version=COMPANYFACTS_CALCULATION_VERSION
                if mode == "future_snapshot"
                else "sec-companyfacts.v20",
            )
        )
    elif mode == "next_session":
        tags["contextual/research_session"] = (target + timedelta(days=1)).isoformat()
    elif mode == "force":
        tags["contextual/force_fundamental_refresh"] = "true"
    elif mode == "new_incident":
        session.add(
            DeadLetter(
                job_name="daily_companyfacts_filing_manifest",
                external_id=str(refresh.security.id),
                exception_type="TimeoutError",
                exception_message="new source outage",
                payload={},
            )
        )
        refresh.source_error = TimeoutError("source still unavailable")
    session.commit()

    result = refresh.run(tags=tags)
    assert refresh.action_coverage_calls == 2
    assert refresh.facts_calls == (1 if mode == "same_session" else 2)
    assert result["facts"] == (0 if mode == "same_session" else 1)
    assert result["remaining_security_ids"] == []
    assert result["backlog_remaining"] is (mode == "new_incident")
    assert result["retry_security_ids"] == (
        [str(refresh.security.id)] if mode == "new_incident" else []
    )
    if mode == "new_incident":
        assert result["source_fetch_failures"] == 1
        assert session.scalar(select(DeadLetter)).resolved_at is None


def test_completed_checkpoint_without_snapshot_does_not_suppress_acquisition(session, refresh):
    from quant_research.db.models import WorkflowRun
    from quant_research.services.research_recovery import research_session_from_context

    assert (
        session.scalar(
            select(FundamentalSnapshot).where(
                FundamentalSnapshot.security_id == refresh.security.id
            )
        )
        is None
    )
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            status="succeeded",
            metrics={
                "research_session": research_session_from_context(object()).isoformat(),
                "completed_security_ids": [str(refresh.security.id)],
                "remaining_security_ids": [],
                "retry_security_ids": [],
                "backlog_remaining": False,
            },
        )
    )
    session.commit()
    result = refresh.run(bounded=True)
    assert result["facts"] == 1
    assert result["completed_security_ids"] == [str(refresh.security.id)]


def test_preopen_new_filing_readmits_completed_issuer_and_acquires_manifest(
    session, refresh, monkeypatch
):
    from quant_research.db.models import WorkflowRun
    from quant_research.orchestration.scheduling import preopen_fundamental_job
    from quant_research.services.research_recovery import (
        new_primary_filing_due_ids,
        research_session_from_context,
    )
    from tests.test_research_recovery import _new_sec_filing

    now = datetime.now(UTC)
    security, prior, accession = _new_sec_filing(session, now=now)
    target = research_session_from_context(object()).isoformat()
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=prior.as_of,
            finished_at=prior.as_of,
            status="succeeded",
            metrics={
                "research_session": target,
                "completed_security_ids": [str(security.id)],
                "remaining_security_ids": [],
                "retry_security_ids": [],
                "backlog_remaining": False,
            },
        )
    )
    session.commit()
    refresh.needs_primary = False
    # The only reason to fetch SEC submissions here is the newly retained filing.
    current = prior.metrics["sec_filing_evidence_manifest"] | {
        "cutoff": now.isoformat(),
        "listed_accessions": [accession],
        "complete": True,
    }
    monkeypatch.setattr(
        fundamental_assets, "persist_issuer_filing_manifest", lambda *a, **kw: current
    )
    first = refresh.run(tags=preopen_fundamental_job.tags)
    assert first["facts"] == 1
    assert refresh.submissions_calls == 1
    assert refresh.persisted_manifests == [current]
    assert not new_primary_filing_due_ids(session, datetime.now(UTC))
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=now,
            finished_at=datetime.now(UTC),
            status="succeeded",
            metrics=first | {"research_session": target},
        )
    )
    session.commit()
    second = refresh.run(tags=preopen_fundamental_job.tags)
    assert second["facts"] == 0
    assert refresh.submissions_calls == 1
    assert refresh.action_coverage_calls == 2


def test_delivery_variant_asset_parses_canonical_raw_and_preserves_decision_inputs(
    session, refresh, selected_body_refresh, monkeypatch
):
    from hashlib import sha256

    from quant_research.services import fundamentals
    from tests.test_sec_filing_evidence import _DELIVERY_BODY, _DELIVERY_SCRIPT

    state = selected_body_refresh
    for values in state.submissions["filings"]["recent"].values():
        values.pop()  # Remove the fixture's unrelated private-clock gap.
    accession = "0000123456-26-000001"
    state.body_contents[accession] = _DELIVERY_BODY.decode()
    parsed = []

    def normalize(companyfacts, as_of, *, primary_documents, supplementary_documents):
        primary = next(raw for raw in primary_documents if raw.provider_id == accession)
        parsed.append(primary)
        return {
            "cash": {
                "value": "100",
                "end": "2026-06-30",
                "accession": accession,
                "primary_reconciliation": {"raw_sha256": sha256(primary.raw_bytes).hexdigest()},
            }
        }

    monkeypatch.setattr(fundamentals, "_normalize_companyfacts", normalize)
    monkeypatch.setattr(
        fundamental_assets, "persist_fundamentals", fundamentals.persist_fundamentals
    )
    first = refresh.run(bounded=True)
    assert first["source_fetch_failures"] == 0
    state.body_contents[accession] = _DELIVERY_BODY.replace(
        b"</body>", _DELIVERY_SCRIPT + b"</body>"
    ).decode()
    second = refresh.run(bounded=True, force=True)
    assert second["source_fetch_failures"] == 0
    assert second["changed_fundamental_snapshots"] == 0
    latest = session.scalar(select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc()))
    manifest = latest.metrics["sec_filing_evidence_manifest"]
    entry = next(row for row in manifest["documents"] if row["accession"] == accession)
    assert manifest["complete"] is True
    assert "delivery_variation" in entry
    assert parsed[-1].raw_bytes == parsed[0].raw_bytes == _DELIVERY_BODY
    assert parsed[-1].retrieved_at == parsed[0].retrieved_at
    assert latest.metrics["cash"]["primary_reconciliation"]["raw_sha256"] == entry["sha256"]
    replay = normalize(
        {}, state.observed, primary_documents=(parsed[-1],), supplementary_documents=()
    )
    assert replay["cash"] == latest.metrics["cash"]


@pytest.mark.parametrize("change", ["delivery", "canonical_hash", "provenance", "status"])
def test_delivery_receipt_decision_projection_preserves_canonical_changes(change):
    from copy import deepcopy

    from quant_research.services.fundamentals import fundamental_decision_metrics

    original = {
        "sec_filing_evidence_manifest": {
            "documents": [
                {
                    "sha256": "a" * 64,
                    "status": "persisted",
                    "fetch_provenance": {"issuer_cik": "123"},
                }
            ]
        }
    }
    updated = deepcopy(original)
    entry = updated["sec_filing_evidence_manifest"]["documents"][0]
    entry["delivery_variation"] = {"sha256": "b" * 64, "retrieved_at": "new observation"}
    if change == "canonical_hash":
        entry["sha256"] = "c" * 64
    elif change == "provenance":
        entry["fetch_provenance"]["issuer_cik"] = "456"
    elif change == "status":
        entry["status"] = "unresolved"
    assert (fundamental_decision_metrics(original) == fundamental_decision_metrics(updated)) == (
        change == "delivery"
    )
    assert "delivery_variation" in entry  # Projection must not mutate immutable source evidence.


@pytest.mark.parametrize("has_fresh", [False, True])
@pytest.mark.parametrize("due_kind", ["held", "filing", "research"])
def test_due_retries_share_existing_capacity_without_starving_backlog(
    session, refresh, monkeypatch, has_fresh, due_kind
):
    from quant_research.db.models import WorkflowRun
    from quant_research.services.research_recovery import research_session_from_context

    first = refresh.security
    securities = [first]
    for index in range(60):
        security = Security(
            ticker=f"RETRY{index}",
            name="Retry fixture",
            cik=f"{223457 + index:010d}",
            exchange=first.exchange,
            sector=first.sector,
            active_from=first.active_from,
            avg_daily_dollar_volume=first.avg_daily_dollar_volume,
            last_price=first.last_price,
            eligibility_price=first.eligibility_price,
            eligibility_price_as_of=first.eligibility_price_as_of,
            market_data_as_of=first.market_data_as_of,
        )
        session.add(security)
        securities.append(security)
    session.flush()
    retries = securities[:60]
    fresh = securities[60:] if has_fresh else []
    retry_ids = [str(row.id) for row in retries]
    due_ids = {row.id for row in retries[28:]}
    retry_ciks = {row.cik for row in retries}
    for row in retries:
        fundamental_assets._record_fundamental_failure(session, row, TimeoutError("retry"))
    monkeypatch.setattr(fundamental_assets, "pending_fundamental_securities", lambda *a, **k: fresh)
    monkeypatch.setattr(
        fundamental_assets,
        "held_action_coverage_due_ids",
        lambda *args: due_ids if due_kind == "held" else set(),
    )
    monkeypatch.setattr(
        fundamental_assets,
        "new_primary_filing_due_ids",
        lambda *args: due_ids if due_kind == "filing" else set(),
    )
    monkeypatch.setattr(
        fundamental_assets,
        "research_source_security_ids",
        lambda *args: due_ids if due_kind == "research" else set(),
    )
    original = fundamental_assets.SecCompanyFactsSource.get_submissions

    async def submissions(source, cik):
        if cik in retry_ciks:
            raise TimeoutError("still unavailable")
        return await original(source, cik)

    monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_submissions", submissions)
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            status="blocked",
            metrics={
                "research_session": research_session_from_context(object()).isoformat(),
                "retry_security_ids": retry_ids,
                "backlog_remaining": True,
            },
        )
    )
    session.commit()
    result = refresh.run(bounded=True)
    capacity = 8 if has_fresh else 40
    urgent = retries[28 : 28 + capacity // 2]
    ordinary = retries[: capacity // 2]
    expected = fresh + urgent + ordinary
    assert refresh.persisted_tickers == [row.ticker for row in expected]
    assert result["facts"] == capacity + len(fresh)
    attempted = {str(row.id) for row in urgent + ordinary}
    assert result["retry_security_ids"] == [
        identity for identity in retry_ids if identity not in attempted
    ] + [str(row.id) for row in urgent + ordinary]
    assert result["backlog_remaining"] is True
    assert result["source_fetch_failures"] == capacity


def test_expiring_admitted_filing_reopens_completed_checkpoint_without_universe_replay(
    session, refresh, monkeypatch
):
    from datetime import timedelta

    from quant_research.db.models import WorkflowRun
    from quant_research.services.research_recovery import research_session_from_context
    from tests.paper_execution_support import _daily_queue_candidate

    admitted = _daily_queue_candidate(session)
    assert admitted.security_id == refresh.security.id
    now = datetime.now(UTC)
    session.add(
        FundamentalSnapshot(
            security_id=refresh.security.id,
            as_of=now,
            fiscal_period="Q2",
            metrics=share_basis_metrics(now)
            | {
                "sec_filing_evidence_manifest": {
                    "complete": True,
                    "cutoff": (now - timedelta(hours=2)).isoformat(),
                }
            },
            source_document_ids=[],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    checkpoint = {
        "completed_security_ids": [str(refresh.security.id)],
        "remaining_security_ids": [],
        "retry_security_ids": [],
        "backlog_remaining": False,
        "research_session": research_session_from_context(object()).isoformat(),
    }
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=now,
            finished_at=now,
            status="succeeded",
            metrics=checkpoint,
        )
    )
    session.commit()
    monkeypatch.setattr(fundamental_assets, "pending_fundamental_securities", lambda *a, **k: [])
    result = refresh.run(bounded=True)
    assert refresh.persisted_tickers == ["TEST"]
    assert result["filing_coverage_renewals_due"] == 1
    assert result["inputs_changed"] is True  # Coherent downstream scan consumes new observation.
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            status="succeeded",
            metrics=result | {"research_session": checkpoint["research_session"]},
        )
    )
    session.commit()
    assert refresh.run(bounded=True)["facts"] == 0


@pytest.mark.parametrize(
    "mode",
    [
        "unchanged",
        "fresh_sibling",
        "forced",
        "manual_retry",
        "new_filing",
        "held_rollover",
        "next_session",
    ],
)
def test_supplementary_size_limit_preserves_unknown_coverage_and_retry_capacity(
    session, refresh, selected_body_refresh, monkeypatch, mode
):
    from copy import deepcopy

    from quant_research.adapters.http import ProviderResponseTooLargeError
    from quant_research.db.models import WorkflowRun
    from quant_research.services.coverage_authentication import claims_coverage_screen
    from quant_research.services.research_recovery import research_session_from_context
    from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash
    from tests.test_sec_filing_evidence import _documents_by_id

    state = selected_body_refresh
    for values in state.submissions["filings"]["recent"].values():
        values.pop()  # The real BTI case has complete primary coverage.
    state.supplementary_error = ProviderResponseTooLargeError("100000000-byte budget")
    primary_proofs = []
    original = fundamental_assets.persist_issuer_filing_manifest

    def capture(*args, **kwargs):
        payload = original(*args, **kwargs)
        primary_proofs.append(deepcopy(payload))
        return payload

    monkeypatch.setattr(fundamental_assets, "persist_issuer_filing_manifest", capture)
    identity = str(refresh.security.id)
    first = refresh.run(bounded=True)
    assert first["retry_security_ids"] == []
    assert first["filing_supplementary_size_limitations"] == 1
    assert first["source_fetch_failures"] == 0
    assert first["completed_security_ids"] == [identity]
    snapshot = session.scalar(select(FundamentalSnapshot))
    manifest = snapshot.metrics["sec_filing_evidence_manifest"]
    assert manifest["complete"] is False
    for key in ["documents", "clock_sources", "manifest_hash"]:
        assert manifest[key] == primary_proofs[0][key]
    assert issuer_filing_manifest_hash(manifest) == manifest["manifest_hash"]
    assert all(row["status"] == "persisted" for row in manifest["documents"])
    accession = state.supplementary_calls[0]
    assert manifest["incomplete_reason"] == f"filing_supplementary_size_limit:{accession}"
    screen, review = claims_coverage_screen(
        refresh.security, snapshot, datetime.now(UTC), _documents_by_id(session)
    )
    assert screen["coverage_status"] == "incomplete" and review is True
    incident = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    assert incident.exception_type == "SecCurrentFilingsError"
    assert incident.exception_message == f"filing_supplementary_size_limit: {accession}"
    target = research_session_from_context(object())
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            status="succeeded",
            metrics=first | {"research_session": target.isoformat()},
        )
    )
    session.commit()
    if mode == "fresh_sibling":
        peer = Security(
            ticker="FRESH",
            name="Fresh issuer",
            cik="0000999999",
            exchange="NYSE",
            active_from=refresh.security.active_from,
            avg_daily_dollar_volume=refresh.security.avg_daily_dollar_volume,
            last_price=refresh.security.last_price,
            eligibility_price=refresh.security.eligibility_price,
            eligibility_price_as_of=refresh.security.eligibility_price_as_of,
        )
        session.add(peer)
        session.commit()
        refresh.needs_primary = False
        monkeypatch.setattr(
            fundamental_assets, "pending_fundamental_securities", lambda *a, **k: [peer]
        )
    if mode in {"new_filing", "held_rollover"}:
        monkeypatch.setattr(
            fundamental_assets,
            "new_primary_filing_due_ids"
            if mode == "new_filing"
            else "held_action_coverage_due_ids",
            lambda *_: {refresh.security.id},
        )
    if mode == "next_session":
        monkeypatch.setattr(
            fundamental_assets,
            "research_session_from_context",
            lambda _: target + timedelta(days=1),
        )
    tags = (
        {"contextual/retry_fundamental_security_ids": identity} if mode == "manual_retry" else None
    )
    before = len(state.supplementary_calls)
    second = refresh.run(bounded=True, force=mode == "forced", tags=tags)
    assert second["facts"] == (0 if mode == "unchanged" else 1)
    deferred = mode in {"unchanged", "fresh_sibling"}
    assert second["filing_supplementary_size_limitations_deferred"] == deferred
    assert len(state.supplementary_calls) - before == (0 if deferred else 1)
    if mode == "fresh_sibling":
        assert second["retry_security_ids"] == []
        assert refresh.persisted_tickers[-1] == "FRESH"
    session.refresh(incident)
    assert incident.resolved_at is None
    assert incident.attempt_count == (1 if deferred else 2)


@pytest.mark.parametrize(
    "failure",
    [
        "primary",
        "header",
        "clock_auth",
        "pending",
        "body_auth",
        "persistence",
        "supplementary_timeout",
        "mixed_supplementary",
    ],
)
def test_supplementary_size_limit_never_defers_genuine_failures(
    session, refresh, selected_body_refresh, monkeypatch, failure
):
    from quant_research.adapters.http import ProviderResponseTooLargeError

    state = selected_body_refresh
    for values in state.submissions["filings"]["recent"].values():
        values.pop()
    accession = next(iter(state.headers))
    state.supplementary_error = ProviderResponseTooLargeError("100000000-byte budget")
    if failure == "primary":
        state.body_errors[accession] = TimeoutError("primary fetch failed")
    elif failure == "header":
        state.headers[accession] = TimeoutError("header fetch failed")
    elif failure == "clock_auth":
        state.headers[accession] = SecCurrentFilingsError(
            "filing_index_header_authentication", accession
        )
    elif failure == "pending":
        state.headers[accession] = SecCurrentFilingsError("filing_acquisition_pending", accession)
    elif failure == "body_auth":
        state.body_metadata = {"issuer_cik": "0000999999"}
    elif failure == "mixed_supplementary":
        from quant_research.adapters.sec import issuer_filing_manifest
        from tests.test_sec_filing_evidence import _clock_headers

        recent = state.submissions["filings"]["recent"]
        other = "0000123456-26-000003"
        for key, value in {
            "accessionNumber": other,
            "form": "8-K",
            "acceptanceDateTime": (state.observed - timedelta(days=1)).isoformat(),
            "primaryDocument": "other.htm",
        }.items():
            recent[key].append(value)
        state.headers = _clock_headers(
            refresh.security,
            issuer_filing_manifest(state.submissions, refresh.security.cik, state.observed),
            state.observed,
        )
        original = fundamental_assets.SecCompanyFactsSource.get_indexed_filing

        async def mixed(source, filing):
            if filing.accession == other:
                raise TimeoutError("another supplemental source failed")
            return await original(source, filing)

        monkeypatch.setattr(fundamental_assets.SecCompanyFactsSource, "get_indexed_filing", mixed)
    elif failure == "persistence":
        refresh.capital_error = RuntimeError("capital persistence failed")
    else:
        state.supplementary_error = TimeoutError("supplementary source timeout")
    result = refresh.run(bounded=True)
    assert result["retry_security_ids"] == [str(refresh.security.id)]
    assert result["completed_security_ids"] == []
    assert result["source_fetch_failures"] >= (0 if failure == "pending" else 1)
    if failure == "mixed_supplementary":
        assert len(list(session.scalars(select(DeadLetter)))) == 1
    incident = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    assert incident is not None and not incident.exception_message.startswith(
        "filing_supplementary_size_limit:"
    )
