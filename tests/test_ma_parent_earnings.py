"""Authentic parent earnings and explicit net-income forecast; no approval or cash ownership."""

import gzip
import json
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from quant_research.adapters.sec import SecIssuerFiling, SecIssuerFilingManifest
from quant_research.db.models import Document, FundamentalSnapshot, Security
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.services.sec_evidence_resolution import authenticated_parent_earnings_model
from quant_research.services.sec_filing_evidence import (
    persist_issuer_filing_manifest,
    persist_supplementary_filing,
)
from quant_research.storage import MemoryObjectStore
from tests.test_common_class_shares import original

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


@lru_cache
def originals():
    base = Path(__file__).parent / "fixtures/current_capital_reconciliation"
    raws = []
    for label in ("annual", "current"):
        meta = json.loads((base / f"MA-{label}-source.json").read_text())
        body = gzip.decompress((base / f"MA-{label}.html.gz").read_bytes())
        assert sha256(body).hexdigest() == meta["sha256"]
        raws.append(
            RawDocument.model_validate(
                {k: v for k, v in meta.items() if k in RawDocument.model_fields}
                | {"raw_bytes": body}
            )
        )
    return raws


@lru_cache
def producer():
    facts = json.loads(
        gzip.decompress(
            (
                Path(__file__).parent
                / "fixtures/obsolete_financial_sources/MA-companyfacts.json.gz"
            ).read_bytes()
        )
    )
    return normalize_companyfacts(
        facts,
        datetime(2026, 10, 13, 9, tzinfo=UTC),
        primary_documents=originals(),
        supplementary_documents=[original("MA")],
    )


def source_scope(session):
    raws = originals()
    cutoff = datetime(2026, 10, 13, 9, tzinfo=UTC)
    security = Security(
        id=uuid4(),
        ticker="MA",
        name="Mastercard Incorporated",
        exchange="NYSE",
        active_from=raws[0].published_at.date(),
        cik="0001141391",
    )
    session.add(security)
    session.flush()
    store = MemoryObjectStore()
    filings = tuple(
        SecIssuerFiling(
            r.provider_id,
            r.provider_metadata["form"],
            r.published_at,
            r.provider_metadata["primary_document"],
        )
        for r in raws
    )
    manifest = persist_issuer_filing_manifest(
        session,
        store,
        security,
        SecIssuerFilingManifest(
            security.cik, cutoff, raws[0].published_at, raws[1].provider_id, filings, True, None
        ),
        {r.provider_id: r for r in raws},
    )
    rights = persist_supplementary_filing(session, store, original("MA"))
    docs = {str(d.id): d for d in session.scalars(select(Document))}
    metrics = deepcopy(producer())
    metrics["sec_filing_evidence_manifest"] = manifest
    metrics["supplementary_source_documents"] = {
        "contract": "supplementary-financial-sources.v1",
        "documents": [
            {
                "document_id": rights.provider_metadata["supplementary_document_id"],
                "provider_id": rights.provider_id,
                "raw_sha256": sha256(rights.raw_bytes).hexdigest(),
                "canonical_url": str(rights.canonical_url),
                "form": "10-K",
                "issuer_cik": security.cik,
                **{
                    k: getattr(rights, k).isoformat()
                    for k in ("published_at", "first_seen_at", "retrieved_at")
                },
            }
        ],
    }
    fundamental = FundamentalSnapshot(
        id=uuid4(),
        security_id=security.id,
        as_of=cutoff,
        fiscal_period="LTM",
        metrics=metrics,
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        source_document_ids=list(docs),
    )
    return fundamental, docs, security.cik, cutoff, store


