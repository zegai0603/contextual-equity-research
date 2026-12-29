"""Retained whole HRI source; transformations below are adverse QA mechanisms only."""

import gzip
import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.cash_flow import _aggregate_capital_expenditure
from quant_research.processing.companyfacts.investing import _primary_investing_section
from quant_research.processing.companyfacts.normalization import (
    normalize_companyfacts,
    primary_financial_reconciliation_accessions,
)
from quant_research.processing.inline_xbrl import primary_duration_rows
from quant_research.processing.reverse_cash_flows import select_cash_flows
from quant_research.services.sec_evidence_resolution import authenticate_primary_investing_capex
from quant_research.storage import MemoryObjectStore

FIXTURE = Path(__file__).parent / "fixtures" / "hri_rental_capex"


@pytest.fixture(scope="module")
def original():
    packet = json.loads(gzip.decompress((FIXTURE / "packet.json.gz").read_bytes()))
    facts = json.loads(gzip.decompress((FIXTURE / "HRI-companyfacts.json.gz").read_bytes()))
    raws = []
    for doc in packet["documents"]:
        body = gzip.decompress((FIXTURE / (doc["provider_id"] + ".html.gz")).read_bytes())
        assert sha256(body).hexdigest() == doc["sha256"]
        raws.append(
            RawDocument(
                **{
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
                },
                source_name="sec_edgar",
                source_type="sec",
                evidence_tier="tier_1_primary",
                raw_bytes=body,
            )
        )
    cutoff = datetime.fromisoformat(packet["fundamental"]["as_of"])
    return (
        packet,
        facts,
        raws,
        cutoff,
        normalize_companyfacts(facts, cutoff, primary_documents=raws),
    )


def scope(original):
    packet, _, raws, cutoff, metrics = original

    def model(row):
        return SimpleNamespace(
            **{
                key: datetime.fromisoformat(value)
                if isinstance(value, str)
                and key
                in {
                    "as_of",
                    "published_at",
                    "first_seen_at",
                    "retrieved_at",
                    "effective_at",
                    "created_at",
                }
                else value
                for key, value in row.items()
            }
        )

    sources = {s["id"]: model(s) for s in packet["sources"]}
    docs = {d["id"]: model(d) for d in packet["documents"]}
    store = MemoryObjectStore()
    for doc in docs.values():
        doc.source = sources[doc.source_id]
    for raw in raws:
        doc = next(d for d in docs.values() if d.provider_id == raw.provider_id)
        store.objects[doc.object_key] = raw.raw_bytes
    fresh = deepcopy(metrics)
    fresh["sec_filing_evidence_manifest"] = deepcopy(
        packet["fundamental"]["metrics"]["sec_filing_evidence_manifest"]
    )
    return docs, store, cutoff, fresh


def section(original, role, damage=None):
    packet, _, raws, _, metrics = original
    period = metrics["operating_cash_flow_ltm"]["components"][role]
    raw = next(r for r in raws if r.provider_id == period["accession"])
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    contexts, units = primary_duration_rows(soup, period, packet["security"]["cik"])
    tables = [
        t
        for t in soup.find_all("table")
        if t.find("table") is None
        and t.find(
            "ix:nonfraction",
            attrs={"name": "us-gaap:" + period["concept"], "contextref": set(contexts)},
        )
    ]
    assert len(tables) == 1
    if damage is not None:
        damage(soup, tables[0], contexts)
        contexts, units = primary_duration_rows(soup, period, packet["security"]["cik"])
    return _primary_investing_section(
        tables[0], soup, period, packet["security"]["cik"], contexts, units
    )


def test_actual_full_feed_preserves_original_and_separate_gross_components(original):
    packet, _, _, _, metrics = original
    captured = packet["fundamental"]
    assert captured["calculation_version"] == "sec-companyfacts.v18"
    assert captured["metrics"]["capital_expenditure_ltm"]["value"] == "159000000"
    assert captured["calculation_version"] != COMPANYFACTS_CALCULATION_VERSION
    assert metrics["operating_cash_flow_ltm"]["value"] == "1264000000"
    assert metrics["capital_expenditure_rental_equipment_ltm"]["value"] == "1233000000"
    assert metrics["capital_expenditure_ppe_ltm"]["value"] == "159000000"
    capex = metrics["capital_expenditure_ltm"]
    assert capex["value"] == "1392000000"
    assert capex["coverage"]["status"] == "primary_components_proven"
    assert set(capex["components"]) == {
        "capital_expenditure_rental_equipment",
        "capital_expenditure_ppe",
    }
    assert set(capex["source_metric_ids"]) == {v["metric_id"] for v in capex["components"].values()}
    assert select_cash_flows(metrics) is None  # Existing method; not an intrinsic equity rejection.


