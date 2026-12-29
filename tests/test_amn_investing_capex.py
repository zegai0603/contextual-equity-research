"""Original retained AMN source capability; hostile transformations are QA only."""

import gzip
import json
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from bs4 import BeautifulSoup

from quant_research.db.models import Document, FundamentalSnapshot, Security, Source
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.investing import _primary_investing_section
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.inline_xbrl import primary_duration_rows
from quant_research.processing.reverse_cash_flows import select_cash_flows
from quant_research.services.coverage_authentication import (
    complete_economic_capex,
    resolved_capex_coverage,
)
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.sec_evidence_resolution import authenticate_primary_investing_capex
from quant_research.storage import MemoryObjectStore

FIXTURE = Path(__file__).parent / "fixtures" / "amn_investing_capex"


def packet():
    native = json.loads(gzip.decompress((FIXTURE / "packet.json.gz").read_bytes()))
    facts = json.loads(gzip.decompress((FIXTURE / "companyfacts.gz").read_bytes()))
    raws = []
    for doc in native["documents"]:
        if not (FIXTURE / (doc["provider_id"] + ".gz")).exists():
            continue
        data = {
            key: doc[key]
            for key in (
                "provider_id",
                "canonical_url",
                "title",
                "content_type",
                "published_at",
                "first_seen_at",
                "retrieved_at",
                "effective_at",
                "provider_metadata",
            )
        }
        raws.append(
            RawDocument(
                **data,
                source_name=doc["source"]["name"],
                source_type=doc["source"]["source_type"],
                evidence_tier=doc["source"]["evidence_tier"],
                raw_bytes=gzip.decompress((FIXTURE / (doc["provider_id"] + ".gz")).read_bytes()),
            )
        )
    return native, facts, raws


@pytest.fixture(scope="module")
def original():
    native, facts, raws = packet()
    cutoff = datetime.fromisoformat(native["fundamental"]["as_of"])
    return (
        native,
        facts,
        raws,
        cutoff,
        normalize_companyfacts(facts, cutoff, primary_documents=raws),
    )


def scope(original):
    native, _, raws, cutoff, metrics = original
    security = Security(**{k: v for k, v in native["security"].items() if k in {"ticker", "cik"}})
    security.id = UUID(native["security"]["id"])
    sources, documents = {}, {}
    store = MemoryObjectStore()
    for raw_doc in native["documents"]:
        source = sources.setdefault(
            raw_doc["source"]["id"],
            Source(
                id=UUID(raw_doc["source"]["id"]),
                **{
                    k: raw_doc["source"][k]
                    for k in (
                        "name",
                        "source_type",
                        "evidence_tier",
                    )
                },
            ),
        )
        data = {k: v for k, v in raw_doc.items() if k != "source"}
        data["id"] = UUID(data["id"])
        data.pop("source_id", None)
        data.pop("embedding", None)  # recorded before the column was dropped
        for k in ("published_at", "first_seen_at", "retrieved_at", "effective_at", "created_at"):
            data[k] = datetime.fromisoformat(data[k])
        doc = Document(source=source, **data)
        documents[str(doc.id)] = doc
        for raw in raws:
            if raw.provider_id == doc.provider_id:
                store.objects[doc.object_key] = raw.raw_bytes
    data = native["fundamental"]
    fundamental = FundamentalSnapshot(
        id=UUID(data["id"]),
        security_id=security.id,
        as_of=cutoff,
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        source_document_ids=data["source_document_ids"],
        metrics=deepcopy(metrics),
        fiscal_period=data["fiscal_period"],
        period_end=datetime.fromisoformat(data["period_end"]).date(),
    )
    fundamental.metrics["sec_filing_evidence_manifest"] = deepcopy(
        data["metrics"]["sec_filing_evidence_manifest"]
    )
    return security, fundamental, documents, cutoff, store


@pytest.mark.parametrize("role", ["annual", "current_ytd", "prior_ytd"])
def test_original_full_source_investing_rows_close(original, role):
    native, _, raws, _, metrics = original
    period = metrics["operating_cash_flow_ltm"]["components"][role]
    raw = next(raw for raw in raws if raw.provider_id == period["accession"])
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    contexts, units = primary_duration_rows(soup, period, native["security"]["cik"])
    table = next(
        t
        for t in soup.find_all("table")
        if t.find("table") is None
        and t.find(
            "ix:nonfraction",
            attrs={"name": "us-gaap:" + period["concept"], "contextref": set(contexts)},
        )
    )
    section = _primary_investing_section(
        table, soup, period, native["security"]["cik"], contexts, units
    )
    assert section is not None
    assert sum(Decimal(r["cash_value"]) for r in section["investing_rows"]) == Decimal(
        section["cash_subtotal"]["cash_value"]
    )


def test_original_normalizer_and_current_reader_reproduce_cash_capex(original):
    assert original[4]["capital_expenditure_ltm"]["value"] == "32144000"
    assert (
        original[4]["capital_expenditure_ltm"]["coverage"]["status"] == "primary_components_proven"
    )
    security, fundamental, docs, cutoff, store = scope(original)
    resolved = resolved_capex_coverage(
        security,
        fundamental,
        select_cash_flows(fundamental.metrics),
        {},
        docs,
        cutoff,
        object_store=store,
    )
    assert complete_economic_capex(resolved)
    assert set(resolved["primary_components_resolution"]["period_resolutions"]) == {
        "annual",
        "current_ytd",
        "prior_ytd",
    }