def test_original_parent_sources_reproduce_net_forecast_without_cash_or_book_credit(session):
    args = source_scope(session)
    model = authenticated_parent_earnings_model(*args[:4], object_store=args[4])
    bridge = model.earnings_bridge
    assert bridge.starting_metric.value == Decimal("16257000000")
    assert bridge.output_metric.value == Decimal("15405305500")
    assert bridge.output_metric.status.value == "assumed"
    assert [a.amount for a in bridge.adjustments] == [Decimal("-587000000"), Decimal("-264694500")]
    assert Decimal(
        json.loads(model.source_proof.location)["financing_forecast"][
            "variable_plus_200bp_sensitivity"
        ]
    ) == Decimal("24200000")
    proof = json.loads(model.source_proof.location)
    assert proof["nonoperating_income_forecast"]["components"] == {
        "investment_income_net": {"signed_ltm": "336000000", "deduction": "336000000"},
        "other_nonoperating_net": {"signed_ltm": "251000000", "deduction": "251000000"},
        "equity_investment_gain_loss": {"signed_ltm": "-131000000", "deduction": "0"},
    }
    assert [p["common_value"] for p in proof["periods"]] == [
        "14968000000",
        "8270000000",
        "6981000000",
    ]
    assert (
        proof["periods"][1]["equity_income_attribution"]["ledger"][-1]["signed_values"]["nci"]
        == "-5000000"
    )
    assert [
        p["equity_income_attribution"]["ledger"][1]["columns"]["nci"]["fact"]
        for p in proof["periods"]
    ] == [None, None, None]


@pytest.mark.parametrize(
    "damage",
    [
        "drop_equity",
        "rehashed_equity",
        "drop_forecast",
        "changed_forecast",
        "drop_financing",
        "changed_financing",
        "changed_rate",
        "drop_financing_deduction",
        "drop_deduction",
        "double_deduction",
        "restore_interest",
        "reported_forecast",
        "wrong_period",
        "wrong_parent",
        "nci_movement_as_income",
        "missing_original",
    ],
)
def test_new_authority_rejects_changed_or_missing_source_and_forecast(session, damage):
    fundamental, docs, cik, cutoff, store = source_scope(session)
    model = fundamental.metrics["parent_common_earnings"]["model"]
    bridge = model["earnings_bridge"]
    proof = json.loads(model["source_proof"]["location"])
    if damage == "drop_equity":
        proof["periods"][1].pop("equity_income_attribution")
    elif damage == "rehashed_equity":
        proof["periods"][1]["equity_income_attribution"]["ledger"][-1]["signed_values"]["nci"] = "0"
    elif damage == "drop_forecast":
        proof.pop("nonoperating_income_forecast")
    elif damage == "changed_forecast":
        proof["nonoperating_income_forecast"]["value"] = "1"
    elif damage == "drop_financing":
        proof.pop("financing_forecast")
    elif damage == "changed_financing":
        proof["financing_forecast"]["value"] = "1"
    elif damage == "changed_rate":
        proof["periods"][1]["financing_forecast"]["floating_assumed_rate"] = ".0001"
    elif damage == "drop_financing_deduction":
        bridge["adjustments"] = [
            a
            for a in bridge["adjustments"]
            if a["adjustment_id"] != "deduct-assumed-financing-earnings"
        ]
    elif damage == "drop_deduction":
        bridge["adjustments"] = []
    elif damage == "double_deduction":
        bridge["adjustments"] *= 2
    elif damage == "restore_interest":
        bridge["output_metric"]["value"] = str(
            Decimal(bridge["output_metric"]["value"]) + Decimal("748000000")
        )
    elif damage == "reported_forecast":
        bridge["output_metric"]["status"] = "reported"
    elif damage == "wrong_period":
        proof["periods"][1]["start"] = "2026-04-01"
    elif damage == "wrong_parent":
        proof["periods"][1]["parent_row"]["value"] = "8271000000"
    elif damage == "nci_movement_as_income":
        proof["periods"][1]["attribution_rows"].append(
            proof["periods"][1]["equity_income_attribution"]["ledger"][2]["columns"]["nci"]["fact"]
        )
    else:
        store.objects.pop(next(iter(store.objects)))
    model["source_proof"]["location"] = json.dumps(proof, sort_keys=True)
    with pytest.raises((ValueError, RuntimeError)):
        authenticated_parent_earnings_model(fundamental, docs, cik, cutoff, object_store=store)


