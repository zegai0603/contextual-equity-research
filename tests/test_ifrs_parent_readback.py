"""Actual annual, SEC anchor, issuer release, PDF and ECB connected readback."""

import gzip
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from quant_research.adapters.sec import SecIssuerFiling, SecIssuerFilingManifest
from quant_research.db.models import Document, FundamentalSnapshot, Security
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.services.issuer_financial_evidence import authenticated_ifrs_parent_metrics
from quant_research.services.sec_evidence_resolution import authenticated_parent_earnings_model
from quant_research.services.sec_filing_evidence import (
    persist_issuer_filing_manifest,
    persist_supplementary_filing,
)
from quant_research.storage import MemoryObjectStore
from tests.test_ifrs_parent_earnings import ISSUER, annual
from tests.test_issuer_financial_sources import anchor, originals

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
CUTOFF = datetime(2026, 10, 13, 11, tzinfo=UTC)


def source_scope(session, extra=()):
    security = Security(
        id=uuid4(),
        ticker="NOK",
        name="Nokia Corporation",
        exchange="NYSE",
        cik=ISSUER,
        active_from=annual().published_at.date(),
    )
    session.add(security)
    session.flush()
    store = MemoryObjectStore()
    primary = [annual(), anchor(), *extra]
    filings = tuple(
        SecIssuerFiling(
            raw.provider_id,
            raw.provider_metadata["form"],
            raw.published_at,
            raw.provider_metadata["primary_document"],
        )
        for raw in primary
    )
    manifest = persist_issuer_filing_manifest(
        session,
        store,
        security,
        SecIssuerFilingManifest(
            ISSUER, CUTOFF, primary[0].published_at, primary[0].provider_id, filings, True, None
        ),
        {raw.provider_id: raw for raw in primary},
    )
    supplement = [persist_supplementary_filing(session, store, raw) for raw in originals()]
    facts = json.loads(
        gzip.decompress(
            (
                Path(__file__).parent / "fixtures/ifrs_parent_earnings/companyfacts.json.gz"
            ).read_bytes()
        )
    )
    metrics = normalize_companyfacts(
        facts, CUTOFF, primary_documents=primary, supplementary_documents=supplement
    )
    assert metrics is not None
    metrics["sec_filing_evidence_manifest"] = manifest
    metrics["supplementary_source_documents"] = {
        "contract": "supplementary-financial-sources.v1",
        "documents": [
            {
                "document_id": raw.provider_metadata["supplementary_document_id"],
                "provider_id": raw.provider_id,
                "source_name": raw.source_name,
                "source_type": raw.source_type.value,
                "raw_sha256": sha256(raw.raw_bytes).hexdigest(),
                "canonical_url": str(raw.canonical_url),
                "metadata": raw.provider_metadata,
                **{
                    key: getattr(raw, key).isoformat()
                    for key in ("published_at", "effective_at", "first_seen_at", "retrieved_at")
                },
            }
            for raw in supplement
        ],
    }
    fund = FundamentalSnapshot(
        id=uuid4(),
        security_id=security.id,
        as_of=CUTOFF,
        metrics=metrics,
        fiscal_period="2026-H1",
        period_end=datetime(2026, 6, 30).date(),
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        source_document_ids=[],
    )
    docs = {str(d.id): d for d in session.scalars(select(Document))}
    return fund, docs, store, security


def test_exact_five_originals_reproduce_native_and_listed_forecast(session):
    fund, docs, store, _ = source_scope(session)
    result = authenticated_ifrs_parent_metrics(fund, docs, ISSUER, CUTOFF, object_store=store)
    assert result["current_shares"]["value"] == "5598644598"
    assert Decimal(result["cash"]["value"]) == Decimal("4348000000") * Decimal("1.1181")
    assert result["cash"]["status"] == "derived"
    assert result["ifrs_reported_capital"]["values"]["cash"] == "4348000000"
    model = authenticated_parent_earnings_model(fund, docs, ISSUER, CUTOFF, object_store=store)
    assert model.earnings_bridge.output_metric.currency == "EUR"
    assert model.earnings_bridge.output_metric.value == 51000000
    assert result["ifrs_funding_review"]["status"] == "required"


