"""Retained TDC originals; changed source examples are synthetic adverse controls."""

import gzip
import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from bs4 import BeautifulSoup

from quant_research.db.models import Document, FundamentalSnapshot, Security, Source
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.investing import (
    _primary_investing_section,
    primary_investing_row_classification,
)
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.inline_xbrl import (
    primary_duration_rows,
    primary_earnings_namespace,
    primary_signed_row,
)
from quant_research.processing.reverse_cash_flows import select_cash_flows
from quant_research.services.coverage_authentication import (
    complete_economic_capex,
    resolved_capex_coverage,
)
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.storage import MemoryObjectStore

FIXTURE = Path(__file__).parent / "fixtures" / "tdc_operating_settlement"
REASON = "nonrecurring_operating_cash_receipt_reconciliation_required"


@pytest.fixture(scope="module")
def original():
    native = json.loads(gzip.decompress((FIXTURE / "packet.json.gz").read_bytes()))
    binding = json.loads((FIXTURE / "source-bindings.json").read_text())
    raw = {}
    primary = []
    sources = {item["id"]: item for item in native["sources"]}
    for document in native["documents"]:
        name = document["provider_id"] + ".gz"
        stored = (FIXTURE / name).read_bytes()
        body = gzip.decompress(stored)
        assert sha256(stored).hexdigest() == binding["files"][name]["fixture_sha256"]
        assert sha256(body).hexdigest() == document["sha256"]
        raw[document["provider_id"]] = body
        source = sources[document["source_id"]]
        primary.append(
            RawDocument.model_validate(
                {key: document[key] for key in RawDocument.model_fields if key in document}
                | {
                    "raw_bytes": body,
                    "source_name": source["name"],
                    "source_type": source["source_type"],
                    "evidence_tier": source["evidence_tier"],
                }
            )
        )
    stored = (FIXTURE / "companyfacts.json.gz").read_bytes()
    body = gzip.decompress(stored)
    assert sha256(stored).hexdigest() == binding["files"]["companyfacts.json.gz"]["fixture_sha256"]
    assert sha256(body).hexdigest() == binding["files"]["companyfacts.json.gz"]["raw_sha256"]
    assert (
        "companyfacts_sha256:" + sha256(body).hexdigest()
        in native["fundamental"]["source_document_ids"]
    )
    facts = json.loads(body)
    assert int(facts["cik"]) == int(native["security"]["cik"])
    fresh = normalize_companyfacts(
        facts, datetime.fromisoformat(native["fundamental"]["as_of"]), primary_documents=primary
    )
    for key in (
        "operating_cash_flow_ltm",
        "capital_expenditure_ltm",
        "stock_based_compensation_ltm",
    ):
        assert fresh[key]["value"] == native["fundamental"]["metrics"][key]["value"]
    return native, raw, fresh


def scope(original):
    native, raw, fresh = original
    security = Security(
        id=UUID(native["security"]["id"]),
        ticker="TDC",
        cik=native["security"]["cik"],
        name=native["security"]["name"],
        exchange=native["security"]["exchange"],
        active_from=datetime.fromisoformat(native["security"]["active_from"]).date(),
        last_price=Decimal(native["security"]["last_price"]),
    )
    sources = {
        item["id"]: Source(
            id=UUID(item["id"]),
            **{key: item[key] for key in ("name", "source_type", "evidence_tier")},
        )
        for item in native["sources"]
    }
    documents, store = {}, MemoryObjectStore()
    for item in native["documents"]:
        data = deepcopy(item)
        data["id"] = UUID(data["id"])
        source = sources[data.pop("source_id")]
        data.pop("embedding", None)  # recorded before the column was dropped
        for key in ("published_at", "first_seen_at", "retrieved_at", "effective_at", "created_at"):
            data[key] = datetime.fromisoformat(data[key])
        document = Document(source=source, **data)
        documents[str(document.id)] = document
        store.objects[document.object_key] = raw[document.provider_id]
    item = native["fundamental"]
    fundamental = FundamentalSnapshot(
        id=uuid4(),  # Disposable new producer snapshot; the captured native row is unchanged.
        security_id=security.id,
        as_of=datetime.fromisoformat(item["as_of"]),
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        metrics=deepcopy(fresh)
        | {
            key: deepcopy(item["metrics"][key])
            for key in ("sec_filing_evidence_manifest", "share_actions_coverage", "share_basis")
            if key in item["metrics"]
        },
        source_document_ids=item["source_document_ids"],
        fiscal_period=item["fiscal_period"],
        period_end=datetime.fromisoformat(item["period_end"]).date(),
    )
    return security, fundamental, documents, datetime.fromisoformat(native["cutoff"]), store


