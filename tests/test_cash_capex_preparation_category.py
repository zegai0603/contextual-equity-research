"""WGO's PP&E-only capex takes an assumed reserve at quarter size.

The authentic filings show one PP&E purchase line beside non-productive investing rows,
so the reserve is the larger of LTM unspecified net investing receipts and 10% of LTM
PP&E capex. Changed metadata and statement cases are synthetic adverse controls.
"""

import gzip
import json
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import func, select

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import (
    Document,
    FundamentalSnapshot,
    PortfolioSnapshot,
    ResearchApproval,
    ResearchSnapshot,
    Security,
    Source,
    ValuationRun,
)
from quant_research.domain.financials import TargetPriceContract
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.reverse_cash_flows import select_cash_flows
from quant_research.services.autonomous_assumptions import deterministic_research_assumptions
from quant_research.services.autonomous_research import AutonomousResearchPolicy
from quant_research.services.coverage_authentication import (
    complete_economic_capex,
    resolved_capex_coverage,
)
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_valuation import authenticate_cash_capex_contract
from quant_research.services.research_workflow import ResearchWorkflow
from quant_research.storage import MemoryObjectStore

FIXTURE = Path(__file__).parent / "fixtures/wgo_capex_category"
REASON = "economic_capex_source_coverage_incomplete"
RESERVE_LABEL = "assumed_ppe_only_capex_reserve_deducted"
# Authentic WGO LTM: PP&E 39.4 + 16.8 - 29.2 = 27.0m; other, net 2.4 + 0.1 - 1.6 = 0.9m.
RESERVE = max(Decimal("900000"), Decimal("0.10") * Decimal("27000000"))
# Synthetic control only: WGO's authentic treasury assessment is unresolved and takes the
# cash-yield haircut (pinned in test_authentic_unresolved_treasury_haircut_reaches_capex_hold).
SYNTHETIC_TREASURY = {
    "contract": "sec-treasury-income-assessment.v1",
    "status": "not_identified",
    "limitation": "Synthetic control isolating the WGO capex hold; not an issuer assessment.",
}


@pytest.fixture
def capex_gate(monkeypatch):
    from quant_research.services import sec_evidence_resolution

    # The screen, underwriting and publication share this module's resolved assessment.
    monkeypatch.setattr(
        sec_evidence_resolution,
        "authenticated_treasury_income_forecast",
        lambda *args, **kwargs: deepcopy(SYNTHETIC_TREASURY),
    )


@pytest.fixture(scope="module")
def originals():
    bindings = json.loads((FIXTURE / "source-bindings.json").read_text())["files"]
    for name, binding in bindings.items():
        assert sha256((FIXTURE / name).read_bytes()).hexdigest() == binding["fixture_sha256"]
    native = json.loads(gzip.decompress((FIXTURE / "packet.json.gz").read_bytes()))
    facts = json.loads(gzip.decompress((FIXTURE / "companyfacts-parsed.json.gz").read_bytes()))
    metadata = json.loads(gzip.decompress((FIXTURE / "original-metadata.json.gz").read_bytes()))
    raw = []
    for item in metadata:
        body = gzip.decompress((FIXTURE / (item["provider_id"] + ".gz")).read_bytes())
        assert sha256(body).hexdigest() == bindings[item["provider_id"] + ".gz"]["logical_sha256"]
        raw.append(RawDocument.model_validate(item | {"raw_bytes": body}))
    fresh = normalize_companyfacts(
        facts, datetime.fromisoformat(native["fundamental"]["as_of"]), primary_documents=raw
    )
    assert fresh["operating_cash_flow_ltm"]["value"] == "207600000"
    assert Decimal(fresh["capital_expenditure_ltm"]["value"]) == Decimal("27000000")
    return native, raw, fresh


def row(model, data):
    values = deepcopy(data)
    values.pop("embedding", None)  # recorded before the column was dropped
    for column in model.__table__.columns:
        value = values.get(column.key)
        if value is None:
            continue
        kind = column.type.python_type
        if kind is UUID:
            values[column.key] = UUID(value)
        elif kind is Decimal:
            values[column.key] = Decimal(value)
        elif kind in (datetime, date):
            values[column.key] = kind.fromisoformat(value)
        elif getattr(column.type, "enum_class", None):
            values[column.key] = kind(value)
    return model(**values)


