"""The ordinary writer and immutable replay retain explicit foreign financial holds."""

import base64
import gzip
import json
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import select

from quant_research.adapters.sec import SecIssuerFiling, SecIssuerFilingManifest
from quant_research.db.models import Document, Security
from quant_research.services.fundamentals import persist_fundamentals
from quant_research.services.issuer_financial_evidence import (
    authenticated_sec_native_parent_metrics,
)
from quant_research.services.sec_filing_evidence import (
    persist_issuer_filing_manifest,
    persist_supplementary_filing,
)
from quant_research.storage import MemoryObjectStore
from tests.test_issuer_financial_sources import originals
from tests.test_sec_native_parent import CUTOFF, fixture, original

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


def source_scope(session, ticker, *, action_coverage=None, source_damage=None):
    security = Security(
        id=uuid4(),
        ticker=ticker,
        name="WPP plc" if ticker == "WPP" else "Pembina Pipeline Corporation",
        exchange="NYSE",
        cik=fixture(ticker)["issuer_cik"],
        active_from=datetime(2025, 1, 1).date(),
    )
    session.add(security)
    session.flush()
    store = MemoryObjectStore()
    primary = [original(ticker, p + "_primary") for p in ("annual", "interim")]
    if source_damage == "missing_interim":
        primary = primary[:1]
    filings = tuple(
        SecIssuerFiling(
            r.provider_id,
            r.provider_metadata["form"],
            r.effective_at,
            r.provider_metadata["primary_document"],
            public_available_at=r.published_at,
        )
        for r in primary
    )
    manifest = persist_issuer_filing_manifest(
        session,
        store,
        security,
        SecIssuerFilingManifest(
            security.cik,
            CUTOFF,
            primary[0].published_at,
            primary[0].provider_id,
            filings,
            True,
            None,
        ),
        {r.provider_id: r for r in primary},
    )
    supplements = [
        original(ticker, p + "_complete")
        for p in ("annual", "interim")
        if p + "_complete" in fixture(ticker)
    ] + [originals()[-1]]
    if source_damage == "missing_interim":
        supplements = [
            r
            for r in supplements
            if r.provider_id != original(ticker, "interim_primary").provider_id
        ]
    elif source_damage == "unsupported_layout":
        current = original(ticker, "interim_complete")
        body = current.raw_bytes.replace(b"Cost of sales", b"Unsupported cost presentation")
        assert body != current.raw_bytes
        supplements = [
            r.model_copy(update={"raw_bytes": body}) if r.provider_id == current.provider_id else r
            for r in supplements
        ]
    supplements = [persist_supplementary_filing(session, store, r) for r in supplements]
    facts_bytes = gzip.decompress(base64.b64decode(fixture(ticker)["companyfacts_gzip_base64"]))
    assert sha256(facts_bytes).hexdigest() == fixture(ticker)["companyfacts_sha256"]
    fund = persist_fundamentals(
        session,
        security,
        json.loads(facts_bytes),
        CUTOFF,
        filing_evidence_manifest=manifest,
        primary_filing_documents=primary,
        supplementary_filing_documents=supplements,
        share_actions_coverage=action_coverage,
    )
    session.flush()
    docs = {str(d.id): d for d in session.scalars(select(Document))}
    return fund, docs, store, security


@pytest.mark.parametrize("damage", ["missing_interim", "unsupported_layout"])
def test_ordinary_writer_keeps_unsupported_layout_separate_from_source_integrity(session, damage):
    fund, _, _, _ = source_scope(session, "PBA", source_damage=damage)
    assert fund.metrics["parent_common_earnings"]["status"] == "unsupported"
    assert (
        fund.metrics["parent_common_earnings"]["reason"]
        == "SEC_native_parent_financial_layout_unsupported"
    )
    assert fund.metrics["current_capital_reconciliation"]["status"] == "reconciliation_required"
    assert "sec_native_parent_sources" not in fund.metrics
    assert "equity_currency_translation" not in fund.metrics
    assert "share_precision" not in fund.metrics.get("current_shares", {})


@pytest.mark.parametrize("ticker", ["WPP", "PBA"])
def test_ordinary_writer_and_original_readback_preserve_financial_refusal(session, ticker):
    fund, docs, store, security = source_scope(session, ticker)
    result = authenticated_sec_native_parent_metrics(
        fund, docs, security.cik, CUTOFF, object_store=store
    )
    assert result["parent_common_earnings"]["reported_common_rolling"] == (
        "-240000000" if ticker == "WPP" else "1652000000"
    )
    assert result["current_capital_reconciliation"]["status"] == "reconciliation_required"
    if ticker == "WPP":
        assert security.security_type == "adr" and security.adr_ratio == Decimal(5)
    else:
        assert security.security_type == "common_stock" and security.adr_ratio is None