def source_period(original, role="current_ytd"):
    native, raw, _ = original
    period = deepcopy(
        native["fundamental"]["metrics"]["operating_cash_flow_ltm"]["components"][role]
    )
    soup = BeautifulSoup(raw[period["accession"]], "lxml")
    contexts, units = primary_duration_rows(soup, period, native["security"]["cik"])
    anchor = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:" + period["concept"], "contextref": set(contexts)},
    )
    assert anchor is not None
    return soup, period, contexts, units, anchor.find_parent("table")


def investing_row(soup, item, contexts, units, issuer):
    row = primary_signed_row(
        item.find_parent("tr"), item["name"].removeprefix("us-gaap:"), issuer, contexts, units
    )
    assert row is not None
    namespace = primary_earnings_namespace(item)
    prefix = item["name"].partition(":")[0]
    return row | {
        "qname": item["name"],
        "namespace_uri": namespace,
        "issuer_namespace": bool(
            namespace
            and namespace == soup.find("html").get("xmlns:" + prefix)
            and "fasb.org/us-gaap/" not in namespace
        ),
    }


def resolved(scope_data):
    security, fundamental, documents, cutoff, store = scope_data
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


def settlement_review(soup, period):
    from quant_research.processing.companyfacts.investing import primary_operating_settlement_review

    return primary_operating_settlement_review(soup, period)


def cash_contract(scope_data, *, manual=False):
    """Explicit synthetic forecast; reported original OCF/capex remain its dependencies."""
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.domain.financials import TargetPriceContract
    from quant_research.services.sec_evidence_resolution import (
        authenticated_treasury_income_forecast,
    )
    from tests.trade_ready_support import _valuation_assumptions

    security, fundamental, documents, cutoff, store = scope_data
    security._fixture_cash_metrics = fundamental.metrics
    security._fixture_treasury_assessment = authenticated_treasury_income_forecast(
        fundamental, documents, security.cik, cutoff, object_store=store
    )
    with use_clock(SimulationClock(cutoff)):
        assumptions = _valuation_assumptions(security)
    payload = assumptions["valuation_contract"]
    if manual:
        payload["scenario"]["scenario_id"] = "manual-explicit-synthetic-forecast"
    return TargetPriceContract.model_validate(payload)


def test_original_three_cash_periods_and_settlement_quantities_stay_distinct(original):
    metrics = original[0]["fundamental"]["metrics"]
    assert metrics["operating_cash_flow_ltm"]["value"] == "761000000"
    assert [
        metrics["operating_cash_flow_ltm"]["components"][role]["value"]
        for role in ("annual", "current_ytd", "prior_ytd")
    ] == ["305000000", "507000000", "51000000"]
    soup, _, _, _, _ = source_period(original)
    text = soup.get_text(" ", strip=True)
    for amount in ("480", "121", "22", "337"):
        assert amount in text
    assert "nonrecurring_operating_cash_receipts_ltm" not in metrics
    assert metrics["cash_flow_quality"]["status"] == "supported"  # Captured old classification.