def scope(originals):
    native, raw, fresh = originals
    security = row(Security, native["security"])
    sources = {s["id"]: row(Source, s) for s in native["sources"]}
    documents, store = {}, MemoryObjectStore()
    bodies = {r.provider_id: r.raw_bytes for r in raw}
    for item in native["documents"]:
        document = row(Document, item)
        document.source = sources[item["source_id"]]
        documents[str(document.id)] = document
        if document.provider_id in bodies:
            store.objects[document.object_key] = bodies[document.provider_id]
    fundamental = row(FundamentalSnapshot, native["fundamental"])
    fundamental.id = uuid4()  # Disposable fresh producer snapshot, never a native update.
    fundamental.metrics = deepcopy(fundamental.metrics) | deepcopy(fresh)
    fundamental.calculation_version = COMPANYFACTS_CALCULATION_VERSION
    return security, fundamental, documents, datetime.fromisoformat(native["cutoff"]), store


def resolution(data):
    security, fundamental, documents, cutoff, store = data
    return resolved_capex_coverage(
        security,
        fundamental,
        select_cash_flows(fundamental.metrics),
        {},
        documents,
        cutoff,
        object_store=store,
        review_cash=True,
    )


def candidate(session, originals, data):
    from quant_research.domain.enums import DetectorType
    from quant_research.services.evaluation_gates import detector_maturity
    from quant_research.services.fundamentals import build_capital_structure
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
    from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding

    security, fundamental, documents, cutoff, store = data
    session.add_all([security, fundamental, *documents.values()])
    session.flush()
    capital = build_capital_structure(session, security, fundamental, cutoff)
    assert capital is not None
    session.commit()
    price = originals[0]["price"]
    inputs = ReverseExpectationsInputs(
        fundamental,
        capital,
        (Decimal(price[0]), datetime.fromisoformat(price[1]), price[2]),
        detector_maturity(session, DetectorType.REVERSE_EXPECTATIONS),
        documents,
    )
    with use_clock(SimulationClock(cutoff)):
        finding = build_reverse_expectations_finding(
            session, security, cutoff, inputs=inputs, object_store=store
        )
        assert finding is not None
        workflow = ResearchWorkflow(session, object_store=store)
        result = workflow.record_finding(finding)
    return result, workflow


def contract(session, originals, data):
    security, _, _, cutoff, _ = data
    detected, _ = candidate(session, originals, data)
    with use_clock(SimulationClock(cutoff)):
        return TargetPriceContract.model_validate(
            deterministic_research_assumptions(detected, security)["valuation_contract"]
        )


def authenticate(data, model, *, required=False):
    security, fundamental, documents, cutoff, store = data
    return authenticate_cash_capex_contract(
        model,
        fundamental,
        subject_security=security,
        filing_documents_by_id=documents,
        object_store=store,
        decision_as_of=cutoff,
        required=required,
    )


