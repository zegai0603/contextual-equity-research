"""Discovery accepts session-scoped coverage only with a proven SEC feed; approval keeps 2h."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from quant_research.db.models import DeadLetter, Document, Source, WorkflowRun
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.filing_coverage import (
    APPROVAL_MAX_AGE_BOUND,
    SESSION_SEC_FEED_BOUND,
    CoverageFreshness,
    StaleFilingCoverageError,
    approval_source_observations,
    authenticate_approval_source_observations,
    discovery_coverage_floor,
    persist_filing_coverage,
)
from quant_research.services.research_recovery import research_filing_coverage_due_ids
from tests.test_current_claim_classification import _inputs
from tests.test_filing_coverage_observations import _renew
from tests.test_filing_coverage_observations import approval_context as approval_context

DISCOVERY = CoverageFreshness.DISCOVERY


@pytest.fixture
def rdvt(session):
    # Authentic complete RDVT inventory; only the observation clock moves in these tests.
    security, fundamentals, _, documents = _inputs()
    # Only the financial authority needs a session; the issuer row is not read.
    session.add(fundamentals)
    session.flush()
    manifest = fundamentals.metrics["sec_filing_evidence_manifest"]
    return security, fundamentals, documents, datetime.fromisoformat(manifest["cutoff"])


def _feed(session, *, start, end, finished=None, status="succeeded"):
    """One hourly SEC poll that read the current-filings feed from ``start`` through ``end``."""
    finished = finished or end + timedelta(minutes=5)
    session.add(
        WorkflowRun(
            workflow_name="hourly_primary_ingestion",
            status="succeeded",
            started_at=finished - timedelta(minutes=3),
            finished_at=finished,
            metrics={
                "source_metrics": [
                    {
                        "source": "sec_edgar",
                        "status": status,
                        "cursor_before": start.isoformat(),
                        "cursor_after": end.isoformat(),
                    }
                ]
            },
        )
    )
    session.flush()


def _filing(session, security, *, published, first_seen, accession="0001720116-26-000009"):
    source = session.scalar(select(Source).where(Source.name == "sec_edgar"))
    if source is None:
        source = Source(
            name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            enabled=True,
        )
        session.add(source)
        session.flush()
    index = (
        f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/"
        f"{accession.replace('-', '')}/{accession}-index.htm"
    )
    session.add(
        Document(
            source_id=source.id,
            provider_id=f"{accession}-index.htm",
            canonical_url=index,
            title="Current report",
            content_type="text/html",
            object_key="fixture/current-report",
            normalized_text="Current report.",
            sha256="b" * 64,
            simhash=1,
            market_session="regular",
            published_at=published,
            first_seen_at=first_seen,
            retrieved_at=first_seen,
            effective_at=published,
            provider_metadata={
                "filing_index_url": index,
                "primary_document_resolved": True,
                "authenticated_origin": "https://www.sec.gov",
                "form": "8-K",
                "entry_id": f"urn:tag:sec.gov,2008:accession-number={accession}",
            },
        )
    )
    session.flush()


def test_session_floor_is_the_close_before_the_latest_completed_session():
    # Thursday after the close: Wednesday's close. Monday after the close: Friday's close.
    assert discovery_coverage_floor(datetime(2026, 10, 8, 20, 41, tzinfo=UTC)) == datetime(
        2026, 10, 7, 20, tzinfo=UTC
    )
    assert discovery_coverage_floor(datetime(2026, 10, 12, 21, tzinfo=UTC)) == datetime(
        2026, 10, 9, 20, tzinfo=UTC
    )
    # Before Thursday's close the latest completed session is Wednesday.
    assert discovery_coverage_floor(datetime(2026, 10, 8, 15, tzinfo=UTC)) == datetime(
        2026, 10, 6, 20, tzinfo=UTC
    )


def test_discovery_accepts_eight_hour_complete_coverage_without_a_newer_filing(session, rdvt):
    security, fundamentals, documents, cutoff = rdvt
    as_of = cutoff + timedelta(hours=8)
    _feed(session, start=cutoff - timedelta(hours=1), end=as_of - timedelta(minutes=45))

    screen, review_required = claims_coverage_screen(
        security, fundamentals, as_of, documents, coverage_rule=DISCOVERY
    )

    assert review_required is False
    assert screen["coverage_status"] == "complete"
    assert screen["coverage_freshness"] == {
        "rule": "discovery",
        "applied_bound": SESSION_SEC_FEED_BOUND,
        "fresh": True,
        "max_age_seconds": 7200,
        "session_floor": discovery_coverage_floor(as_of).isoformat(),
        "sec_feed_through": (as_of - timedelta(minutes=45)).isoformat(),
    }
    # The same inventory is stale for preparation, approval and entry.
    approval, approval_review = claims_coverage_screen(security, fundamentals, as_of, documents)
    assert approval_review is True
    assert approval["coverage_status"] == "incomplete"
    assert approval["coverage_freshness"] == {
        "rule": "approval",
        "applied_bound": APPROVAL_MAX_AGE_BOUND,
        "fresh": False,
        "max_age_seconds": 7200,
        "blocker": "coverage_older_than_approval_bound",
    }
    # Feed rows and filings first seen after the scan clock cannot rewrite its reproduction.
    _filing(
        session,
        security,
        published=as_of - timedelta(minutes=10),
        first_seen=as_of + timedelta(minutes=5),
    )
    _feed(
        session,
        start=as_of - timedelta(minutes=45),
        end=as_of + timedelta(minutes=30),
    )
    reproduced, _ = claims_coverage_screen(
        security, fundamentals, as_of, documents, coverage_rule=DISCOVERY
    )
    assert reproduced == screen


def test_discovery_keeps_two_hour_coverage_without_a_feed_proof(session, rdvt):
    security, fundamentals, documents, cutoff = rdvt
    as_of = cutoff + timedelta(hours=1)
    screen, _ = claims_coverage_screen(
        security, fundamentals, as_of, documents, coverage_rule=DISCOVERY
    )
    assert screen["coverage_status"] == "complete"
    assert screen["coverage_freshness"]["applied_bound"] == APPROVAL_MAX_AGE_BOUND


def test_contiguous_polls_including_a_bounded_backlog_prove_the_feed(session, rdvt):
    security, fundamentals, documents, cutoff = rdvt
    as_of = cutoff + timedelta(hours=8)
    link = cutoff + timedelta(hours=3)
    _feed(session, start=cutoff - timedelta(hours=1), end=link, status="degraded")
    _feed(session, start=link, end=as_of - timedelta(minutes=45))
    screen, _ = claims_coverage_screen(
        security, fundamentals, as_of, documents, coverage_rule=DISCOVERY
    )
    assert screen["coverage_status"] == "complete"
    assert (
        screen["coverage_freshness"]["sec_feed_through"]
        == (as_of - timedelta(minutes=45)).isoformat()
    )


@pytest.mark.parametrize("published_after_cutoff", [timedelta(hours=1), timedelta(hours=7)])
def test_discovery_rejects_a_newer_primary_filing_after_the_cutoff(
    session, rdvt, published_after_cutoff
):
    security, fundamentals, documents, cutoff = rdvt
    as_of = cutoff + timedelta(hours=8)
    _feed(session, start=cutoff - timedelta(hours=1), end=as_of - timedelta(minutes=45))
    published = cutoff + published_after_cutoff
    _filing(session, security, published=published, first_seen=published + timedelta(minutes=5))

    screen, review_required = claims_coverage_screen(
        security, fundamentals, as_of, documents, coverage_rule=DISCOVERY
    )

    assert review_required is True
    assert screen["coverage_status"] == "incomplete"
    assert screen["coverage_freshness"]["fresh"] is False
    assert screen["coverage_freshness"]["blocker"] == "newer_primary_filing_retained"
    assert "incomplete_filing_coverage" in {
        item["code"] for item in screen["obligation_resolution"]["blockers"]
    }


@pytest.mark.parametrize(
    "feed",
    ["missing", "lagging", "gap", "failed", "finished_after_scan", "document_failure"],
)
def test_discovery_rejects_coverage_when_sec_feed_freshness_is_unproven(session, rdvt, feed):
    security, fundamentals, documents, cutoff = rdvt
    as_of = cutoff + timedelta(hours=8)
    through = as_of - timedelta(minutes=45)
    if feed == "lagging":
        _feed(session, start=cutoff - timedelta(hours=1), end=as_of - timedelta(hours=3))
    elif feed == "gap":
        _feed(session, start=cutoff - timedelta(hours=1), end=cutoff + timedelta(hours=2))
        _feed(session, start=cutoff + timedelta(hours=3), end=through)
    elif feed == "failed":
        _feed(session, start=cutoff - timedelta(hours=1), end=through, status="failed")
    elif feed == "finished_after_scan":
        _feed(
            session,
            start=cutoff - timedelta(hours=1),
            end=through,
            finished=as_of + timedelta(minutes=1),
        )
    elif feed == "document_failure":
        _feed(session, start=cutoff - timedelta(hours=1), end=through)
        # A feed disclosure that failed processing may be this issuer's newer filing.
        session.add(
            DeadLetter(
                job_name="hourly_source_ingestion:sec_edgar:document",
                external_id="0001720116-26-000009-index.htm",
                exception_type="ValueError",
                exception_message="malformed disclosure",
                payload={
                    "provider_id": "0001720116-26-000009-index.htm",
                    "canonical_url": (
                        "https://www.sec.gov/Archives/edgar/data/1720116/"
                        "000172011626000009/report.htm"
                    ),
                    "published_at": (cutoff + timedelta(hours=2)).isoformat(),
                },
                created_at=cutoff + timedelta(hours=3),
            )
        )
        session.flush()

    screen, _ = claims_coverage_screen(
        security, fundamentals, as_of, documents, coverage_rule=DISCOVERY
    )

    assert screen["coverage_status"] == "incomplete"
    assert screen["coverage_freshness"]["fresh"] is False
    assert screen["coverage_freshness"]["blocker"] == (
        "sec_feed_document_failure_unresolved"
        if feed == "document_failure"
        else "sec_feed_freshness_unproven"
    )


def test_discovery_rejects_a_cutoff_before_the_session_floor(session, rdvt):
    security, fundamentals, documents, cutoff = rdvt
    # Friday after the close: coverage from Thursday morning predates Thursday's close.
    as_of = datetime(2026, 10, 9, 21, tzinfo=UTC)
    assert cutoff < discovery_coverage_floor(as_of)
    _feed(session, start=cutoff - timedelta(hours=1), end=as_of - timedelta(minutes=45))

    screen, _ = claims_coverage_screen(
        security, fundamentals, as_of, documents, coverage_rule=DISCOVERY
    )

    assert screen["coverage_status"] == "incomplete"
    assert screen["coverage_freshness"]["blocker"] == "coverage_cutoff_before_session_floor"


def test_approval_and_entry_keep_two_hours_and_an_admitted_renewal_restores_them(
    session, approval_context
):
    approval, intent, research, candidate, fund = approval_context
    manifest = fund.metrics["sec_filing_evidence_manifest"]
    late = datetime.fromisoformat(manifest["cutoff"]) + timedelta(hours=8)
    # A proven feed is a discovery input only; it never loosens approval or entry.
    _feed(
        session,
        start=late - timedelta(hours=9),
        end=late - timedelta(minutes=45),
        finished=late - timedelta(minutes=40),
    )

    def approve():
        return approval_source_observations(
            session,
            candidate=candidate,
            research=research,
            risk_id=approval.risk_proposal_id,
            input_hash=approval.input_hash,
            checked_at=late,
        )

    with pytest.raises(StaleFilingCoverageError):
        approve()
    with pytest.raises(ValueError):
        authenticate_approval_source_observations(approval, intent, current_as_of=late)
    # Admitted and held names are renewed hourly; the renewal restores both checks.
    assert candidate.security_id in research_filing_coverage_due_ids(
        session, late, security_ids={candidate.security_id}
    )
    assert persist_filing_coverage(session, fund, _renew(manifest, late), late)
    assert approve()["coverage_observation"]["cutoff"] == late.isoformat()
    authenticate_approval_source_observations(approval, intent, current_as_of=late)
