"""Inventory renewal is not financial-source authentication or an alternative writer."""

import sys
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from quant_research.adapters.sec import issuer_filing_manifest
from quant_research.db.models import (
    Document,
    FilingCoverageObservation,
    FundamentalSnapshot,
    Security,
)
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.services.filing_coverage import persist_filing_coverage
from quant_research.services.filing_inventory_renewal import unchanged_filing_inventory
from quant_research.services.sec_filing_evidence import persist_issuer_filing_manifest
from quant_research.storage import MemoryObjectStore
from tests.share_basis_support import share_basis_metrics
from tests.test_fundamental_manifest_recovery import refresh as refresh
from tests.test_sec_filing_evidence import _clock_headers


@pytest.fixture
def inventory_clock(monkeypatch):
    from quant_research.clock import SimulationClock, use_clock

    actual = datetime.now(UTC)
    # Noon keeps fixture offsets inside one UTC date, but never in the future:
    # production code reads the real clock and rejects future observations.
    observed = actual.replace(hour=min(actual.hour, 12), minute=0, second=0, microsecond=0)
    offset = actual - observed

    class FixtureDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) - offset

    monkeypatch.setattr(sys.modules[__name__], "datetime", FixtureDatetime)
    with use_clock(SimulationClock(observed)):
        yield


@pytest.fixture
def inventory(session, inventory_clock):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    at = datetime.now(UTC).replace(microsecond=0)
    security.eligibility_price_as_of = at
    accession = "0000123456-26-000001"
    accepted = at - timedelta(days=10)
    submissions = {
        "cik": security.cik,
        "filings": {
            "recent": {
                "accessionNumber": [accession],
                "form": ["10-Q"],
                "acceptanceDateTime": [accepted.isoformat()],
                "primaryDocument": ["quarterly.htm"],
                "filingDate": [accepted.date().isoformat()],
                "reportDate": ["2026-06-30"],
                "items": [""],
            }
        },
    }
    manifest = issuer_filing_manifest(submissions, security.cik, at)
    raw = RawDocument(
        provider_id=accession,
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=(
            "https://www.sec.gov/Archives/edgar/data/123456/"
            f"{accession.replace('-', '')}/quarterly.htm"
        ),
        title="Controlled quarterly source",
        content_type="text/html",
        raw_bytes=(
            b"<html><p>For the quarterly period ended June 30, 2026</p>"
            b"<p>Controlled test source.</p></html>"
        ),
        published_at=accepted,
        effective_at=accepted,
        first_seen_at=at,
        retrieved_at=at,
        provider_metadata={
            "authenticated_origin": "https://www.sec.gov",
            "issuer_cik": security.cik,
            "accession": accession,
            "form": "10-Q",
            "primary_document": "quarterly.htm",
            "primary_document_resolved": True,
            "header_accepted_at": accepted.isoformat(),
        },
    )
    store = MemoryObjectStore()
    receipt = persist_issuer_filing_manifest(
        session,
        store,
        security,
        manifest,
        {accession: raw},
        clock_headers=_clock_headers(security, manifest, at),
    )
    assert receipt["complete"]
    metrics = share_basis_metrics(at)
    action = metrics["share_actions_coverage"]
    action.update(
        source_reference=(
            f"alpaca_corporate_actions/aa/{'a' * 64}-{action['start']}:{action['end']}"
        ),
        coverage_scope="complete_provider_pagination_snapshot",
        query_date_basis="provider_process_date",
    )
    from quant_research.processing.share_basis import reconcile_share_basis

    metrics["share_basis"] = reconcile_share_basis(
        metrics["current_shares"], action, price_as_of=at, as_of=at
    )
    assert metrics["share_basis"]["status"] == "ok"
    metrics["sec_filing_evidence_manifest"] = receipt
    at = datetime.now(UTC)
    fund = FundamentalSnapshot(
        security_id=security.id,
        as_of=at,
        metrics=metrics,
        source_document_ids=[f"companyfacts_sha256:{sha256(b'{}').hexdigest()}"],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        fiscal_period="latest_available",
    )
    session.add(fund)
    session.flush()
    calls = []
    original = store.get_immutable_for_decision

    def read(key, **kwargs):
        calls.append(key)
        return original(key, **kwargs)

    store.get_immutable_for_decision = read
    return SimpleNamespace(
        security=security,
        fund=fund,
        submissions=submissions,
        store=store,
        at=at,
        action=action,
        calls=calls,
        raw=raw,
    )