def test_original_authentication_carries_the_ppe_only_capex_reserve(originals):
    data = scope(originals)
    coverage = resolution(data)
    assert coverage["status"] == "ppe_only" and not complete_economic_capex(coverage)
    assert data[1].metrics["operating_cash_flow_ltm"]["value"] == "207600000"
    assert Decimal(data[1].metrics["capital_expenditure_ltm"]["value"]) == 27000000
    assert data[1].metrics["capital_expenditure_ltm"]["coverage"]["included"] == [
        "capital_expenditure_ppe"
    ]
    assert coverage["cash_normalization"]["status"] == "forecast_assumption_available"
    reserve = coverage["cash_normalization"]["combined_capex_forecast"]
    assert reserve["contract"] == "ppe-only-capex-reserve.v1"
    assert reserve["method"] == "ppe_only_capex_reserve"
    assert reserve["status"] == "assumed"
    assert reserve["productive_capex"] == "27000000"
    assert reserve["unspecified_net_investing_receipts"] == "900000"
    assert reserve["reserve_rate"] == "0.10"
    assert Decimal(reserve["reserve_amount"]) == RESERVE == Decimal("2700000")
    assert reserve["reserve_basis"] == "rate"
    assert set(reserve["document_ids"]) == {
        str(d.id)
        for d in data[2].values()
        if d.provider_id in {r.provider_id for r in originals[1]}
    }
    expected = {
        "annual": ("39400000", "2400000"),
        "current_ytd": ("16800000", "100000"),
        "prior_ytd": ("29200000", "1600000"),
    }
    for name, amounts in expected.items():
        period = reserve["periods"][name]
        assert tuple(period["amounts"].values()) == amounts
        rows = period["statement"]["investing_rows"]
        assert [row["classification"] for row in rows].count("capital_expenditure_ppe") == 1
        assert sum(Decimal(row["cash_value"]) for row in rows) == Decimal(
            period["statement"]["cash_subtotal"]["cash_value"]
        )
    assert {
        row["classification"] for row in reserve["periods"]["annual"]["statement"]["investing_rows"]
    } == {
        "capital_expenditure_ppe",
        "business_acquisition",
        "asset_disposal",
        "unspecified_net_investing_receipt",
    }
    assert resolution(data) == coverage


def test_authentic_treasury_haircut_and_capex_reserve_both_deduct_once(session, originals):
    from quant_research.services.sec_evidence_resolution import (
        authenticated_treasury_income_forecast,
        resolved_treasury_income_assessment,
    )

    data = scope(originals)
    security, fundamental, documents, cutoff, store = data
    reserve = resolution(data)["cash_normalization"]["combined_capex_forecast"]
    receipt = authenticated_treasury_income_forecast(
        fundamental, documents, security.cik, cutoff, object_store=store
    )
    assert receipt["status"] == "unresolved"
    haircut = resolved_treasury_income_assessment(
        fundamental, documents, security.cik, cutoff, object_store=store
    )
    assert haircut["status"] == "assumed"
    assert haircut["method"] == "cash_balance_yield_bound"
    assert Decimal(haircut["value"]) == Decimal("57100000") * Decimal("0.05")
    assert haircut["fallback_from"] == {"status": "unresolved", "reason": receipt["reason"]}
    detected, _ = candidate(session, originals, data)
    missing = detected.research_priority["missing_core_evidence"]
    assert "Complete economic-capex bridge" not in missing
    preliminary = detected.research_priority["preliminary_valuation"]
    snapshot = preliminary["valuation_contract"]["source_assumption_snapshot"]
    assert snapshot["treasury_income_forecast"] == json.dumps(haircut, sort_keys=True)
    assert snapshot["treasury_income_assessment"] == json.dumps(haircut, sort_keys=True)
    assert snapshot["combined_capex_forecast"] == json.dumps(reserve, sort_keys=True)
    assert preliminary["after_tax_interest_added_back"] == "0"
    assert Decimal(preliminary["assumed_capex_reserve_deduction"]) == RESERVE
    assert "treasury_income_cash_yield_fallback_deducted" in preliminary["quality_adjustments"]
    assert RESERVE_LABEL in preliminary["quality_adjustments"]
    assert "economic_capex_completeness_unverified" not in preliminary["quality_adjustments"]
    owner = next(
        bridge
        for bridge in preliminary["cash_flow_bridges"]
        if bridge["bridge_id"].endswith(":ocf-to-owner-cash")
    )
    deductions = {item["adjustment_id"]: Decimal(item["amount"]) for item in owner["adjustments"]}
    assert deductions["deduct-assumed-combined-capex-reserve"] == -RESERVE
    assert deductions["deduct-assumed-treasury-income"] == -Decimal(haircut["value"])
    assert deductions["deduct-economic-capex"] == -Decimal("27000000")
    assert "assumed capex reserve" in detected.research_priority["evidence"][0]["statement"]
    with use_clock(SimulationClock(cutoff)):
        model = TargetPriceContract.model_validate(
            deterministic_research_assumptions(detected, security)["valuation_contract"]
        )
    # The treasury haircut and the capex reserve reproduce and validate together.
    authenticate(data, model)
    lineage = model.dcf_calculation_lineage
    assert lineage is not None
    # Synthetic adverse controls: a milder downside or no reproduced DCF is not fixed stress.
    for adverse in (
        model.model_copy(
            update={
                "dcf_calculation_lineage": lineage.model_copy(
                    update={"downside_growth": Decimal("-0.05")}
                )
            }
        ),
        model.model_copy(update={"dcf_calculation_lineage": None}),
    ):
        with pytest.raises(ValueError, match="requires a fixed-stress target"):
            authenticate(data, adverse)
    for table in (ValuationRun, ResearchApproval):
        assert session.scalar(select(func.count()).select_from(table)) == 0


