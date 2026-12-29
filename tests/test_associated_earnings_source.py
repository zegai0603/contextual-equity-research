"""Authentic SEC originals and adverse current-report source association controls."""

import gzip
import json
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.domain.source_schemas import RawDocument
from quant_research.services.sec_event_terms import (
    associated_earnings_filing,
    associated_earnings_source,
)
from tests.test_capital_balance_sheet_reconciliation import current
from tests.test_fundamental_manifest_recovery import refresh as refresh


def sources():
    packet = json.loads(
        gzip.decompress(
            (Path(__file__).parent / "fixtures/sec/associated-current-report.json.gz").read_bytes()
        )
    )
    text = packet["submissions_raw_text"]
    assert sha256(text.encode()).hexdigest() == packet["submissions_sha256"]
    event = packet["event"]
    event["raw_bytes"] = event.pop("raw_text").encode()
    assert sha256(event["raw_bytes"]).hexdigest() == event.pop("raw_sha256")
    return (
        json.loads(text),
        RawDocument.model_validate(event),
        current("YELP"),
        datetime.fromisoformat(packet["cutoff"]),
    )


def select_and_bind(submissions, event, periodic, cutoff):
    filing, receipt = associated_earnings_filing(submissions, "0001345016", cutoff, periodic)
    assert filing is not None, receipt
    return associated_earnings_source(event, periodic, "YELP INC", "0001345016", cutoff, receipt)


def test_authentic_current_report_discovers_preceding_earnings_original():
    submissions, event, periodic, cutoff = sources()
    receipt = select_and_bind(submissions, event, periodic, cutoff)
    assert receipt["status"] == "verified"
    assert receipt["event_accession"] == "0001345016-26-000059"
    assert receipt["period_end"] == "2026-06-30"
    assert receipt["event_sha256"] == sha256(event.raw_bytes).hexdigest()
    for key in ("published_at", "first_seen_at", "retrieved_at"):
        assert receipt[key] == getattr(event, key).isoformat()
    suffixed = event.model_copy(update={"provider_id": event.provider_id + ":complete-submission"})
    assert select_and_bind(submissions, suffixed, periodic, cutoff) == receipt


@pytest.mark.parametrize(
    "defect",
    [
        "issuer",
        "items",
        "form",
        "wrong_period",
        "missing_period",
        "future",
        "arrays",
        "duplicate_date",
        "later_amendment",
        "recent_type",
        "acceptance_type",
        "cover_date",
    ],
)
def test_unresolved_source_selection_stays_optional_and_explicit(defect):
    submissions, event, periodic, cutoff = sources()
    recent = submissions["filings"]["recent"]
    i = recent["accessionNumber"].index(event.provider_id)
    j = recent["accessionNumber"].index(periodic.provider_id)
    if defect == "issuer":
        submissions["cik"] = "0000000001"
    elif defect in {"items", "form"}:
        recent[defect][i] = "9.01" if defect == "items" else "10-Q"
    elif defect in {"wrong_period", "missing_period"}:
        recent["reportDate"][j] = "2026-03-31" if defect == "wrong_period" else ""
    elif defect == "future":
        recent["acceptanceDateTime"][i] = (cutoff + timedelta(days=1)).isoformat()
    elif defect == "arrays":
        recent["items"].pop()
    elif defect in {"duplicate_date", "later_amendment"}:
        for key in recent:
            recent[key].append(deepcopy(recent[key][i]))
        recent["accessionNumber"][-1] = "0001345016-26-999999"
        if defect == "later_amendment":
            recent["form"][-1] = "8-K/A"
            recent["filingDate"][-1] = "2026-08-10"
            recent["acceptanceDateTime"][-1] = "2026-08-10T20:00:00Z"
    elif defect == "recent_type":
        submissions["filings"]["recent"] = []
    elif defect == "acceptance_type":
        recent["acceptanceDateTime"][i] = 123
    else:
        changed = periodic.raw_bytes.replace(b"June 30,", b"June 99,")
        assert changed != periodic.raw_bytes
        periodic = periodic.model_copy(update={"raw_bytes": changed})
    filing, receipt = associated_earnings_filing(submissions, "0001345016", cutoff, periodic)
    # A preceding older results announcement can be selected, but raw period binding must fail.
    if filing is not None:
        assert filing.accession != event.provider_id
        assert (
            associated_earnings_source(event, periodic, "YELP INC", "0001345016", cutoff, receipt)[
                "status"
            ]
            == "uncertain"
        )
    else:
        assert receipt["status"] in {"uncertain", "not_found"}
        assert receipt["reason"]