@pytest.mark.parametrize(
    "damage",
    [
        "unknown_positive",
        "untagged_positive",
        "offsetting_unknown",
        "income_sign",
        "income_unit",
        "income_period",
        "other_total",
        "tax",
        "net",
        "cash_gain",
        "duplicate_gain",
        "income_namespace",
        "hidden_income",
        "positive_interest",
    ],
)
def test_complete_nonoperating_inventory_cannot_swallow_unknown_income(damage):
    from bs4 import BeautifulSoup

    from quant_research.processing.companyfacts.parent_earnings import primary_earnings_source_rows

    soup = BeautifulSoup(originals()[1].raw_bytes, "lxml")
    try:
        tag = soup.find(
            "ix:nonfraction", attrs={"name": "us-gaap:InvestmentIncomeNet", "contextref": "c-1"}
        )
        row = tag.find_parent("tr")
        table = tag.find_parent("table")
        if damage in {"unknown_positive", "untagged_positive", "offsetting_unknown"}:
            row.insert_after(
                BeautifulSoup("<tr><th>Unexplained income</th><td>100</td></tr>", "lxml").tr
            )
            if damage == "offsetting_unknown":
                row.insert_after(
                    BeautifulSoup("<tr><th>Unexplained expense</th><td>(100)</td></tr>", "lxml").tr
                )
            if damage == "untagged_positive":
                tag.unwrap()
        elif damage == "income_sign":
            tag["sign"] = "-"
        elif damage == "income_unit":
            tag["unitref"] = "shares"
        elif damage == "income_period":
            tag["contextref"] = "c-10"
        elif damage == "other_total":
            table.find(
                "ix:nonfraction",
                attrs={"name": "us-gaap:NonoperatingIncomeExpense", "contextref": "c-1"},
            ).string = "197"
        elif damage == "tax":
            table.find(
                "ix:nonfraction",
                attrs={"name": "us-gaap:IncomeTaxExpenseBenefit", "contextref": "c-1"},
            ).string = "2,029"
        elif damage == "net":
            table.find(
                "ix:nonfraction", attrs={"name": "us-gaap:ProfitLoss", "contextref": "c-1"}
            ).string = "8,271"
        elif damage == "cash_gain":
            soup.find(
                "ix:nonfraction",
                attrs={"name": "us-gaap:EquitySecuritiesFvNiRealizedGainLoss", "contextref": "c-1"},
            ).string = "69"
        elif damage == "duplicate_gain":
            row.insert_after(
                deepcopy(
                    table.find(
                        "ix:nonfraction",
                        attrs={"name": "us-gaap:EquitySecuritiesFvNiGainLoss", "contextref": "c-1"},
                    ).find_parent("tr")
                )
            )
        elif damage == "income_namespace":
            tag["xmlns:us-gaap"] = "http://wrong.invalid/2026"
        elif damage == "hidden_income":
            tag["style"] = "display:none"
        elif damage == "positive_interest":
            table.find(
                "ix:nonfraction",
                attrs={"name": "us-gaap:InterestExpenseNonoperating", "contextref": "c-1"},
            ).find_parent("td").string = "403"
        result = primary_earnings_source_rows(
            soup, {"start": "2026-01-01", "end": "2026-06-30"}, "0001141391"
        )
        assert result["nonoperating_income_forecast"] is None
    finally:
        soup.decompose()