def test_publication_binds_the_capex_reserve_receipt_and_deduction(session, capex_gate, originals):
    data = scope(originals)
    model = contract(session, originals, data)
    authenticate(data, model)
    snapshot = model.scenario.source_assumption_snapshot
    receipt = json.loads(snapshot["combined_capex_forecast"])
    # Synthetic adverse controls: a changed receipt or a dropped deduction never publishes.
    changed = model.model_copy(
        update={
            "scenario": model.scenario.model_copy(
                update={
                    "source_assumption_snapshot": snapshot
                    | {
                        "combined_capex_forecast": json.dumps(
                            receipt | {"reserve_amount": "900000"}, sort_keys=True
                        )
                    }
                }
            )
        }
    )
    with pytest.raises(ValueError, match="combined_capex_forecast assumption does not reproduce"):
        authenticate(data, changed)
    bridges = json.loads(snapshot["cash_flow_bridges"])
    for bridge in bridges:
        bridge["adjustments"] = [
            item
            for item in bridge["adjustments"]
            if item["adjustment_id"] != "deduct-assumed-combined-capex-reserve"
        ]
    dropped = model.model_copy(
        update={
            "scenario": model.scenario.model_copy(
                update={
                    "source_assumption_snapshot": snapshot
                    | {"cash_flow_bridges": json.dumps(bridges, sort_keys=True)}
                }
            )
        }
    )
    with pytest.raises(
        ValueError, match="combined_capex_forecast must be deducted once|typed source lineage"
    ):
        authenticate(data, dropped)
    assert session.scalar(select(func.count()).select_from(ValuationRun)) == 0
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


def _portfolio(workflow, cutoff):
    return workflow.ingest_portfolio(
        PortfolioSnapshotInput(as_of=cutoff, nav=Decimal("100000"), cash=Decimal("100000"))
    )


@pytest.mark.parametrize("treasury", ["synthetic_not_identified", "authentic_haircut"])
def test_ordinary_prepare_publishes_at_quarter_size_with_capex_reserve_sizing(
    session, monkeypatch, originals, treasury
):
    from quant_research.db.models import RiskProposal

    if treasury == "synthetic_not_identified":
        from quant_research.services import sec_evidence_resolution

        monkeypatch.setattr(
            sec_evidence_resolution,
            "authenticated_treasury_income_forecast",
            lambda *args, **kwargs: deepcopy(SYNTHETIC_TREASURY),
        )
    data = scope(originals)
    security, _, _, cutoff, store = data
    detected, workflow = candidate(session, originals, data)
    prepared, blocked = [], []
    policy = AutonomousResearchPolicy(session, None, None, object_store=store)
    with use_clock(SimulationClock(cutoff)):
        portfolio = _portfolio(workflow, cutoff)
        policy._prepare_candidate(detected, portfolio, workflow, prepared, blocked)
    assert blocked == []
    assert [item["ticker"] for item in prepared] == [security.ticker]
    research = session.get(ResearchSnapshot, UUID(prepared[0]["research_snapshot_id"]))
    assert research is not None
    assert not any("capex" in failure for failure in research.readiness_failures)
    risk = session.get(RiskProposal, UUID(prepared[0]["risk_proposal_id"]))
    assert risk is not None
    constraints = risk.constraints
    assert constraints["policy_uncertainty_multiplier"] == "0.25"
    assert risk.proposed_max_notional == (
        Decimal(constraints["pre_uncertainty_maximum_notional"]) * Decimal("0.25")
    ).quantize(Decimal("0.01"))
    sizing = constraints["capex_reserve_sizing"]
    assert sizing == {
        "method": "ppe_only_capex_reserve",
        "multiplier": "0.25",
        "reason": sizing["reason"],
    }
    assert "PP&E only" in sizing["reason"] and "not compounded" in sizing["reason"]
    # The authentic treasury haircut is a second quarter-size reason that never compounds.
    assert ("treasury_income_sizing" in constraints) is (treasury == "authentic_haircut")
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