@pytest.mark.parametrize(
    "role,expected", [("annual", "1000000"), ("current_ytd", "1000000"), ("prior_ytd", "0")]
)
def test_original_software_primitive_is_known_but_other_investing_remains_unknown(
    original, role, expected
):
    soup, period, contexts, units, table = source_period(original, role)
    item = table.find(
        "ix:nonfraction",
        attrs={"name": "tdc:AdditionsToCapitalizedSoftware", "contextref": set(contexts)},
    )
    assert item is not None
    row = investing_row(soup, item, contexts, units, original[0]["security"]["cik"])
    assert Decimal(row["value"]) == Decimal(expected)
    assert Decimal(row["cash_value"]) == -Decimal(expected)
    assert row["issuer_namespace"] is True
    assert row["source_text"] == "additions to capitalized software"
    assert primary_investing_row_classification(row) == "capital_expenditure_software"
    other = next(
        tag
        for tag in table.find_all("ix:nonfraction", attrs={"contextref": set(contexts)})
        if "OtherInvestingActivities" in tag.get("name", "")
    )
    other_row = investing_row(soup, other, contexts, units, original[0]["security"]["cik"])
    assert primary_investing_row_classification(other_row) is None
    assert (
        _primary_investing_section(
            table, soup, period, original[0]["security"]["cik"], contexts, units
        )
        is None
    )
    assert not complete_economic_capex(
        original[0]["fundamental"]["metrics"]["capital_expenditure_ltm"]["coverage"]
    )


@pytest.mark.parametrize(
    "damage",
    [
        "concept",
        "qname",
        "namespace",
        "standard_alias",
        "caption",
        "acquisition",
        "inflow",
        "negative_tag",
        "amount",
        "nonfinite",
    ],
)
def test_software_caption_alone_never_authorizes_a_cash_cost(original, damage):
    soup, _, contexts, units, table = source_period(original)
    item = table.find(
        "ix:nonfraction",
        attrs={"name": "tdc:AdditionsToCapitalizedSoftware", "contextref": set(contexts)},
    )
    row = investing_row(soup, item, contexts, units, original[0]["security"]["cik"])
    assert primary_investing_row_classification(row) == "capital_expenditure_software"
    if damage == "concept":
        row["concept"] = "tdc:AcquisitionSoftware"
    elif damage == "qname":
        row["qname"] = "other:AdditionsToCapitalizedSoftware"
    elif damage == "namespace":
        row["issuer_namespace"] = False
    elif damage == "standard_alias":
        row["concept"] = row["qname"] = "us-gaap:AdditionsToCapitalizedSoftware"
    elif damage == "caption":
        row["source_text"] = "software assets"
    elif damage == "acquisition":
        row["source_text"] = "additions to capitalized software from acquisition"
    elif damage == "inflow":
        row["cash_value"] = row["value"]
    elif damage == "negative_tag":
        row["value"] = "-1000000"
    elif damage == "amount":
        row["cash_value"] = "-2000000"
    else:
        row["cash_value"] = "NaN"
    assert primary_investing_row_classification(row) is None


@pytest.mark.parametrize("damage", ["issuer", "period", "unit", "nil", "wrong_transform"])
def test_actual_software_tag_requires_issuer_duration_and_explicit_numeric_unit(original, damage):
    soup, period, contexts, units, table = source_period(original, "prior_ytd")
    item = table.find(
        "ix:nonfraction",
        attrs={"name": "tdc:AdditionsToCapitalizedSoftware", "contextref": set(contexts)},
    )
    assert (
        primary_signed_row(
            item.find_parent("tr"), item["name"], original[0]["security"]["cik"], contexts, units
        )["value"]
        == "0"
    )
    if damage == "issuer":
        soup.find("xbrli:context", attrs={"id": item["contextref"]}).find(
            "xbrli:identifier"
        ).string = "9999"
    elif damage == "period":
        soup.find("xbrli:context", attrs={"id": item["contextref"]}).find(
            "xbrli:enddate"
        ).string = "2024-06-30"
    elif damage == "unit":
        item["unitref"] = "shares"
    elif damage == "nil":
        item["xsi:nil"] = "true"
    else:
        item["xmlns:ixt"] = "urn:unrelated-transform"
    contexts, units = primary_duration_rows(soup, period, original[0]["security"]["cik"])
    assert (
        primary_signed_row(
            item.find_parent("tr"), item["name"], original[0]["security"]["cik"], contexts, units
        )
        is None
    )