@pytest.mark.parametrize(
    "damage", ["unbound_financing", "swapped_financing_columns", "capitalized_interest"]
)
def test_unresolved_financing_prevents_supported_model_and_publication(
    session, monkeypatch, damage
):
    from bs4 import BeautifulSoup

    import tests.test_ma_parent_earnings as current

    raw_sources = originals()
    soup = BeautifulSoup(raw_sources[1].raw_bytes, "lxml")
    try:
        table = next(
            t
            for t in soup.find_all("table")
            if "Effective Interest Rate" in t.get_text(" ", strip=True)
            and t.find(
                "ix:nonfraction", attrs={"name": "us-gaap:DebtLongtermAndShorttermCombinedAmount"}
            )
        )
        if damage == "unbound_financing":
            table.append(
                BeautifulSoup(
                    "<tr><th>Additional financing</th><td>500</td><td>0</td></tr>", "lxml"
                ).tr
            )
        elif damage == "swapped_financing_columns":
            for text in table.find_all(string=True):
                if str(text) in {"June 30,", "December 31,", "2026", "2025"}:
                    text.replace_with(
                        {
                            "June 30,": "December 31,",
                            "December 31,": "June 30,",
                            "2026": "2025",
                            "2025": "2026",
                        }[str(text)]
                    )
        else:
            table.insert_after(
                BeautifulSoup(
                    "<div>During the six months ended June 30, 2026, we capitalized $50 million "
                    "of interest costs that will be amortized over the next year.</div>",
                    "lxml",
                ).div
            )
        altered = raw_sources[1].model_copy(update={"raw_bytes": str(soup).encode()})
    finally:
        soup.decompose()
    producer.cache_clear()
    monkeypatch.setattr(current, "originals", lambda: [raw_sources[0], altered])
    try:
        args = source_scope(session)
        assert args[0].metrics["parent_common_earnings"]["status"] == "unsupported"
        with pytest.raises(ValueError):
            authenticated_parent_earnings_model(*args[:4], object_store=args[4])
    finally:
        producer.cache_clear()


def test_claims_readback_loads_supplementary_class_rights_and_retains_financial_hold(session):
    from quant_research.db.models import Candidate, CapitalStructureSnapshot, FeatureSnapshot
    from quant_research.services.coverage_authentication import claims_coverage_screen
    from quant_research.services.sec_obligation_resolution import (
        candidate_claims_resolution,
        persist_claims_evidence,
    )

    fundamental, docs, cik, cutoff, store = source_scope(session)
    session.add(fundamental)
    security = session.get(Security, fundamental.security_id)
    model = authenticated_parent_earnings_model(fundamental, docs, cik, cutoff, object_store=store)
    screen, held = claims_coverage_screen(
        security, fundamental, cutoff, docs, parent_earnings=model, use_current_coverage=False
    )
    assert held
    assert screen["obligation_resolution"]["status"] == "blocked"
    feature = FeatureSnapshot(
        security_id=security.id,
        as_of=cutoff,
        features={},
        source_timestamps={},
        calculation_version="fixture",
    )
    session.add(feature)
    session.flush()
    candidate = Candidate(
        security_id=security.id,
        feature_snapshot_id=feature.id,
        gross_score=0,
        penalty_score=0,
        final_score=0,
        bucket="source_readback",
        score_components={},
        why_surfaced="Source-readback regression only",
        first_rejection="Unresolved claims",
    )
    # This pair only binds the refusal; no financial decision is made from these values.
    capital = CapitalStructureSnapshot(
        security_id=security.id,
        as_of=cutoff,
        price=Decimal("595.09"),
        current_shares=Decimal("876009940"),
        market_cap=Decimal("521305755194.60"),
        cash=Decimal("9821000000"),
        debt=Decimal("24643000000"),
        enterprise_value=Decimal("536127755194.60"),
        calculation_version="fixture",
    )
    session.add_all([candidate, capital])
    session.flush()
    persist_claims_evidence(session, candidate, fundamental, capital, screen)
    assert (
        candidate_claims_resolution(
            session,
            candidate,
            fundamental_snapshot=fundamental,
            capital_structure=capital,
            object_store=store,
        )
        == screen["obligation_resolution"]
    )
    # The legacy manifest-only loader omitted this required class-rights original.
    manifest_ids = {
        e["document_id"] for e in fundamental.metrics["sec_filing_evidence_manifest"]["documents"]
    }
    assert len(set(docs) - manifest_ids) == 1
    missing_rights = {k: d for k, d in docs.items() if k in manifest_ids}
    with pytest.raises(ValueError):
        authenticated_parent_earnings_model(
            fundamental, missing_rights, cik, cutoff, object_store=store
        )


