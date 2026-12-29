"""Full retained PRGS sources test capex coverage, not candidate admission.

All hostile variants are synthetic source/proof transformations. Original acquisition,
capital and stale claim clocks are preserved in the point-in-time diagnostic replay.
"""

import gzip
import json
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from quant_research.db.models import (
    Document,
    FundamentalSnapshot,
    PriceBar,
    Security,
    SecurityEligibilitySnapshot,
    Source,
)
from quant_research.db.session import Base
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.investing import (
    _primary_investing_section,
    primary_investing_row_classification,
)
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.inline_xbrl import primary_duration_rows
from quant_research.processing.reverse_cash_flows import select_cash_flows
from quant_research.services.coverage_authentication import (
    claims_coverage_screen,
    complete_economic_capex,
    resolved_capex_coverage,
)
from quant_research.services.event_underwriting import _event_flow_inputs
from quant_research.services.fundamentals import build_capital_structure, persist_fundamentals
from quant_research.services.research_candidates import finding_qualifies_for_candidate
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding
from tests.test_current_economic_components import (
    _changed,
    _scope,
    _source_store,
)

FIXTURES = Path(__file__).parent / "fixtures" / "prgs_investing_capex"


def _packet():
    packet = json.loads(gzip.decompress((FIXTURES / "packet.json.gz").read_bytes()))
    facts_bytes = gzip.decompress((FIXTURES / "companyfacts.json.gz").read_bytes())
    assert sha256(facts_bytes).hexdigest() == packet["companyfacts_sha256"]
    raws = []
    for document in packet["documents"]:
        if "fixture_raw_file" not in document:
            continue
        body = gzip.decompress((FIXTURES / document["fixture_raw_file"]).read_bytes())
        assert sha256(body).hexdigest() == document["sha256"]
        data = {
            key: document[key]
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
        raws.append(RawDocument(**data, **document["source"], raw_bytes=body))
    return json.loads(facts_bytes), raws, datetime.fromisoformat(packet["cutoff"]), packet


@pytest.fixture(scope="module")
def original():
    facts, raws, cutoff, packet = _packet()
    return (
        facts,
        raws,
        cutoff,
        packet,
        normalize_companyfacts(facts, cutoff, primary_documents=raws),
    )


def _section(original, role, soup=None):
    _, raws, _, _, metrics = original
    period = metrics["operating_cash_flow_ltm"]["components"][role]
    raw = next(raw for raw in raws if raw.provider_id == period["accession"])
    soup = soup or BeautifulSoup(raw.raw_bytes, "lxml")
    contexts, units = primary_duration_rows(soup, period, "0000876167")
    tables = [
        table
        for table in soup.find_all("table")
        if not table.find("table")
        and table.find(
            "ix:nonfraction",
            attrs={"name": "us-gaap:" + period["concept"], "contextref": set(contexts)},
        )
    ]
    assert len(tables) == 1
    return _primary_investing_section(tables[0], soup, period, "0000876167", contexts, units)


@pytest.mark.parametrize(
    ("role", "subtotal", "capex"),
    [
        ("annual", "-26919000", "5702000"),
        ("current_ytd", "-6264000", "6264000"),
        ("prior_ytd", "-23493000", "2840000"),
    ],
)
def test_original_full_statement_is_complete_without_counting_acquisition_cash(
    original, role, subtotal, capex
):
    section = _section(original, role)
    assert section is not None
    assert section["cash_subtotal"]["cash_value"] == subtotal
    rows = section["investing_rows"]
    assert sum(Decimal(row["cash_value"]) for row in rows) == Decimal(subtotal)
    assert -sum(
        Decimal(row["cash_value"])
        for row in rows
        if row["classification"].startswith("capital_expenditure_")
    ) == Decimal(capex)
    assert any(row["classification"] == "business_acquisition" for row in rows)
    if role == "annual":
        zero_rows = [row for row in rows if row["classification"] == "reported_zero_investment"]
        assert len(zero_rows) == 2
        assert all(Decimal(row["value"]) == Decimal(row["cash_value"]) == 0 for row in zero_rows)


@pytest.mark.parametrize("role", ["annual", "current_ytd", "prior_ytd"])
def test_source_serializer_roundtrip_is_a_positive_control(original, role):
    assert _section(original, role) is not None
    period = original[4]["operating_cash_flow_ltm"]["components"][role]
    raw = next(raw for raw in original[1] if raw.provider_id == period["accession"])
    assert _section(
        original, role, BeautifulSoup(str(BeautifulSoup(raw.raw_bytes, "lxml")), "lxml")
    )


@pytest.mark.parametrize(
    "damage",
    [
        "duplicate_header",
        "duplicate_subtotal",
        "wrong_header",
        "wrong_subtotal_caption",
        "subtotal_amount",
        "missing_acquisition",
        "acquisition_caption",
        "acquisition_concept",
        "acquisition_other_standard_concept",
        "unknown_nonzero",
        "hidden_unknown_zero",
        "software_cash",
        "intangible_cash",
        "broad_overlap",
        "investment_positive",
        "investment_negative",
        "investment_nil",
        "zero_namespace",
        "investment_unit",
        "investment_product_unit",
        "investment_wrong_context",
        "investment_wrong_column",
        "investment_display_mismatch",
        "acquisition_sign",
    ],
)
def test_source_damage_cannot_certify_the_whole_investing_interval(original, damage):
    assert _section(original, "annual") is not None
    raw = next(raw for raw in original[1] if raw.provider_metadata["form"] == "10-K")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    investment = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:PaymentsToAcquireInvestments", "contextref": "c-1"},
    )
    acquisition = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:PaymentsToAcquireBusinessesNetOfCashAcquired", "contextref": "c-1"},
    )
    subtotal = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:NetCashProvidedByUsedInInvestingActivities", "contextref": "c-1"},
    )
    table = subtotal.find_parent("table")
    header = next(
        row
        for row in table.find_all("tr")
        if row.get_text(strip=True) == "Cash flows used in investing activities:"
    )
    if damage == "duplicate_header":
        header.insert_after(deepcopy(header))
    elif damage == "duplicate_subtotal":
        subtotal.find_parent("tr").insert_after(deepcopy(subtotal.find_parent("tr")))
    elif damage == "wrong_header":
        header.find("td").string = "Expected future investing activities:"
    elif damage == "wrong_subtotal_caption":
        subtotal.find_parent("tr").find("td").string = "Investment fair value"
    elif damage == "subtotal_amount":
        subtotal.string = "26,920"
    elif damage == "missing_acquisition":
        acquisition.find_parent("tr").decompose()
    elif damage == "acquisition_caption":
        acquisition.find_parent("tr").find("td").string = "Payments for productive assets"
    elif damage == "acquisition_concept":
        acquisition["name"] = "prgs:PaymentsToAcquireBusinessesNetOfCashAcquired"
    elif damage == "acquisition_other_standard_concept":
        acquisition["name"] = "us-gaap:PaymentsForProceedsFromBusinessesAndInterestInAffiliates"
    elif damage == "acquisition_sign":
        acquisition["sign"] = "-"
    elif damage in {"investment_positive", "investment_negative", "investment_display_mismatch"}:
        investment["format"] = "ixt:num-dot-decimal"
        investment.string = "1"
        if damage == "investment_negative":
            investment["sign"] = "-"
        elif damage == "investment_display_mismatch":
            investment["scale"] = "0"
            investment.string = "—"
    elif damage == "investment_nil":
        investment["xsi:nil"] = "true"
    elif damage == "zero_namespace":
        investment["xmlns:ixt"] = "https://invalid.example/transform"
    elif damage in {"investment_unit", "investment_product_unit"}:
        unit = soup.find("xbrli:unit", attrs={"id": investment["unitref"]})
        if damage == "investment_unit":
            unit.find("xbrli:measure").string = "xbrli:shares"
        else:
            unit.append(deepcopy(unit.find("xbrli:measure")))
    elif damage == "investment_wrong_context":
        investment["contextref"] = "c-15"
        investment["format"] = "ixt:num-dot-decimal"
        investment.string = "1"
    elif damage == "investment_wrong_column":
        cells = investment.find_parent("tr").find_all("td", recursive=False)
        cell = investment.find_parent("td")
        cells[-1].append(investment.extract())
        cell.string = "1"
    else:
        row = deepcopy(investment.find_parent("tr"))
        item = row.find("ix:nonfraction", attrs={"contextref": "c-1"})
        item["name"] = {
            "software_cash": "us-gaap:PaymentsForSoftware",
            "intangible_cash": "us-gaap:PaymentsToAcquireIntangibleAssets",
            "broad_overlap": "us-gaap:PaymentsToAcquireProductiveAssets",
        }.get(damage, "prgs:UnclassifiedInvestment")
        row.find("td").string = {
            "software_cash": "Payments associated with capitalized software development",
            "intangible_cash": "Purchases of intangible assets",
            "broad_overlap": "Capital expenditures",
        }.get(damage, "Unmodeled investment")
        if damage == "hidden_unknown_zero":
            row["style"] = "display:none"
        elif damage != "unknown_zero":
            item["format"] = "ixt:num-dot-decimal"
            item.string = "1"
        subtotal.find_parent("tr").insert_before(row)
    assert _section(original, "annual", soup) is None