@pytest.mark.parametrize(
    "damage", ["issuer", "period", "hash", "future_manifest", "future_acceptance", "missing"]
)
def test_current_original_cash_authority_rejects_wrong_scope_and_integrity(original, damage):
    data = scope(original)
    security, fundamental, documents, cutoff, store = data
    current = next(d for d in documents.values() if d.provider_id == "0001628280-26-053103")
    if damage == "issuer":
        security.cik = "0000000999"
    elif damage == "period":
        fundamental.metrics["operating_cash_flow_ltm"]["components"]["current_ytd"]["end"] = (
            "2026-03-31"
        )
    elif damage == "hash":
        store.objects[current.object_key] = b"source corruption"
    elif damage == "future_manifest":
        from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

        manifest = fundamental.metrics["sec_filing_evidence_manifest"]
        manifest["cutoff"] = (cutoff + timedelta(seconds=1)).isoformat()
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    elif damage == "future_acceptance":
        from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

        manifest = fundamental.metrics["sec_filing_evidence_manifest"]
        entry = next(e for e in manifest["documents"] if e["accession"] == current.provider_id)
        future = (cutoff + timedelta(seconds=1)).isoformat()
        entry["accepted_at"] = entry["public_available_at"] = future
        entry["fetch_provenance"]["accepted_at"] = future
        entry["fetch_provenance"]["published_at"] = future
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    else:
        del store.objects[current.object_key]
    with pytest.raises((ValueError, ResearchReadinessError)):
        resolved(data)


def test_actual_received_settlement_is_a_hold_without_invented_normalization(original):
    soup, period, _, _, _ = source_period(original)
    review = settlement_review(soup, period)
    assert review["status"] == "normalization_required"
    assert review["reason"] == REASON
    assert (review["start"], review["end"]) == ("2026-01-01", "2026-06-30")
    assert len(review["source_excerpts"]) == len(set(review["source_excerpts"]))
    assert "value" not in review
    assert "normalized_value" not in review
    text = " ".join(review["source_excerpts"])
    for amount in ("480", "121", "22", "337"):
        assert amount in text  # Distinct gross/paid expense/paid tax/reported contribution.
    assert settlement_review(BeautifulSoup(str(soup), "lxml"), period) == review
    coverage = resolved(scope(original))
    assert coverage["cash_normalization"] == review
    assert not complete_economic_capex(coverage)
    assert original[0]["fundamental"]["metrics"]["capital_expenditure_ltm"]["value"] == "25000000"


def test_original_cash_authority_reuses_only_the_two_selected_filing_bodies(original):
    data = scope(original)
    reads = []
    actual = data[4].get_immutable_for_decision

    def recorded(key, **kwargs):
        reads.append(key)
        return actual(key, **kwargs)

    data[4].get_immutable_for_decision = recorded
    assert resolved(data)["cash_normalization"]["reason"] == REASON
    assert sorted(reads) == sorted(data[4].objects)


@pytest.mark.parametrize("role", ["annual", "prior_ytd"])
def test_future_annual_agreement_is_not_received_cash_in_selected_period(original, role):
    soup, period, _, _, _ = source_period(original, role)
    assert settlement_review(soup, period) is None


@pytest.mark.parametrize(
    "damage",
    ["clean", "future", "negated", "gain_only", "other_party", "nonoperating", "wrong_period"],
)
def test_cash_receipt_requires_affirmative_own_operating_cash_in_current_period(original, damage):
    soup, period, contexts, units, table = source_period(original)
    replacements = {
        "clean": "The litigation remains pending. No payment has been received.",
        "future": (
            "During the six months ended June 30, 2026, we entered into a litigation settlement "
            "agreement. We will receive $480 million cash in 2027; any payment will be reported "
            "as an operating activity."
        ),
        "negated": (
            "During the six months ended June 30, 2026, we did not receive $480 million cash "
            "under the litigation settlement agreement. No cash was reported as an operating "
            "activity."
        ),
        "gain_only": (
            "During the six months ended June 30, 2026, we recognized a $480 million litigation "
            "settlement gain. The gain is not a cash receipt and no cash was received or reported "
            "as an operating activity."
        ),
        "other_party": (
            "During the six months ended June 30, 2026, SAP received a gross payment of $480 "
            "million cash under the litigation settlement agreement, reported by SAP as an "
            "operating activity."
        ),
        "nonoperating": (
            "During the six months ended June 30, 2026, we received $480 million cash under the "
            "litigation settlement agreement, reported as an investing activity."
        ),
        "wrong_period": (
            "During the six months ended June 30, 2025, we received $480 million cash under the "
            "litigation settlement agreement, reported as an operating activity."
        ),
    }
    nodes = [
        node
        for node in soup.find_all(["div", "p"])
        if not node.find(["div", "p"])
        and node.find_parent("table") is None
        and (
            "sap" in node.get_text(" ", strip=True).casefold()
            or "settlement net proceeds" in node.get_text(" ", strip=True).casefold()
        )
    ]
    assert len(nodes) >= 3
    for node in nodes:
        node.clear()
        node.append(replacements[damage])
    anchor = table.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:" + period["concept"], "contextref": set(contexts)},
    )
    assert (
        primary_signed_row(
            anchor.find_parent("tr"),
            period["concept"],
            original[0]["security"]["cik"],
            contexts,
            units,
        )["value"]
        == "507000000"
    )  # Narrative mutation preserves the actual cash statement.
    assert settlement_review(soup, period) is None