@pytest.mark.parametrize(
    "damage", [None, "amount", "source", "clock", "removed", "duplicate", "replace_with_duplicate"]
)
def test_nonoperating_frozen_inventory_permutation_preserves_exact_source_authority(
    session, damage
):
    from quant_research.processing.companyfacts.parent_earnings import parent_nonoperating_forecast

    fundamental, docs, cik, cutoff, store = source_scope(session)
    model = fundamental.metrics["parent_common_earnings"]["model"]
    proof = json.loads(model["source_proof"]["location"])
    for period in proof["periods"]:
        period["nonoperating_income_forecast"]["rows"].reverse()
    rows = proof["periods"][1]["nonoperating_income_forecast"]["rows"]
    if damage == "amount":
        rows[0]["value"] = str(Decimal(rows[0]["value"]) + 1)
    elif damage == "source":
        rows[0]["source_line"] += " changed"
    elif damage == "clock":
        rows[0]["observed_at"] = cutoff.isoformat()
    elif damage == "removed":
        rows.pop()
    elif damage == "duplicate":
        rows.append(deepcopy(rows[0]))
    elif damage == "replace_with_duplicate":
        rows[-1] = deepcopy(rows[0])
    forecast = parent_nonoperating_forecast(proof["periods"])
    proof["nonoperating_income_forecast"] = forecast
    model["source_proof"]["location"] = json.dumps(proof, sort_keys=True)
    metric = next(
        m
        for m in model["earnings_bridge"]["source_metrics"]
        if m["metric_name"] == "assumed_nonoperating_earnings_deduction"
    )
    metric["source"]["location"] = json.dumps(forecast, sort_keys=True)
    frozen = json.dumps(fundamental.metrics, sort_keys=True)
    if damage is None:
        actual = authenticated_parent_earnings_model(
            fundamental, docs, cik, cutoff, object_store=store
        )
        assert actual.earnings_bridge.output_metric.value == Decimal("15405305500")
    else:
        with pytest.raises(ValueError, match="authenticated current source reproduction"):
            authenticated_parent_earnings_model(fundamental, docs, cik, cutoff, object_store=store)
    assert json.dumps(fundamental.metrics, sort_keys=True) == frozen


def test_nonoperating_receipts_emit_rows_in_statement_order():
    proof = json.loads(producer()["parent_common_earnings"]["model"]["source_proof"]["location"])
    for period in proof["periods"]:
        statement = period["normalization_tables"][0]
        positions = [
            statement.index(row["source_line"])
            for row in period["nonoperating_income_forecast"]["rows"]
        ]
        assert positions == sorted(positions)


def test_nonoperating_source_receipt_is_independent_of_process_hash_seed():
    import os
    import subprocess
    import sys

    script = """
import json
from bs4 import BeautifulSoup
from tests.test_ma_parent_earnings import originals
from quant_research.processing.companyfacts.parent_earnings import primary_earnings_source_rows
soup = BeautifulSoup(originals()[1].raw_bytes, 'lxml')
try:
    period = {'start': '2026-01-01', 'end': '2026-06-30'}
    rows = primary_earnings_source_rows(soup, period, '0001141391')
    print(json.dumps(rows['nonoperating_income_forecast'], sort_keys=True))
finally:
    soup.decompose()
"""
    outputs = [
        subprocess.check_output(
            [sys.executable, "-c", script],
            env=os.environ | {"PYTHONHASHSEED": seed},
            text=True,
            timeout=30,
        )
        for seed in ("1", "42")
    ]
    assert outputs[0] == outputs[1]