@pytest.mark.parametrize(
    "damage",
    [
        "pdf_missing",
        "release_missing",
        "fx_missing",
        "fx_value",
        "ratio",
        "shares",
        "cash",
        "native_currency",
        "annual_missing",
        "stale_fx",
        "future_cutoff",
        "metadata_link",
    ],
)
def test_readback_does_not_rebind_source_denominator_or_currency(session, damage):
    fund, docs, store, _ = source_scope(session)
    external = fund.metrics["supplementary_source_documents"]["documents"]
    if damage in {"pdf_missing", "release_missing", "fx_missing"}:
        index = {"release_missing": 0, "pdf_missing": 1, "fx_missing": 2}[damage]
        docs.pop(external[index]["document_id"])
    elif damage == "annual_missing":
        docs.pop(fund.metrics["sec_filing_evidence_manifest"]["documents"][0]["document_id"])
    elif damage == "fx_value":
        fund.metrics["equity_currency_translation"]["rate"] = "2"
    elif damage == "ratio":
        fund.metrics["depositary_receipt"]["ordinary_per_ads"] = "2"
    elif damage == "shares":
        fund.metrics["current_shares"]["value"] = "5598645000"
    elif damage == "cash":
        fund.metrics["cash"]["value"] = "4348000000"
    elif damage == "native_currency":
        fund.metrics["ifrs_reported_capital"]["currency"] = "USD"
    elif damage == "metadata_link":
        doc = docs[external[1]["document_id"]]
        doc.provider_metadata = deepcopy(doc.provider_metadata)
        doc.provider_metadata["linked_release"]["raw_sha256"] = "0" * 64
    cutoff = CUTOFF + timedelta(days=6) if damage == "stale_fx" else CUTOFF
    if damage == "future_cutoff":
        cutoff = CUTOFF - timedelta(days=1)
    with pytest.raises(ValueError):
        authenticated_ifrs_parent_metrics(fund, docs, ISSUER, cutoff, object_store=store)


def test_originals_reach_conditional_research_without_claims_or_currency_waiver(session):
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.domain.enums import DetectorMaturity
    from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
    from quant_research.services.fundamentals import (
        _apply_depositary_receipt,
        build_capital_structure,
        capital_bridge_at_price,
    )
    from quant_research.services.research_valuation import prepare_valuation_contract
    from quant_research.services.research_workflow import ResearchWorkflow
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
    from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding
    from tests.share_basis_support import share_basis_metrics

    fund, docs, store, security = source_scope(session)
    session.info["original_source_store"] = store
    # Isolated quote/action observations exercise the actual writer; no native price claim.
    security.last_price = security.eligibility_price = Decimal("5")
    security.market_data_as_of = security.eligibility_price_as_of = CUTOFF
    security.avg_daily_dollar_volume = Decimal("10000000")
    coverage = share_basis_metrics(CUTOFF)["share_actions_coverage"]
    coverage["start"] = "2026-06-01"
    fund.metrics["share_actions_coverage"] = coverage
    _apply_depositary_receipt(
        session, security, fund.metrics["depositary_receipt"], [annual()], CUTOFF
    )
    session.add(fund)
    session.flush()
    with use_clock(SimulationClock(CUTOFF)):
        capital = build_capital_structure(session, security, fund, CUTOFF)
        assert capital is not None
        assert capital.current_shares == Decimal("5598644598")
        inputs = ReverseExpectationsInputs(
            fund, capital, (security.last_price, CUTOFF, None), DetectorMaturity.MATURE, docs
        )
        reasons = []
        finding = build_reverse_expectations_finding(
            session,
            security,
            CUTOFF,
            inputs=inputs,
            unavailable_input_reasons=reasons,
            object_store=store,
        )
        assert finding is not None, reasons
        assert finding.missing_core_evidence
        assert (
            finding.preliminary_valuation["common_equity_claims_resolution"]["status"] == "blocked"
        )
        candidate = ResearchWorkflow(session, object_store=store).record_finding(finding)
        assumptions = lineage_aware_research_assumptions(
            session, candidate, security, object_store=store
        )
        assert assumptions["underwriting_resolution"]["status"] == "blocked"
        assert "mandatory_funding_terms_unresolved" in {
            item["code"] for item in assumptions["underwriting_resolution"]["blockers"]
        }
        assert assumptions["valuation_role"] == "screen_diagnostic"
        contract, base, downside = prepare_valuation_contract(
            assumptions,
            current_price=security.last_price,
            capital_structure=capital,
            current_capital=capital_bridge_at_price(capital, security.last_price),
            readiness=[],
            fundamental_snapshot=fund,
            session=session,
            object_store=store,
        )
        assert contract is not None
        assert contract.scenario.selected_cash_flow.currency == "EUR"
        assert contract.base_equity_value.currency == "USD"
        assert contract.base_equity_value.value == Decimal("510000000") * Decimal("1.1181")
        assert base == contract.base_equity_value.value / capital.current_shares
        assert security.last_price > base > downside > 0
        assert (
            Decimal(assumptions["sensitivities"]["earnings_multiple_grid"][1]["equity_value"])
            == contract.base_equity_value.value
        )
        snapshot = ResearchWorkflow(session, object_store=store).create_research_snapshot(
            candidate.id, assumptions
        )
        assert snapshot.readiness_failures
        from quant_research.db.models import ResearchApproval
        from quant_research.services.research_decisions import approval_eligibility_failures

        assert approval_eligibility_failures(base_failures=snapshot.readiness_failures)
        assert session.scalar(select(ResearchApproval)) is None