QUARTERLY, ANNUAL = "0001628280-26-045496", "0000107687-25-000034"


def _cell(table, name, context):
    return table.find("ix:nonfraction", attrs={"name": "us-gaap:" + name, "contextref": context})


def _set_subtotal(table, **values):
    for context, value in values.items():
        _cell(table, "NetCashProvidedByUsedInInvestingActivities", context).string = value


def _outflow(item, value):
    """Show one tagged fact as a displayed outflow of value (millions)."""
    for attribute in ("format", "sign"):
        item.attrs.pop(attribute, None)
    item.string = value
    if "(" not in item.parent.get_text():
        item.insert_before("(")
        item.insert_after(")")


def _copied_ppe_row(table, concept, caption):
    source = _cell(table, "PaymentsToAcquirePropertyPlantAndEquipment", "c-1").find_parent("tr")
    copy = deepcopy(source)
    for item in copy.find_all("ix:nonfraction"):
        item["name"] = "us-gaap:" + concept
        item["id"] = item["id"] + "-synthetic"
    copy.find("td").find("span").string = caption
    source.insert_after(copy)
    _set_subtotal(table, **{"c-1": "28.1", "c-5": "54.7"})  # 11.3 + 16.8, 25.5 + 29.2


# Synthetic statement edits, applied to the parsed DOM after the checksum is verified.
STATEMENT_EDITS = {
    "second_ppe_row": (
        QUARTERLY,
        lambda table, soup: _copied_ppe_row(
            table,
            "PaymentsToAcquirePropertyPlantAndEquipment",
            "Purchases of property and equipment",
        ),
    ),
    "software_row": (
        QUARTERLY,
        lambda table, soup: _copied_ppe_row(
            table,
            "PaymentsForSoftware",
            "Payments associated with capitalized software development",
        ),
    ),
    "unclassified_outflow": (
        QUARTERLY,
        lambda table, soup: (
            _outflow(_cell(table, "PaymentsForProceedsFromOtherInvestingActivities", "c-1"), "0.1"),
            _set_subtotal(table, **{"c-1": "11.5"}),
        ),
    ),
    # A note placing productive spending inside other investing cash, in words the screen
    # must still read: no listed verb and a separate sentence.
    "contrary_note": (
        QUARTERLY,
        lambda table, soup: soup.body.append(
            BeautifulSoup(
                "<div>Other investing activities. These were for capitalized software "
                "development costs.</div>",
                "lxml",
            ).div
        ),
    ),
    # 10% of FY2025 PP&E capex of 39.4m is 3.94m.
    "acquisition_above_limit": (
        ANNUAL,
        lambda table, soup: (
            _outflow(_cell(table, "PaymentsToAcquireBusinessesNetOfCashAcquired", "c-1"), "5.0"),
            _set_subtotal(table, **{"c-1": "39.8"}),
        ),
    ),
    "acquisition_within_limit": (
        ANNUAL,
        lambda table, soup: (
            _outflow(_cell(table, "PaymentsToAcquireBusinessesNetOfCashAcquired", "c-1"), "3.9"),
            _set_subtotal(table, **{"c-1": "38.7"}),
        ),
    ),
}