def test_repeated_note_and_mda_are_one_hold_not_multiple_cash_deductions(original):
    soup, period, _, _, _ = source_period(original)
    before = settlement_review(soup, period)
    for node in list(soup.find_all(["div", "p"])):
        if (
            not node.find(["div", "p"])
            and node.find_parent("table") is None
            and "sap" in node.get_text(" ", strip=True).casefold()
        ):
            node.insert_after(deepcopy(node))
    assert settlement_review(soup, period) == before


@pytest.mark.parametrize("manual", [False, True])
def test_cash_publication_and_manual_forecast_cannot_waive_original_receipt_hold(original, manual):
    from quant_research.services.research_valuation import authenticate_cash_capex_contract

    data = scope(original)
    security, fundamental, documents, cutoff, store = data
    contract = cash_contract(data, manual=manual)
    with pytest.raises(ResearchReadinessError, match="^" + REASON + "$"):
        authenticate_cash_capex_contract(
            contract,
            fundamental,
            subject_security=security,
            filing_documents_by_id=documents,
            object_store=store,
            decision_as_of=cutoff,
        )


def test_event_reader_propagates_settlement_not_customer_deposit_reason(original):
    from quant_research.services.event_underwriting import _event_flow_inputs

    data = scope(original)
    with pytest.raises(ResearchReadinessError, match="^" + REASON + "$"):
        _event_flow_inputs(
            data[1], data[3], omit_interest_addback=True, capex_coverage=resolved(data)
        )


@pytest.mark.parametrize("manual", [False, True])
def test_new_admission_source_boundary_reauthenticates_cached_cash_model(session, original, manual):
    from sqlalchemy import func, select

    from quant_research.clock import SimulationClock, use_clock
    from quant_research.db.models import ResearchApproval, ResearchSnapshot, ValuationRun
    from quant_research.domain.enums import DetectorMaturity
    from quant_research.services.research_decisions import ResearchDecisionService
    from quant_research.services.research_workflow import ResearchWorkflow
    from tests.trade_ready_support import _finding

    data = scope(original)
    security, fundamental, documents, cutoff, store = data
    contract = cash_contract(data, manual=manual)
    session.add_all([security, fundamental, *documents.values()])
    with use_clock(SimulationClock(cutoff)):
        session.flush()
        candidate = ResearchWorkflow(session, object_store=store).record_finding(
            _finding(security, DetectorMaturity.MATURE)
        )
        # Deliberately synthetic cached publication; no claim TDC passed earlier source gates.
        valuation = ValuationRun(
            candidate_id=candidate.id,
            method="synthetic_cached_cash",
            as_of=cutoff,
            inputs=contract.model_dump(mode="json"),
            outputs={},
            calculation_version="fixture.v1",
            valid=True,
        )
        session.add(valuation)
        session.flush()
        research = ResearchSnapshot(
            candidate_id=candidate.id,
            version=1,
            as_of=cutoff,
            valuation_run_id=valuation.id,
            payload={
                "assumptions": {"valuation_contract": contract.model_dump(mode="json")},
                "input_lineage": {"fundamental_snapshot_id": str(fundamental.id)},
            },
            evidence_hash="synthetic-source-boundary",
            readiness_failures=[],
        )
        session.add(research)
        session.flush()
        with pytest.raises(ResearchReadinessError, match="^" + REASON + "$"):
            ResearchDecisionService(session, object_store=store)._authenticate_new_cash_approval(
                candidate, research
            )
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