def test_retained_native_version_cannot_authorize_fresh_metrics(original):
    security, fundamental, docs, cutoff, store = scope(original)
    fundamental.calculation_version = original[0]["fundamental"]["calculation_version"]
    assert fundamental.calculation_version != COMPANYFACTS_CALCULATION_VERSION
    resolved = resolved_capex_coverage(
        security,
        fundamental,
        select_cash_flows(fundamental.metrics),
        {},
        docs,
        cutoff,
        object_store=store,
    )
    assert not complete_economic_capex(resolved)
    assert resolved["status"] == "source_unreconciled"


def _source_sections(original, damage=None):
    native, _, raws, _, metrics = original
    period = metrics["operating_cash_flow_ltm"]["components"]["annual"]
    raw = next(raw for raw in raws if raw.provider_id == period["accession"])
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    contexts, units = primary_duration_rows(soup, period, native["security"]["cik"])
    table = next(
        t
        for t in soup.find_all("table")
        if t.find("table") is None
        and t.find(
            "ix:nonfraction",
            attrs={"name": "us-gaap:" + period["concept"], "contextref": set(contexts)},
        )
    )
    if damage is not None:
        damage(soup, table, contexts)
    return _primary_investing_section(
        table, soup, period, native["security"]["cik"], contexts, units
    )


@pytest.mark.parametrize(
    "damage",
    [
        "shadowed",
        "custom_qname",
        "namespace_deleted",
        "wrong_sign",
        "generic_caption",
        "nonzero_custom",
        "custom_shadow",
        "unknown_zero",
        "unknown_nonzero",
        "hidden_spend",
        "unit",
        "column",
        "context",
        "subtotal",
        "duplicate",
    ],
)
def test_hostile_actual_raw_inventory_cannot_supply_capex_authority(original, damage):
    def alter(soup, table, contexts):
        item = table.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:PaymentsToAcquireShortTermInvestments",
                "contextref": set(contexts),
            },
        )
        if damage == "shadowed":
            item["xmlns:us-gaap"] = "urn:issuer-lookalike"
        elif damage == "custom_qname":
            item["name"] = "amn:PaymentsToAcquireShortTermInvestments"
        elif damage == "namespace_deleted":
            soup.find("html").attrs.pop("xmlns:us-gaap")
        elif damage == "wrong_sign":
            item["sign"] = "-"
        elif damage == "generic_caption":
            item.find_parent("tr").find("td").string = "Other investments"
        elif damage in {"nonzero_custom", "custom_shadow"}:
            item = table.find(
                "ix:nonfraction",
                attrs={
                    "name": "amn:CashAcquiredFromAcquisitionIncludingSettlements",
                    "contextref": set(contexts),
                },
            )
            if damage == "nonzero_custom":
                item.string = "1"
                item["format"] = "ixt:num-dot-decimal"
            else:
                item["xmlns:amn"] = "urn:unrelated"
        elif damage in {"unknown_zero", "unknown_nonzero"}:
            item["name"] = "amn:UnknownCash"
            item.find_parent("tr").find("td").string = "Unknown cash use"
            if damage == "unknown_zero":
                item.string = "—"
                item["format"] = "ixt:fixed-zero"
        elif damage == "hidden_spend":
            item["style"] = "display:none"
        elif damage == "unit":
            item["unitref"] = "shares"
        elif damage == "context":
            item["contextref"] = "invalid-issuer-period"
        elif damage == "column":
            item.find_parent("td").insert_before(soup.new_tag("td"))
        elif damage == "subtotal":
            table.find(
                "ix:nonfraction",
                attrs={
                    "name": "us-gaap:NetCashProvidedByUsedInInvestingActivities",
                    "contextref": set(contexts),
                },
            ).string = "4303"
        else:
            item.find_parent("tr").insert_after(deepcopy(item.find_parent("tr")))

    assert _source_sections(original) is not None
    assert _source_sections(original, alter) is None


@pytest.mark.parametrize(
    "damage",
    [
        "qname",
        "namespace",
        "signed_value",
        "role",
        "row_removed",
        "subtotal",
        "context",
        "column",
        "blank",
        "operating",
        "other_table",
    ],
)
@pytest.mark.parametrize("complete_status", [False, True])
def test_copied_or_cached_complete_proof_never_replaces_original_facts(
    original,
    damage,
    complete_status,
):
    security, fundamental, docs, cutoff, store = scope(original)
    coverage = fundamental.metrics["capital_expenditure_ltm"]["coverage"]
    period = coverage["periods"]["annual"]
    row = period["investing_rows"][1]
    if damage == "qname":
        row["concept"] = "issuer:PaymentsToAcquireShortTermInvestments"
    elif damage == "namespace":
        row["namespace_uri"] = "http://fasb.org/us-gaap/2099"
    elif damage == "signed_value":
        row["value"] = "-" + row["value"]
    elif damage == "role":
        row["classification"] = "capital_expenditure_ppe"
    elif damage == "row_removed":
        period["investing_rows"].pop()
    elif damage == "subtotal":
        period["cash_subtotal"]["value"] = "4303000"
    elif damage == "context":
        row["context_id"] = "unrelated"
    elif damage == "column":
        row["column_index"] += 1
    elif damage == "blank":
        period["comparative_blank_rows"].append({"source_line": "Extra |", "column_index": 1})
    elif damage == "operating":
        period["operating_cash_row"]["value"] = "999999999"
    else:
        period["source_lines"] = list(reversed(period["source_lines"]))
    if complete_status:
        coverage.update(
            status="source_reconciled_components",
            primary_components_resolution={
                "contract": "sec-primary-cash-components.v2",
                "reproduced_ltm": True,
            },
        )
    with pytest.raises(ValueError, match="original capex"):
        resolved_capex_coverage(
            security,
            fundamental,
            select_cash_flows(fundamental.metrics),
            {},
            docs,
            cutoff,
            object_store=store,
        )