def edit_statement(monkeypatch, damage):
    """Apply one synthetic investing-statement edit; return the parsed sections by period."""
    from quant_research.services import sec_evidence_resolution

    accession, edit = STATEMENT_EDITS[damage]
    original = sec_evidence_resolution._primary_investing_section
    seen: dict[tuple[str, str], object] = {}

    def edited(table, soup, period, *args, **kwargs):
        if period["accession"] == accession and not table.get("data-synthetic-edit"):
            table["data-synthetic-edit"] = damage
            edit(table, soup)
        section = original(table, soup, period, *args, **kwargs)
        seen[period["accession"], period["start"]] = section
        return section

    monkeypatch.setattr(sec_evidence_resolution, "_primary_investing_section", edited)
    return seen


@pytest.mark.parametrize(
    "damage,classification",
    [
        ("second_ppe_row", "capital_expenditure_ppe"),
        ("software_row", "capital_expenditure_software"),
        ("unclassified_outflow", None),
        ("acquisition_above_limit", "business_acquisition"),
        ("contrary_note", "unspecified_net_investing_receipt"),
    ],
)
def test_synthetic_productive_unknown_or_acquisitive_outflows_keep_the_hold(
    session, capex_gate, monkeypatch, originals, damage, classification
):
    seen = edit_statement(monkeypatch, damage)
    data = scope(originals)
    coverage = resolution(data)
    edited = seen[
        (QUARTERLY, "2025-08-31")
        if STATEMENT_EDITS[damage][0] == QUARTERLY
        else (ANNUAL, "2024-09-01")
    ]
    if classification is None:
        assert edited is None  # An unknown outflow leaves no forecastable inventory.
    else:
        # The edit parses; the reserve gate, not the statement reader, refuses it.
        assert edited is not None
        assert classification in {row["classification"] for row in edited["investing_rows"]}
    assert coverage["status"] == "ppe_only" and not complete_economic_capex(coverage)
    assert "combined_capex_forecast" not in coverage.get("cash_normalization", {})
    reason = (
        "economic_capex_acquisition_outflow_above_reserve_limit"
        if damage == "acquisition_above_limit"
        else REASON
    )
    if damage == "acquisition_above_limit":
        refusal = coverage["cash_normalization"]["ppe_only_capex_reserve_refusal"]
        assert refusal["acquisition_limit"] == "0.10"
        assert refusal["periods_above_limit"] == {
            "annual": {"business_acquisition_outflow": "5000000", "productive_capex": "39400000"}
        }
    detected, _ = candidate(session, originals, data)
    preliminary = detected.research_priority["preliminary_valuation"]
    assert RESERVE_LABEL not in preliminary["quality_adjustments"]
    assert "economic_capex_completeness_unverified" in preliminary["quality_adjustments"]
    assert (reason in preliminary["quality_adjustments"]) is (reason != REASON)
    assert "Complete economic-capex bridge" in detected.research_priority["missing_core_evidence"]
    security, _, _, cutoff, _ = data
    with use_clock(SimulationClock(cutoff)):
        model = TargetPriceContract.model_validate(
            deterministic_research_assumptions(detected, security)["valuation_contract"]
        )
    with pytest.raises(ResearchReadinessError, match="^" + reason + "$"):
        authenticate(data, model)
    assert session.scalar(select(func.count()).select_from(ValuationRun)) == 0


def test_synthetic_acquisition_within_limit_is_allowed_and_not_reserved(monkeypatch, originals):
    seen = edit_statement(monkeypatch, "acquisition_within_limit")
    coverage = resolution(scope(originals))
    reserve = coverage["cash_normalization"]["combined_capex_forecast"]
    rows = seen[ANNUAL, "2024-09-01"]["investing_rows"]
    assert {
        row["cash_value"] for row in rows if row["classification"] == "business_acquisition"
    } == {"-3900000.0"}
    assert Decimal(reserve["reserve_amount"]) == RESERVE