def test_a_visible_zero_unknown_row_is_carried_as_immaterial(original):
    raw = next(raw for raw in original[1] if raw.provider_metadata["form"] == "10-K")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    investment = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:PaymentsToAcquireInvestments", "contextref": "c-1"},
    )
    subtotal = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:NetCashProvidedByUsedInInvestingActivities", "contextref": "c-1"},
    )
    row = deepcopy(investment.find_parent("tr"))
    row.find("ix:nonfraction", attrs={"contextref": "c-1"})["name"] = "prgs:UnclassifiedInvestment"
    row.find("td").string = "Unmodeled investment"
    subtotal.find_parent("tr").insert_before(row)
    section = _section(original, "annual", soup)
    # A row that moves no cash cannot hide capex; the hidden and nonzero variants still hold.
    assert section is not None
    assert [
        (r["classification"], r["cash_value"])
        for r in section["investing_rows"]
        if r["source_text"] == "unmodeled investment"
    ] == [("immaterial_unclassified", "0")]
    assert section["immaterial_unclassified_bound"]["unclassified_cash"] == "0"


@pytest.mark.parametrize("cash,tagged", [("1", "1"), ("-1", "1"), ("0", "1"), ("NaN", "0")])
def test_generic_investment_rule_requires_individual_finite_tagged_and_displayed_zero(cash, tagged):
    row = {
        "concept": "PaymentsToAcquireInvestments",
        "source_text": "purchases of investments",
        "cash_value": "0",
        "value": "0",
    }
    assert primary_investing_row_classification(row) == "reported_zero_investment"
    row.update(cash_value=cash, value=tagged)
    assert primary_investing_row_classification(row) is None