@pytest.mark.parametrize(
    "role,subtotal,rental,ppe",
    [
        ("annual", "-4944000000", "1097000000", "157000000"),
        ("current_ytd", "-389000000", "557000000", "82000000"),
        ("prior_ytd", "-4560000000", "421000000", "80000000"),
    ],
)
def test_full_original_cash_section_and_periods(original, role, subtotal, rental, ppe):
    proven = section(original, role)
    assert proven is not None
    assert sum(Decimal(r["cash_value"]) for r in proven["investing_rows"]) == Decimal(subtotal)
    classified = {
        r["classification"]: -Decimal(r["cash_value"])
        for r in proven["investing_rows"]
        if r["classification"].startswith("capital_expenditure_")
    }
    assert classified == {
        "capital_expenditure_rental_equipment": Decimal(rental),
        "capital_expenditure_ppe": Decimal(ppe),
    }
    assert Decimal(proven["cash_subtotal"]["cash_value"]) == Decimal(subtotal)


def test_actual_raw_reader_authenticates_fresh_component_receipts(original):
    docs, store, cutoff, metrics = scope(original)
    periods = metrics["capital_expenditure_ltm"]["coverage"]["periods"]
    sources = {
        role: next(d for d in docs.values() if d.provider_id == p["accession"])
        for role, p in periods.items()
    }
    assert (
        authenticate_primary_investing_capex(
            periods,
            sources,
            original[0]["security"]["cik"],
            object_store=store,
            capital_metrics=metrics,
            capital_sources=docs,
            decision_as_of=cutoff,
        )
        is None
    )


@pytest.mark.parametrize("role", ["annual", "current_ytd", "prior_ytd"])
@pytest.mark.parametrize(
    "damage",
    [
        "broad_ppe",
        "rental_qname",
        "namespace",
        "sign",
        "unit",
        "context",
        "extra_rental",
        "missing_rental",
        "subtotal",
        "entity",
        "scope",
        "column",
        "hidden",
    ],
)
def test_wrong_or_overlapping_original_row_cannot_close_source(original, role, damage):
    def alter(soup, table, contexts):
        rental = table.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:PaymentsToAcquireEquipmentOnLease",
                "contextref": set(contexts),
            },
        )
        ppe = table.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
                "contextref": set(contexts),
            },
        )
        if damage == "broad_ppe":
            label = ppe.find_parent("tr").find("td")
            label.clear()
            label.append("Purchases of property and equipment")
        elif damage == "rental_qname":
            rental["name"] = "us-gaap:PaymentsToAcquireInvestments"
        elif damage == "namespace":
            rental["xmlns:us-gaap"] = "urn:foreign-taxonomy"
        elif damage == "sign":
            rental["sign"] = "-"
        elif damage == "unit":
            rental["unitref"] = "unknown-unit"
        elif damage == "context":
            rental["contextref"] = "unknown-period-issuer"
        elif damage == "extra_rental":
            rental.find_parent("tr").insert_after(deepcopy(rental.find_parent("tr")))
        elif damage == "missing_rental":
            rental.find_parent("tr").decompose()
        elif damage == "entity":
            soup.find("xbrli:context", id=rental["contextref"]).find(
                "xbrli:identifier"
            ).string = "0000000999"
        elif damage == "scope":
            context = soup.find("xbrli:context", id=rental["contextref"])
            scenario = soup.new_tag("xbrli:scenario")
            scenario.append(soup.new_tag("unsupported:scope"))
            context.append(scenario)
        elif damage == "column":
            rental.find_parent("td")["style"] = "display:none"
        elif damage == "hidden":
            rental["style"] = "display:none"
        else:
            subtotal = table.find(
                "ix:nonfraction",
                attrs={
                    "name": "us-gaap:NetCashProvidedByUsedInInvestingActivities",
                    "contextref": set(contexts),
                },
            )
            subtotal.string = "1"

    assert section(original, role, alter) is None


