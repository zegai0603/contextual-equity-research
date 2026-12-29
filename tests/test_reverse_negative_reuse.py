"""Successful diagnostic reuse never manufactures a candidate or source authority."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import (
    Candidate,
    CapitalStructureSnapshot,
    DetectorRun,
    Document,
    FeatureSnapshot,
    FundamentalSnapshot,
)
from quant_research.domain.enums import DetectorMaturity, DetectorType
from quant_research.services import reverse_expectations_scan as scan
from quant_research.services.detector_scan_context import COMPLETE_NEGATIVE_SCREEN
from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
from tests.test_research_query_scaling import _eligible_security_fixture
from tests.trade_ready_support import _finding

AT = datetime(2026, 10, 13, 11, tzinfo=UTC)


def fixture(session, monkeypatch):
    security, _ = _eligible_security_fixture(session, AT)
    from quant_research.services.universe import capture_security_eligibility

    security.market_cap_as_of = security.liquidity_as_of = security.eligibility_price_as_of = (
        AT - timedelta(hours=15)
    )
    capture_security_eligibility(session, security, captured_at=AT)
    session.commit()
    doc = session.scalar(select(Document))
    fund = FundamentalSnapshot(
        id=uuid4(),
        security_id=security.id,
        as_of=AT,
        fiscal_period="LTM",
        calculation_version=scan.COMPANYFACTS_CALCULATION_VERSION,
        source_document_ids=[str(doc.id)],
        metrics={
            "sec_filing_evidence_manifest": {
                "cutoff": AT.isoformat(),
                "complete": True,
                "documents": [{"document_id": str(doc.id)}],
            }
        },
    )
    capital = CapitalStructureSnapshot(
        id=uuid4(),
        security_id=security.id,
        as_of=AT,
        price=Decimal("10"),
        current_shares=Decimal("100000000"),
        market_cap=Decimal("1000000000"),
        cash=Decimal("100"),
        debt=Decimal("10"),
        other_senior_claims=Decimal("0"),
        enterprise_value=Decimal("999999910"),
        source_document_ids=[str(doc.id)],
        calculation_version="fixture",
    )
    inputs = ReverseExpectationsInputs(
        fund, capital, (Decimal("10"), AT, "bar"), DetectorMaturity.EXPERIMENTAL, {str(doc.id): doc}
    )
    monkeypatch.setattr(scan, "preload_reverse_expectations_inputs", lambda *a, **kw: [inputs])
    calls = []

    def build(_session, _security, at, **kw):
        calls.append(at)
        return _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
            update={
                "as_of": at,
                "research_priority_score": 45,
                "preliminary_valuation": {"status": "source_supported"},
            }
        )

    monkeypatch.setattr(scan, "build_reverse_expectations_finding", build)

    def run(at):
        with use_clock(SimulationClock(at)):
            record = DetectorRun(
                detector_type=DetectorType.REVERSE_EXPECTATIONS,
                detector_version=scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION,
                as_of=at,
                universe_as_of=at,
                input_manifest={},
                status="running",
            )
            session.add(record)
            session.flush()
            found = scan.run_reverse_expectations_scan(session, at, record)
        return found, record

    return security, inputs, calls, run


def test_exact_successful_negative_reuses_thin_snapshot_without_candidate(session, monkeypatch):
    _, _, calls, run = fixture(session, monkeypatch)
    assert run(AT)[0] == []
    _, second = run(AT + timedelta(minutes=1))
    assert len(calls) == 1
    assert second.input_manifest["negative_retry_skip_count"] == 1
    rows = list(session.scalars(select(FeatureSnapshot)))
    assert len(rows) == 1 and rows[0].features == {"screen_cache": COMPLETE_NEGATIVE_SCREEN}
    assert len(str(rows[0].source_timestamps)) < 150
    assert session.scalar(select(Candidate)) is None


def test_supported_source_method_refusal_is_diagnostic_without_candidate_or_cache(
    session, monkeypatch
):
    security, inputs, _, run = fixture(session, monkeypatch)
    finding = _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
        update={
            "research_priority_score": 0,
            "preliminary_valuation": {
                "status": "blocked_nonpositive_normalized_common_earnings",
                "limitation_type": "financial_method",
                "sec_native_parent_sources": {"contract": "sec-native-parent-forecast.v1"},
            },
        }
    )
    monkeypatch.setattr(scan, "build_reverse_expectations_finding", lambda *a, **kw: finding)
    found, record = run(AT)
    assert not found
    assert record.input_manifest["reverse_inputs_unavailable_count"] == 0
    assert record.input_manifest["financial_method_refusal_count"] == 1
    assert record.input_manifest["financial_method_refusals"][0]["fundamental_snapshot_id"] == str(
        inputs.fundamentals.id
    )
    assert session.scalar(select(Candidate)) is None
    assert session.scalar(select(FeatureSnapshot)) is None


@pytest.mark.parametrize(
    "change",
    [
        "amount",
        "source_hash",
        "source_metadata",
        "source_clock",
        "source_name",
        "source_tier",
        "source_type",
        "model_contract",
        "normalized_text",
        "document_id",
        "capital",
        "price",
        "maturity",
        "producer",
        "runtime",
        "freshness",
        "incomplete",
        "next_day",
        "eligibility",
        "adr",
    ],
)
def test_changed_input_never_reuses_successful_negative(session, monkeypatch, change):
    security, inputs, calls, run = fixture(session, monkeypatch)
    run(AT)
    at = AT + timedelta(minutes=1)
    doc = next(iter(inputs.filing_documents_by_id.values()))
    if change == "amount":
        inputs.fundamentals.metrics["cash"] = {"value": "101"}
    elif change == "source_hash":
        doc.sha256 = "1" * 64
    elif change == "source_metadata":
        doc.provider_metadata = doc.provider_metadata | {"proof": "changed"}
    elif change == "source_name":
        doc.source.name = "different_authority"
    elif change == "source_tier":
        from quant_research.domain.enums import EvidenceTier

        doc.source.evidence_tier = next(t for t in EvidenceTier if t != doc.source.evidence_tier)
    elif change == "source_type":
        from quant_research.domain.enums import SourceType

        doc.source.source_type = next(t for t in SourceType if t != doc.source.source_type)
    elif change == "model_contract":
        inputs.fundamentals.metrics["parent_common_earnings"] = {"contract": "changed"}
    elif change == "source_clock":
        doc.retrieved_at = AT + timedelta(seconds=1)
    elif change == "normalized_text":
        doc.normalized_text += " changed"
    elif change == "document_id":
        inputs.filing_documents_by_id[str(uuid4())] = inputs.filing_documents_by_id.pop(str(doc.id))
    elif change == "capital":
        inputs.capital.cash += 1
    elif change == "price":
        object.__setattr__(inputs, "price", (Decimal("11"), AT, "changed"))
    elif change == "maturity":
        object.__setattr__(inputs, "maturity", DetectorMaturity.MATURE)
    elif change == "producer":
        inputs.fundamentals.calculation_version = "old"
    elif change == "runtime":
        monkeypatch.setenv("SOURCE_REVISION", "different")
    elif change == "freshness":
        at = AT + timedelta(hours=2, seconds=1)
    elif change == "incomplete":
        inputs.fundamentals.metrics["sec_filing_evidence_manifest"]["complete"] = False
    elif change == "next_day":
        at = AT + timedelta(days=1)
    elif change == "eligibility":
        from quant_research.services.universe import capture_security_eligibility

        security.market_cap += 1
        capture_security_eligibility(session, security, captured_at=at)
    elif change == "adr":
        security.adr_ratio = Decimal("2")
    # Renewal here only keeps ordinary eligibility valid; the selected source gap is unchanged.
    if change in {"freshness", "next_day"}:
        from quant_research.services.universe import capture_security_eligibility

        security.market_cap_as_of = security.liquidity_as_of = security.eligibility_price_as_of = (
            at - timedelta(hours=15)
        )
        capture_security_eligibility(session, security, captured_at=at)
    _, record = run(at)
    assert record.input_manifest["negative_retry_skip_count"] == 0
    assert len(calls) == 2


@pytest.mark.parametrize(
    "outcome",
    ["none", "unavailable", "unavailable_finding", "error", "out_of_bounds", "invalid_input"],
)
def test_incomplete_first_attempt_remains_retryable_and_can_surface(session, monkeypatch, outcome):
    security, _, calls, run = fixture(session, monkeypatch)

    def missing(*args, **kw):
        if outcome in {"unavailable", "unavailable_finding"}:
            kw["unavailable_input_reasons"].append(
                "parent_earnings_original_source_unavailable:missing"
            )
        if outcome == "unavailable_finding":
            return _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
                update={
                    "research_priority_score": 45,
                    "preliminary_valuation": {"status": "source_supported"},
                }
            )
        if outcome == "error":
            raise RuntimeError("source transport")
        if outcome == "out_of_bounds":
            raise scan.ReverseDCFOutOfBoundsError("outside")
        if outcome == "invalid_input":
            raise ValueError("capex requires available source-linked USD cash dependencies")
        return None

    monkeypatch.setattr(scan, "build_reverse_expectations_finding", missing)
    if outcome == "error":
        with pytest.raises(RuntimeError):
            run(AT)
        session.rollback()
    else:
        _, first = run(AT)
        if outcome == "invalid_input":
            # One issuer's invalid input is recorded for that issuer; the round completes.
            assert first.input_manifest["reverse_inputs_unavailable"] == [
                {
                    "security_id": str(security.id),
                    "reasons": [
                        "reverse_input_invalid: capex requires available source-linked USD "
                        "cash dependencies"
                    ],
                }
            ]
    assert session.scalar(select(FeatureSnapshot)) is None
    monkeypatch.setattr(
        scan,
        "build_reverse_expectations_finding",
        lambda *a, **kw: _finding(security, DetectorMaturity.EXPERIMENTAL),
    )
    found, record = run(AT + timedelta(minutes=1))
    assert len(found) == 1 and record.input_manifest["negative_retry_skip_count"] == 0


@pytest.mark.parametrize(
    "damage",
    [
        "future_as_of",
        "future_created",
        "backdated_created",
        "wrong_marker",
        "wrong_version",
        "malformed_fingerprint",
    ],
)
def test_invalid_cache_row_cannot_suppress_evaluation(session, monkeypatch, damage):
    _, _, calls, run = fixture(session, monkeypatch)
    run(AT)
    old = session.scalar(select(FeatureSnapshot))
    # Use a fresh synthetic record, never mutate append-only source history.
    session.execute(__import__("sqlalchemy").delete(FeatureSnapshot))
    kwargs = dict(
        security_id=old.security_id,
        as_of=AT,
        created_at=AT,
        features=deepcopy(old.features),
        source_timestamps=deepcopy(old.source_timestamps),
        calculation_version=old.calculation_version,
    )
    if damage == "future_as_of":
        kwargs["as_of"] = AT + timedelta(hours=1)
    elif damage == "future_created":
        kwargs["created_at"] = AT + timedelta(hours=1)
    elif damage == "backdated_created":
        kwargs["created_at"] = AT - timedelta(seconds=1)
    elif damage == "wrong_marker":
        kwargs["features"] = {"screen_cache": "other"}
    elif damage == "wrong_version":
        kwargs["calculation_version"] = "other"
    else:
        kwargs["source_timestamps"] = {"negative_input_fingerprint": []}
    session.add(FeatureSnapshot(**kwargs))
    session.commit()
    _, record = run(AT + timedelta(minutes=1))
    assert len(calls) == 2 and record.input_manifest["negative_retry_skip_count"] == 0


def test_unrelated_cohort_documents_do_not_invalidate_issuer_cache(session, monkeypatch):
    from types import SimpleNamespace

    _, inputs, calls, run = fixture(session, monkeypatch)
    sibling = str(uuid4())
    inputs.filing_documents_by_id[sibling] = SimpleNamespace(sha256="unrelated")
    run(AT)
    inputs.filing_documents_by_id[sibling].sha256 = "changed sibling"
    object.__setattr__(
        inputs,
        "filing_documents_by_id",
        dict(reversed(list(inputs.filing_documents_by_id.items()))),
    )
    _, record = run(AT + timedelta(minutes=1))
    assert len(calls) == 1 and record.input_manifest["negative_retry_skip_count"] == 1


@pytest.mark.parametrize("offset", [-12, 14])
def test_cache_day_uses_utc_not_caller_offset(session, monkeypatch, offset):
    from datetime import timezone

    from quant_research.services.detector_scan_context import negative_screen_fingerprints

    security, _, _, run = fixture(session, monkeypatch)
    run(AT)
    cutoff = (AT + timedelta(minutes=1)).astimezone(timezone(timedelta(hours=offset)))
    found = negative_screen_fingerprints(
        session, [security.id], cutoff, scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION
    )
    assert security.id in found
    assert not negative_screen_fingerprints(
        session,
        [security.id],
        cutoff + timedelta(days=1),
        scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION,
    )


def test_existing_reverse_candidate_keeps_ordinary_lifecycle(session, monkeypatch):
    from quant_research.services.research_workflow import ResearchWorkflow

    security, _, calls, run = fixture(session, monkeypatch)
    run(AT)
    with use_clock(SimulationClock(AT)):
        prior = ResearchWorkflow(session).record_finding(
            _finding(security, DetectorMaturity.EXPERIMENTAL)
        )
    _, record = run(AT + timedelta(minutes=1))
    assert len(calls) == 2 and record.input_manifest["negative_retry_skip_count"] == 0
    session.refresh(prior)
    assert prior.status.value == "expired"


@pytest.mark.parametrize("initially_missing", [False, True])
def test_authentic_nok_originals_reuse_diagnostic_and_preserve_funding_hold(
    session, monkeypatch, initially_missing
):
    import json
    from time import monotonic

    from quant_research.db.models import PriceBar, Security
    from quant_research.services.fundamentals import (
        _apply_depositary_receipt,
        build_capital_structure,
    )
    from quant_research.services.universe import capture_security_eligibility
    from tests.share_basis_support import share_basis_metrics
    from tests.test_ifrs_parent_earnings import annual
    from tests.test_ifrs_parent_readback import CUTOFF, source_scope

    session.scalar(select(Security).where(Security.ticker == "TEST")).active_to = datetime(
        2020, 1, 2
    ).date()
    fund, docs, store, security = source_scope(session)
    price_at = CUTOFF - timedelta(hours=15)
    security.last_price = security.eligibility_price = Decimal("5")
    security.market_data_as_of = security.eligibility_price_as_of = price_at
    security.sector = "Technology"
    security.avg_daily_dollar_volume = Decimal("10000000")
    security.liquidity_as_of = price_at
    security.liquidity_feed = "sip"
    security.liquidity_observation_count = 20
    coverage = share_basis_metrics(CUTOFF)["share_actions_coverage"]
    coverage["start"] = "2026-06-01"
    fund.metrics["share_actions_coverage"] = coverage
    with use_clock(SimulationClock(CUTOFF)):
        _apply_depositary_receipt(
            session, security, fund.metrics["depositary_receipt"], [annual()], CUTOFF
        )
        session.flush()
    session.add(fund)
    session.flush()
    ready = CUTOFF + timedelta(seconds=1)
    with use_clock(SimulationClock(ready)):
        capital = build_capital_structure(session, security, fund, ready)
        assert capital is not None
        capture_security_eligibility(session, security, captured_at=ready)
        session.add(
            PriceBar(
                security_id=security.id,
                timestamp=price_at,
                open=Decimal("5"),
                high=Decimal("5"),
                low=Decimal("5"),
                close=Decimal("5"),
                volume=1000000,
                feed="sip",
                delay_seconds=0,
            )
        )
        session.commit()
    reads = []
    missing = initially_missing

    class Store:
        def get_immutable_for_decision(self, key, **kwargs):
            reads.append(key)
            if missing:
                raise FileNotFoundError(key)
            return store.get_immutable_for_decision(key, **kwargs)

    findings = []
    original = scan.build_reverse_expectations_finding

    def build(*args, **kwargs):
        finding = original(*args, **kwargs)
        findings.append(finding)
        return finding

    monkeypatch.setattr(scan, "build_reverse_expectations_finding", build)
    frozen = json.dumps(fund.metrics, sort_keys=True)
    elapsed = []
    if missing:
        with use_clock(SimulationClock(ready)):
            assert scan.run_reverse_expectations_scan(session, ready, object_store=Store()) == []
        assert session.scalar(select(FeatureSnapshot)) is None
        assert reads and findings == [None]
        missing = False
        reads.clear()
        findings.clear()
    for at in (ready, ready + timedelta(minutes=1)):
        started = monotonic()
        with use_clock(SimulationClock(at)):
            assert scan.run_reverse_expectations_scan(session, at, object_store=Store()) == []
        elapsed.append(monotonic() - started)
    assert len(reads) == 5, (
        findings,
        security.market_cap,
        security.market_cap_as_of,
        security.adr_ratio_source,
    )
    assert len(findings) == 1 and findings[0] is not None
    assert findings[0].research_priority_score < 60
    assert "mandatory_funding_terms_unresolved" in {
        b["code"]
        for b in findings[0].preliminary_valuation["common_equity_claims_resolution"]["blockers"]
    }
    assert json.dumps(fund.metrics, sort_keys=True) == frozen
    assert session.scalar(select(Candidate)) is None
    assert len(list(session.scalars(select(FeatureSnapshot)))) == 1
    if not initially_missing:
        # A controlled new issuer filing is outside the still-current manifest inventory.
        original_document = next(iter(docs.values()))
        observed = ready + timedelta(seconds=30)
        new_document = Document(
            source_id=original_document.source_id,
            provider_id="0000924613-26-999999",
            canonical_url="https://www.sec.gov/Archives/edgar/data/924613/new-filing.htm",
            title="Controlled new issuer filing",
            content_type="text/html",
            object_key="controlled/new-filing",
            sha256="a" * 64,
            normalized_text="New financial filing outside the selected manifest",
            normalized_text_sha256="b" * 64,
            provider_metadata={"issuer_cik": security.cik, "form": "6-K"},
            simhash=0,
            market_session="regular",
            published_at=observed,
            effective_at=observed,
            first_seen_at=observed,
            retrieved_at=observed,
        )
        session.add(new_document)
        session.flush()
        as_of = ready + timedelta(minutes=2)
        with use_clock(SimulationClock(as_of)):
            assert scan.run_reverse_expectations_scan(session, as_of, object_store=Store()) == []
        assert len(findings) == 1 and len(reads) == 5
        inputs = scan.preload_reverse_expectations_inputs(session, [(security, as_of)])[0]
        reasons = []
        forced = original(
            session,
            security,
            as_of,
            inputs=inputs,
            unavailable_input_reasons=reasons,
            object_store=Store(),
        )
        assert not reasons and forced is not None
        assert forced.preliminary_valuation["status"] == findings[0].preliminary_valuation["status"]
        assert forced.research_priority_score == findings[0].research_priority_score
        assert forced.missing_core_evidence == findings[0].missing_core_evidence
        prior = scan._negative_screen_fingerprint("same", inputs, as_of)
        successor = deepcopy(inputs.fundamentals.metrics)
        successor["sec_filing_evidence_manifest"]["documents"].append(
            {"document_id": str(new_document.id), "accession": new_document.provider_id}
        )
        inputs.fundamentals.metrics = successor
        inputs.filing_documents_by_id[str(new_document.id)] = new_document
        assert scan._negative_screen_fingerprint("same", inputs, as_of) != prior
        inputs.fundamentals.metrics = json.loads(frozen)
    print(
        json.dumps(
            {
                "authentic_nok_scan_seconds": elapsed,
                "original_reads": len(reads),
                "financial_authority_unchanged": True,
            }
        )
    )


@pytest.mark.parametrize("manifest", [None, [], "bad", {}])
def test_malformed_manifest_disables_reuse_without_changing_reader(session, monkeypatch, manifest):
    _, inputs, _, _ = fixture(session, monkeypatch)
    inputs.fundamentals.metrics["sec_filing_evidence_manifest"] = manifest
    assert scan._negative_screen_fingerprint("input", inputs, AT) is None
    assert session.scalar(select(FeatureSnapshot)) is None


def test_absent_manifest_is_not_cacheable(session, monkeypatch):
    _, inputs, _, _ = fixture(session, monkeypatch)
    inputs.fundamentals.metrics.clear()
    assert scan._negative_screen_fingerprint("input", inputs, AT) is None