@pytest.mark.parametrize(
    "damage", ["custom_concept", "wrong_caption", "other_zero_concept", "tagged_nonfinite"]
)
def test_reported_zero_is_not_a_generic_unknown_investment_exemption(damage):
    row = {
        "concept": "ProceedsFromSaleMaturityAndCollectionsOfInvestments",
        "source_text": "sales and maturities of investments",
        "cash_value": "0",
        "value": "0",
    }
    assert primary_investing_row_classification(row) == "reported_zero_investment"
    if damage == "custom_concept":
        row["concept"] = "prgs:" + row["concept"]
    elif damage == "wrong_caption":
        row["source_text"] = "Unclassified intangible investment"
    elif damage == "other_zero_concept":
        row["concept"] = "PaymentsToAcquireInvestments"
    else:
        row["value"] = "NaN"
    assert primary_investing_row_classification(row) is None


@pytest.mark.parametrize(
    "concept",
    ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireBusinessesNetOfCashAcquired"],
)
def test_canonical_empty_separator_filter_cannot_hide_a_monetary_cell(concept):
    facts, raws, cutoff, _ = _packet()
    scope = _scope(facts, raws, cutoff)
    flows = select_cash_flows(scope[1].metrics)
    assert complete_economic_capex(
        resolved_capex_coverage(
            *scope[:2], flows, {}, scope[2], cutoff, object_store=_source_store(scope[2])
        )
    )
    index = next(i for i, raw in enumerate(raws) if raw.provider_metadata["form"] == "10-K")
    soup = BeautifulSoup(raws[index].raw_bytes, "lxml")
    item = soup.find("ix:nonfraction", attrs={"name": "us-gaap:" + concept, "contextref": "c-1"})
    item["style"] = "display:none"
    raws[index] = _changed(raws[index], soup)
    security, fundamental, docs, _ = _scope(facts, raws, cutoff)
    flows = select_cash_flows(fundamental.metrics)
    coverage = resolved_capex_coverage(
        security, fundamental, flows, {}, docs, cutoff, object_store=_source_store(docs)
    )
    assert not complete_economic_capex(coverage)
    with pytest.raises(
        ResearchReadinessError, match="event_underwriting_incomplete_economic_capex"
    ):
        _event_flow_inputs(fundamental, cutoff, capex_coverage=coverage)