@pytest.mark.parametrize(
    "error,reason",
    [
        (TimeoutError("deadline"), "deadline"),
        (FileNotFoundError("missing"), "missing"),
        (PermissionError("access_denied"), "access_denied"),
        (OSError("transport"), "transport"),
    ],
)
def test_unavailable_originals_are_named_source_holds(original, error, reason):
    security, fundamental, docs, cutoff, store = scope(original)

    def failed(*args, **kwargs):
        raise error

    store.get_immutable_for_decision = failed
    with pytest.raises(ResearchReadinessError, match="original_source_unavailable:" + reason):
        resolved_capex_coverage(
            security,
            fundamental,
            select_cash_flows(fundamental.metrics),
            {},
            docs,
            cutoff,
            object_store=store,
        )


def test_original_scope_reads_each_filing_once_with_primitive_period_reuse(original, monkeypatch):
    from quant_research.services import sec_evidence_resolution as reader

    security, fundamental, docs, _, store = scope(original)
    periods = fundamental.metrics["capital_expenditure_ltm"]["coverage"]["periods"]
    sources = {
        name: next(d for d in docs.values() if d.provider_id == p["accession"])
        for name, p in periods.items()
    }
    calls = []
    read = store.get_immutable_for_decision

    def observe(key, **limits):
        calls.append((key, limits))
        return read(key, **limits)

    store.get_immutable_for_decision = observe
    clocks = iter([0, 0.1, 1000, 1000.1])  # Parsing is not an I/O deadline.
    monkeypatch.setattr(reader, "monotonic", lambda: next(clocks))
    authenticate_primary_investing_capex(periods, sources, security.cik, object_store=store)
    assert len(calls) == len({key for key, _ in calls}) == 2
    assert all(
        limits == {"maximum_bytes": 100_000_000, "timeout_seconds": 10} for _, limits in calls
    )
    monkeypatch.undo()
    store.get_immutable_for_decision = lambda *a, **kw: b"corrupt"
    with pytest.raises(ValueError, match="original capex object differs"):
        authenticate_primary_investing_capex(periods, sources, security.cik, object_store=store)


def cash_contract(original):
    """Unchanged diagnostic math; update only actual same-value source dependencies."""
    from quant_research.domain.financials import TargetPriceContract
    from quant_research.processing.companyfacts.facts import (
        financial_component_source_metrics,
        financial_source_metric,
    )

    native, _, _, cutoff, metrics = original
    selected = financial_source_metric(metrics["capital_expenditure_ltm"])
    leaves = financial_component_source_metrics(metrics["capital_expenditure_ltm"], cutoff)
    replacements = {m.metric_id: m.model_dump(mode="json") for m in [selected, *leaves]}
    inputs = native["valuation"]["inputs"]
    payload = deepcopy(
        {
            name: inputs.get(name)
            for name in (
                "scenario",
                "base_equity_value",
                "downside_equity_value",
                "dcf_calculation_lineage",
            )
        }
    )
    scenarios = [payload["scenario"]]
    if payload["dcf_calculation_lineage"]:
        scenarios.append(payload["dcf_calculation_lineage"]["scenario"])
    for scenario in scenarios:
        snapshot = scenario["source_assumption_snapshot"]
        snapshot["economic_capex_source"] = json.dumps(
            {
                "selected_metric": selected.model_dump(mode="json"),
                "source_metrics": [m.model_dump(mode="json") for m in leaves],
            },
            sort_keys=True,
        )
        bridges = json.loads(snapshot["cash_flow_bridges"])
        for bridge in bridges:
            bridge["source_metrics"] = [
                replacements.get(m["metric_id"], m) for m in bridge["source_metrics"]
            ]
        snapshot["cash_flow_bridges"] = json.dumps(bridges, sort_keys=True)
    return TargetPriceContract.model_validate(payload)