@pytest.mark.parametrize("value", ["1", "-1"])
def test_nonzero_unknown_other_is_not_a_financial_exclusion(original, value):
    def alter(soup, table, contexts):
        other = table.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:PaymentsForProceedsFromOtherInvestingActivities",
                "contextref": set(contexts),
            },
        )
        other.string = value

    assert section(original, "annual", alter) is None


@pytest.mark.parametrize("role", ["annual", "current_ytd", "prior_ytd"])
def test_aggregate_cannot_add_cf_only_or_disconnected_fleet_operand(original, role):
    metrics = deepcopy(original[4])
    metrics["capital_expenditure_rental_equipment_ltm"]["components"][role].pop(
        "primary_reconciliation"
    )
    assert _aggregate_capital_expenditure(metrics, suffix="_ltm") is None
    assert (
        metrics["capital_expenditure_total_coverage"]["reason"]
        == "rental_and_non_rental_capex_overlap_unreconciled"
    )


def test_cf_only_missing_originals_cannot_certify_fleet_plus_broad_ppe(original):
    _, facts, _, cutoff, _ = original
    metrics = normalize_companyfacts(facts, cutoff)
    assert "capital_expenditure_ltm" not in metrics
    assert metrics["capital_expenditure_total_coverage"]["status"] == "partial"


def test_ordinary_selector_keeps_both_exact_fleet_periodic_sources(original):
    _, facts, _, cutoff, _ = original
    assert {"0001364479-26-000050", "0001364479-26-000109"}.issubset(
        primary_financial_reconciliation_accessions(facts, cutoff)
    )


@pytest.mark.parametrize("damage", ["caption", "qname", "signed_amount", "deleted_row"])
def test_copied_rehashed_proof_cannot_replace_original_authority(original, damage):
    docs, store, cutoff, metrics = scope(original)
    periods = deepcopy(metrics["capital_expenditure_ltm"]["coverage"]["periods"])
    row = next(
        r
        for r in periods["current_ytd"]["investing_rows"]
        if r["classification"] == "capital_expenditure_ppe"
    )
    if damage == "caption":
        row["source_text"] = "purchases of property and equipment"
    elif damage == "qname":
        row["qname"] = "hri:PaymentsToAcquirePropertyPlantAndEquipment"
    elif damage == "signed_amount":
        row["cash_value"] = "-1"
    else:
        periods["current_ytd"]["investing_rows"].remove(row)
    sources = {
        role: next(d for d in docs.values() if d.provider_id == p["accession"])
        for role, p in periods.items()
    }
    with pytest.raises(ValueError):
        authenticate_primary_investing_capex(
            periods,
            sources,
            original[0]["security"]["cik"],
            object_store=store,
            capital_metrics=metrics,
            capital_sources=docs,
            decision_as_of=cutoff,
        )


@pytest.mark.parametrize("role", ["annual", "current_ytd", "prior_ytd"])
def test_zero_ltm_fleet_cannot_erase_positive_overlapping_period(original, role):
    metrics = deepcopy(original[4])
    metrics["capital_expenditure_rental_equipment_ltm"]["value"] = "0"
    rental = metrics["capital_expenditure_rental_equipment_ltm"]["components"][role]
    ppe = metrics["capital_expenditure_ppe_ltm"]["components"][role]
    for operand in (rental, ppe):
        proof = operand["primary_reconciliation"]
        for row in proof["investing_section"]["investing_rows"]:
            if row["classification"] == "capital_expenditure_ppe":
                row["source_text"] = "purchases of property and equipment"
        if proof["source_row"]["classification"] == "capital_expenditure_ppe":
            proof["source_row"]["source_text"] = "purchases of property and equipment"
    assert _aggregate_capital_expenditure(metrics, suffix="_ltm") is None


@pytest.mark.parametrize("damage", ["broad_total", "different_period", "disposal_netting"])
def test_overlapping_total_or_netting_cannot_replace_gross_productive_spending(original, damage):
    metrics = deepcopy(original[4])
    if damage == "broad_total":
        metrics["capital_expenditure_reported_total_ltm"] = deepcopy(
            metrics["capital_expenditure_ppe_ltm"]
        )
    elif damage == "different_period":
        metrics["capital_expenditure_rental_equipment_ltm"]["components"]["prior_ytd"]["start"] = (
            "2024-01-02"
        )
    else:
        metrics["capital_expenditure_reported_total_ltm"] = deepcopy(
            metrics["capital_expenditure_ltm"]
        )
        metrics["capital_expenditure_reported_total_ltm"]["value"] = "897000000"
    assert _aggregate_capital_expenditure(metrics, suffix="_ltm") is None