def _model_row(model, values):
    converted = {}
    for column in model.__table__.columns:
        if column.key not in values:
            continue
        value = values[column.key]
        if value is not None:
            kind = column.type.python_type
            if kind in {UUID, Decimal, datetime, date}:
                value = kind.fromisoformat(value) if kind in {datetime, date} else kind(value)
        converted[column.key] = value
    return model(**converted)


@pytest.fixture(scope="module")
def persisted(original):
    facts, raws, cutoff, packet, _ = original
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        binding = packet["market_binding"]
        security = _model_row(Security, binding["security"])
        eligibility = _model_row(SecurityEligibilitySnapshot, binding["eligibility"])
        for key in binding["eligibility"]:
            if hasattr(Security, key) and key not in {"id", "security_id", "created_at"}:
                setattr(security, key, getattr(eligibility, key))
        price = _model_row(PriceBar, binding["price_bar"])
        security.last_price, security.market_data_as_of = price.close, price.timestamp
        session.add_all([security, eligibility, price])
        docs, sources = {}, {}
        for saved in packet["documents"]:
            source_id = UUID(saved["source_id"])
            if source_id not in sources:
                source = saved["source"]
                sources[source_id] = Source(
                    id=source_id,
                    name=source["source_name"],
                    source_type=source["source_type"],
                    evidence_tier=source["evidence_tier"],
                )
                session.add(sources[source_id])
            doc = _model_row(Document, saved)
            raw = next((r for r in raws if r.provider_id == doc.provider_id), None)
            if raw is not None:
                doc._fixture_raw_bytes = raw.raw_bytes
            docs[str(doc.id)] = doc
            session.add(doc)
        session.flush()
        retained = packet["fundamental"]["metrics"]
        fundamental = persist_fundamentals(
            session,
            security,
            facts,
            cutoff,
            raw_object_key=packet["companyfacts_key"],
            filing_evidence_manifest=deepcopy(retained["sec_filing_evidence_manifest"]),
            share_actions_coverage=deepcopy(retained["share_actions_coverage"]),
            primary_filing_documents=raws,
        )
        capital = build_capital_structure(session, security, fundamental, cutoff)
        assert capital is not None and capital.debt == Decimal("1232635000")
        session.commit()
        yield security, fundamental, docs, cutoff, session
    engine.dispose()


def test_original_persistence_event_inputs_and_reverse_diagnostic_keep_claim_holds(persisted):
    security, fundamental, docs, cutoff, session = persisted
    claims, review_required = claims_coverage_screen(security, fundamental, cutoff, docs)
    assert review_required and claims["coverage_status"] == "incomplete"
    assert cutoff - datetime.fromisoformat(claims["manifest_cutoff"]) > timedelta(hours=2)
    flows = select_cash_flows(fundamental.metrics)
    store = _source_store(
        {key: doc for key, doc in docs.items() if hasattr(doc, "_fixture_raw_bytes")}
    )
    coverage = resolved_capex_coverage(
        security, fundamental, flows, claims, docs, cutoff, object_store=store
    )
    assert complete_economic_capex(coverage)
    assert coverage["status"] == "source_reconciled_components"
    assert _event_flow_inputs(fundamental, cutoff, capex_coverage=coverage)[:4] == (
        Decimal("328272000"),
        Decimal("9126000"),
        Decimal("72436000"),
        Decimal("58736000"),
    )
    reasons = []
    finding = build_reverse_expectations_finding(
        session, security, cutoff, unavailable_input_reasons=reasons, object_store=store
    )
    assert finding is not None and not reasons
    assert not finding_qualifies_for_candidate(finding)
    assert "Complete economic-capex bridge" not in finding.missing_core_evidence
    assert any("claims review" in reason for reason in finding.missing_core_evidence)
    # Unresolved treasury income takes the cash-yield haircut; the claims hold still applies.
    snapshot = finding.preliminary_valuation["valuation_contract"]["source_assumption_snapshot"]
    assessment = json.loads(snapshot["treasury_income_forecast"])
    assert assessment["method"] == "cash_balance_yield_bound"
    assert assessment["fallback_from"] == {
        "status": "unresolved",
        "reason": "treasury primary statement unavailable or ambiguous",
    }
    assert "Treasury income normalization for the endogenous-growth model" not in (
        finding.missing_core_evidence
    )


