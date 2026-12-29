"""Acquisition clocks cannot replace economic authority or weaken current entry checks."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, func, select

from quant_research.db.models import (
    FilingCoverageObservation,
    FundamentalSnapshot,
    ResearchApproval,
    Security,
    WorkflowRun,
)
from quant_research.services import fundamentals as writer
from quant_research.services.filing_coverage import (
    approval_source_observations,
    authenticate_approval_source_observations,
    coverage_cutoff,
    filing_coverage_observation,
    persist_filing_coverage,
    preload_filing_coverage,
)
from quant_research.services.research_recovery import research_filing_coverage_due_ids
from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

NOW = datetime(2026, 10, 12, 12, tzinfo=UTC)


def _renew(manifest, at):
    value = deepcopy(manifest) | {"cutoff": at.isoformat()}
    value["manifest_hash"] = issuer_filing_manifest_hash(value)
    return value


@pytest.fixture
def coverage(session, monkeypatch):
    # Controlled writer mechanism fixture, not purported investment evidence.
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    security.eligibility_price_as_of = None
    metric = {"cash": {"value": "100", "end": "2026-06-30", "accession": "source-a"}}
    monkeypatch.setattr(writer, "_normalize_companyfacts", lambda *a, **kw: deepcopy(metric))
    manifest = _renew(
        {
            "schema_version": "sec-issuer-filing-manifest.v2",
            "issuer_cik": security.cik,
            "issuer_security_id": str(security.id),
            "complete": True,
            "window_start": "2026-07-30T12:00:00+00:00",
            "listed_accessions": ["source-a"],
            "documents": [{"accession": "source-a", "sha256": "a" * 64}],
        },
        NOW,
    )
    fund = writer.persist_fundamentals(
        session, security, {}, NOW, filing_evidence_manifest=manifest
    )
    session.commit()
    return security, fund, manifest, metric


def test_identical_reacquisition_preserves_financial_id_bytes_and_refreshes_only_observation(
    session, coverage
):
    security, fund, manifest, _ = coverage
    original = deepcopy(fund.metrics)
    renewed_at = NOW + timedelta(hours=3)
    renewed = _renew(manifest, renewed_at)
    result = writer.persist_fundamentals(
        session, security, {}, renewed_at, filing_evidence_manifest=renewed
    )
    session.commit()
    assert result.id == fund.id
    assert result.metrics == original and result.as_of == NOW
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 1
    proof = filing_coverage_observation(fund, renewed_at)
    assert proof["base_manifest_hash"] == manifest["manifest_hash"]
    assert proof["manifest_hash"] == renewed["manifest_hash"]
    assert coverage_cutoff(fund, renewed_at) == renewed_at
    assert coverage_cutoff(fund, renewed_at - timedelta(seconds=1)) == NOW
    assert (
        research_filing_coverage_due_ids(session, renewed_at, security_ids={security.id}) == set()
    )
    assert research_filing_coverage_due_ids(
        session, renewed_at + timedelta(hours=1), security_ids={security.id}
    ) == {security.id}
    # An identical attempt remains idempotent, retaining its first recorded authority.
    writer.persist_fundamentals(session, security, {}, renewed_at, filing_evidence_manifest=renewed)
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 1


@pytest.mark.parametrize(
    "change", ["value", "source", "inventory", "incomplete", "bad_hash", "window", "version"]
)
def test_nonclock_change_remains_new_financial_authority(session, coverage, change):
    security, fund, manifest, metric = coverage
    later = NOW + timedelta(hours=3)
    renewed = _renew(manifest, later)
    if change == "value":
        metric["cash"]["value"] = "101"
    elif change == "source":
        metric["cash"]["accession"] = "source-b"
    elif change == "inventory":
        renewed["documents"].append({"accession": "new-source"})
    elif change == "incomplete":
        renewed["complete"] = False
    elif change == "window":
        renewed["window_start"] = NOW.isoformat()
    elif change == "version":
        # Change producer version; do not rewrite the old persisted record.
        writer._COMPANYFACTS_CALCULATION_VERSION += ".test"
    if change != "bad_hash":
        renewed["manifest_hash"] = issuer_filing_manifest_hash(renewed)
    else:
        renewed["manifest_hash"] = "bad"
    try:
        result = writer.persist_fundamentals(
            session, security, {}, later, filing_evidence_manifest=renewed
        )
    finally:
        if change == "version":
            writer._COMPANYFACTS_CALCULATION_VERSION = (
                writer._COMPANYFACTS_CALCULATION_VERSION.removesuffix(".test")
            )
    assert result.id != fund.id
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 0


def test_observation_batch_is_one_query_and_new_authority_invalidates_cache(session, coverage):
    _, fund, manifest, _ = coverage
    later = NOW + timedelta(hours=3)
    selects = []

    def count(_conn, _cursor, statement, *_):
        if "filing_coverage_observations" in statement:
            selects.append(statement)

    event.listen(session.bind, "before_cursor_execute", count)
    try:
        preload_filing_coverage(session, [fund], later)
        for _ in range(40):
            assert filing_coverage_observation(fund, later) is None
        assert len(selects) == 1
        assert persist_filing_coverage(session, fund, _renew(manifest, later), later)
        assert filing_coverage_observation(fund, later) is not None
    finally:
        event.remove(session.bind, "before_cursor_execute", count)


@pytest.mark.parametrize(
    "damage", ["wrong_base", "wrong_issuer", "hash", "future", "missing", "malformed"]
)
def test_frozen_observation_rejects_wrong_or_missing_authority(session, coverage, damage):
    _, fund, manifest, _ = coverage
    later = NOW + timedelta(hours=3)
    assert persist_filing_coverage(session, fund, _renew(manifest, later), later)
    receipt = filing_coverage_observation(fund, later)
    if damage == "wrong_base":
        receipt["fundamental_snapshot_id"] = str(uuid4())
    elif damage == "wrong_issuer":
        receipt["issuer_cik"] = "0000000001"
    elif damage == "hash":
        receipt["proof_hash"] = "bad"
    elif damage == "missing":
        receipt["observation_id"] = str(uuid4())
    elif damage == "malformed":
        receipt = {}
    with pytest.raises(ValueError):
        filing_coverage_observation(
            fund,
            later - timedelta(seconds=1) if damage == "future" else later,
            receipt=receipt,
            current=False,
        )


def test_observation_is_append_only_and_survives_operational_retention(session, coverage):
    from quant_research.db.models import ImmutableRecordError
    from quant_research.services.operations import prune_operational_rows

    _, fund, manifest, _ = coverage
    assert persist_filing_coverage(session, fund, _renew(manifest, NOW), NOW)
    observation = session.scalar(select(FilingCoverageObservation))
    session.add(
        WorkflowRun(workflow_name="old", started_at=NOW, finished_at=NOW, status="succeeded")
    )
    session.commit()
    prune_operational_rows(
        session, now=NOW + timedelta(days=100), workflow_days=90, dead_letter_days=30
    )
    session.commit()
    assert session.get(FilingCoverageObservation, observation.id) is observation
    assert session.scalar(select(func.count()).select_from(WorkflowRun)) == 0
    observation.proof = {"forged": True}
    with pytest.raises(ImmutableRecordError):
        session.flush()
    session.rollback()


@pytest.fixture
def approval_context(session):
    from decimal import Decimal

    from quant_research.clock import utc_now
    from quant_research.db.models import Candidate, ResearchSnapshot
    from quant_research.domain.research_schemas import PortfolioSnapshotInput
    from tests.paper_execution_support import _approved_intent

    intent = _approved_intent(
        session, PortfolioSnapshotInput(as_of=utc_now(), nav=Decimal(100000), cash=Decimal(100000))
    )
    approval = session.get(ResearchApproval, intent.approval_id)
    research = session.get(ResearchSnapshot, approval.research_snapshot_id)
    candidate = session.get(Candidate, approval.candidate_id)
    fund = session.get(
        FundamentalSnapshot,
        UUID(research.payload["input_lineage"]["fundamental_snapshot_id"]),
    )
    return approval, intent, research, candidate, fund


def test_approval_freezes_exact_proof_current_entry_expires_and_equivalent_renewal_recovers(
    session, approval_context
):
    approval, intent, research, candidate, fund = approval_context
    proof = deepcopy(approval.source_observation_proofs)
    initial = datetime.fromisoformat(proof["checked_at"])
    manifest = fund.metrics["sec_filing_evidence_manifest"]
    cutoff = datetime.fromisoformat(manifest["cutoff"])
    authenticate_approval_source_observations(
        approval, intent, current_as_of=cutoff + timedelta(hours=2)
    )
    late = cutoff + timedelta(hours=2, microseconds=1)
    with pytest.raises(ValueError):
        authenticate_approval_source_observations(approval, intent, current_as_of=late)
    assert persist_filing_coverage(session, fund, _renew(manifest, late), late)
    authenticate_approval_source_observations(approval, intent, current_as_of=late)
    assert approval.source_observation_proofs == proof
    assert proof["coverage_observation"] is None
    # A newly visible observation at the approval's timestamp cannot rebind its old proof.
    assert persist_filing_coverage(session, fund, _renew(manifest, initial), initial)
    authenticate_approval_source_observations(approval, intent)
    assert approval.source_observation_proofs == proof
    refreshed = approval_source_observations(
        session,
        candidate=candidate,
        research=research,
        risk_id=approval.risk_proposal_id,
        input_hash=approval.input_hash,
        checked_at=late,
    )
    assert refreshed["coverage_observation"] is not None


def _successor(session, fund, at, **metrics):
    snapshot = FundamentalSnapshot(
        security_id=fund.security_id,
        as_of=at,
        period_end=fund.period_end,
        fiscal_period=fund.fiscal_period,
        metrics=deepcopy(fund.metrics)
        | {"sec_filing_evidence_manifest": _renew(fund.metrics["sec_filing_evidence_manifest"], at)}
        | metrics,
        source_document_ids=fund.source_document_ids,
        calculation_version=fund.calculation_version,
    )
    session.add(snapshot)
    session.flush()
    return snapshot


def test_entry_takes_current_coverage_from_an_equivalent_successor(session, approval_context):
    approval, intent, _, _, fund = approval_context
    proof = deepcopy(approval.source_observation_proofs)
    cutoff = datetime.fromisoformat(fund.metrics["sec_filing_evidence_manifest"]["cutoff"])
    late = cutoff + timedelta(hours=3)
    with pytest.raises(ValueError):
        authenticate_approval_source_observations(approval, intent, current_as_of=late)
    # A renewal appends a successor; only that latest snapshot is renewed from then on.
    _successor(session, fund, late - timedelta(minutes=5), share_actions_coverage={"renewed": 1})
    authenticate_approval_source_observations(approval, intent, current_as_of=late)
    # The frozen approval proof is replayed exactly as before.
    authenticate_approval_source_observations(approval, intent)
    assert approval.source_observation_proofs == proof
    # The successor's own coverage still has to be current.
    with pytest.raises(ValueError):
        authenticate_approval_source_observations(
            approval, intent, current_as_of=late + timedelta(hours=2)
        )


@pytest.mark.parametrize("change", ["decision_metric", "new_filing"])
def test_entry_refuses_coverage_from_a_successor_with_new_inputs(session, approval_context, change):
    approval, intent, _, _, fund = approval_context
    cutoff = datetime.fromisoformat(fund.metrics["sec_filing_evidence_manifest"]["cutoff"])
    late = cutoff + timedelta(hours=3)
    at = late - timedelta(minutes=5)
    if change == "decision_metric":
        _successor(session, fund, at, revenue_ltm={"value": "1", "unit": "USD"})
    else:
        manifest = _renew(fund.metrics["sec_filing_evidence_manifest"], at)
        manifest["documents"] = [*manifest.get("documents", []), {"accession": "new-8-k"}]
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
        _successor(session, fund, at, sec_filing_evidence_manifest=manifest)
    with pytest.raises(ValueError):
        authenticate_approval_source_observations(approval, intent, current_as_of=late)


@pytest.mark.parametrize(
    "version",
    [
        "sec-companyfacts.v24",
        "sec-companyfacts.v25",
        "sec-companyfacts.v26",
        "sec-companyfacts.v27",
        "sec-companyfacts.v28",
    ],
)
def test_new_version_cannot_drop_both_approval_proof_and_mirror(session, approval_context, version):
    approval, intent, research, _, fund = approval_context
    # Persist a separately versioned source authority; this is an adversarial fixture only.
    successor = FundamentalSnapshot(
        security_id=fund.security_id,
        as_of=fund.as_of + timedelta(microseconds=1),
        fiscal_period=fund.fiscal_period,
        metrics=deepcopy(fund.metrics),
        source_document_ids=fund.source_document_ids,
        calculation_version=version,
    )
    session.add(successor)
    session.flush()
    from quant_research.db.models import ResearchSnapshot

    successor_research = ResearchSnapshot(
        candidate_id=research.candidate_id,
        version=research.version + 1,
        as_of=research.as_of,
        payload=research.payload
        | {
            "input_lineage": research.payload["input_lineage"]
            | {"fundamental_snapshot_id": str(successor.id)}
        },
        evidence_hash="adversarial",
        readiness_failures=[],
    )
    session.add(successor_research)
    session.flush()
    # Unsaved copies model corrupt readback without mutating historical rows.
    from sqlalchemy.orm import make_transient

    session.expunge(approval)
    make_transient(approval)
    approval.id = uuid4()
    approval.research_snapshot_id = successor_research.id
    approval.source_observation_proofs = None
    session.add(approval)
    session.flush()
    fake_intent = SimpleNamespace(
        approval_id=approval.id, risk_constraints={}, security_id=intent.security_id
    )
    with pytest.raises(ValueError, match="requires approval coverage proof"):
        authenticate_approval_source_observations(approval, fake_intent)


@pytest.mark.parametrize("damage", ["proof", "mirror", "checked_at", "risk", "observation"])
def test_approval_proof_replay_rejects_partial_or_forged_authority(
    session, approval_context, damage
):
    approval, intent, _, _, _ = approval_context
    saved = deepcopy(approval.source_observation_proofs)
    original_constraints = deepcopy(intent.risk_constraints)
    damaged = deepcopy(saved)
    if damage == "proof":
        damaged = None
    elif damage == "mirror":
        intent.risk_constraints = original_constraints | {
            "approval_lineage": original_constraints["approval_lineage"]
            | {"source_observation_proof_hash": "bad"}
        }
    elif damage == "checked_at":
        damaged["checked_at"] = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    elif damage == "risk":
        damaged["risk_proposal_id"] = str(uuid4())
    elif damage == "observation":
        damaged["coverage_observation"] = {}
    approval.source_observation_proofs = damaged
    try:
        with pytest.raises(ValueError):
            authenticate_approval_source_observations(approval, intent)
    finally:
        approval.source_observation_proofs = saved
        intent.risk_constraints = original_constraints


def test_coverage_migration_adds_authorities_without_touching_legacy_approval():
    import importlib

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE securities (id UUID PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE fundamental_snapshots (id UUID PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE research_approvals (id UUID PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO research_approvals (id) VALUES ('legacy')")
        migration = importlib.import_module(
            "migrations.versions.20261012_0020_filing_coverage_observations"
        )
        with Operations.context(MigrationContext.configure(connection)):
            legacy = importlib.import_module(
                "migrations.versions.20260818_0017_execution_integrity"
            )
            legacy._create_sqlite_triggers({"research_approvals"})
            migration.upgrade()
        assert connection.exec_driver_sql(
            "SELECT id, source_observation_proofs FROM research_approvals"
        ).one() == ("legacy", None)
        assert "filing_coverage_observations" in sa.inspect(connection).get_table_names()
        inspector = sa.inspect(connection)
        assert {
            tuple(item["constrained_columns"])
            for item in inspector.get_foreign_keys("filing_coverage_observations")
        } == {("security_id",), ("fundamental_snapshot_id",)}
        assert any(
            item["name"] == "ix_filing_coverage_fundamental_as_of"
            for item in inspector.get_indexes("filing_coverage_observations")
        )
        connection.exec_driver_sql(
            "INSERT INTO filing_coverage_observations "
            "(id, security_id, fundamental_snapshot_id, as_of, proof, created_at) "
            "VALUES ('o','s','f','2026-10-12','{}','2026-10-12')"
        )
        with pytest.raises(sa.exc.IntegrityError, match="immutable"):
            connection.exec_driver_sql(
                "UPDATE filing_coverage_observations SET proof = '{}' WHERE id = 'o'"
            )
        with pytest.raises(sa.exc.IntegrityError, match="append-only"):
            connection.exec_driver_sql(
                "UPDATE research_approvals SET source_observation_proofs = '{}' WHERE id = 'legacy'"
            )
        with pytest.raises(RuntimeError, match="cannot be removed"):
            migration.downgrade()
    engine.dispose()


def test_reverse_retry_changes_only_when_coverage_enters_or_leaves_fresh_state(session, coverage):
    from quant_research.domain.enums import DetectorMaturity
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
    from quant_research.services.reverse_expectations_scan import _reverse_input_fingerprint

    security, fund, manifest, _ = coverage
    inputs = ReverseExpectationsInputs(fund, None, None, DetectorMaturity.MATURE, {})
    initial = _reverse_input_fingerprint(security, None, inputs, NOW)
    stale_at = NOW + timedelta(hours=3)
    stale = _reverse_input_fingerprint(security, None, inputs, stale_at)
    assert stale != initial
    assert persist_filing_coverage(session, fund, _renew(manifest, stale_at), stale_at)
    assert _reverse_input_fingerprint(security, None, inputs, stale_at) == initial
    later = stale_at + timedelta(hours=1)
    assert persist_filing_coverage(session, fund, _renew(manifest, later), later)
    assert _reverse_input_fingerprint(security, None, inputs, later) == initial


def test_actual_originals_refresh_preserves_capital_and_exact_claims_authority(
    session,
    primary_revision,  # noqa: F811
):
    from quant_research.db.models import Document, EvidenceItem
    from quant_research.services.coverage_authentication import claims_coverage_screen
    from quant_research.services.sec_obligation_resolution import (
        candidate_claims_resolution,
        persist_claims_evidence,
    )

    candidate, fund, capital, original_screen, store, _ = primary_revision
    original = session.scalar(
        select(EvidenceItem).where(EvidenceItem.evidence_type == "common_equity_bridge")
    )
    old_provenance = deepcopy(original.provenance)
    at = datetime.fromisoformat(fund.metrics["sec_filing_evidence_manifest"]["cutoff"]) + timedelta(
        hours=3
    )
    from quant_research.services.fundamentals import build_capital_structure
    from tests.test_capital_balance_sheet_reconciliation import documents as originals
    from tests.test_capital_balance_sheet_reconciliation import packet

    same = writer.persist_fundamentals(
        session,
        session.get(Security, fund.security_id),
        packet("YELP")["facts"],
        at,
        raw_object_key=packet("YELP")["companyfacts_key"],
        filing_evidence_manifest=_renew(fund.metrics["sec_filing_evidence_manifest"], at),
        share_actions_coverage=packet("YELP")["share_actions_coverage"],
        primary_filing_documents=originals("YELP"),
    )
    assert same.id == fund.id
    same_capital = build_capital_structure(
        session, session.get(Security, fund.security_id), same, at
    )
    assert same_capital.id == capital.id
    documents = {str(doc.id): doc for doc in session.scalars(select(Document))}
    security = session.get(Security, fund.security_id)
    screen, _ = claims_coverage_screen(security, fund, at, documents)
    assert screen["coverage_status"] == "complete"
    assert screen["coverage_observation"]
    persist_claims_evidence(session, candidate, fund, capital, screen)
    session.commit()
    assert original.provenance == old_provenance
    assert (
        session.scalar(
            select(func.count())
            .select_from(EvidenceItem)
            .where(EvidenceItem.evidence_type == "common_equity_bridge")
        )
        == 1
    )
    assert (
        candidate_claims_resolution(
            session,
            candidate,
            fundamental_snapshot=fund,
            capital_structure=capital,
            object_store=store,
        )
        == original_screen["obligation_resolution"]
    )


# This fixture reuses retained full YELP originals and their authenticated source clocks.
from tests.test_claims_evidence_revisions import primary_revision  # noqa: E402, F401, F811


def test_preflight_and_queue_hold_stale_coverage_then_resume_same_approval(
    session, approval_context
):
    from decimal import Decimal

    from quant_research.clock import SimulationClock, use_clock
    from quant_research.services.entry_priority import PaperEntryQueueService
    from quant_research.services.paper_execution import PaperExecutionService
    from tests.paper_execution_support import FakeExecutionClient, FakePortfolioSource, _settings

    approval, intent, _, candidate, fund = approval_context
    settings = _settings()
    client = FakeExecutionClient()
    service = PaperExecutionService(session, settings, client, FakePortfolioSource())
    service.set_control(
        action="enable",
        reason="Coverage mechanism test",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    manifest = fund.metrics["sec_filing_evidence_manifest"]
    now = datetime.fromisoformat(manifest["cutoff"]) + timedelta(hours=2, microseconds=1)
    frozen = deepcopy(approval.source_observation_proofs)
    security = session.get(Security, fund.security_id)
    queue = PaperEntryQueueService(session, settings, client)
    quote = {"trade": {"p": "8.75", "t": now.isoformat()}}
    with use_clock(SimulationClock(now)):
        with pytest.raises(RuntimeError, match="approval_source_observation_unreconciled"):
            service.preflight.load_valid_intent(intent.id)
        blocked = queue._queue_item(
            fifo_rank=1,
            row=(intent, approval, candidate, security),
            raw_quote=quote,
            closes=[Decimal(8)] * 21,
            generated_at=now,
            earnings_calendar=None,
        )
        assert blocked["blocker"] == "approval_source_observation_unreconciled"
        assert persist_filing_coverage(session, fund, _renew(manifest, now), now)
        assert service.preflight.load_valid_intent(intent.id)[0].id == intent.id
        renewed = queue._queue_item(
            fifo_rank=1,
            row=(intent, approval, candidate, security),
            raw_quote=quote,
            closes=[Decimal(8)] * 21,
            generated_at=now,
            earnings_calendar=None,
        )
        assert renewed["blocker"] != "approval_source_observation_unreconciled"
    assert approval.source_observation_proofs == frozen


async def test_equivalent_coverage_renewal_preserves_published_research_and_valuation_ids(session):
    from quant_research.clock import utc_now
    from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
    from tests.test_event_underwriting import _candidate, _event_text, _fundamentals
    from tests.trade_ready_support import _fixture_store, _workflow

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    _fundamentals(session, security)
    day = security.market_data_as_of
    candidate = await _candidate(
        session,
        "coverage-renewal-model",
        _event_text(
            "corporate_action",
            day.strftime("%B %-d, %Y"),
            (day + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    workflow = _workflow(session)
    original = workflow.create_research_snapshot(candidate.id, assumptions)
    fund = session.scalar(
        select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
    )
    manifest = fund.metrics["sec_filing_evidence_manifest"]
    observed = utc_now()
    assert persist_filing_coverage(session, fund, _renew(manifest, observed), observed)
    session.commit()
    repeated = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert repeated == assumptions
    renewed = workflow.create_research_snapshot(candidate.id, repeated)
    assert renewed.id == original.id
    assert renewed.valuation_run_id == original.valuation_run_id


def test_held_case_keeps_historical_authority_after_current_entry_coverage_expires(
    session, approval_context
):
    from decimal import Decimal

    from quant_research.db.models import ResearchCase, RiskProposal
    from quant_research.services.paper_case_checks import build_paper_case_check
    from tests.test_intrinsic_downside_monitoring import _filled_entry

    approval, intent, research, candidate, fund = approval_context
    entry = _filled_entry(session, intent, Decimal("9"))
    manifest = fund.metrics["sec_filing_evidence_manifest"]
    now = datetime.fromisoformat(manifest["cutoff"]) + timedelta(hours=2, microseconds=1)
    args = dict(
        intent=intent,
        approval=approval,
        candidate=candidate,
        research=research,
        risk=session.get(RiskProposal, approval.risk_proposal_id),
        research_case=session.scalar(
            select(ResearchCase).where(ResearchCase.candidate_id == candidate.id)
        ),
        security=session.get(Security, fund.security_id),
        latest_same_security=None,
        portfolio=None,
        position=None,
        position_diagnostics=None,
        now=now,
    )
    frozen = deepcopy(approval.source_observation_proofs)
    held = build_paper_case_check(entry, **args)
    assert held.get("unavailable_reason") != "approval_source_observation_unreconciled"
    assert "evidence_overdue" in held and "falsifiers" in held
    assert build_paper_case_check(entry, **args, position_closed=True)["status"] == "closed"
    assert persist_filing_coverage(session, fund, _renew(manifest, now), now)
    renewed = build_paper_case_check(entry, **args)
    assert renewed.get("unavailable_reason") != "approval_source_observation_unreconciled"
    assert approval.source_observation_proofs == frozen
    approval.source_observation_proofs = frozen | {"receipt_hash": "tampered"}
    try:
        invalid = build_paper_case_check(entry, **args)
        assert invalid["unavailable_reason"] == "approval_source_observation_unreconciled"
    finally:
        approval.source_observation_proofs = frozen


@pytest.mark.parametrize("malformed", [None, {}])
def test_claims_cannot_drop_a_present_observation_receipt(session, primary_revision, malformed):  # noqa: F811
    from quant_research.services.sec_obligation_resolution import persist_claims_evidence

    candidate, fund, capital, screen, _, _ = primary_revision
    with pytest.raises(ValueError, match="coverage observation"):
        persist_claims_evidence(
            session, candidate, fund, capital, screen | {"coverage_observation": malformed}
        )


@pytest.mark.parametrize("renew_clock", [False, True])
def test_current_acquisition_rederives_instead_of_reusing_a_future_base(
    session, coverage, renew_clock
):
    security, fund, manifest, _ = coverage
    future = FundamentalSnapshot(
        security_id=fund.security_id,
        as_of=NOW + timedelta(days=1),
        fiscal_period="future",
        metrics=deepcopy(fund.metrics),
        source_document_ids=deepcopy(fund.source_document_ids),
        calculation_version=fund.calculation_version,
    )
    session.add(future)
    session.commit()
    at = NOW + timedelta(hours=3)
    renewed = _renew(manifest, at) if renew_clock else manifest
    current = writer.persist_fundamentals(
        session, security, {}, at, filing_evidence_manifest=renewed
    )
    assert current.id != future.id and current.as_of == at
    assert not persist_filing_coverage(session, future, _renew(manifest, at), at)
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 0
    with pytest.raises(ValueError, match="future-dated"):
        filing_coverage_observation(future, at)


def test_receipt_cannot_predate_its_base_even_at_a_later_read_cutoff(session, coverage):
    from quant_research.services.filing_coverage import _proof

    _, fund, _, _ = coverage
    base_time = NOW + timedelta(hours=2)
    later_base = FundamentalSnapshot(
        security_id=fund.security_id,
        as_of=base_time,
        fiscal_period="later",
        metrics=deepcopy(fund.metrics),
        source_document_ids=fund.source_document_ids,
        calculation_version=fund.calculation_version,
    )
    session.add(later_base)
    session.flush()
    observed = NOW + timedelta(hours=1)
    row = FilingCoverageObservation(
        security_id=fund.security_id,
        fundamental_snapshot_id=later_base.id,
        as_of=observed,
        proof=_proof(later_base, observed, observed),
    )
    session.add(row)
    session.flush()
    with pytest.raises(ValueError, match="differs from financial authority"):
        filing_coverage_observation(later_base, NOW + timedelta(hours=3))