def test_standard_balance_taxonomy_still_requires_annual_fleet_source(original):
    # Isolate selector reachability from HRI's other custom-debt/source dependencies.
    facts = deepcopy(original[1])
    standard = facts["facts"]["us-gaap"]
    facts["facts"] = {
        "dei": facts["facts"]["dei"],
        "us-gaap": {
            key: standard[key]
            for key in (
                "CashAndCashEquivalentsAtCarryingValue",
                "NetCashProvidedByUsedInOperatingActivities",
                "PaymentsToAcquireEquipmentOnLease",
            )
        },
    }
    for key in ("DebtAndCapitalLeaseObligations", "LongTermDebtNoncurrent"):
        facts["facts"]["us-gaap"][key] = deepcopy(standard["CashAndCashEquivalentsAtCarryingValue"])
    expected = {"0001364479-26-000050", "0001364479-26-000109"}
    assert expected.issubset(primary_financial_reconciliation_accessions(facts, original[3]))
    del facts["facts"]["us-gaap"]["PaymentsToAcquireEquipmentOnLease"]
    # Annual operating-cash authority remains required independently of rental spending.
    assert expected.issubset(primary_financial_reconciliation_accessions(facts, original[3]))


@pytest.mark.parametrize(
    "shape", ["obsolete_annual", "mismatched_ltm", "current_point", "unknown_flow"]
)
def test_rental_selector_uses_current_operating_scope_without_obsolete_dependencies(
    original, shape
):
    facts = deepcopy(original[1])
    standard = facts["facts"]["us-gaap"]
    facts["facts"] = {
        "dei": facts["facts"]["dei"],
        "us-gaap": {
            key: standard[key]
            for key in (
                "CashAndCashEquivalentsAtCarryingValue",
                "NetCashProvidedByUsedInOperatingActivities",
                "PaymentsToAcquireEquipmentOnLease",
            )
        },
    }
    for key in ("DebtAndCapitalLeaseObligations", "LongTermDebtNoncurrent"):
        facts["facts"]["us-gaap"][key] = deepcopy(standard["CashAndCashEquivalentsAtCarryingValue"])
    fleet = facts["facts"]["us-gaap"]["PaymentsToAcquireEquipmentOnLease"]["units"]["USD"]
    if shape in {"obsolete_annual", "mismatched_ltm"}:
        years = {2018} if shape == "obsolete_annual" else {2018, 2019}
        fleet[:] = [f for f in fleet if int(f["end"][:4]) in years]
        assert fleet
    elif shape == "current_point":
        fleet[:] = [f for f in fleet if f["accn"] == "0001364479-26-000109"]
    else:
        del facts["facts"]["us-gaap"]["NetCashProvidedByUsedInOperatingActivities"]
    selected = primary_financial_reconciliation_accessions(facts, original[3])
    assert not any(a[11:13] in {"18", "19", "20"} for a in selected)
    # Obsolete rental-only periods stay excluded; current OCF authority includes its annual.
    assert {"0001364479-26-000050", "0001364479-26-000109"}.issubset(selected)


@pytest.mark.parametrize(
    "namespace", ["http://fasbXorg/us-gaap/2026", "https://fasb-org/us-gaap/2026"]
)
def test_fasb_host_is_literal_in_producer_and_original_cash_readback(original, namespace):
    from quant_research.processing.normalize import normalize_document
    from tests.test_current_economic_components import _changed

    docs, store, cutoff, metrics = scope(original)
    period = deepcopy(metrics["operating_cash_flow_ltm"]["components"]["current_ytd"])
    raw = next(r for r in original[2] if r.provider_id == period["accession"])
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    contexts, _ = primary_duration_rows(soup, period, original[0]["security"]["cik"])
    for fact in soup.find_all(
        "ix:nonfraction",
        attrs={"name": "us-gaap:" + period["concept"], "contextref": set(contexts)},
    ):
        fact["xmlns:us-gaap"] = namespace
    changed = _changed(raw, soup)
    updated = normalize_companyfacts(
        original[1], cutoff, primary_documents=[r if r is not raw else changed for r in original[2]]
    )
    assert updated.get("capital_expenditure_ltm", {}).get("coverage", {}).get("status") != (
        "primary_components_proven"
    )
    doc = next(d for d in docs.values() if d.provider_id == period["accession"])
    doc.sha256 = sha256(changed.raw_bytes).hexdigest()
    doc.provider_metadata = changed.provider_metadata
    doc.normalized_text = normalize_document(changed).text
    doc.normalized_text_sha256 = sha256(doc.normalized_text.encode()).hexdigest()
    doc.object_key = store.put_immutable("sec_edgar", doc.provider_id, changed.raw_bytes)
    with pytest.raises(ValueError, match="original operating cash source"):
        authenticate_primary_investing_capex(
            {"current_ytd": period},
            {"current_ytd": doc},
            original[0]["security"]["cik"],
            object_store=store,
            operating_only=True,
        )