def test_current_approval_boundary_rejects_stale_fx_despite_fresh_sec_coverage(session):
    from types import SimpleNamespace

    from quant_research.services.filing_coverage import approval_source_observations

    fund, docs, store, security = source_scope(session)
    session.add(fund)
    session.flush()
    candidate = SimpleNamespace(id=uuid4(), security_id=security.id)
    research = SimpleNamespace(
        id=uuid4(), payload={"input_lineage": {"fundamental_snapshot_id": str(fund.id)}}
    )
    kwargs = dict(candidate=candidate, research=research, risk_id=uuid4(), input_hash="a" * 64)
    # This is the source prerequisite only, not approval of the unresolved funding case.
    first = approval_source_observations(session, checked_at=CUTOFF, **kwargs)
    assert first is not None
    with pytest.raises(ValueError, match="FX source is stale"):
        approval_source_observations(session, checked_at=CUTOFF + timedelta(days=6), **kwargs)
    assert approval_source_observations(session, checked_at=CUTOFF, frozen=first, **kwargs) == first


def test_readback_keeps_one_sec_budget_and_one_external_budget(session, monkeypatch):
    import quant_research.services.sec_evidence_resolution as sec

    fund, docs, store, _ = source_scope(session)
    calls = []
    loader = sec.authenticated_financial_source_documents

    def record(*args, **kwargs):
        calls.append(args[2])
        return loader(*args, **kwargs)

    monkeypatch.setattr(sec, "authenticated_financial_source_documents", record)
    authenticated_ifrs_parent_metrics(fund, docs, ISSUER, CUTOFF, object_store=store)
    assert len(calls) == 1 and len(calls[0]) == 2


@pytest.mark.parametrize(
    "entitlement,accepted",
    [
        ("one ordinary share", True),
        ("ten ordinary shares", False),
        ("a variable number of ordinary shares", False),
    ],
)
def test_later_direct_ads_entitlement_must_agree_with_annual_source(session, entitlement, accepted):
    original = anchor()
    body = original.raw_bytes.replace(
        b"</BODY>",
        f"<p>Each American depositary share represents {entitlement}.</p></BODY>".encode(),
    )
    assert body != original.raw_bytes
    later = original.model_copy(
        update={
            "provider_id": "0001104659-26-105772",
            "canonical_url": str(original.canonical_url).replace(
                "000110465926086081", "000110465926105772"
            ),
            "raw_bytes": body,
            "published_at": datetime(2026, 9, 8, tzinfo=UTC),
            "effective_at": datetime(2026, 9, 8, tzinfo=UTC),
        }
    )
    later = later.model_copy(
        update={
            "provider_metadata": dict(later.provider_metadata)
            | {
                "accession": later.provider_id,
                "header_accepted_at": later.published_at.isoformat(),
                "public_available_at": later.published_at.isoformat(),
            }
        }
    )
    fund, docs, store, _ = source_scope(session, [later])
    manifest = fund.metrics["sec_filing_evidence_manifest"]
    assert manifest["complete"], manifest["incomplete_reason"]
    if accepted:
        assert authenticated_ifrs_parent_metrics(fund, docs, ISSUER, CUTOFF, object_store=store)
    else:
        with pytest.raises(ValueError, match="later ADS entitlement"):
            authenticated_ifrs_parent_metrics(fund, docs, ISSUER, CUTOFF, object_store=store)