def renew(session, case, **kwargs):
    result = unchanged_filing_inventory(
        session,
        case.store,
        case.security,
        case.fund,
        {},
        case.submissions,
        case.action,
        kwargs.pop("cutoff", case.at + timedelta(hours=1)),
        **kwargs,
    )
    return result[0] if result is not None else None


def test_exact_inventory_reuses_base_and_only_existing_thin_authority(session, inventory):
    old = deepcopy(inventory.fund.metrics)
    result = renew(session, inventory)
    assert result is not None
    assert len(inventory.calls) == 1
    assert persist_filing_coverage(
        session, inventory.fund, result, inventory.at + timedelta(hours=1)
    )
    session.flush()
    assert inventory.fund.metrics == old
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 1
    assert {
        k: v
        for k, v in old["sec_filing_evidence_manifest"].items()
        if k not in {"cutoff", "manifest_hash"}
    } == {k: v for k, v in result.items() if k not in {"cutoff", "manifest_hash"}}


@pytest.mark.parametrize("requires_review", [False, True])
def test_new_liability_interpretation_is_checked_after_authenticated_body_read(
    session, inventory, monkeypatch, requires_review
):
    calls = []

    def review(facts, metrics, raw, cutoff):
        assert inventory.calls
        assert raw.raw_bytes == inventory.raw.raw_bytes
        assert raw.provider_id == inventory.raw.provider_id
        assert metrics == inventory.fund.metrics
        assert cutoff == inventory.at + timedelta(hours=1)
        calls.append(raw)
        return requires_review

    monkeypatch.setattr(
        "quant_research.services.filing_inventory_renewal.primary_liability_subtotal_review_required",
        review,
    )
    assert (renew(session, inventory) is None) is requires_review
    assert len(calls) == 1


@pytest.mark.parametrize("currency", [None, "GBP", "CAD"])
def test_native_currency_external_requirement_takes_ordinary_writer_path(
    session, inventory, monkeypatch, currency
):
    calls = []

    def currency_from_original(issuer, cutoff, originals):
        assert inventory.calls
        assert originals[0].raw_bytes == inventory.raw.raw_bytes
        calls.append(originals[0].provider_id)
        return currency

    monkeypatch.setattr(
        "quant_research.processing.sec_native_parent.sec_native_currency", currency_from_original
    )
    assert (renew(session, inventory) is None) is (currency is not None)
    assert calls == [inventory.raw.provider_id]


@pytest.mark.parametrize(
    "change",
    [
        "companyfacts",
        "version",
        "future",
        "yesterday",
        "price",
        "action",
        "action_future",
        "incomplete",
        "hash",
        "new_filing",
        "api_clock",
        "filename",
        "source_tier",
        "text",
        "normalization",
        "missing_object",
        "missing_header",
        "probe_failure",
        "expired",
        "component",
        "external",
        "null_manifest",
    ],
)
def test_changed_or_unavailable_source_takes_existing_full_path(session, inventory, change):
    case = inventory
    if change == "companyfacts":
        case.fund.source_document_ids = []
    elif change == "version":
        case.fund.calculation_version = "old"
    elif change == "future":
        case.fund.as_of = case.at + timedelta(hours=2)
    elif change == "yesterday":
        case.fund.as_of = case.at - timedelta(days=1)
    elif change == "price":
        case.security.eligibility_price_as_of = case.at + timedelta(minutes=1)
    elif change == "action":
        case.action = case.action | {"end": (case.at.date() + timedelta(days=1)).isoformat()}
    elif change == "action_future":
        case.action = case.action | {"observed_at": (case.at + timedelta(hours=2)).isoformat()}
    elif change in {"incomplete", "hash", "component"}:
        key, value = {
            "incomplete": ("complete", False),
            "hash": ("manifest_hash", "bad"),
            "component": ("component_accessions", ["x"]),
        }[change]
        case.fund.metrics = case.fund.metrics | {
            "sec_filing_evidence_manifest": case.fund.metrics["sec_filing_evidence_manifest"]
            | {key: value}
        }
    elif change == "new_filing":
        r = case.submissions["filings"]["recent"]
        for v in list(r.values()):
            v.append(v[0])
        r["accessionNumber"][-1] = "0000123456-26-000002"
        r["form"][-1] = "8-K"
    elif change == "api_clock":
        case.submissions["filings"]["recent"]["acceptanceDateTime"][0] = (
            case.at - timedelta(days=9)
        ).isoformat()
    elif change == "filename":
        case.submissions["filings"]["recent"]["primaryDocument"][0] = "new.htm"
    elif change in {"source_tier", "text", "normalization", "expired"}:
        d = session.scalar(select(Document))
        if change == "source_tier":
            d.source.evidence_tier = EvidenceTier.REPUTABLE_NEWS
        elif change == "text":
            d.normalized_text += " changed"
        elif change == "normalization":
            d.provider_metadata = {}
        else:
            d.provider_metadata = d.provider_metadata | {
                "raw_retention_expired_at": case.at.isoformat()
            }
    elif change == "missing_object":
        case.store.objects.pop(next(k for k in case.store.objects if k.startswith("sec_edgar/")))
    elif change == "missing_header":
        case.store.objects.pop(
            next(k for k in case.store.objects if k.startswith("sec_index_header/"))
        )
    elif change == "probe_failure":
        case.store.probe_immutable_objects = lambda *a, **kw: False
    elif change == "external":
        case.security.cik = "0000924613"
    elif change == "null_manifest":
        case.fund.metrics = case.fund.metrics | {"sec_filing_evidence_manifest": None}
    assert renew(session, case) is None
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 0