@pytest.mark.parametrize("status", ["partial", "source_unreconciled", "unknown", None, [], {}])
def test_returned_status_does_not_waive_completeness_or_swallow_unknowns(
    session, capex_gate, originals, status
):
    data = scope(originals)
    data[1].metrics["capital_expenditure_ltm"]["coverage"]["status"] = status
    from quant_research.services.sec_evidence_resolution import (
        authenticated_treasury_income_forecast,
    )
    from tests.trade_ready_support import _valuation_assumptions

    data[0]._fixture_cash_metrics = data[1].metrics
    data[0]._fixture_treasury_assessment = authenticated_treasury_income_forecast(
        data[1], data[2], data[0].cik, data[3], object_store=data[4]
    )
    with use_clock(SimulationClock(data[3])):
        model = TargetPriceContract.model_validate(
            _valuation_assumptions(data[0])["valuation_contract"]
        )
    assert resolution(data)["status"] == status
    if status == "partial":
        with pytest.raises(ResearchReadinessError, match="^" + REASON + "$"):
            authenticate(data, model)
    else:
        with pytest.raises(ValueError, match="authenticated complete current source reproduction"):
            authenticate(data, model)


@pytest.mark.parametrize(
    "damage", ["object_bytes", "missing_body", "provenance", "issuer", "operating_period"]
)
def test_actual_source_integrity_and_unavailable_errors_remain_distinct(
    session, capex_gate, originals, damage
):
    data = scope(originals)
    model = contract(session, originals, data)
    security, fundamental, documents, _, store = data
    current = fundamental.metrics["operating_cash_flow_ltm"]["components"]["current_ytd"]
    doc = next(d for d in documents.values() if d.provider_id == current["accession"])
    if damage == "object_bytes":
        store.objects[doc.object_key] += b"changed"
    elif damage == "missing_body":
        del store.objects[doc.object_key]
    elif damage == "provenance":
        entry = next(
            e
            for e in fundamental.metrics["sec_filing_evidence_manifest"]["documents"]
            if e["accession"] == current["accession"]
        )
        entry["fetch_provenance"] = []
    elif damage == "issuer":
        security.cik = "0000000001"
    else:
        current["end"] = "2027-05-30"
    with pytest.raises((ValueError, ResearchReadinessError)) as error:
        authenticate(data, model)
    assert str(error.value) != REASON
    if damage == "object_bytes":
        assert isinstance(error.value, ValueError)
        assert str(error.value) == "checksum_mismatch"
    elif damage == "missing_body":
        assert isinstance(error.value, ResearchReadinessError)
        assert "source_unavailable:missing" in str(error.value)
    elif damage in {"provenance", "issuer"}:
        assert isinstance(error.value, ValueError)


def test_unrelated_runtime_error_is_not_translated_to_an_evidence_hold(
    session, capex_gate, originals
):
    data = scope(originals)
    model = contract(session, originals, data)

    class BrokenStore(MemoryObjectStore):
        def get_immutable_for_decision(self, *args, **kwargs):
            raise RuntimeError("unrelated runtime failure")

    data = (*data[:-1], BrokenStore())
    with pytest.raises(RuntimeError, match="^unrelated runtime failure$"):
        authenticate(data, model)


@pytest.mark.parametrize("manual", [False, True])
def test_new_cash_admission_cannot_waive_original_incomplete_capex(
    session, capex_gate, monkeypatch, originals, manual
):
    from quant_research.services.research_decisions import ResearchDecisionService

    # Synthetic control: a capitalized-software outflow takes no reserve, so a cached cash
    # admission cannot waive the incomplete source.
    edit_statement(monkeypatch, "software_row")
    data = scope(originals)
    detected, workflow = candidate(session, originals, data)
    security, fundamental, _, cutoff, store = data
    with use_clock(SimulationClock(cutoff)):
        assumptions = deterministic_research_assumptions(detected, security)
        if manual:
            assumptions["valuation_contract"]["scenario"]["scenario_id"] = (
                "manual-cached-source-control"
            )
        model = TargetPriceContract.model_validate(assumptions["valuation_contract"])
        # Explicit synthetic cached-publication adversary, never a valid native admission.
        values = model.model_dump(mode="json")
        valuation = ValuationRun(
            candidate_id=detected.id,
            method="synthetic_cached_cash",
            as_of=cutoff,
            inputs=values,
            outputs={},
            calculation_version="fixture.cached.v1",
            valid=True,
        )
        session.add(valuation)
        session.flush()
        research = ResearchSnapshot(
            candidate_id=detected.id,
            version=1,
            as_of=cutoff,
            valuation_run_id=valuation.id,
            payload={
                "assumptions": assumptions,
                "input_lineage": {"fundamental_snapshot_id": str(fundamental.id)},
            },
            evidence_hash="synthetic-cached-source-adversary",
            readiness_failures=[],
        )
        session.add(research)
        session.flush()
        with pytest.raises(ResearchReadinessError, match="^" + REASON + "$"):
            ResearchDecisionService(session, object_store=store)._authenticate_new_cash_approval(
                detected, research
            )
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