def test_original_diagnostic_contract_requires_raw_reproduction_at_publication(original):
    from quant_research.services.research_valuation import authenticate_cash_capex_contract

    security, fundamental, docs, _, store = scope(original)
    contract = cash_contract(original)
    decision = datetime.fromisoformat(original[0]["risk"]["as_of"])
    with pytest.raises(ResearchReadinessError, match="operating_customer_deposit_refund"):
        authenticate_cash_capex_contract(
            contract,
            fundamental,
            subject_security=security,
            filing_documents_by_id=docs,
            object_store=store,
            decision_as_of=decision,
        )
    store.get_immutable_for_decision = lambda *a, **kw: b"corruption"
    with pytest.raises(ValueError, match="original capex object differs"):
        authenticate_cash_capex_contract(
            contract,
            fundamental,
            subject_security=security,
            filing_documents_by_id=docs,
            object_store=store,
            decision_as_of=decision,
        )


def cached_cash_case(session, monkeypatch, original):
    """Synthetic cached-ready gates isolate admission; AMN is genuinely NOT qualified."""
    from quant_research.db.models import (
        Candidate,
        PortfolioSnapshot,
        ResearchSnapshot,
        RiskProposal,
        ValuationRun,
    )
    from quant_research.services.research_workflow import ResearchWorkflow
    from quant_research.services.review import ReviewService
    from tests.test_prgs_investing_capex import _model_row

    native = original[0]
    security, fundamental, docs, _, store = scope(original)
    security = _model_row(Security, native["security"])
    candidate = _model_row(Candidate, native["candidate"])
    portfolio = _model_row(PortfolioSnapshot, native["portfolio"])
    valuation = _model_row(ValuationRun, native["valuation"])
    research = _model_row(ResearchSnapshot, native["research"])
    risk = _model_row(RiskProposal, native["risk"])
    contract = cash_contract(original).model_dump(mode="json")
    valuation.inputs = dict(valuation.inputs) | contract
    research.payload = deepcopy(research.payload)
    research.payload["assumptions"]["valuation_contract"] = contract
    research.readiness_failures = []
    risk.readiness_failures = []
    session.add_all(
        [security, fundamental, *docs.values(), candidate, portfolio, valuation, research, risk]
    )
    session.flush()
    # Only unrelated case gates are synthetic. Source/capital/price/claims are not invented.
    monkeypatch.setattr(ReviewService, "case_completeness_failures", lambda *_: [])
    return ResearchWorkflow(session, object_store=store), candidate, research, risk


@pytest.mark.parametrize("policy", [False, True])
@pytest.mark.parametrize(
    "damage",
    ["object", "copied_sign", "stripped_research", "stripped_both", "provenance", "inventory"],
)
def test_cached_new_cash_admission_reauthenticates_and_cannot_be_waived(
    session,
    monkeypatch,
    original,
    policy,
    damage,
):
    from sqlalchemy import func, select

    from quant_research.clock import SimulationClock, use_clock
    from quant_research.db.models import ResearchApproval, ValuationRun
    from quant_research.domain.enums import DecisionType
    from quant_research.domain.research_schemas import ResearchDecisionRequest

    workflow, candidate, research, risk = cached_cash_case(session, monkeypatch, original)
    if damage == "object":
        workflow.object_store.get_immutable_for_decision = lambda *a, **kw: b"corrupt"
    elif damage == "copied_sign":
        fundamental = session.get(FundamentalSnapshot, UUID(original[0]["fundamental"]["id"]))
        fundamental.metrics["capital_expenditure_ltm"]["coverage"]["periods"]["annual"][
            "investing_rows"
        ][1]["value"] = "-36148000"
    elif damage in {"provenance", "inventory"}:
        from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

        fundamental = session.get(FundamentalSnapshot, UUID(original[0]["fundamental"]["id"]))
        manifest = fundamental.metrics["sec_filing_evidence_manifest"]
        if damage == "provenance":
            manifest["documents"][0]["fetch_provenance"] = None
        else:
            manifest["documents"] = [None]
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    else:
        valuation = session.get(ValuationRun, research.valuation_run_id)
        containers = [research.payload["assumptions"]["valuation_contract"]]
        if damage == "stripped_both":
            containers.append(valuation.inputs)
        for item in containers:
            item["scenario"]["scenario_id"] = "manual-stripped-channels"
            item["scenario"]["source_assumption_snapshot"] = {
                key: value
                for key, value in item["scenario"]["source_assumption_snapshot"].items()
                if not key.startswith("economic_capex_")
            }
            item["dcf_calculation_lineage"] = None
    with (
        use_clock(SimulationClock(risk.as_of)),
        pytest.raises(
            ResearchReadinessError,
            match="economic_capex_new_approval_source_unreconciled",
        ),
    ):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                typed_ticker="AMN",
                rationale="Disposable source-boundary control",
                waived_gates={"economic_capex_new_approval_source_unreconciled": "cannot waive"},
            ),
            policy=policy,
        )
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


def test_cached_cash_active_intent_is_not_readjudicated(session, monkeypatch, original):
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.domain.enums import DecisionType
    from quant_research.domain.research_schemas import ResearchDecisionRequest

    workflow, candidate, _, risk = cached_cash_case(session, monkeypatch, original)
    request = ResearchDecisionRequest(
        decision=DecisionType.APPROVE,
        typed_ticker="AMN",
        rationale="Synthetic ready-gate idempotence only",
    )
    with use_clock(SimulationClock(risk.as_of)):
        # A pre-existing synthetic intent tests reuse, not current AMN eligibility.
        with monkeypatch.context() as patch:
            patch.setattr(workflow.decisions, "_authenticate_new_cash_approval", lambda *_: None)
            approval, intent = workflow.decide(candidate.id, request)
        assert intent is not None and not intent.executable
        monkeypatch.setattr(
            workflow.decisions,
            "_authenticate_new_cash_approval",
            lambda *_: pytest.fail("Active existing intent must not be readjudicated"),
        )
        reused, reused_intent = workflow.decide(candidate.id, request)
    assert reused.id == approval.id and reused_intent.id == intent.id