@pytest.mark.parametrize(
    "defect",
    [
        "issuer",
        "form",
        "not_complete",
        "public_clock",
        "future_observation",
        "period",
        "primary_binding",
        "malformed_announcement_date",
    ],
)
def test_exact_original_identity_period_and_knowledge_are_required(defect):
    submissions, event, periodic, cutoff = sources()
    _, selection = associated_earnings_filing(submissions, "0001345016", cutoff, periodic)
    if defect in {"issuer", "form", "not_complete"}:
        key, value = {
            "issuer": ("issuer_cik", "0000000001"),
            "form": ("form", "10-Q"),
            "not_complete": ("complete_submission", False),
        }[defect]
        event = event.model_copy(
            update={"provider_metadata": event.provider_metadata | {key: value}}
        )
    elif defect == "public_clock":
        event = event.model_copy(update={"published_at": periodic.published_at + timedelta(days=1)})
    elif defect == "future_observation":
        event = event.model_copy(update={"retrieved_at": cutoff + timedelta(seconds=1)})
    elif defect in {"period", "malformed_announcement_date"}:
        # The primary 8-K paragraph is plain HTML text in the authentic SGML.
        old = b"June&#160;30, 2026"
        new = b"March 31, 2026" if defect == "period" else b"June 99, 2026"
        changed = event.raw_bytes.replace(old, new)
        assert changed != event.raw_bytes
        event = event.model_copy(update={"raw_bytes": changed})
    else:
        selection["periodic_sha256"] = "0" * 64
    assert (
        associated_earnings_source(event, periodic, "YELP INC", "0001345016", cutoff, selection)[
            "status"
        ]
        == "uncertain"
    )


@pytest.mark.parametrize(
    "error", [TimeoutError("optional source timeout"), ValueError("bad original")]
)
def test_optional_acquisition_failure_does_not_fail_financial_refresh(
    session, refresh, monkeypatch, error
):
    from quant_research.adapters.sec import SecIssuerFiling
    from quant_research.orchestration import fundamental_assets
    from quant_research.orchestration.source_assets import pending_fundamental_securities

    # Exercise acquisition error ownership; real identity/period selection is tested above.
    refresh.needs_primary = True
    cutoff = refresh.security.eligibility_price_as_of
    monkeypatch.setattr(
        fundamental_assets,
        "associated_earnings_filing",
        lambda *args: (
            SecIssuerFiling("0001234567-26-000001", "8-K", cutoff, "earnings.htm"),
            {"contract": "current-report-earnings-discovery.v1", "status": "selected"},
        ),
    )

    async def unavailable(self, filing):
        raise error

    monkeypatch.setattr(
        fundamental_assets.SecCompanyFactsSource, "get_indexed_filing", unavailable, raising=False
    )
    result = refresh.run()
    assert result["facts"] == 1
    assert result["associated_earnings_discovery_counts"] == {"unavailable": 1}
    assert result["associated_earnings_discovery_samples"][0]["reason"] == str(error)
    assert refresh.persisted_manifests[-1]["complete"] is True
    assert pending_fundamental_securities(
        session, [refresh.security], today=refresh.today + timedelta(days=1)
    ) == [refresh.security]
    # An already-completed record from the deployed calculation version re-enters on release.
    from sqlalchemy import update

    from quant_research.db.models import FundamentalSnapshot

    # Historical-version fixture setup via SQL, without changing the append-only ORM contract.
    session.execute(update(FundamentalSnapshot).values(calculation_version="sec-companyfacts.v20"))
    session.expire_all()
    assert pending_fundamental_securities(session, [refresh.security], today=refresh.today) == [
        refresh.security
    ]