def persisted_scope(session, original):
    from quant_research.db.models import Document, FundamentalSnapshot, Security, Source
    from quant_research.services.fundamentals import persist_fundamentals
    from tests.test_prgs_investing_capex import _model_row

    packet, facts, raws, cutoff, _ = original
    security = _model_row(Security, packet["security"])
    session.add(security)
    for row in packet["sources"]:
        session.add(_model_row(Source, row))
    documents = {d["id"]: _model_row(Document, d) for d in packet["documents"]}
    session.add_all(documents.values())
    captured = _model_row(FundamentalSnapshot, packet["fundamental"])
    session.add(captured)
    session.flush()
    fresh = persist_fundamentals(
        session,
        security,
        facts,
        cutoff + timedelta(microseconds=1),
        filing_evidence_manifest=deepcopy(captured.metrics["sec_filing_evidence_manifest"]),
        share_actions_coverage=deepcopy(captured.metrics["share_actions_coverage"]),
        primary_filing_documents=raws,
    )
    store = scope(original)[1]
    return security, captured, fresh, documents, store


def test_actual_persistence_renews_version_without_retagging_captured_history(session, original):
    from quant_research.db.models import CapitalStructureSnapshot
    from quant_research.services.event_underwriting import _event_flow_inputs
    from quant_research.services.fundamentals import (
        CAPITAL_STRUCTURE_CALCULATION_VERSION,
        build_capital_structure,
        capital_inputs_are_compatible,
        persist_fundamentals,
    )
    from quant_research.services.research_errors import ResearchReadinessError

    security, captured, fresh, _, _ = persisted_scope(session, original)
    assert fresh.id != captured.id
    assert fresh.calculation_version == COMPANYFACTS_CALCULATION_VERSION
    assert captured.calculation_version == "sec-companyfacts.v18"
    assert captured.metrics["capital_expenditure_ltm"]["value"] == "159000000"
    assert fresh.metrics["capital_expenditure_ltm"]["value"] == "1392000000"
    # v24 wrote 7,944m: the 32m current caption plus the note's 27m current principal again.
    # Containment of the 27m needs an explicit note proof, so the capital snapshot is held.
    coverage = fresh.metrics["debt_balance_sheet_coverage"]
    assert coverage["status"] == "current_borrowing_reconciliation_required"
    assert "debt_total" not in fresh.metrics
    assert build_capital_structure(session, security, fresh, original[3]) is None
    # The v24 capital values stay unusable: old normalizer, and no proven current debt.
    v24_capital = CapitalStructureSnapshot(
        cash=Decimal("43000000"),
        debt=Decimal("7944000000"),
        current_shares=Decimal("33431444"),
        other_senior_claims=Decimal("0"),
        source_document_ids=fresh.source_document_ids,
        calculation_version=CAPITAL_STRUCTURE_CALCULATION_VERSION,
    )
    assert not capital_inputs_are_compatible(v24_capital, captured)
    assert not capital_inputs_are_compatible(v24_capital, fresh)
    assert (
        persist_fundamentals(
            session,
            security,
            original[1],
            fresh.as_of,
            filing_evidence_manifest=fresh.metrics["sec_filing_evidence_manifest"],
            share_actions_coverage=fresh.metrics["share_actions_coverage"],
            primary_filing_documents=original[2],
        ).id
        == fresh.id
    )
    with pytest.raises(ResearchReadinessError, match="event_underwriting_missing_compatible"):
        _event_flow_inputs(fresh, original[3])
    assert select_cash_flows(fresh.metrics) is None