@pytest.mark.parametrize(
    "coverage_shape", ["component", "reported_total", "known_alias", "stripped"]
)
def test_current_operating_deposit_hold_survives_cached_capex_shapes(original, coverage_shape):
    security, fundamental, docs, cutoff, store = scope(original)
    fundamental.metrics.pop("operating_customer_deposit_funding_review", None)
    fundamental.metrics["cash_flow_quality"] = {"status": "supported"}
    capex = fundamental.metrics["capital_expenditure_ltm"]
    if coverage_shape != "component":
        capex["coverage"] = {
            "status": {
                "reported_total": "issuer_reported_total",
                "known_alias": "complete",
                "stripped": "complete",
            }[coverage_shape]
        }
        for child in capex["components"].values():
            for period in child.get("components", {}).values():
                period.pop("primary_reconciliation", None)
    result = resolved_capex_coverage(
        security,
        fundamental,
        select_cash_flows(fundamental.metrics),
        {},
        docs,
        cutoff,
        object_store=store,
        review_cash=True,
    )
    assert result["cash_normalization"]["reason"] == (
        "operating_customer_deposit_refund_reconciliation_required"
    )
    if coverage_shape == "component":
        assert complete_economic_capex(result)


@pytest.mark.parametrize(
    "signal", ["original", "settled", "recurring", "noncash", "stale", "investment_only", "hidden"]
)
def test_operating_deposit_signal_is_source_positive_and_current(original, signal):
    from quant_research.processing.companyfacts.investing import primary_operating_deposit_review

    native, _, raws, _, metrics = original
    period = metrics["operating_cash_flow_ltm"]["components"]["current_ytd"]
    raw = next(raw for raw in raws if raw.provider_id == period["accession"])
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    if signal in {"settled", "recurring", "investment_only", "noncash", "hidden"}:
        for node in soup.find_all(["div", "p"]):
            if node.find(["div", "p"]):
                continue
            text = node.get_text(" ", strip=True)
            if "remaining four events" in text:
                if signal == "hidden":
                    node["hidden"] = ""
                elif signal in {"settled", "recurring", "investment_only"}:
                    node.clear()
                    node.append("All customer deposit reconciliations have been fully settled.")
            if "receipts of client deposits" in text and signal == "noncash":
                node.clear()
                node.append(
                    text.replace("receipts of client deposits", "noncash client deposit reserves")
                )
    if signal == "stale":
        period = dict(period) | {"end": "2025-06-30"}
    review = primary_operating_deposit_review(soup, period)
    assert bool(review) == (signal == "original")
    if review:
        assert len(review["source_excerpts"]) == 2
        assert "value" not in review  # Balance changes are not exact sustainable cash deductions.


def test_original_cash_quality_and_event_hold_are_independent_of_claims(original):
    from quant_research.services.event_underwriting import _event_flow_inputs

    metrics = original[4]
    assert metrics["cash_flow_quality"]["status"] == "normalization_required"
    assert metrics["cash_flow_quality"]["reasons"] == [
        "operating_customer_deposit_refund_reconciliation_required"
    ]
    security, fundamental, docs, cutoff, store = scope(original)
    result = resolved_capex_coverage(
        security,
        fundamental,
        select_cash_flows(fundamental.metrics),
        {},
        docs,
        cutoff,
        object_store=store,
        review_cash=True,
    )
    with pytest.raises(ResearchReadinessError, match="operating_customer_deposit_refund"):
        _event_flow_inputs(fundamental, cutoff, capex_coverage=result)


@pytest.mark.parametrize(
    "clock_damage", ["quote_cutoff", "missing", "naive", "future_manifest", "future_source"]
)
def test_publication_uses_explicit_decision_not_quote_or_future_source(original, clock_damage):
    from datetime import timedelta

    from quant_research.services.research_valuation import authenticate_cash_capex_contract
    from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

    security, fundamental, docs, _, store = scope(original)
    contract = cash_contract(original)
    decision = datetime.fromisoformat(original[0]["risk"]["as_of"])
    if clock_damage == "quote_cutoff":
        decision = contract.scenario.as_of
    elif clock_damage == "missing":
        decision = None
    elif clock_damage == "naive":
        decision = decision.replace(tzinfo=None)
    elif clock_damage == "future_manifest":
        manifest = fundamental.metrics["sec_filing_evidence_manifest"]
        manifest["cutoff"] = (decision + timedelta(seconds=1)).isoformat()
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    else:
        current = next(doc for doc in docs.values() if doc.provider_id == "0001628280-26-054507")
        current.first_seen_at = decision + timedelta(seconds=1)
    with pytest.raises((ValueError, ResearchReadinessError)):
        authenticate_cash_capex_contract(
            contract,
            fundamental,
            subject_security=security,
            filing_documents_by_id=docs,
            object_store=store,
            decision_as_of=decision,
        )