def test_clean_source_cash_forecast_sibling_remains_publishable(session, original):
    from sqlalchemy import select

    from quant_research.clock import SimulationClock, use_clock
    from quant_research.domain.financials import TargetPriceContract
    from quant_research.services.research_valuation import authenticate_cash_capex_contract
    from tests.trade_ready_support import (
        _capital_structure,
        _fixture_store,
        _security,
        _valuation_assumptions,
    )

    cutoff = datetime.fromisoformat(original[0]["cutoff"])
    security = _security(session)
    with use_clock(SimulationClock(cutoff)):
        _capital_structure(session, security)
        fundamental = session.scalar(
            select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
        )
        contract = TargetPriceContract.model_validate(
            _valuation_assumptions(security)["valuation_contract"]
        )
        authenticate_cash_capex_contract(
            contract,
            fundamental,
            subject_security=security,
            session=session,
            object_store=_fixture_store(session),
            decision_as_of=cutoff,
        )


@pytest.mark.parametrize(
    "case,expected_hold",
    [
        ("separate_investing", False),
        ("semicolon_investing", False),
        ("negated_settlement_cause", False),
        ("direct_named_cause", True),
        ("immediate_named_continuation", True),
        ("different_agreement", False),
        ("interrupted_continuation", False),
        ("conditional_receipt", False),
        ("future_receipt", False),
        ("negated_receipt", False),
        ("conditional_cause", False),
        ("future_cause", False),
        ("negated_cause", False),
        ("contradictory_operating", True),
    ],
)
def test_named_operating_cause_cannot_borrow_an_unrelated_or_hypothetical_receipt(
    original, case, expected_hold
):
    """Synthetic clauses isolate causal attribution; original source authentication is separate."""
    period = original[0]["fundamental"]["metrics"]["operating_cash_flow_ltm"]["components"][
        "current_ytd"
    ]
    definition = "We resolved litigation under the “Example Settlement Agreement”."
    receipt = (
        "During the six months ended June 30, 2026, we received $480 million cash from the "
        "Example Settlement Agreement."
    )
    funding = (
        "Cash provided by operating activities for the six months ended June 30, 2026 "
        "increased due to customer collections."
    )
    nonoperating = (
        "Cash received from the Example Settlement Agreement was classified as investing cash flow."
    )
    operating = funding.replace(
        "customer collections", "cash received from the Example Settlement Agreement"
    )
    if case == "separate_investing":
        operating = funding + " " + nonoperating
    elif case == "semicolon_investing":
        operating = funding[:-1] + "; " + nonoperating
    elif case == "negated_settlement_cause":
        operating = (
            funding[:-1] + ", not due to cash received from the Example Settlement Agreement."
        )
    elif case in {"immediate_named_continuation", "interrupted_continuation"}:
        operating = (
            "Cash provided by operating activities was $507 million, which increased by "
            "$456 million in the six months ended June 30, 2026. "
            + ("Customer collections improved. " if case == "interrupted_continuation" else "")
            + "$337 million of the increase was due to net proceeds received as a result of "
            "the Example Settlement Agreement."
        )
    elif case == "different_agreement":
        definition += " We resolved litigation under the “Other Settlement Agreement”."
        operating = operating.replace("Example Settlement Agreement", "Other Settlement Agreement")
    elif case == "conditional_receipt":
        receipt = receipt.replace("we received", "if we received")
    elif case == "future_receipt":
        receipt = receipt.replace("we received", "we will receive")
    elif case == "negated_receipt":
        receipt = receipt.replace("we received", "we did not receive")
    elif case == "conditional_cause":
        operating = "If " + operating.casefold()
    elif case == "future_cause":
        operating = operating.replace("increased due to", "will increase due to")
    elif case == "negated_cause":
        operating = operating.replace("increased due to", "did not increase due to")
    elif case == "contradictory_operating":
        operating += " " + nonoperating
    soup = BeautifulSoup(
        "<html><body>"
        + "".join("<p>" + text + "</p>" for text in (definition, receipt, operating))
        + "</body></html>",
        "lxml",
    )
    review = settlement_review(soup, period)
    assert bool(review) is expected_hold
    if review:
        assert review["reason"] == REASON
        assert "value" not in review
