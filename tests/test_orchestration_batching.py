from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from dagster import Failure
from quant_research.adapters.sec import SecCurrentFilingsPollResult
from quant_research.db.models import (
    DeadLetter,
    FundamentalSnapshot,
    Security,
    SourceCursor,
)
from quant_research.domain.enums import CandidateStatus, DetectorType
from quant_research.orchestration import maintenance_assets, market_refresh_assets, source_assets
from quant_research.orchestration.definitions import defs
from quant_research.orchestration.fundamental_assets import (
    research_source_security_ids,
)
from quant_research.orchestration.source_assets import (
    pending_fundamental_securities,
    source_poll_due,
)
from quant_research.orchestration.support import ensure_source
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.services.operations import run_transaction_with_retry, workflow_singleton
from quant_research.services.source_polling import next_source_poll_at
from quant_research.services.source_registry import ConfiguredSource
from tests.share_basis_support import share_basis_metrics


def test_pending_fundamentals_use_one_membership_query_and_preserve_order(session) -> None:
    first = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert first is not None
    second = Security(
        ticker="NEXT",
        name="Next Systems",
        cik="0000123457",
        exchange="NASDAQ",
        sector="Technology",
        active_from=date(2020, 1, 1),
        market_cap=Decimal("1200000000"),
        avg_daily_dollar_volume=Decimal("10000000"),
        last_price=Decimal("9"),
        market_data_as_of=datetime.now(UTC),
    )
    session.add(second)
    session.flush()
    observed = datetime(2026, 8, 12, 1, tzinfo=UTC)
    first.eligibility_price_as_of = observed
    session.add(
        FundamentalSnapshot(
            security_id=first.id,
            as_of=datetime(2026, 8, 12, 1, tzinfo=UTC),
            period_end=date(2026, 6, 30),
            fiscal_period="Q2",
            metrics=share_basis_metrics(observed),
            source_document_ids=["fixture:complete-action-ledger"],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    session.commit()
    select_count = 0

    def count_selects(*statement: object) -> None:
        nonlocal select_count
        if str(statement[2]).lstrip().upper().startswith("SELECT"):
            select_count += 1

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", count_selects)
    try:
        pending = pending_fundamental_securities(session, [first, second], today=date(2026, 8, 12))
    finally:
        event.remove(bind, "before_cursor_execute", count_selects)

    assert [item.ticker for item in pending] == ["NEXT"]
    assert select_count == 1


@pytest.mark.parametrize("case", ["future_only", "future_and_present", "same_time_tie"])
def test_pending_fundamentals_select_latest_known_snapshot(session, case) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    observed = datetime.now(UTC)
    security.eligibility_price_as_of = observed
    rows = [(UUID(int=2), observed + timedelta(days=1), {})]
    if case != "future_only":
        rows.append((UUID(int=1), observed, share_basis_metrics(observed)))
    if case == "same_time_tie":
        # The larger UUID is the same deterministic tie-breaker used by source readers.
        rows[0] = (UUID(int=2), observed, {})
    for row_id, as_of, metrics in rows:
        session.add(
            FundamentalSnapshot(
                id=row_id,
                security_id=security.id,
                as_of=as_of,
                period_end=observed.date(),
                fiscal_period=f"Q{row_id.int}",
                metrics=metrics,
                source_document_ids=[],
                calculation_version=COMPANYFACTS_CALCULATION_VERSION,
            )
        )
    session.commit()
    pending = pending_fundamental_securities(session, [security], today=observed.date())
    assert bool(pending) is (case != "future_and_present")


@pytest.mark.parametrize("status", ["supported", "unsupported", None, "malformed", []])
def test_pending_fundamentals_preserve_proforma_share_authority(session, status) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    observed = datetime.now(UTC)
    security.eligibility_price_as_of = observed
    metrics = share_basis_metrics(observed)
    metrics["proforma_current_shares"] = metrics.pop("current_shares")
    metrics["current_capital_reconciliation"] = {
        "component_status": {"current_shares": status} if isinstance(status, str) else status
    }
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=observed,
            period_end=observed.date(),
            fiscal_period="Q2",
            metrics=metrics,
            source_document_ids=[],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    session.commit()
    pending = pending_fundamental_securities(session, [security], today=observed.date())
    assert bool(pending) is (status != "supported")


def test_filing_evidence_targets_all_admitted_candidates(session) -> None:
    from tests.paper_execution_support import _daily_queue_candidate

    candidate = _daily_queue_candidate(session)
    candidate.status = CandidateStatus.SCORED
    session.commit()
    assert research_source_security_ids(session) == {candidate.security_id}

    candidate.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    assert research_source_security_ids(session) == set()

    candidate.expires_at = datetime.now(UTC) + timedelta(days=1)
    candidate.status = CandidateStatus.DAILY_QUEUE
    candidate.detector_type = DetectorType.CORPORATE_ACTION
    session.commit()
    assert research_source_security_ids(session) == {candidate.security_id}

    candidate.status = CandidateStatus.REJECTED
    session.commit()
    assert research_source_security_ids(session) == set()


def test_hourly_singleton_coalesces_overlap_without_blocking(session) -> None:
    bind = session.get_bind()
    assert isinstance(bind, Engine)
    with (
        workflow_singleton(bind, "hourly_primary_ingestion") as first,
        workflow_singleton(bind, "hourly_primary_ingestion") as overlap,
    ):
        assert first is True
        assert overlap is False
    with workflow_singleton(bind, "hourly_primary_ingestion") as next_run:
        assert next_run is True


def test_market_refresh_overlap_stops_before_tracking_or_downstream_success(monkeypatch) -> None:
    @contextmanager
    def overlap(*_: object) -> Iterator[bool]:
        yield False

    def unexpected_refresh(*_: object) -> None:
        raise AssertionError("overlap must not start a tracked market refresh")

    monkeypatch.setattr(market_refresh_assets, "workflow_singleton", overlap)
    monkeypatch.setattr(
        market_refresh_assets, "_run_after_close_market_refresh", unexpected_refresh
    )

    compute = market_refresh_assets.after_close_market_refresh.node_def.compute_fn.decorated_fn
    with pytest.raises(Failure, match="duplicate run was coalesced"):
        compute(object())


def test_hourly_overlap_does_not_create_a_tracked_workflow_success(monkeypatch) -> None:
    @contextmanager
    def overlap(*_: object) -> Iterator[bool]:
        yield False

    def unexpected_tracked_run(*_: object) -> None:
        raise AssertionError("coalesced ingestion must not create a tracked workflow run")

    monkeypatch.setattr(source_assets, "workflow_singleton", overlap)
    monkeypatch.setattr(source_assets, "_tracked_hourly_primary_ingestion", unexpected_tracked_run)

    compute = source_assets.hourly_primary_ingestion.node_def.compute_fn.decorated_fn
    result = compute(object())

    assert result["status"] == "coalesced_overlap"
    assert result["coverage"] == "cursor_unchanged_next_run_catches_up"


def test_hourly_coordinator_preserves_success_when_a_sibling_source_fails(
    session, monkeypatch
) -> None:
    configs = {
        name: ConfiguredSource(
            name=name,
            enabled=True,
            source_type="news",
            evidence_tier="reputable_news",
            cadence="hourly",
            retention="provider_policy_applies",
        )
        for name in ("successful_source", "failed_source")
    }
    adapters = [SimpleNamespace(name=name) for name in configs]
    published_at = datetime(2026, 8, 27, 1, tzinfo=UTC)

    async def mixed_poll(adapter, *_args, **_kwargs):
        if adapter.name == "failed_source":
            raise RuntimeError("injected sibling failure")
        documents = (SimpleNamespace(published_at=published_at),)
        return (
            list(documents),
            1,
            1,
            SecCurrentFilingsPollResult(
                documents=documents,
                next_cursor=published_at,
                metadata_pages=1,
                metadata_item_count=1,
                eligible_item_count=1,
                known_replay_item_count=0,
                pending_item_count=0,
                followup_requests=0,
                backlog_remaining=False,
                replay_started_at=published_at,
                coverage_through=published_at,
            ),
        )

    class Log:
        def exception(self, *_args) -> None:
            return None

    class Context:
        log = Log()

        def __init__(self) -> None:
            self.metadata = {}

        def add_output_metadata(self, metadata) -> None:
            self.metadata = metadata

    monkeypatch.setattr(
        source_assets,
        "get_settings",
        lambda: SimpleNamespace(sources_config_path="unused"),
    )
    monkeypatch.setattr(source_assets, "load_source_registry", lambda _path: configs)
    monkeypatch.setattr(source_assets, "ensure_infrastructure", lambda: object())
    monkeypatch.setattr(source_assets, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(
        source_assets,
        "_configured_hourly_adapters",
        lambda *_args: (adapters, []),
    )
    monkeypatch.setattr(source_assets, "DeterministicModelProvider", lambda: object())
    monkeypatch.setattr(source_assets, "_poll_and_process_source", mixed_poll)

    context = Context()
    result = source_assets._run_hourly_primary_ingestion(context)

    assert result["documents"] == 1
    assert result["market_events"] == 1
    assert [metric["status"] for metric in result["source_metrics"]] == [
        "succeeded",
        "failed",
    ]
    assert context.metadata["new_market_events"] == 1
    dead_letter = session.scalar(
        select(DeadLetter).where(DeadLetter.job_name == "hourly_source_ingestion:failed_source")
    )
    assert dead_letter is not None
    assert dead_letter.exception_message == "injected sibling failure"


def test_transaction_deadlock_retry_is_bounded_and_rolls_back_each_attempt() -> None:
    class Deadlock(Exception):
        sqlstate = "40P01"

    class FakeSession:
        def __init__(self) -> None:
            self.rollbacks = 0

        def commit(self) -> None:
            raise AssertionError("a permanently deadlocked operation must never commit")

        def rollback(self) -> None:
            self.rollbacks += 1

    attempts = 0
    delays: list[float] = []
    database_session = FakeSession()

    def deadlocked_operation() -> int:
        nonlocal attempts
        attempts += 1
        raise OperationalError("INSERT", {}, Deadlock())

    with pytest.raises(OperationalError):
        run_transaction_with_retry(
            database_session,  # type: ignore[arg-type]
            deadlocked_operation,
            max_attempts=3,
            sleep=delays.append,
        )

    assert attempts == 3
    assert database_session.rollbacks == 3
    assert delays == [0.1, 0.2]


def test_transaction_deadlock_retry_commits_the_successful_idempotent_retry() -> None:
    class Deadlock(Exception):
        sqlstate = "40P01"

    class FakeSession:
        def __init__(self) -> None:
            self.commits = 0
            self.rollbacks = 0

        def commit(self) -> None:
            self.commits += 1

        def rollback(self) -> None:
            self.rollbacks += 1

    attempts = 0
    database_session = FakeSession()

    def transient_operation() -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OperationalError("INSERT", {}, Deadlock())
        return 17

    result = run_transaction_with_retry(
        database_session,  # type: ignore[arg-type]
        transient_operation,
        sleep=lambda _: None,
    )

    assert result == 17
    assert attempts == 2
    assert database_session.rollbacks == 1
    assert database_session.commits == 1


def test_paper_lifecycle_coalesces_before_broker_clients_are_created(monkeypatch) -> None:
    @contextmanager
    def overlap(*_: object) -> Iterator[bool]:
        yield False

    def unexpected_tracked_run(*_: object) -> None:
        raise AssertionError("coalesced paper cycle must not create a tracked workflow run")

    class Context:
        def __init__(self) -> None:
            self.metadata: dict[str, object] = {}

        def add_output_metadata(self, metadata: dict[str, object]) -> None:
            self.metadata = metadata

    monkeypatch.setattr(maintenance_assets, "workflow_singleton", overlap)
    monkeypatch.setattr(maintenance_assets, "_tracked_paper_lifecycle", unexpected_tracked_run)

    context = Context()
    compute = maintenance_assets.paper_lifecycle.node_def.compute_fn.decorated_fn
    result = compute(context)

    assert result == {
        "environment": "paper",
        "status": "coalesced_overlap",
        "checked": 0,
    }
    assert context.metadata == result


def test_source_poll_due_enforces_configured_request_interval() -> None:
    configured = ConfiguredSource(
        name="sec_edgar",
        enabled=True,
        source_type="sec",
        evidence_tier="primary",
        cadence="hourly",
        retention="metadata_and_source_copy",
        configuration={
            "poll_interval_minutes": 120,
            "poll_jitter_tolerance_minutes": 5,
        },
    )
    last_polled_at = datetime(2026, 8, 5, 12, tzinfo=UTC)
    cursor = SourceCursor(
        source_id=uuid4(),
        cursor_value=datetime(2026, 8, 5, 10, tzinfo=UTC).isoformat(),
        last_polled_at=last_polled_at,
    )

    assert not source_poll_due(
        configured,
        cursor,
        now=datetime(2026, 8, 5, 13, 54, tzinfo=UTC),
    )
    assert source_poll_due(
        configured,
        cursor,
        now=datetime(2026, 8, 5, 13, 55, tzinfo=UTC),
    )
    assert source_poll_due(
        configured,
        None,
        now=datetime(2026, 8, 5, 12, tzinfo=UTC),
    )


def test_source_poll_due_retries_persisted_errors_on_next_ingestion_cycle() -> None:
    sec = ConfiguredSource(
        name="sec_edgar",
        enabled=True,
        source_type="sec",
        evidence_tier="primary",
        cadence="hourly",
        retention="indefinite",
        configuration={},
    )
    cursor = SourceCursor(
        source_id=uuid4(),
        cursor_value=datetime(2026, 8, 5, 10, tzinfo=UTC).isoformat(),
        last_polled_at=datetime(2026, 8, 5, 12, 3, tzinfo=UTC),
    )

    assert source_poll_due(
        sec,
        cursor,
        now=datetime(2026, 8, 5, 12, 18, tzinfo=UTC),
        source_error="degraded: bounded_sec_catchup_backlog_remaining",
    )

    assert not source_poll_due(
        sec,
        cursor,
        now=datetime(2026, 8, 5, 12, 45, tzinfo=UTC),
    )
    assert source_poll_due(
        sec,
        cursor,
        now=datetime(2026, 8, 5, 13, tzinfo=UTC),
    )


def test_configured_sec_poll_cadence_fits_feed_freshness_lag() -> None:
    from pathlib import Path

    from quant_research.services.filing_coverage import SEC_FEED_MAX_LAG
    from quant_research.services.source_registry import load_source_registry

    configured = load_source_registry(Path("config/sources.yaml"))["sec_edgar"]
    last_polled_at = datetime(2026, 10, 28, 8, 0, tzinfo=UTC)
    cursor = SourceCursor(source_id=uuid4(), cursor_value="cursor", last_polled_at=last_polled_at)
    # The 15-minute ingestion schedule must reach a due SEC poll within 30 minutes, so two
    # consecutive failed polls still leave a successful one inside the freshness lag.
    assert not source_poll_due(configured, cursor, now=last_polled_at + timedelta(minutes=15))
    assert source_poll_due(configured, cursor, now=last_polled_at + timedelta(minutes=30))
    assert 3 * timedelta(minutes=30) + timedelta(minutes=15) < SEC_FEED_MAX_LAG


def test_source_retry_timestamp_is_the_same_boundary_used_by_scheduler() -> None:
    configured = ConfiguredSource(
        name="sec_edgar",
        enabled=True,
        source_type="sec",
        evidence_tier="primary",
        cadence="hourly",
        retention="metadata_and_source_copy",
        configuration={"poll_interval_minutes": 60},
    )
    last_polled_at = datetime(2026, 8, 5, 12, 3, tzinfo=UTC)
    cursor = SourceCursor(
        source_id=uuid4(),
        cursor_value="cursor",
        last_polled_at=last_polled_at,
    )
    retry_at = next_source_poll_at(
        configured.name,
        last_polled_at,
        configured_interval_minutes=60,
        source_error="provider_dns: provider host could not be resolved",
    )

    assert retry_at == datetime(2026, 8, 5, 12, 18, tzinfo=UTC)
    assert not source_poll_due(
        configured,
        cursor,
        now=retry_at - timedelta(microseconds=1),
        source_error="provider_dns: provider host could not be resolved",
    )
    assert source_poll_due(
        configured,
        cursor,
        now=retry_at,
        source_error="provider_dns: provider host could not be resolved",
    )


def test_sec_failed_attempt_timestamp_survives_rollback_and_gates_retry(session) -> None:
    configured = ConfiguredSource(
        name="sec_edgar",
        enabled=True,
        source_type="sec",
        evidence_tier="primary",
        cadence="hourly",
        retention="metadata_and_source_copy",
        configuration={},
    )
    source = ensure_source(session, configured)
    coverage = {
        "contract": "bounded_replay_sec_cursor.v1",
        "gap_free": False,
        "through": "2026-08-05T10:00:00+00:00",
    }
    source.retrieval_policy = {"coverage": coverage}
    cursor_value = "2026-08-05T10:00:00+00:00"
    cursor = SourceCursor(
        source_id=source.id,
        cursor_value=cursor_value,
        last_polled_at=datetime(2026, 8, 5, 10, tzinfo=UTC),
    )
    session.add(cursor)
    session.commit()
    attempted_at = datetime(2026, 8, 5, 12, tzinfo=UTC)

    persisted = source_assets._record_source_poll_attempt(
        session,
        source=source,
        cursor_row=cursor,
        cursor_value=cursor_value,
        attempted_at=attempted_at,
    )
    persisted.cursor_value = "uncommitted-processing-progress"
    session.flush()
    session.rollback()
    session.expire_all()

    failed_cursor = session.scalar(select(SourceCursor).where(SourceCursor.source_id == source.id))
    assert failed_cursor is not None
    assert failed_cursor.cursor_value == cursor_value
    assert failed_cursor.last_polled_at.replace(tzinfo=UTC) == attempted_at
    assert source.retrieval_policy == {"coverage": coverage}
    assert not source_poll_due(
        configured,
        failed_cursor,
        now=attempted_at,
        source_error="provider_timeout: request failed",
    )
    assert not source_poll_due(
        configured,
        failed_cursor,
        now=attempted_at + timedelta(minutes=14, seconds=59),
        source_error="provider_timeout: request failed",
    )
    assert source_poll_due(
        configured,
        failed_cursor,
        now=attempted_at + timedelta(minutes=15),
        source_error="provider_timeout: request failed",
    )


def test_primary_ingestion_schedule_wakes_for_bounded_source_retries() -> None:
    schedule = defs.get_schedule_def("hourly_ingestion_job_schedule")

    assert schedule.cron_schedule == "*/15 * * * *"


def test_source_governance_policy_is_persisted(session) -> None:
    configured = ConfiguredSource(
        name="alpha_vantage_news",
        enabled=True,
        source_type="news",
        evidence_tier="reputable_news",
        cadence="every_2_hours_watchlist_only",
        retention="provider_policy_applies",
        entitlement="api_key_required",
        signal_use="metadata_only",
        configuration={"poll_interval_minutes": 120},
    )

    source = ensure_source(session, configured)
    session.commit()

    assert source.entitlement == "api_key_required"
    assert source.retrieval_policy["signal_use"] == "metadata_only"