@pytest.mark.parametrize("policy", [False, True])
def test_unmodified_cached_cash_admission_retains_distinct_normalization_hold(
    session,
    monkeypatch,
    original,
    policy,
):
    from sqlalchemy import func, select

    from quant_research.clock import SimulationClock, use_clock
    from quant_research.db.models import ResearchApproval
    from quant_research.domain.enums import DecisionType
    from quant_research.domain.research_schemas import ResearchDecisionRequest

    workflow, candidate, _, risk = cached_cash_case(session, monkeypatch, original)
    with (
        use_clock(SimulationClock(risk.as_of)),
        pytest.raises(
            ResearchReadinessError,
            match="^operating_customer_deposit_refund_reconciliation_required$",
        ),
    ):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                typed_ticker="AMN",
                rationale="Normalization cannot be waived",
                waived_gates={
                    "operating_customer_deposit_refund_reconciliation_required": "No override"
                },
            ),
            policy=policy,
        )
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


def test_cash_source_boundary_preserves_unrelated_implementation_errors(
    session, monkeypatch, original
):
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.domain.enums import DecisionType
    from quant_research.domain.research_schemas import ResearchDecisionRequest

    workflow, candidate, _, risk = cached_cash_case(session, monkeypatch, original)

    def broken(*args, **kwargs):
        raise RuntimeError("unrelated implementation failure")

    monkeypatch.setattr(workflow.object_store, "get_immutable_for_decision", broken)
    with use_clock(SimulationClock(risk.as_of)), pytest.raises(RuntimeError, match="unrelated"):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                typed_ticker="AMN",
                rationale="Unrelated control",
            ),
        )


@pytest.mark.parametrize("damage", ["normalization", "provenance", "inventory"])
def test_normalization_hold_does_not_stop_valid_cash_policy_sibling(
    session, monkeypatch, original, damage
):
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.domain.enums import DetectorMaturity
    from quant_research.services.autonomous_research import AutonomousResearchPolicy
    from tests import trade_ready_support

    workflow, candidate, _, risk = cached_cash_case(session, monkeypatch, original)
    cutoff = risk.as_of
    if damage != "normalization":
        from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

        fundamental = session.get(FundamentalSnapshot, UUID(original[0]["fundamental"]["id"]))
        manifest = fundamental.metrics["sec_filing_evidence_manifest"]
        if damage == "provenance":
            manifest["documents"][0]["fetch_provenance"] = None
        else:
            manifest["documents"] = [None]
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)

    sibling_security = trade_ready_support._security(session)
    sibling_security.market_data_as_of = cutoff.replace(hour=4, minute=0, second=0)
    with use_clock(SimulationClock(cutoff)):
        trade_ready_support._capital_structure(session, sibling_security)
        workflow.object_store.objects.update(trade_ready_support._fixture_store(session).objects)
        sibling = workflow.record_finding(
            trade_ready_support._finding(sibling_security, DetectorMaturity.MATURE)
        )
        workflow.create_research_snapshot(
            sibling.id, trade_ready_support._valuation_assumptions(sibling_security)
        )
        workflow.create_risk_proposal(sibling.id)
        approved, blocked = AutonomousResearchPolicy(
            session,
            None,
            None,
            object_store=workflow.object_store,
        ).approve_ready_candidates()
    assert len(approved) == 1
    assert blocked == [
        {
            "candidate_id": str(candidate.id),
            "ticker": "AMN",
            "reason": (
                "operating_customer_deposit_refund_reconciliation_required"
                if damage == "normalization"
                else "economic_capex_new_approval_source_unreconciled"
            ),
        }
    ]


@pytest.mark.parametrize("strip", [False, True])
def test_manual_cash_publication_cannot_bypass_current_raw_incidence(original, strip):
    from quant_research.domain.financials import TargetPriceContract
    from quant_research.services.research_valuation import authenticate_cash_capex_contract

    security, fundamental, docs, _, store = scope(original)
    payload = cash_contract(original).model_dump(mode="json")
    payload["scenario"]["scenario_id"] = "manual-cash-target"
    payload["dcf_calculation_lineage"] = None
    if strip:
        payload["scenario"]["source_assumption_snapshot"] = {
            "model_basis": "Manual cash forecast, without capex proof"
        }
    with pytest.raises((ValueError, ResearchReadinessError)) as rejected:
        authenticate_cash_capex_contract(
            TargetPriceContract.model_validate(payload),
            fundamental,
            subject_security=security,
            filing_documents_by_id=docs,
            object_store=store,
            decision_as_of=datetime.fromisoformat(original[0]["risk"]["as_of"]),
        )
    assert str(rejected.value) == (
        "economic capex coverage requires its typed source lineage"
        if strip
        else "operating_customer_deposit_refund_reconciliation_required"
    )