@pytest.mark.parametrize(
    "damage",
    [
        "missing_original",
        "capital",
        "source_period",
        "forecast",
        "fx",
        "listing",
        "precision_missing",
        "precision_widened",
        "precision_relabel",
        "source_clock",
    ],
)
def test_complete_replay_refuses_rebound_source_or_output(session, damage):
    fund, docs, store, security = source_scope(session, "PBA")
    fund.metrics = deepcopy(fund.metrics)
    if damage == "missing_original":
        docs.pop(next(k for k, d in docs.items() if d.source.name == "ecb_fx"))
    elif damage == "capital":
        fund.metrics["ifrs_reported_capital"]["values"]["hybrid_notes"] = "0"
    elif damage == "source_period":
        fund.metrics["sec_native_parent_sources"]["periods"][1]["start"] = "2026-02-01"
    elif damage == "forecast":
        fund.metrics["parent_common_earnings"]["model"]["earnings_bridge"]["output_metric"][
            "value"
        ] = "1652000000"
    elif damage == "fx":
        fund.metrics["equity_currency_translation"]["rate"] = "1"
    elif damage == "precision_missing":
        fund.metrics["current_shares"].pop("share_precision")
    elif damage == "precision_widened":
        fund.metrics["current_shares"]["share_precision"]["lower"] = "581553000"
    elif damage == "precision_relabel":
        fund.metrics["current_shares"]["status"] = "reported"
    elif damage == "source_clock":
        from datetime import timedelta

        document = next(d for d in docs.values() if d.source.name == "ecb_fx")
        document.retrieved_at = CUTOFF + timedelta(seconds=1)
    else:
        fund.metrics["listed_security_source"]["security_type"] = "adr"
    with pytest.raises(ValueError):
        authenticated_sec_native_parent_metrics(
            fund, docs, security.cik, CUTOFF, object_store=store
        )


def test_frozen_source_replay_and_current_fx_freshness_remain_distinct(session):
    from datetime import timedelta

    fund, docs, store, security = source_scope(session, "PBA")
    original_metrics = deepcopy(fund.metrics)
    with pytest.raises(ValueError, match="FX source or freshness"):
        authenticated_sec_native_parent_metrics(
            fund, docs, security.cik, CUTOFF + timedelta(days=6), object_store=store
        )
    reproduced = authenticated_sec_native_parent_metrics(
        fund, docs, security.cik, CUTOFF, object_store=store
    )
    assert all(original_metrics[key] == value for key, value in reproduced.items())
    assert fund.metrics == original_metrics


def test_wpp_nonpositive_research_retains_source_capital_and_ads_ledger(session):
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.domain.enums import DetectorMaturity
    from quant_research.services.fundamentals import build_capital_structure
    from quant_research.services.research_workflow import ResearchWorkflow
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
    from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding
    from tests.share_basis_support import share_basis_metrics

    actions = share_basis_metrics(CUTOFF)["share_actions_coverage"]
    actions["start"] = "2026-06-01"
    fund, docs, store, security = source_scope(session, "WPP", action_coverage=actions)
    security.last_price = security.eligibility_price = Decimal("25")
    security.market_data_as_of = security.eligibility_price_as_of = CUTOFF
    security.liquidity_feed = "sip"
    with use_clock(SimulationClock(CUTOFF)):
        capital = build_capital_structure(session, security, fund, CUTOFF)
        assert capital.current_shares == Decimal("1078802358") / 5
        finding = build_reverse_expectations_finding(
            session,
            security,
            CUTOFF,
            object_store=store,
            inputs=ReverseExpectationsInputs(
                fund, capital, (security.last_price, CUTOFF, None), DetectorMaturity.MATURE, docs
            ),
        )
        assert finding is not None
        assert finding.research_priority_score == 0
        ledger = finding.preliminary_valuation["sec_native_parent_sources"]
        assert ledger["reported_common_rolling"] == "-240000000"
        assert ledger["listing"]["ordinary_per_ads"] == "5"
        assert ledger["reported_capital"]["values"]["debt_total"] == "5345000000"
        candidate = ResearchWorkflow(session, object_store=store).record_finding(finding)
        assert candidate is not None
        assert finding.evidence[0].provenance["fundamental_snapshot_id"] == str(fund.id)


def test_pba_source_to_conditional_valuation_preserves_endpoint_and_funding_hold(session):
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.domain.enums import DetectorMaturity
    from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
    from quant_research.services.fundamentals import (
        build_capital_structure,
        capital_bridge_at_price,
    )
    from quant_research.services.research_valuation import prepare_valuation_contract
    from quant_research.services.research_workflow import ResearchWorkflow
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
    from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding
    from tests.share_basis_support import share_basis_metrics

    actions = share_basis_metrics(CUTOFF)["share_actions_coverage"]
    actions["start"] = "2026-06-01"
    fund, docs, store, security = source_scope(session, "PBA", action_coverage=actions)
    session.info["original_source_store"] = store
    security.last_price = security.eligibility_price = Decimal("40")
    security.market_data_as_of = security.eligibility_price_as_of = CUTOFF
    security.liquidity_feed = "sip"
    security.avg_daily_dollar_volume = Decimal("10000000")
    with use_clock(SimulationClock(CUTOFF)):
        capital = build_capital_structure(session, security, fund, CUTOFF)
        assert capital is not None
        assert capital.current_shares == Decimal("581556000")
        assert security.market_cap == Decimal("40") * Decimal("581554000")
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
        assert (
            finding.preliminary_valuation["common_equity_claims_resolution"]["status"] == "blocked"
        )
        scenario = finding.preliminary_valuation["valuation_contract"]
        assert scenario["share_schedule"]["current_shares"]["status"] == "assumed"
        assert scenario["share_schedule"]["current_shares"]["value"] == "581556000"
        candidate = ResearchWorkflow(session, object_store=store).record_finding(finding)
        assumptions = lineage_aware_research_assumptions(
            session, candidate, security, object_store=store
        )
        assert assumptions["underwriting_resolution"]["status"] == "blocked"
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
        assert base == Decimal("11040000000") * Decimal(
            fund.metrics["equity_currency_translation"]["rate"]
        ) / Decimal("581556000")
        assert base < security.last_price
        snapshot = ResearchWorkflow(session, object_store=store).create_research_snapshot(
            candidate.id, assumptions
        )
        assert snapshot.readiness_failures
