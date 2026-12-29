"""Explicit incomplete source inventories retain ordinary bounded recovery ownership."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from quant_research.adapters.sec import SecIssuerFilingManifest
from quant_research.db.models import DeadLetter, FundamentalSnapshot, WorkflowRun
from quant_research.orchestration import fundamental_assets
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.services.research_recovery import research_session_from_context
from tests.share_basis_support import share_basis_metrics
from tests.test_fundamental_host_outage import _siblings
from tests.test_fundamental_manifest_recovery import refresh as refresh

MISSING = "required_financial_filing_unavailable:0001690820-20-000052"


def _checkpoint(session, metrics):
    now = datetime.now(UTC)
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=now,
            finished_at=now,
            status="blocked",
            metrics=metrics
            | {
                "research_session": research_session_from_context(object()).isoformat(),
            },
        )
    )
    session.commit()


def _completed(session, security, *, reason=MISSING, complete=False, future=False):
    now = datetime.now(UTC)
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=now + timedelta(days=1) if future else now,
            fiscal_period="Q2",
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
            metrics=share_basis_metrics(now)
            | {
                "sec_filing_evidence_manifest": {
                    "complete": complete,
                    "incomplete_reason": reason,
                    "cutoff": now.isoformat(),
                }
            },
            source_document_ids=["fixture:complete-action-ledger"],
        )
    )
    session.commit()


@pytest.mark.parametrize("reason", [MISSING, "filing_supplementary_size_limit:old;" + MISSING])
def test_current_completed_incomplete_manifest_without_incident_reenters_retry(
    session, refresh, reason
):
    identity = str(refresh.security.id)
    _completed(session, refresh.security, reason=reason)
    _checkpoint(
        session,
        {
            "completed_security_ids": [identity],
            "remaining_security_ids": [],
            "retry_security_ids": [],
            "backlog_remaining": False,
        },
    )
    assert session.scalar(select(DeadLetter)) is None
    result = refresh.run(bounded=True)
    assert refresh.facts_calls == 1
    assert result["completed_security_ids"] == [identity]
    assert result["retry_security_ids"] == []
    assert refresh.persisted_manifests[-1]["complete"] is True


@pytest.mark.parametrize(
    "reason", [MISSING, "filing_public_availability_unresolved:old;" + MISSING]
)
def test_new_incomplete_metadata_has_durable_retry_then_resolves(
    session, refresh, monkeypatch, reason
):
    original = fundamental_assets.issuer_filing_manifest
    monkeypatch.setattr(
        fundamental_assets,
        "issuer_filing_manifest",
        lambda *a, **kw: SecIssuerFilingManifest(
            a[1], datetime.now(UTC), None, None, (), False, reason
        ),
    )
    identity = str(refresh.security.id)
    result = refresh.run(bounded=True)
    assert result["completed_security_ids"] == []
    assert result["retry_security_ids"] == [identity]
    failure = session.scalar(select(DeadLetter))
    assert failure.exception_type == "SecCurrentFilingsError"
    assert failure.exception_message == (
        "incomplete_filing_manifest: " + reason if ";" in reason else reason.replace(":", ": ", 1)
    )
    assert refresh.persisted_manifests[-1]["incomplete_reason"] == reason
    assert failure.resolved_at is None
    _checkpoint(session, result)
    monkeypatch.setattr(fundamental_assets, "issuer_filing_manifest", original)
    result = refresh.run(bounded=True)
    session.refresh(failure)
    assert failure.resolved_at is not None
    assert result["completed_security_ids"] == [identity]
    assert result["retry_security_ids"] == []


@pytest.mark.parametrize(
    "reason",
    [
        "filing_public_availability_unresolved:accession",
        "filing_text_extraction_unavailable:accession",
        "filing_supplementary_size_limit:accession",
    ],
)
def test_known_terminal_source_deferral_is_not_reopened_without_new_authority(
    session, refresh, reason
):
    identity = str(refresh.security.id)
    _completed(session, refresh.security, reason=reason)
    session.add(
        DeadLetter(
            job_name="daily_companyfacts_filing_manifest",
            external_id=identity,
            exception_type="SecCurrentFilingsError",
            exception_message=reason,
            payload={"ticker": refresh.security.ticker},
            attempt_count=1,
        )
    )
    session.commit()
    _checkpoint(
        session,
        {
            "completed_security_ids": [identity],
            "remaining_security_ids": [],
            "retry_security_ids": [],
            "backlog_remaining": False,
        },
    )
    result = refresh.run(bounded=True)
    assert refresh.facts_calls == 0
    assert result["completed_security_ids"] == [identity]


def test_concrete_transport_exception_remains_incident_authority(session, refresh):
    refresh.source_error = TimeoutError("exact transport failure")
    result = refresh.run(bounded=True)
    failure = session.scalar(select(DeadLetter))
    assert failure.exception_type == "TimeoutError"
    assert failure.exception_message == "exact transport failure"
    assert result["retry_security_ids"] == [str(refresh.security.id)]


@pytest.mark.parametrize("scope", ["same", "extra", "malformed", "mixed", "transport", "newer"])
def test_generic_body_gap_inherits_only_its_exact_prior_text_deferral(session, refresh, scope):
    identity = str(refresh.security.id)
    accession = "0001690820-26-000055"
    reason = f"unresolved_filings:{accession}"
    if scope == "extra":
        reason += ",0001690820-26-000009"
    elif scope == "malformed":
        reason += ",invalid-accession"
    elif scope == "mixed":
        reason += ";" + MISSING
    if scope != "newer":
        _completed(session, refresh.security, reason=reason)
    session.add(
        DeadLetter(
            job_name="daily_companyfacts_filing_manifest",
            external_id=identity,
            exception_type="TimeoutError" if scope == "transport" else "SecCurrentFilingsError",
            exception_message=(
                "source timed out"
                if scope == "transport"
                else f"filing_text_extraction_unavailable: {accession}:10-Q:empty_normalized_text"
            ),
            payload={"ticker": refresh.security.ticker},
            attempt_count=1,
        )
    )
    session.commit()
    _checkpoint(
        session,
        {
            "completed_security_ids": [identity],
            "remaining_security_ids": [],
            "retry_security_ids": [],
            "backlog_remaining": False,
        },
    )
    if scope == "newer":
        _completed(session, refresh.security, reason=reason)
    result = refresh.run(bounded=True)
    assert refresh.facts_calls == (0 if scope == "same" else 1)
    assert result["filing_text_extraction_limitations_deferred"] == (1 if scope == "same" else 0)
    assert result["completed_security_ids"] == [identity]


def test_recovered_checkpoint_uses_existing_retry_reservation_and_progresses(session, refresh):
    securities = _siblings(session, refresh.security, 50)
    orphan_ids = [str(s.id) for s in securities[:10]]
    for security in securities[:10]:
        _completed(session, security)
    _checkpoint(
        session,
        {
            "completed_security_ids": orphan_ids,
            "remaining_security_ids": [],
            "retry_security_ids": [],
            "backlog_remaining": False,
        },
    )
    result = refresh.run(bounded=True)
    assert refresh.facts_calls == 40
    assert len(set(result["completed_security_ids"]) & set(orphan_ids)) == 8
    assert len(result["retry_security_ids"]) == 2
    assert len(result["remaining_security_ids"]) == 9
    _checkpoint(session, result)
    result = refresh.run(bounded=True)
    assert len(result["completed_security_ids"]) == 51
    assert result["retry_security_ids"] == result["remaining_security_ids"] == []