def test_available_metadata_does_not_replace_original_byte_checks(session, inventory):
    # HEAD cannot diagnose bitrot behind unchanged metadata; mandatory financial readers do.
    key = next(k for k in inventory.store.objects if k.startswith("sec_edgar/"))
    inventory.store.objects[key] = b"corrupt"
    assert renew(session, inventory) is None  # selected periodic is always read as well


@pytest.mark.parametrize(
    "field",
    [
        "security_type",
        "adr_ratio",
        "adr_ratio_source",
        "depositary_receipt",
        "supplements_null",
        "supplements_list",
        "primary_clock",
        "primary_metadata",
        "missing_identity",
        "missing_clock_filename",
    ],
)
def test_listing_and_frozen_identity_changes_require_full_writer(session, inventory, field):
    from decimal import Decimal

    case = inventory
    if field == "security_type":
        case.security.security_type = "adr"
    elif field == "adr_ratio":
        case.security.adr_ratio = Decimal("1")
    elif field == "adr_ratio_source":
        case.security.adr_ratio_source = "changed"
    elif field == "depositary_receipt":
        case.fund.metrics = case.fund.metrics | {"depositary_receipt": {"status": "supported"}}
    elif field.startswith("supplements_"):
        case.fund.metrics = case.fund.metrics | {
            "supplementary_source_documents": None if field.endswith("null") else []
        }
    elif field in {"primary_clock", "primary_metadata"}:
        d = session.scalar(select(Document))
        if field == "primary_clock":
            d.retrieved_at += timedelta(seconds=1)
        else:
            d.provider_metadata = d.provider_metadata | {"changed_authority": "different"}
    else:
        from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

        m = deepcopy(case.fund.metrics["sec_filing_evidence_manifest"])
        if field == "missing_identity":
            m["documents"][0].pop("document_identity_sha256")
        else:
            next(iter(m["clock_sources"].values())).pop("primary_document")
        m["manifest_hash"] = issuer_filing_manifest_hash(m)
        case.fund.metrics = case.fund.metrics | {"sec_filing_evidence_manifest": m}
    assert renew(session, case) is None