@pytest.mark.parametrize(
    "repeat", ["duplicate", "corroborating_support", "corroborating_unsettled"]
)
def test_corresponding_current_positive_paragraphs_preserve_normalization_hold(original, repeat):
    from quant_research.processing.companyfacts.investing import primary_operating_deposit_review

    _, _, raws, _, metrics = original
    period = metrics["operating_cash_flow_ltm"]["components"]["current_ytd"]
    raw = next(raw for raw in raws if raw.provider_id == period["accession"])
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    text_key = (
        "receipts of client deposits"
        if repeat != "corroborating_unsettled"
        else "remaining four events"
    )
    node = next(
        node
        for node in soup.find_all(["div", "p"])
        if not node.find(["div", "p"]) and text_key in node.get_text(" ", strip=True)
    )
    copied = deepcopy(node)
    if repeat != "duplicate":
        copied.append(" This remains an unresolved current cash-timing matter.")
    node.insert_after(copied)
    review = primary_operating_deposit_review(soup, period)
    assert review is not None
    assert review["reason"] == "operating_customer_deposit_refund_reconciliation_required"
    assert len(review["source_excerpts"]) == (2 if repeat == "duplicate" else 3)
    assert len(set(review["source_excerpts"])) == len(review["source_excerpts"])


@pytest.mark.parametrize("damage", ["missing_accession", "missing_components", "invalid_period"])
def test_incomplete_operating_source_period_is_strict_without_keyerror(original, damage):
    security, fundamental, docs, cutoff, store = scope(original)
    flows = select_cash_flows(fundamental.metrics)
    fundamental.metrics["capital_expenditure_ltm"].pop("coverage")
    fundamental.metrics["capital_expenditure_ltm"].pop("components")
    operating = fundamental.metrics["operating_cash_flow_ltm"]
    if damage == "missing_accession":
        operating["components"]["current_ytd"].pop("accession")
    elif damage == "missing_components":
        operating.pop("components")
    else:
        operating["components"]["current_ytd"] = None
    with pytest.raises(ValueError, match="operating cash source.*invalid structure"):
        resolved_capex_coverage(
            security, fundamental, flows, {}, docs, cutoff, object_store=store, review_cash=True
        )


@pytest.mark.parametrize("damage", ["missing", "cik", "security_id", "session_cik", "session_none"])
def test_cash_source_binds_actual_issuer_subject(session, original, damage):
    from quant_research.services.research_valuation import authenticate_cash_capex_contract

    security, fundamental, docs, _, store = scope(original)
    subject = security
    actual_session = None
    if damage == "missing":
        subject = None
    elif damage == "cik":
        subject.cik = "0000000999"
    elif damage == "security_id":
        from uuid import uuid4

        subject.id = uuid4()
    else:
        subject = scope(original)[0]
        security.name = original[0]["security"]["name"]
        security.exchange = original[0]["security"]["exchange"]
        security.active_from = datetime.fromisoformat(original[0]["security"]["active_from"]).date()
        security.cik = "0000000999" if damage == "session_cik" else None
        session.add(security)
        session.flush()
        actual_session = session
    with pytest.raises(ValueError, match="actual issuer subject"):
        authenticate_cash_capex_contract(
            cash_contract(original),
            fundamental,
            session=actual_session,
            subject_security=subject,
            filing_documents_by_id=docs,
            object_store=store,
            decision_as_of=datetime.fromisoformat(original[0]["risk"]["as_of"]),
        )


@pytest.mark.parametrize("policy", [False, True])
def test_wrong_subject_cached_cash_admission_is_nonwaivable(session, monkeypatch, original, policy):
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.domain.enums import DecisionType
    from quant_research.domain.research_schemas import ResearchDecisionRequest

    workflow, candidate, _, risk = cached_cash_case(session, monkeypatch, original)
    workflow.session.get(Security, candidate.security_id).cik = "0000000999"
    with (
        use_clock(SimulationClock(risk.as_of)),
        pytest.raises(
            ResearchReadinessError, match="^economic_capex_new_approval_source_unreconciled$"
        ),
    ):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                typed_ticker="AMN",
                rationale="Subject association cannot be waived",
                waived_gates={"economic_capex_new_approval_source_unreconciled": "No override"},
            ),
            policy=policy,
        )