@pytest.mark.parametrize("role", ["annual", "current_ytd", "prior_ytd"])
@pytest.mark.parametrize(
    "damage",
    [
        "hash",
        "accepted_clock",
        "source_url",
        "component_unit",
        "component_period",
        "component_amount",
        "missing_period",
        "missing_row",
        "classification",
        "zero_amount",
        "document_missing",
        "document_observation_future",
        "document_issuer",
        "source_text",
    ],
)
def test_full_source_consumer_rejects_each_corrupted_period(persisted, original, role, damage):
    security, saved, saved_docs, cutoff, _ = persisted
    fundamental = FundamentalSnapshot(
        id=saved.id,
        security_id=saved.security_id,
        as_of=saved.as_of,
        metrics=deepcopy(saved.metrics),
        calculation_version=saved.calculation_version,
    )
    docs = dict(saved_docs)
    payload = fundamental.metrics["capital_expenditure_ltm"]
    period = payload["coverage"]["periods"][role]
    component = payload["components"]["capital_expenditure_ppe"]["components"][role]
    proof = period["primary_reconciliation"]
    if damage == "hash":
        proof["raw_sha256"] = "0" * 64
    elif damage == "accepted_clock":
        proof["accepted_at"] = (cutoff + timedelta(seconds=1)).isoformat()
    elif damage == "source_url":
        proof["source_url"] = "https://www.sec.gov/Archives/edgar/data/999/other.htm"
    elif damage.startswith("component_"):
        component[
            {"component_unit": "unit", "component_period": "end", "component_amount": "value"}[
                damage
            ]
        ] = {"component_unit": "EUR", "component_period": "2026-09-01", "component_amount": "1"}[
            damage
        ]
    elif damage == "missing_period":
        del payload["coverage"]["periods"][role]
    elif damage == "missing_row":
        period["investing_rows"].pop()
    elif damage == "classification":
        period["investing_rows"][0]["classification"] = "financial_investment"
    elif damage == "zero_amount":
        row = next(
            (row for row in period["investing_rows"] if row["value"] == "0"),
            period["investing_rows"][0],
        )
        row["value"] = "1"
    else:
        original_doc = next(
            doc for doc in saved_docs.values() if doc.provider_id == period["accession"]
        )
        if damage == "document_missing":
            docs.pop(str(original_doc.id))
        else:
            source_row = next(
                d for d in original[3]["documents"] if d["id"] == str(original_doc.id)
            )
            doc = _model_row(Document, source_row)
            doc.source = original_doc.source
            if damage == "document_observation_future":
                doc.retrieved_at = cutoff + timedelta(seconds=1)
            elif damage == "document_issuer":
                doc.provider_metadata = deepcopy(doc.provider_metadata) | {
                    "issuer_cik": "0000000999"
                }
            else:
                doc.normalized_text = doc.normalized_text.replace(
                    period["source_lines"][0], "Future plans"
                )
            docs[str(doc.id)] = doc
    flows = select_cash_flows(fundamental.metrics)
    store = _source_store(
        {key: doc for key, doc in docs.items() if hasattr(doc, "_fixture_raw_bytes")}
    )
    if damage in {"missing_row", "classification", "zero_amount"}:
        with pytest.raises(ValueError, match="original capex (?:row inventory|fact identity)"):
            resolved_capex_coverage(
                security, fundamental, flows, {}, docs, cutoff, object_store=store
            )
        return
    coverage = resolved_capex_coverage(
        security, fundamental, flows, {}, docs, cutoff, object_store=store
    )
    assert not complete_economic_capex(coverage)
    with pytest.raises(
        ResearchReadinessError, match="event_underwriting_incomplete_economic_capex"
    ):
        _event_flow_inputs(fundamental, cutoff, capex_coverage=coverage)