def test_complete_source_backed_cash_sibling_still_authenticates(session, originals):
    from tests.trade_ready_support import (
        _capital_structure,
        _fixture_store,
        _security,
        _valuation_assumptions,
    )

    cutoff = datetime.fromisoformat(originals[0]["cutoff"])
    security = _security(session)
    with use_clock(SimulationClock(cutoff)):
        _capital_structure(session, security)
        fundamental = session.scalar(
            select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
        )
        model = TargetPriceContract.model_validate(
            _valuation_assumptions(security)["valuation_contract"]
        )
        authenticate_cash_capex_contract(
            model,
            fundamental,
            session=session,
            object_store=_fixture_store(session),
            decision_as_of=cutoff,
            required=True,
        )


@pytest.mark.parametrize(
    "damage,category,reason",
    [
        ("checksum", "technical_failure", "checksum_mismatch"),
        ("missing", "financial_eligibility", "economic_capex_original_source_unavailable:missing"),
    ],
)
def test_ordinary_prepare_keeps_actual_integrity_and_unavailable_categories(
    session, capex_gate, originals, damage, category, reason
):
    data = scope(originals)
    detected, workflow = candidate(session, originals, data)
    _, fundamental, documents, cutoff, store = data
    accession = fundamental.metrics["operating_cash_flow_ltm"]["components"]["current_ytd"][
        "accession"
    ]
    document = next(d for d in documents.values() if d.provider_id == accession)
    if damage == "checksum":
        store.objects[document.object_key] += b"changed"
    else:
        del store.objects[document.object_key]
    policy = AutonomousResearchPolicy(session, None, None, object_store=store)
    prepared, blocked = [], []
    with use_clock(SimulationClock(cutoff)):
        policy._prepare_candidate(detected, PortfolioSnapshot(), workflow, prepared, blocked)
    assert prepared == []
    assert blocked[0]["category"] == category
    assert blocked[0]["reason"] == reason
    for model in (ValuationRun, ResearchSnapshot, ResearchApproval):
        assert session.scalar(select(func.count()).select_from(model)) == 0


def test_capex_reserve_quarters_notional_once_and_is_read_from_the_valuation():
    from types import SimpleNamespace

    from quant_research.services.portfolio_risk import capex_reserve_method
    from quant_research.services.research_policy import policy_uncertainty_multiplier

    assert policy_uncertainty_multiplier([]) == 1
    assert policy_uncertainty_multiplier([], ppe_only_capex_reserve=True) == Decimal("0.25")
    assert policy_uncertainty_multiplier(
        [],
        treasury_cash_yield_fallback=True,
        untagged_cash_interest=True,
        ppe_only_capex_reserve=True,
    ) == Decimal("0.25")

    def run(snapshot: dict) -> SimpleNamespace:
        return SimpleNamespace(inputs={"scenario": {"source_assumption_snapshot": snapshot}})

    assert capex_reserve_method(None) is None
    assert capex_reserve_method(run({})) is None
    # The combined-cost forecast records no method and keeps full size.
    assert capex_reserve_method(run({"combined_capex_forecast": json.dumps({})})) is None
    assert (
        capex_reserve_method(
            run({"combined_capex_forecast": json.dumps({"method": "ppe_only_capex_reserve"})})
        )
        == "ppe_only_capex_reserve"
    )