@pytest.mark.parametrize(
    "shape",
    [
        "historical",
        "historical_settled",
        "current_date_elsewhere",
        "mixed_current",
        "partly_settled",
        "contradictory_current_settled",
        "current_then_historical_settled",
        "current_then_undated_historical_settled",
        "current_then_other_current_settled",
        "historical_then_current_settled",
    ],
)
def test_unsettled_deposit_assertion_must_belong_to_current_period(original, shape):
    from quant_research.processing.companyfacts.investing import primary_operating_deposit_review

    _, _, raws, _, metrics = original
    period = metrics["operating_cash_flow_ltm"]["components"]["current_ytd"]
    raw = next(raw for raw in raws if raw.provider_id == period["accession"])
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    node = next(
        node
        for node in soup.find_all(["div", "p"])
        if not node.find(["div", "p"]) and "remaining four events" in node.get_text(" ", strip=True)
    )
    original_text = node.get_text(" ", strip=True)
    if shape in {"historical", "historical_settled", "current_date_elsewhere"}:
        text = "Historical disclosure for the six months ended June 30, 2025: " + original_text
        if shape == "historical_settled":
            text += (
                " These historical events were fully reconciled and settled in 2025; no remaining "
                "customer-deposit refund or incremental invoice reconciliation exists "
                "in the current period."
            )
        if shape == "current_date_elsewhere":
            text = "The current financial statements end June 30, 2026. " + text
    elif shape == "mixed_current":
        text = (
            "As of June 30, 2025, remaining four client deposit events were in reconciliation. "
            "Those prior events were fully settled. As of June 30, 2026, " + original_text
        )
    elif shape == "contradictory_current_settled":
        text = original_text + (
            " All current events have been fully reconciled and settled; no remaining "
            "customer-deposit refund or invoice reconciliation exists in the current period."
        )
    elif shape in {
        "current_then_historical_settled",
        "current_then_undated_historical_settled",
        "current_then_other_current_settled",
    }:
        text = "As of June 30, 2026, " + original_text
        if shape == "current_then_historical_settled":
            text += " As of June 30, 2025,"
        text += (
            " These historical events were fully reconciled and settled; no remaining "
            "customer-deposit refund or invoice reconciliation for those historical events "
            "exists in the current period."
            if shape != "current_then_other_current_settled"
            else " All unrelated current events have been fully reconciled and settled; no "
            "remaining customer-deposit refund or invoice reconciliation for those "
            "unrelated matters exists in the current period."
        )
    elif shape == "historical_then_current_settled":
        text = "As of June 30, 2025, " + original_text
        text += (
            " As of June 30, 2026, all client deposit events have been fully reconciled "
            "and settled; no current customer-deposit refund or invoice reconciliation remains."
        )
    else:
        text = original_text  # One settled event does not clear the four still outstanding.
    node.clear()
    node.append(text)
    review = primary_operating_deposit_review(soup, period)
    assert bool(review) == (
        shape
        in {
            "mixed_current",
            "partly_settled",
            "contradictory_current_settled",
            "current_then_historical_settled",
            "current_then_undated_historical_settled",
            "current_then_other_current_settled",
        }
    )


@pytest.mark.parametrize("invalid", [None, [], "bad"])
def test_malformed_manifest_fetch_provenance_is_a_strict_contained_failure(original, invalid):
    from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

    security, fundamental, docs, cutoff, store = scope(original)
    manifest = deepcopy(fundamental.metrics["sec_filing_evidence_manifest"])
    manifest["documents"][0]["fetch_provenance"] = invalid
    manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    fundamental.metrics = fundamental.metrics | {"sec_filing_evidence_manifest": manifest}
    with pytest.raises(ValueError, match="provenance.*structure"):
        resolved_capex_coverage(
            security,
            fundamental,
            select_cash_flows(fundamental.metrics),
            {},
            docs,
            cutoff,
            object_store=store,
            review_cash=True,
        )


@pytest.mark.parametrize("entries", [None, "bad", {}, [None], ["bad"]])
def test_publication_rejects_malformed_document_inventory_before_lookup(session, original, entries):
    from quant_research.services.research_valuation import authenticate_cash_capex_contract
    from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

    security, fundamental, _, _, store = scope(original)
    security.name = original[0]["security"]["name"]
    security.exchange = original[0]["security"]["exchange"]
    security.active_from = datetime.fromisoformat(original[0]["security"]["active_from"]).date()
    session.add(security)
    session.flush()
    manifest = deepcopy(fundamental.metrics["sec_filing_evidence_manifest"])
    manifest["documents"] = entries
    manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    fundamental.metrics = fundamental.metrics | {"sec_filing_evidence_manifest": manifest}
    with pytest.raises(ValueError, match="document inventory.*structure"):
        authenticate_cash_capex_contract(
            cash_contract(original),
            fundamental,
            session=session,
            object_store=store,
            decision_as_of=datetime.fromisoformat(original[0]["risk"]["as_of"]),
        )


@pytest.mark.parametrize("invalid", [None, [], "bad"])
@pytest.mark.parametrize(
    "field", ["component", "nested_components", "included", "cash_normalization", "manifest"]
)
def test_cash_source_traversal_rejects_malformed_nested_shapes(original, field, invalid):
    security, fundamental, docs, cutoff, store = scope(original)
    capex = fundamental.metrics["capital_expenditure_ltm"]
    key = next(iter(capex["components"]))
    if field == "component":
        capex["components"][key] = invalid
    elif field == "nested_components":
        capex["components"][key]["components"] = invalid
    elif field == "manifest":
        fundamental.metrics["sec_filing_evidence_manifest"] = invalid
    else:
        capex["coverage"] = {"status": "broader_economic_capex", field: invalid}
    if field == "included" and invalid == []:
        result = resolved_capex_coverage(
            security,
            fundamental,
            select_cash_flows(fundamental.metrics),
            {},
            docs,
            cutoff,
            object_store=store,
            review_cash=True,
        )
        assert not complete_economic_capex(result)
        return  # An empty declared list is incomplete, not malformed.
    with pytest.raises(ValueError, match="structure"):
        resolved_capex_coverage(
            security,
            fundamental,
            select_cash_flows(fundamental.metrics),
            {},
            docs,
            cutoff,
            object_store=store,
            review_cash=True,
        )