def test_regular_refresh_uses_renewal_without_financial_normalization(
    session, refresh, inventory, monkeypatch
):
    from quant_research.orchestration import fundamental_assets as assets

    case = inventory
    # The asset uses datetime.now directly; share the progressing fixture clock.
    monkeypatch.setattr(assets, "datetime", datetime)

    async def submissions(*args):
        return case.submissions

    async def actions(*args, **kwargs):
        return case.action, {}

    monkeypatch.setattr(assets.SecCompanyFactsSource, "get_submissions", submissions)
    monkeypatch.setattr(assets, "ensure_infrastructure", lambda: case.store)
    monkeypatch.setattr(assets, "fetch_share_action_coverage", actions)
    monkeypatch.setattr(
        assets, "retained_share_action_coverage", lambda *a, **kw: (case.action, {})
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("unchanged sources must not run financial normalization")

    monkeypatch.setattr(assets, "persist_fundamentals", forbidden)
    result = refresh.run(
        bounded=True, tags={"contextual/retry_fundamental_security_ids": str(case.security.id)}
    )
    assert result["facts"] == 1 and result["unchanged_filing_inventory_renewals"] == 1, result
    assert not result["retry_security_ids"]
    assert result["source_fetch_failures"] == 0
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 1


def test_legacy_receipt_remains_valid_but_needs_one_ordinary_writer(session, inventory):
    from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

    case = inventory
    legacy = deepcopy(case.fund.metrics["sec_filing_evidence_manifest"])
    for entry in legacy["documents"]:
        entry.pop("document_identity_sha256")
    for entry in legacy["clock_sources"].values():
        entry.pop("primary_document")
    legacy["manifest_hash"] = issuer_filing_manifest_hash(legacy)
    saved = case.fund.metrics
    case.fund.metrics = saved | {"sec_filing_evidence_manifest": legacy}
    assert renew(session, case) is None
    # Existing financial reader accepts the unchanged original; only optimization misses.
    from quant_research.services.sec_filing_evidence import manifest_entry_authentication_failure

    entry = legacy["documents"][0]
    d = session.scalar(select(Document))
    assert (
        manifest_entry_authentication_failure(
            entry,
            d,
            accession=entry["accession"],
            form=entry["form"],
            primary_document=entry["primary_document"],
            issuer_cik=case.security.cik,
            accepted_at=datetime.fromisoformat(entry["accepted_at"]),
        )
        is None
    )
    case.fund.metrics = saved
    assert renew(session, case) is not None


@pytest.mark.parametrize(
    "mode, expected_fast",
    [
        ("uncertain", True),
        ("verified", False),
        ("identity", False),
        ("future_observation", False),
        ("unavailable", False),
        ("budget", False),
        ("next_utc_day", False),
    ],
)
def test_optional_source_is_freshly_rechecked_before_renewal(
    session, refresh, inventory, monkeypatch, mode, expected_fast
):
    from quant_research.orchestration import fundamental_assets as assets
    from quant_research.services.sec_event_terms import associated_earnings_filing
    from tests.test_associated_earnings_source import sources

    case = inventory
    submissions, event, periodic, _ = sources()
    case.security.name, case.security.cik = "YELP INC", "0001345016"
    filing, selection = associated_earnings_filing(
        submissions, case.security.cik, datetime.now(UTC), periodic
    )
    assert filing is not None
    if mode != "verified":
        changed = event.raw_bytes.replace(b"June&#160;30, 2026", b"an undisclosed period")
        assert changed != event.raw_bytes
        event = event.model_copy(update={"raw_bytes": changed})
    if mode == "identity":
        event = event.model_copy(
            update={"provider_metadata": event.provider_metadata | {"issuer_cik": "1"}}
        )
    if mode == "future_observation":
        event = event.model_copy(update={"retrieved_at": datetime.now(UTC) + timedelta(days=1)})
    requested = []

    async def current_submissions(*args):
        return submissions

    async def acquire(*args):
        requested.append(filing.accession)
        if mode == "unavailable":
            raise TimeoutError("current optional original unavailable")
        if mode == "budget":
            monotonic = assets.monotonic
            monkeypatch.setattr(assets, "monotonic", lambda: monotonic() + 31)
        if mode == "next_utc_day":

            class NextDay(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime.now(tz) + timedelta(days=1)

            monkeypatch.setattr(assets, "datetime", NextDay)
        return event

    async def actions(*args, **kwargs):
        return case.action, {}

    # The shared inventory helper has independent full source tests above. Here the
    # actual association reader decides whether the asynchronous caller may renew.
    def prospective(*args, **kwargs):
        from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

        manifest = case.fund.metrics["sec_filing_evidence_manifest"] | {
            "cutoff": datetime.now(UTC).isoformat()
        }
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
        return manifest, periodic, filing, selection

    monkeypatch.setattr(assets, "unchanged_filing_inventory", prospective)
    monkeypatch.setattr(assets.SecCompanyFactsSource, "get_submissions", current_submissions)
    monkeypatch.setattr(assets.SecCompanyFactsSource, "get_indexed_filing", acquire, raising=False)
    monkeypatch.setattr(assets, "ensure_infrastructure", lambda: case.store)
    monkeypatch.setattr(assets, "fetch_share_action_coverage", actions)
    monkeypatch.setattr(
        assets, "retained_share_action_coverage", lambda *a, **kw: (case.action, {})
    )
    result = refresh.run(
        bounded=True, tags={"contextual/retry_fundamental_security_ids": str(case.security.id)}
    )
    assert requested
    assert result["unchanged_filing_inventory_renewals"] == int(expected_fast)
    if expected_fast:
        receipt = result["associated_earnings_discovery_samples"][0]
        assert receipt["reason"] == "announcement_current_report_period_unresolved"
        assert receipt["event_sha256"] == sha256(event.raw_bytes).hexdigest()
        for key in ("published_at", "first_seen_at", "retrieved_at"):
            assert receipt[key] == getattr(event, key).isoformat()
        assert not refresh.persisted_manifests
    else:
        assert refresh.persisted_manifests  # Existing writer retains fresh/changed evidence.


def test_legacy_manifest_slow_writer_enrolls_identity_then_allows_thin_renewal(session, inventory):
    from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

    case = inventory
    legacy = deepcopy(case.fund.metrics["sec_filing_evidence_manifest"])
    for entry in legacy["documents"]:
        entry.pop("document_identity_sha256")
    for entry in legacy["clock_sources"].values():
        entry.pop("primary_document")
    legacy["manifest_hash"] = issuer_filing_manifest_hash(legacy)
    from sqlalchemy.orm.attributes import set_committed_value

    set_committed_value(
        case.fund, "metrics", case.fund.metrics | {"sec_filing_evidence_manifest": legacy}
    )
    assert renew(session, case) is None
    manifest = issuer_filing_manifest(case.submissions, case.security.cik, case.at)
    receipt = persist_issuer_filing_manifest(
        session,
        case.store,
        case.security,
        manifest,
        {case.raw.provider_id: case.raw},
        clock_headers=_clock_headers(case.security, manifest, case.at),
    )
    assert receipt["complete"]
    assert receipt["documents"][0]["document_identity_sha256"]
    successor = FundamentalSnapshot(
        security_id=case.security.id,
        as_of=datetime.now(UTC),
        metrics=case.fund.metrics | {"sec_filing_evidence_manifest": receipt},
        source_document_ids=case.fund.source_document_ids,
        calculation_version=case.fund.calculation_version,
        fiscal_period="latest_available",
    )
    session.add(successor)
    session.flush()
    case.fund = successor
    result = renew(session, case)
    assert result is not None
    assert persist_filing_coverage(session, successor, result, case.at + timedelta(hours=1))
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 2


def test_excluded_clock_candidate_filename_change_takes_full_path(session, inventory):
    from dataclasses import replace

    from sqlalchemy.orm.attributes import set_committed_value

    case = inventory
    accession = "0000123456-26-000009"
    recent = case.submissions["filings"]["recent"]
    api_at = case.raw.published_at + timedelta(minutes=1)
    for key, value in {
        "accessionNumber": accession,
        "form": "8-K",
        "primaryDocument": "older.htm",
        "acceptanceDateTime": api_at.isoformat(),
        "filingDate": api_at.date().isoformat(),
        "reportDate": "2026-06-30",
        "items": "",
    }.items():
        recent[key].append(value)
    # The original header puts this clock candidate before the current report window.
    accepted = case.raw.published_at - timedelta(days=1)
    manifest = issuer_filing_manifest(
        case.submissions,
        case.security.cik,
        case.at,
        acceptance_overrides={accession: accepted},
        public_availability_overrides={accession: accepted},
    )
    assert accession in {f.accession for f in manifest.clock_candidates}
    assert accession not in {f.accession for f in manifest.filings}
    all_headers = replace(manifest, filings=manifest.clock_candidates)
    receipt = persist_issuer_filing_manifest(
        session,
        case.store,
        case.security,
        manifest,
        {case.raw.provider_id: case.raw},
        clock_headers=_clock_headers(case.security, all_headers, case.at),
    )
    assert receipt["complete"], receipt["incomplete_reason"]
    set_committed_value(
        case.fund, "metrics", case.fund.metrics | {"sec_filing_evidence_manifest": receipt}
    )
    assert renew(session, case) is not None
    recent["primaryDocument"][-1] = "renamed.htm"
    assert renew(session, case) is None