def chronology_sources(ticker):
    packet = json.loads(
        gzip.decompress(
            (
                Path(__file__).parent / "fixtures/sec/earnings-announcement-chronology.json.gz"
            ).read_bytes()
        )
    )
    row = next(row for row in packet["rows"] if row["ticker"] == ticker)
    for key in ("periodic", "event"):
        source = row[key]
        source["raw_bytes"] = source.pop("raw_text").encode()
        assert sha256(source["raw_bytes"]).hexdigest() == source.pop("raw_sha256")
        row[key] = RawDocument.model_validate(source)
    return row, datetime.fromisoformat(packet["cutoff"])


@pytest.mark.parametrize("ticker,period", [("SSMR", "2026-06-30"), ("PEP", "2026-09-05")])
def test_original_same_day_earnings_after_periodic_report_is_current_evidence(ticker, period):
    row, cutoff = chronology_sources(ticker)
    event, periodic = row["event"], row["periodic"]
    assert periodic.published_at < event.published_at
    assert periodic.published_at.date() == event.published_at.date()
    selection = {
        "status": "selected",
        "periodic_accession": periodic.provider_id,
        "periodic_sha256": sha256(periodic.raw_bytes).hexdigest(),
        "period_end": period,
        "event_accession": event.provider_metadata["accession"],
    }
    receipt = associated_earnings_source(
        event, periodic, row["issuer"], row["cik"], cutoff, selection
    )
    assert receipt["status"] == "verified"
    assert receipt["event_sha256"] == sha256(event.raw_bytes).hexdigest()
    for key in ("published_at", "first_seen_at", "retrieved_at"):
        assert receipt[key] == getattr(event, key).isoformat()


@pytest.mark.parametrize(
    "defect",
    [
        "future",
        "unobserved",
        "wrong_period",
        "alias",
        "foreign_actor",
        "future_release",
        "negated",
        "conflicting_period",
        "weeks_zero",
        "weeks_reversed",
        "weeks_implausible",
    ],
)
def test_passive_original_keeps_issuer_period_and_current_knowledge_guards(defect):
    from quant_research.processing.normalize import normalize_document
    from quant_research.services.sec_event_terms import _earnings_announcement_period

    row, cutoff = chronology_sources("PEP")
    event, periodic = row["event"], row["periodic"]
    selection = {
        "status": "selected",
        "periodic_accession": periodic.provider_id,
        "periodic_sha256": sha256(periodic.raw_bytes).hexdigest(),
        "period_end": "2026-09-05",
        "event_accession": event.provider_metadata["accession"],
    }
    if defect in {"future", "unobserved", "wrong_period"}:
        if defect == "wrong_period":
            selection["period_end"] = "2026-06-30"
        else:
            field = "published_at" if defect == "future" else "retrieved_at"
            event = event.model_copy(update={field: cutoff + timedelta(seconds=1)})
        assert (
            associated_earnings_source(
                event, periodic, row["issuer"], row["cik"], cutoff, selection
            )["status"]
            == "uncertain"
        )
        return
    text = normalize_document(event).text
    changes = {
        "alias": ("reporting PepsiCo’s", "reporting Other’s"),
        "foreign_actor": ("issued by PepsiCo, Inc.", "issued by Other, Inc."),
        "future_release": ("dated October 8, 2026", "dated October 12, 2026"),
        "negated": ("press release issued by", "press release not issued by"),
        "weeks_zero": ("12 and 36 weeks", "0 and 36 weeks"),
        "weeks_reversed": ("12 and 36 weeks", "36 and 12 weeks"),
        "weeks_implausible": ("12 and 36 weeks", "12 and 100 weeks"),
    }
    if defect == "conflicting_period":
        import re

        paragraph = re.search(r"(?m)^Attached as Exhibit[^\n]+", text)[0]
        text = text.replace(
            paragraph, paragraph + "\n" + paragraph.replace("September 5", "June 5")
        )
    else:
        old, new = changes[defect]
        assert old in text
        text = text.replace(old, new)
    assert _earnings_announcement_period(text, row["issuer"], as_of=cutoff.date()) is None
