"""Actual YELP source refreshes retain immutable, exact-input claims authorities."""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import (
    CapitalStructureSnapshot,
    Document,
    EvidenceItem,
    FundamentalSnapshot,
    Security,
)
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.fundamentals import build_capital_structure, persist_fundamentals
from quant_research.services.sec_obligation_resolution import (
    candidate_claims_resolution,
    persist_claims_evidence,
)
from quant_research.storage import MemoryObjectStore
from tests.test_capital_balance_sheet_reconciliation import documents, packet
from tests.test_period_repurchase_corroboration import FIXTURE, _setup

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
REFRESH = json.loads(
    (Path(__file__).parent / "fixtures/events/yelp-monitor-actions.json").read_text()
)


def _rows(session, candidate):
    return list(
        session.scalars(
            select(EvidenceItem).where(
                EvidenceItem.candidate_id == candidate.id,
                EvidenceItem.evidence_type == "common_equity_bridge",
            )
        )
    )


def _receipt(item):
    return {column.key: deepcopy(getattr(item, column.key)) for column in item.__table__.columns}


@pytest.fixture
def primary_revision(session):
    security, original, _, candidate, *_ = _setup(session)
    manifest = deepcopy(original.metrics["sec_filing_evidence_manifest"])
    raws = documents("YELP")
    rows = {str(item.id): item for item in session.scalars(select(Document))}
    originals = {item.provider_id: item.raw_bytes for item in raws}
    store = MemoryObjectStore()
    for document in rows.values():
        if document.provider_id in originals:
            store.objects[document.object_key] = originals[document.provider_id]

    def revision(cutoff, coverage):
        fund = persist_fundamentals(
            session,
            security,
            packet("YELP")["facts"],
            cutoff,
            raw_object_key=packet("YELP")["companyfacts_key"],
            filing_evidence_manifest=manifest,
            share_actions_coverage=coverage,
            primary_filing_documents=raws,
        )
        capital = build_capital_structure(session, security, fund, cutoff)
        assert capital is not None
        screen, _ = claims_coverage_screen(security, fund, cutoff, rows)
        assert screen["obligation_resolution"]["status"] == "assumed_reserve"
        assert Decimal(screen["obligation_resolution"]["reserve_amount"]) == 300_062_000
        return fund, capital, screen

    cutoff = datetime.fromisoformat(FIXTURE["as_of"]) + timedelta(seconds=1)
    fund, capital, screen = revision(cutoff, packet("YELP")["share_actions_coverage"])
    persist_claims_evidence(session, candidate, fund, capital, screen)
    session.commit()
    return candidate, fund, capital, screen, store, revision


def test_real_source_refresh_appends_authority_preserves_history_and_retries(
    session, primary_revision
):
    candidate, fund, capital, screen, store, revision = primary_revision
    original = _rows(session, candidate)[0]
    recorded = _receipt(original)
    assert (
        candidate_claims_resolution(session, candidate, object_store=store)
        == screen["obligation_resolution"]
    )
    cutoff = datetime.fromisoformat(REFRESH["retrieved_at"]) + timedelta(seconds=1)
    refreshed, refreshed_capital, refreshed_screen = revision(cutoff, REFRESH["coverage"])
    assert refreshed.id != fund.id
    # Source/action coverage changed, while unchanged capital may correctly be reused.
    with pytest.raises(ValueError, match="stale"):
        candidate_claims_resolution(session, candidate, object_store=store)
    persist_claims_evidence(session, candidate, refreshed, refreshed_capital, refreshed_screen)
    session.commit()
    assert len(_rows(session, candidate)) == 2
    assert (
        candidate_claims_resolution(session, candidate, object_store=store)
        == refreshed_screen["obligation_resolution"]
    )
    assert (
        candidate_claims_resolution(
            session,
            candidate,
            fundamental_snapshot=fund,
            capital_structure=capital,
            object_store=store,
        )
        == screen["obligation_resolution"]
    )
    later = deepcopy(refreshed_screen)
    later["scan_as_of"] = (cutoff + timedelta(seconds=1)).isoformat()
    persist_claims_evidence(session, candidate, refreshed, refreshed_capital, later)
    session.commit()
    assert len(_rows(session, candidate)) == 2
    current = next(item for item in _rows(session, candidate) if item.id != original.id)
    assert current.provenance["common_equity_claims_screen"] == refreshed_screen
    session.refresh(original)
    assert _receipt(original) == recorded


@pytest.mark.parametrize(
    "defect", ["contradictory", "duplicate", "fundamental_issuer", "capital_issuer", "partial_pair"]
)
def test_revision_authority_rejects_ambiguous_or_mismatched_inputs(
    session, primary_revision, defect
):
    candidate, fund, capital, screen, store, _ = primary_revision
    original = _rows(session, candidate)[0]
    recorded = _receipt(original)
    if defect == "contradictory":
        changed = deepcopy(screen)
        changed["obligation_resolution"]["reserve_amount"] = "1"
        with pytest.raises(ValueError, match="contradictory"):
            persist_claims_evidence(session, candidate, fund, capital, changed)
        assert len(_rows(session, candidate)) == 1
    elif defect == "duplicate":
        session.add(EvidenceItem(**{key: value for key, value in recorded.items() if key != "id"}))
        session.flush()
        with pytest.raises(ValueError, match="ambiguous"):
            candidate_claims_resolution(session, candidate, object_store=store)
        with pytest.raises(ValueError, match="ambiguous"):
            persist_claims_evidence(session, candidate, fund, capital, screen)
    else:
        if defect != "partial_pair":
            foreign = session.scalar(select(Security).where(Security.ticker == "TEST"))
            # In-memory corrupt caller input: no database edit of immutable snapshots.
            (fund if defect == "fundamental_issuer" else capital).security_id = foreign.id
        with session.no_autoflush, pytest.raises(ValueError, match="issuer|both financial"):
            candidate_claims_resolution(
                session,
                candidate,
                fundamental_snapshot=fund,
                capital_structure=None if defect == "partial_pair" else capital,
                object_store=store,
            )
        session.expire(fund)
        session.expire(capital)
    session.refresh(original)
    assert _receipt(original) == recorded


def test_default_authority_excludes_future_financial_and_capital_rows(session, primary_revision):
    candidate, fund, capital, screen, store, _ = primary_revision
    now = datetime.fromisoformat(screen["scan_as_of"])
    for model, row in [(FundamentalSnapshot, fund), (CapitalStructureSnapshot, capital)]:
        values = _receipt(row)
        values.pop("id")
        values["as_of"] = now + timedelta(days=1)
        session.add(model(**values))
    session.flush()
    with use_clock(SimulationClock(now)):
        assert (
            candidate_claims_resolution(session, candidate, object_store=store)
            == screen["obligation_resolution"]
        )
