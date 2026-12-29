"""Eligibility and batch ownership bound discovery memory without hiding evidence holds."""

from datetime import UTC, datetime

import pytest

from quant_research.services import reverse_expectations_scan as scan
from quant_research.services.universe import capture_security_eligibility
from tests.test_research_query_scaling import _eligible_security_fixture


@pytest.mark.parametrize("status", ["policy_ineligible", "data_unavailable"])
def test_unusable_eligibility_never_materializes_financial_documents(session, monkeypatch, status):
    at = datetime(2026, 9, 14, 22, tzinfo=UTC)
    security, _ = _eligible_security_fixture(session, at)
    if status == "policy_ineligible":
        security.market_cap = 100_000_000
    else:
        security.sector = None
    capture_security_eligibility(session, security, captured_at=at)
    session.commit()
    original = scan.preload_reverse_expectations_inputs
    loaded = []

    def capture(db, targets, **kwargs):
        loaded.extend(security.id for security, _ in targets)
        return original(db, targets, **kwargs)

    monkeypatch.setattr(scan, "preload_reverse_expectations_inputs", capture)
    assert scan.run_reverse_expectations_scan(session, at) == []
    assert loaded == []


def test_previous_filing_cohort_is_released_before_next_preload(session, monkeypatch):
    import weakref

    from quant_research.db.models import FundamentalSnapshot
    from tests.test_research_query_scaling import _add_event_graph, _add_security, _add_source

    at = datetime(2026, 9, 14, 22, tzinfo=UTC)
    source = _add_source(session)
    for suffix in (1, 2):
        security = _add_security(session, suffix, observed_at=at)
        _, _, document = _add_event_graph(session, source, security, suffix, at, with_claim=False)
        session.add(
            FundamentalSnapshot(
                security_id=security.id,
                as_of=at,
                fiscal_period="LTM",
                source_document_ids=[str(document.id)],
                calculation_version="cohort-test.v1",
                metrics={
                    "sec_filing_evidence_manifest": {
                        "documents": [{"document_id": str(document.id)}]
                    }
                },
            )
        )
    session.commit()
    original = scan.preload_reverse_expectations_inputs
    previous = []
    observed = []

    def preload(db, targets, **kwargs):
        assert all(reference() is None for reference in previous)
        return original(db, targets, **kwargs)

    def build(_db, security, _at, *, inputs, **_kwargs):
        assert inputs.fundamentals is not None
        assert inputs.filing_documents_by_id
        assert set(inputs.fundamentals.source_document_ids) <= inputs.filing_documents_by_id.keys()
        previous.append(weakref.ref(inputs))
        observed.append(security.id)
        return None

    monkeypatch.setattr(scan, "REVERSE_SCAN_BATCH_SIZE", 1)
    monkeypatch.setattr(scan, "preload_reverse_expectations_inputs", preload)
    monkeypatch.setattr(scan, "build_reverse_expectations_finding", build)
    assert scan.run_reverse_expectations_scan(session, at) == []
    assert len(observed) == 2
    assert all(reference() is None for reference in previous)