def _bind_stale_capex_control(security, captured, fresh, docs, store):
    from quant_research.services.sec_evidence_resolution import (
        authenticated_treasury_income_forecast,
    )

    # Only the capex generation is stale in this explicit synthetic rejection control.
    # Current source authority comes from unchanged full originals, never a fabricated zero.
    security._fixture_cash_metrics = deepcopy(fresh.metrics)
    for key in tuple(security._fixture_cash_metrics):
        if key.startswith("capital_expenditure"):
            security._fixture_cash_metrics.pop(key)
    security._fixture_cash_metrics.update(
        {
            key: deepcopy(value)
            for key, value in captured.metrics.items()
            if key.startswith("capital_expenditure")
        }
    )
    security._fixture_treasury_assessment = authenticated_treasury_income_forecast(
        SimpleNamespace(
            metrics=security._fixture_cash_metrics,
            as_of=fresh.as_of,
            calculation_version=fresh.calculation_version,
            security_id=security.id,
        ),
        docs,
        security.cik,
        fresh.as_of,
        object_store=store,
    )


@pytest.mark.parametrize("stripped", [False, True])
def test_old_or_stripped_cash_contract_cannot_publish_against_fresh_fleet_source(
    session, original, stripped
):
    from quant_research.domain.financials import TargetPriceContract
    from quant_research.services.research_valuation import authenticate_cash_capex_contract
    from tests.trade_ready_support import _valuation_assumptions

    security, captured, fresh, docs, store = persisted_scope(session, original)
    # Explicit synthetic forecast contract exercises authority; this is not HRI underwriting.
    _bind_stale_capex_control(security, captured, fresh, docs, store)
    from quant_research.clock import SimulationClock, use_clock

    with use_clock(SimulationClock(original[3])):
        payload = _valuation_assumptions(security)["valuation_contract"]
    if stripped:
        payload["scenario"]["scenario_id"] = "manual-stripped-fleet-source"
        payload["scenario"]["source_assumption_snapshot"] = {
            key: value
            for key, value in payload["scenario"]["source_assumption_snapshot"].items()
            if not key.startswith("economic_capex_")
        }
    contract = TargetPriceContract.model_validate(payload)
    with pytest.raises(ValueError, match="economic capex"):
        authenticate_cash_capex_contract(
            contract,
            fresh,
            session=session,
            filing_documents_by_id=docs,
            object_store=store,
            decision_as_of=original[3],
        )


@pytest.mark.parametrize("stripped", [False, True])
def test_new_cached_cash_boundary_rejects_old_fleet_source(session, original, stripped):
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.db.models import Candidate, ResearchSnapshot, ValuationRun
    from quant_research.services.research_decisions import ResearchDecisionService
    from tests.test_prgs_investing_capex import _model_row
    from tests.trade_ready_support import _valuation_assumptions

    security, captured, fresh, docs, store = persisted_scope(session, original)
    _bind_stale_capex_control(security, captured, fresh, docs, store)
    with use_clock(SimulationClock(original[3])):
        payload = _valuation_assumptions(security)["valuation_contract"]
    if stripped:
        payload["scenario"]["scenario_id"] = "manual-stripped-fleet-source"
        payload["scenario"]["source_assumption_snapshot"] = {
            key: value
            for key, value in payload["scenario"]["source_assumption_snapshot"].items()
            if not key.startswith("economic_capex_")
        }
    candidate = _model_row(Candidate, original[0]["candidate"])
    candidate.feature_snapshot_id = UUID(original[0]["candidate"]["feature_snapshot_id"])
    session.add(candidate)
    session.flush()
    valuation = ValuationRun(
        candidate_id=candidate.id,
        method="synthetic_cached_forecast_control",
        as_of=original[3],
        inputs=deepcopy(payload),
        outputs={},
        calculation_version="scenario-valuation.v2",
        valid=True,
    )
    session.add(valuation)
    session.flush()
    research = ResearchSnapshot(
        candidate_id=candidate.id,
        version=1,
        as_of=original[3],
        valuation_run_id=valuation.id,
        payload={
            "assumptions": {"valuation_contract": payload},
            "input_lineage": {"fundamental_snapshot_id": str(fresh.id)},
        },
        evidence_hash="synthetic-cached-forecast-control",
        readiness_failures=[],
    )
    session.add(research)
    session.flush()
    with use_clock(SimulationClock(original[3])), pytest.raises(ValueError, match="economic capex"):
        ResearchDecisionService(session, object_store=store)._authenticate_new_cash_approval(
            candidate, research
        )
