"""Known transactions adjust historical anchors; authentic RDVT remains a price-negative case."""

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
from sqlalchemy import func, select

from quant_research.clock import SimulationClock, use_clock, utc_datetime
from quant_research.db.models import (
    Candidate,
    CapitalStructureSnapshot,
    Document,
    FundamentalSnapshot,
    ModelRun,
    Security,
    Source,
)
from quant_research.domain.enums import DetectorType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.capital import (
    _primary_current_capital,
    primary_capital_transactions,
    reconcile_current_capital,
    selected_capital_metric,
)
from quant_research.processing.companyfacts.normalization import (
    normalize_companyfacts,
    primary_financial_reconciliation_accessions,
)
from quant_research.services.event_underwriting import _captured_capital_terms, _event_balance_delta
from quant_research.services.fundamentals import (
    build_capital_structure,
    capital_inputs_are_compatible,
    fundamental_decision_metrics,
    persist_fundamentals,
    reconcile_stale_capital_structures,
)
from quant_research.services.sec_evidence_resolution import (
    _authenticate_current_capital,
    _current_capital_inventory,
    authenticate_primary_investing_capex,
    authenticated_current_capital_documents,
)
from quant_research.storage import MemoryObjectStore
from tests.helpers.historical_inputs import public_reconstruction_financial_document

FIXTURE = Path(__file__).parent / "fixtures" / "current_capital_reconciliation"
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


def packet():
    native = json.loads(gzip.decompress((FIXTURE / "packet.json.gz").read_bytes()))
    facts = json.loads(gzip.decompress((FIXTURE / "companyfacts.json.gz").read_bytes()))
    body = gzip.decompress((FIXTURE / "current.html.gz").read_bytes())
    doc = next(d for d in native["documents"] if d["provider_id"] == "0001193125-26-342598")
    assert sha256(body).hexdigest() == doc["sha256"]
    assert sha256(gzip.decompress((FIXTURE / "companyfacts.json.gz").read_bytes())).hexdigest() == (
        "23a30b716871656eecf34a48aada7c973de2eef938578cc4bee66e132f0571b7"
    )
    raw = RawDocument(
        **{
            k: doc[k]
            for k in (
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
        source_name=doc["source"]["name"],
        source_type=doc["source"]["source_type"],
        evidence_tier=doc["source"]["evidence_tier"],
        raw_bytes=body,
    )
    return native, facts, raw, datetime.fromisoformat(native["at"])


@pytest.fixture(scope="module")
def original():
    native, facts, raw, cutoff = packet()
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=[raw])
    return native, facts, raw, cutoff, metrics


def inventory(raw, cutoff, mutate=None):
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        if mutate:
            mutate(soup)
        return primary_capital_transactions(
            soup, "0001720116", {"accession": raw.provider_id}, cutoff, date(2026, 6, 30)
        )
    finally:
        soup.decompose()


def _clone(cls, values):
    output = {}
    for column in cls.__table__.columns:
        if column.key not in values:
            continue
        value = values[column.key]
        if value is not None:
            kind = column.type.python_type
            if kind is UUID:
                value = UUID(value)
            elif kind is datetime:
                value = datetime.fromisoformat(value)
            elif kind is date:
                value = date.fromisoformat(value)
            elif kind is Decimal:
                value = Decimal(value)
        output[column.key] = value
    return cls(**output)


def test_original_normalizer_preserves_reported_cash_and_captures_offering_once(original):
    native, _, _, _, metrics = original
    ledger = metrics["current_capital_reconciliation"]
    assert ledger["status"] == "supported"
    assert len(ledger["events"]) == 1
    assert Decimal(metrics["cash"]["value"]) == Decimal("49972000")
    assert metrics["cash"]["end"] == "2026-06-30"
    assert Decimal(selected_capital_metric(metrics, "cash")["value"]) == Decimal("158572000")
    assert selected_capital_metric(metrics, "cash")["end"] == "2026-06-30"
    assert selected_capital_metric(metrics, "cash")["status"] == "derived"
    assert selected_capital_metric(metrics, "cash")["gaap_status"] == "non_gaap"
    assert Decimal(selected_capital_metric(metrics, "current_shares")["value"]) == Decimal(
        "16046975"
    )
    assert ledger["events"][0]["captured_by_reported_anchor"]["current_shares"] is True
    assert ledger["events"][0]["approximate"] is True
    assert native["security"]["last_price"] == "79.780000"


def test_original_historical_public_reconstruction_retains_capture_and_reconciles_capital(original):
    _, facts, raw, _, _ = original
    decision = datetime.fromisoformat("2026-08-11T20:00:00+00:00")
    assert raw.retrieved_at > decision > raw.published_at
    captured = normalize_companyfacts(facts, decision, primary_documents=[raw])
    assert captured["current_capital_reconciliation"]["status"] == "reconciliation_required"
    reconstructed = public_reconstruction_financial_document(raw, decision)
    metrics = normalize_companyfacts(facts, decision, primary_documents=[reconstructed])
    assert Decimal(selected_capital_metric(metrics, "cash")["value"]) == Decimal("158572000")
    assert metrics["current_capital_reconciliation"]["status"] == "supported"
    assert reconstructed.raw_bytes == raw.raw_bytes
    assert raw.retrieved_at > decision
    assert reconstructed.provider_metadata["captured_retrieved_at"] == raw.retrieved_at.isoformat()
    assert reconstructed.provider_metadata["replay_availability_basis"] == (
        "historically_public_reconstruction"
    )


@pytest.mark.parametrize("annual", [True, False])
def test_cash_flow_periods_reach_later_balance_original_once_within_budget(annual):
    from quant_research.processing.reverse_cash_flows import select_cash_flows
    from quant_research.services.coverage_authentication import (
        complete_economic_capex,
        resolved_capex_coverage,
    )
    from tests.test_current_economic_components import _scope, _source_store

    security, fundamental, documents, cutoff = _scope()
    if annual:
        fundamental.metrics = {
            key: value for key, value in fundamental.metrics.items() if not key.endswith("_ltm")
        }

    class CountedStore(MemoryObjectStore):
        def __init__(self):
            super().__init__()
            self.reads = []

        def get_immutable_for_decision(self, key, *, maximum_bytes, timeout_seconds):
            self.reads.append(key)
            return super().get_immutable_for_decision(
                key, maximum_bytes=maximum_bytes, timeout_seconds=timeout_seconds
            )

    store = CountedStore()
    store.objects = _source_store(documents).objects
    flows = select_cash_flows(fundamental.metrics)
    result = resolved_capex_coverage(
        security, fundamental, flows, {}, documents, cutoff, object_store=store, review_cash=True
    )
    assert complete_economic_capex(result)
    assert len(store.reads) == len(set(store.reads)) == 2
    if annual:
        current = fundamental.metrics["current_shares"]["accession"]
        missing = {key: doc for key, doc in documents.items() if doc.provider_id != current}
        with pytest.raises(ValueError, match="current capital filing authentication"):
            resolved_capex_coverage(
                security,
                fundamental,
                flows,
                {},
                missing,
                cutoff,
                object_store=store,
                review_cash=True,
            )


def test_actual_disposable_capital_builder_and_reuse(original, session):
    native, facts, raw, cutoff, _ = original
    security = _clone(Security, native["security"])
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=[raw])
    metrics["share_actions_coverage"] = native["fundamental"]["metrics"]["share_actions_coverage"]
    metrics["share_basis"] = native["fundamental"]["metrics"]["share_basis"]
    fund = FundamentalSnapshot(
        security_id=security.id,
        as_of=cutoff,
        period_end=date(2026, 6, 30),
        fiscal_period="latest_available",
        metrics=metrics,
        source_document_ids=native["fundamental"]["source_document_ids"],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )
    session.add_all([security, fund])
    session.flush()
    with use_clock(SimulationClock(cutoff)):
        capital = build_capital_structure(session, security, fund, cutoff)
        assert capital is not None
        assert capital.cash == Decimal("158572000")
        assert capital.current_shares == Decimal("16046975")
        assert capital.enterprise_value == Decimal("1126549665.50")
        assert capital_inputs_are_compatible(capital, fund)
        assert build_capital_structure(session, security, fund, cutoff).id == capital.id
        assert len(list(session.scalars(select(CapitalStructureSnapshot)))) == 1
        old = capital.calculation_version
        capital.calculation_version = "static-capital-claims-upper-bound.v1"
        assert not capital_inputs_are_compatible(capital, fund)
        capital.calculation_version = old


@pytest.mark.parametrize(
    "cash_end,share_end,expected",
    [
        ("2026-06-30", "2026-08-07", ("108600000", "0")),
        ("2026-06-30", "2026-06-30", ("108600000", "1916667")),
        ("2026-08-07", "2026-08-07", ("0", "0")),
    ],
)
def test_per_field_captured_dates_are_independent(original, cash_end, share_end, expected):
    _, _, raw, cutoff, metrics = original
    anchors = deepcopy(metrics)
    anchors["cash"]["end"] = cash_end
    anchors["current_shares"]["end"] = share_end
    ledger = reconcile_current_capital(anchors, [inventory(raw, cutoff)], "0001720116")
    assert tuple(Decimal(ledger["deltas"][key]) for key in ("cash", "current_shares")) == tuple(
        map(Decimal, expected)
    )


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("unitref", "U_shares"),
        ("sign", "-"),
        ("name", "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"),
        ("xmlns:us-gaap", "urn:foreign"),
        ("xmlns:ix", "urn:foreign"),
    ],
)
def test_actual_cash_fact_identity_adverses_are_unresolved(original, attribute, value):
    _, _, raw, cutoff, _ = original
    result = inventory(
        raw,
        cutoff,
        lambda soup: soup.find(
            "ix:nonfraction", attrs={"id": "F_0cdcafb0-3ecf-46c0-aeb0-aac3041e221f"}
        ).attrs.update({attribute: value}),
    )
    assert result["unresolved"]
    assert result["events"] == []


@pytest.mark.parametrize("unit_mutation", ["foreign", "divide", "currency"])
def test_issued_shares_require_original_simple_instance_share_unit(original, unit_mutation):
    _, _, raw, cutoff, _ = original

    def mutate(soup):
        unit = soup.find("xbrli:unit", attrs={"id": "U_shares"})
        if unit_mutation == "foreign":
            unit["xmlns:xbrli"] = "urn:foreign"
        elif unit_mutation == "divide":
            unit.append(soup.new_tag("xbrli:divide"))
        else:
            unit.find("xbrli:measure").string = "iso4217:USD"

    result = inventory(raw, cutoff, mutate)
    assert result["events"] == [] and result["unresolved"]


def test_known_unsupported_issued_language_does_not_certify_absence(original):
    _, _, raw, cutoff, _ = original

    def mutate(soup):
        paragraph = soup.new_tag("p")
        paragraph.string = (
            "On September 1, 2026, the Company issued and sold shares of common stock for cash."
        )
        soup.body.append(paragraph)

    assert inventory(raw, cutoff, mutate)["unresolved"]


def test_historical_completed_unsupported_offering_is_captured_exclusion(original):
    _, _, raw, cutoff, _ = original

    def mutate(soup):
        paragraph = soup.new_tag("p")
        paragraph.string = "On January 1, 2025, the Company completed an offering of common stock."
        soup.body.append(paragraph)

    result = inventory(raw, cutoff, mutate)
    assert result["unresolved"] == [] and len(result["events"]) == 1
    assert any("January 1" in text for text in result["excluded"])


def test_known_unknown_completed_use_holds_and_planned_use_is_not_spending(original):
    _, _, raw, cutoff, _ = original

    def mutate(soup):
        paragraph = soup.new_tag("p")
        paragraph.string = "The Company used the offering proceeds to repay its debt."
        soup.body.append(paragraph)

    assert inventory(raw, cutoff)["unresolved"] == []
    assert inventory(raw, cutoff, mutate)["unresolved"]


def test_mixed_primary_and_secondary_legs_preserve_actual_issuer_capital(original):
    _, _, raw, cutoff, _ = original

    def mutate(soup):
        paragraph = soup.find(
            "ix:nonfraction", attrs={"id": "F_0cdcafb0-3ecf-46c0-aeb0-aac3041e221f"}
        ).find_parent("p")
        paragraph.append(
            " Selling stockholders also sold their shares; the Company will not receive "
            "any proceeds from the selling stockholders' separate sale."
        )

    result = inventory(raw, cutoff, mutate)
    assert result["unresolved"] == []
    assert result["events"][0]["net_cash"] == "108600000.0"
    assert len(result["events"]) == 1


@pytest.mark.parametrize(
    "text",
    [
        "On May 1, 2026, the Company used the offering proceeds to repay its debt.",
        "On May 1, 2026, the Company used the prior offering proceeds to repay its debt.",
    ],
)
def test_historical_offering_uses_do_not_consume_current_offering(original, text):
    _, _, raw, cutoff, _ = original

    def mutate(soup):
        paragraph = soup.new_tag("p")
        paragraph.string = text
        soup.body.append(paragraph)

    result = inventory(raw, cutoff, mutate)
    assert result["unresolved"] == []
    assert result["events"][0]["uses"] == []


@pytest.mark.parametrize(
    "text",
    [
        "On September 1, 2026, the Company completed an offering solely by selling "
        "stockholders. The Company did not receive any proceeds; no new shares were issued.",
        "On September 1, 2026, if approval is obtained, the Company completed an offering.",
        "On September 1, 2026, the Company will complete an offering of common stock.",
    ],
)
def test_pure_secondary_and_nonactual_assertions_do_not_create_capital(original, text):
    _, _, raw, cutoff, _ = original

    def mutate(soup):
        paragraph = soup.new_tag("p")
        paragraph.string = text
        soup.body.append(paragraph)

    result = inventory(raw, cutoff, mutate)
    assert result["unresolved"] == []
    assert len(result["events"]) == 1


def test_conflicting_same_day_programs_cannot_silently_merge(original):
    _, _, raw, cutoff, _ = original

    def mutate(soup):
        paragraph = soup.find(
            "ix:nonfraction", attrs={"id": "F_0cdcafb0-3ecf-46c0-aeb0-aac3041e221f"}
        ).find_parent("p")
        duplicate = deepcopy(paragraph)
        duplicate.find("ix:nonfraction").string = "90.0"
        soup.body.append(duplicate)

    result = inventory(raw, cutoff, mutate)
    assert result["unresolved"]
    assert set(result["unsupported_components"]) == {"cash", "current_shares", "debt_total"}


def test_all_selected_primary_accessions_are_required(original):
    _, facts, raw, cutoff, metrics = original
    missing = deepcopy(metrics)
    missing["current_shares"]["accession"] = "0001193125-26-000001"
    _primary_current_capital(facts, missing, cutoff, [raw])
    assert missing["current_capital_reconciliation"]["status"] == "reconciliation_required"
    assert missing["current_capital_reconciliation"]["missing_accessions"] == [
        "0001193125-26-000001"
    ]
    assert raw.provider_id in primary_financial_reconciliation_accessions(facts, cutoff)


def test_evidence_identity_is_a_decision_input_even_with_equal_money(original):
    metrics = original[-1]
    changed = deepcopy(metrics)
    changed["current_capital_reconciliation"]["events"][0]["source"]["raw_sha256"] = "0" * 64
    assert fundamental_decision_metrics(metrics) != fundamental_decision_metrics(changed)


def test_original_raw_reader_reproduces_ledger_and_rejects_stripped_or_changed_proof(original):
    native, _, raw, cutoff, metrics = original
    row = next(d for d in native["documents"] if d["provider_id"] == raw.provider_id)
    document = _clone(Document, row)
    period = metrics["operating_cash_flow_ltm"]["components"]["current_ytd"]
    store = MemoryObjectStore()
    store.objects[document.object_key] = raw.raw_bytes
    assert (
        authenticate_primary_investing_capex(
            {"current_ytd": period},
            {"current_ytd": document},
            "0001720116",
            object_store=store,
            operating_only=True,
            capital_metrics=metrics,
            decision_as_of=cutoff,
        )
        is None
    )
    for change in ("stripped", "changed"):
        hostile = deepcopy(metrics)
        if change == "stripped":
            hostile.pop("current_capital_reconciliation")
        else:
            hostile["current_capital_reconciliation"]["deltas"]["cash"] = "0"
        with pytest.raises(ValueError, match="current capital"):
            authenticate_primary_investing_capex(
                {"current_ytd": period},
                {"current_ytd": document},
                "0001720116",
                object_store=store,
                operating_only=True,
                capital_metrics=hostile,
                decision_as_of=cutoff,
            )


@pytest.mark.parametrize("damage", ["proforma_value", "reported_label", "dependency", "source"])
def test_actual_derived_leaf_must_reproduce_all_typed_source_fields(original, damage):
    native, _, raw, cutoff, metrics = original
    document = _clone(
        Document, next(d for d in native["documents"] if d["provider_id"] == raw.provider_id)
    )
    period = metrics["operating_cash_flow_ltm"]["components"]["current_ytd"]
    store = MemoryObjectStore()
    store.objects[document.object_key] = raw.raw_bytes
    hostile = deepcopy(metrics)
    leaf = hostile["proforma_cash"]
    if damage == "proforma_value":
        leaf["value"] = str(Decimal(leaf["value"]) + 1)
    elif damage == "reported_label":
        leaf["status"] = "reported"
    elif damage == "dependency":
        leaf["source_metric_ids"] = []
    else:
        leaf["primary_reconciliation"]["source_inventory"][0]["raw_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="current capital"):
        authenticate_primary_investing_capex(
            {"current_ytd": period},
            {"current_ytd": document},
            "0001720116",
            object_store=store,
            operating_only=True,
            capital_metrics=hostile,
            decision_as_of=cutoff,
        )


def test_persisted_naive_utc_public_clock_reproduces_original_source(original):
    native, _, raw, cutoff, metrics = original
    document = _clone(
        Document, next(d for d in native["documents"] if d["provider_id"] == raw.provider_id)
    )
    document.published_at = document.published_at.replace(tzinfo=None)
    period = metrics["operating_cash_flow_ltm"]["components"]["current_ytd"]
    store = MemoryObjectStore()
    store.objects[document.object_key] = raw.raw_bytes
    authenticate_primary_investing_capex(
        {"current_ytd": period},
        {"current_ytd": document},
        "0001720116",
        object_store=store,
        operating_only=True,
        capital_metrics=metrics,
        decision_as_of=cutoff,
    )


def test_current_version_stripped_ledger_cannot_retain_capital_authority(original, session):
    native, _, _, cutoff, metrics = original
    security = _clone(Security, native["security"])
    source = deepcopy(metrics)
    source["share_actions_coverage"] = native["fundamental"]["metrics"]["share_actions_coverage"]
    fund = FundamentalSnapshot(
        security_id=security.id,
        as_of=cutoff,
        period_end=date(2026, 6, 30),
        fiscal_period="latest_available",
        metrics=source,
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        source_document_ids=native["fundamental"]["source_document_ids"],
    )
    session.add_all([security, fund])
    session.flush()
    with use_clock(SimulationClock(cutoff)):
        capital = build_capital_structure(session, security, fund, cutoff)
    assert capital is not None
    detached = FundamentalSnapshot(
        security_id=security.id,
        as_of=cutoff,
        metrics={
            key: value for key, value in source.items() if key != "current_capital_reconciliation"
        },
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )
    assert not capital_inputs_are_compatible(capital, detached, require_cash=False)
    assert not capital_inputs_are_compatible(capital, detached)


def test_changed_original_hash_with_equal_money_creates_fundamental_and_capital_successors(
    original, session
):
    from quant_research.processing.normalize import normalize_document

    native, facts, raw, cutoff, _ = original
    security = _clone(Security, native["security"])
    session.add(security)
    session.flush()
    coverage = native["fundamental"]["metrics"]["share_actions_coverage"]
    body = raw.raw_bytes + b"<!-- source identity change; no financial observation changed -->"
    metadata = deepcopy(raw.provider_metadata)
    changed = raw.model_copy(update={"raw_bytes": body, "provider_metadata": metadata})
    metadata["_contextual_normalization_proof"]["raw_sha256"] = sha256(body).hexdigest()
    metadata["_contextual_normalization_proof"]["normalized_text_sha256"] = sha256(
        normalize_document(changed).text.encode()
    ).hexdigest()
    with use_clock(SimulationClock(cutoff)):
        first = persist_fundamentals(
            session,
            security,
            facts,
            cutoff,
            primary_filing_documents=[raw],
            share_actions_coverage=coverage,
        )
        old_capital = build_capital_structure(session, security, first, cutoff)
    next_decision = cutoff + timedelta(seconds=1)
    with use_clock(SimulationClock(next_decision)):
        second = persist_fundamentals(
            session,
            security,
            facts,
            next_decision,
            primary_filing_documents=[changed],
            share_actions_coverage=coverage,
        )
        new_capital = build_capital_structure(session, security, second, next_decision)
    assert first.id != second.id
    assert old_capital is not None and new_capital is not None
    assert old_capital.cash == new_capital.cash == Decimal("158572000")
    assert old_capital.current_shares == new_capital.current_shares
    assert old_capital.id != new_capital.id
    assert old_capital.source_document_ids != new_capital.source_document_ids
    assert not capital_inputs_are_compatible(old_capital, second)


def _successor_without_capital(original, session):
    """A newer ledger persisted while the eligibility price was briefly unavailable."""
    from quant_research.processing.normalize import normalize_document

    native, facts, raw, cutoff, _ = original
    security = _clone(Security, native["security"])
    session.add(security)
    session.flush()
    coverage = native["fundamental"]["metrics"]["share_actions_coverage"]
    body = raw.raw_bytes + b"<!-- source identity change; no financial observation changed -->"
    metadata = deepcopy(raw.provider_metadata)
    changed = raw.model_copy(update={"raw_bytes": body, "provider_metadata": metadata})
    metadata["_contextual_normalization_proof"]["raw_sha256"] = sha256(body).hexdigest()
    metadata["_contextual_normalization_proof"]["normalized_text_sha256"] = sha256(
        normalize_document(changed).text.encode()
    ).hexdigest()
    with use_clock(SimulationClock(cutoff)):
        first = persist_fundamentals(
            session,
            security,
            facts,
            cutoff,
            primary_filing_documents=[raw],
            share_actions_coverage=coverage,
        )
        old_capital = build_capital_structure(session, security, first, cutoff)
    assert old_capital is not None
    price = security.eligibility_price
    security.eligibility_price = None
    next_decision = cutoff + timedelta(seconds=1)
    with use_clock(SimulationClock(next_decision)):
        second = persist_fundamentals(
            session,
            security,
            facts,
            next_decision,
            primary_filing_documents=[changed],
            share_actions_coverage=coverage,
        )
        refusal: list[str] = []
        assert (
            build_capital_structure(session, security, second, next_decision, refusal=refusal)
            is None
        )
    assert refusal == ["eligibility_price_unavailable"]
    assert first.id != second.id
    assert not capital_inputs_are_compatible(old_capital, second)
    return security, price, old_capital, second, next_decision


def test_stale_capital_is_rebuilt_from_the_newer_ledger_once(original, session, monkeypatch):
    from quant_research.services import fundamentals as service

    security, price, old_capital, second, decided = _successor_without_capital(original, session)
    security.eligibility_price = price
    changes = []
    record = service._record_decision_input_change
    monkeypatch.setattr(
        service,
        "_record_decision_input_change",
        lambda session, **kwargs: changes.append(kwargs["reason"]) or record(session, **kwargs),
    )
    as_of = decided + timedelta(seconds=1)
    with use_clock(SimulationClock(as_of)):
        preview = reconcile_stale_capital_structures(session, [security], as_of=as_of, dry_run=True)
        assert preview | {"stale_security_ids": []} == {
            "checked": 1,
            "current": 0,
            "stale": 1,
            "rebuildable": 1,
            "rebuilt": 0,
            "declined": {},
            "stale_security_ids": [],
            "dry_run": True,
        }
        assert preview["stale_security_ids"] == [str(security.id)]
        assert len(list(session.scalars(select(CapitalStructureSnapshot)))) == 1
        assert changes == []

        rebuilt = reconcile_stale_capital_structures(session, [security], as_of=as_of)
        assert (rebuilt["stale"], rebuilt["rebuilt"], rebuilt["declined"]) == (1, 1, {})
        capitals = list(
            session.scalars(
                select(CapitalStructureSnapshot).order_by(CapitalStructureSnapshot.as_of)
            )
        )
        assert [capital.id for capital in capitals][0] == old_capital.id
        assert len(capitals) == 2
        assert capital_inputs_are_compatible(capitals[-1], second)
        # Equal money, new ledger: values are rebuilt exactly, never within a tolerance.
        assert (capitals[-1].cash, capitals[-1].debt) == (old_capital.cash, old_capital.debt)
        assert changes == ["capital_structure_snapshot_changed"]

        again = reconcile_stale_capital_structures(session, [security], as_of=as_of)
        assert (again["checked"], again["current"], again["stale"], again["rebuilt"]) == (
            1,
            1,
            0,
            0,
        )
        assert len(list(session.scalars(select(CapitalStructureSnapshot)))) == 2
        assert changes == ["capital_structure_snapshot_changed"]


def test_stale_capital_decline_is_counted_without_a_row(original, session):
    security, _, old_capital, second, decided = _successor_without_capital(original, session)
    as_of = decided + timedelta(seconds=1)
    with use_clock(SimulationClock(as_of)):
        result = reconcile_stale_capital_structures(session, [security], as_of=as_of)
    assert (result["stale"], result["rebuilt"]) == (1, 0)
    assert result["declined"] == {"eligibility_price_unavailable": 1}
    assert [row.id for row in session.scalars(select(CapitalStructureSnapshot))] == [old_capital.id]
    assert not capital_inputs_are_compatible(old_capital, second)


def test_stale_capital_decline_after_pricing_rolls_back_its_writes(original, session, monkeypatch):
    from quant_research.db.models import SecurityEligibilitySnapshot
    from quant_research.services import fundamentals as service

    security, price, old_capital, _, decided = _successor_without_capital(original, session)
    security.eligibility_price = price
    session.flush()

    def market_cap_state():
        return (
            security.market_cap,
            utc_datetime(security.market_cap_as_of),
            security.market_cap_source,
        )

    before = market_cap_state()
    eligibility = session.scalar(select(func.count()).select_from(SecurityEligibilitySnapshot))
    monkeypatch.setattr(service, "_monetary_unit", lambda metrics, name: "EUR")
    as_of = decided + timedelta(seconds=1)
    with use_clock(SimulationClock(as_of)):
        result = reconcile_stale_capital_structures(session, [security], as_of=as_of)
    assert (result["rebuildable"], result["rebuilt"]) == (1, 0)
    assert result["declined"] == {"non_usd_monetary_units": 1}
    assert market_cap_state() == before
    assert (
        session.scalar(select(func.count()).select_from(SecurityEligibilitySnapshot)) == eligibility
    )
    assert [row.id for row in session.scalars(select(CapitalStructureSnapshot))] == [old_capital.id]


def test_captured_cash_and_shares_do_not_hide_older_debt_repayment(original):
    _, facts, raw, cutoff, metrics = original
    source = deepcopy(metrics)
    source["cash"]["end"] = source["current_shares"]["end"] = "2026-08-07"
    source["debt_total"] = source["cash"] | {"end": "2026-06-30", "value": "100000000"}
    # Mechanism control only: the selected field windows are independent of their money.
    _primary_current_capital(facts, source, cutoff, [raw])
    assert len(source["current_capital_reconciliation"]["events"]) == 1
    assert source["current_capital_reconciliation"]["deltas"]["cash"] == "0"


@pytest.mark.parametrize("unit,value", [("usd_million", "108.6"), ("usd_amount", "108600000")])
def test_source_identical_event_suppressed_once_but_distinct_later_event_composes(
    original, session, unit, value
):
    native, _, raw, cutoff, metrics = original
    document = _clone(
        Document, next(d for d in native["documents"] if d["provider_id"] == raw.provider_id)
    )
    session.add(document)
    session.flush()
    event = metrics["current_capital_reconciliation"]["events"][0]

    def money(amount):
        return {"value": amount, "unit": "usd_amount"}

    terms = {
        "effective_date": event["effective_date"],
        "cash_proceeds": {"value": value, "unit": unit, "evidence": {"text": event["source_text"]}},
        **{
            key: money("0")
            for key in (
                "cash_repayment",
                "financing_fees",
                "new_debt_principal",
                "retired_debt_principal",
            )
        },
    }
    model = ModelRun(request_payload={"document_id": str(document.id)})
    captures = _captured_capital_terms(session, metrics, model, terms)
    assert captures == {"cash_proceeds"}
    candidate = Candidate(detector_type=DetectorType.FINANCING)
    params = dict(
        cash_end=date(2026, 6, 30),
        debt_end=date(2026, 6, 30),
        share_end=date(2026, 8, 7),
        decision_date=cutoff.date(),
        current_debt=Decimal("4894000"),
    )
    assert _event_balance_delta(candidate, terms, **params, captured_terms=captures)[:3] == (
        0,
        0,
        0,
    )
    later = deepcopy(terms)
    later["effective_date"] = "2026-09-01"
    later["cash_proceeds"] = money("5000000")
    assert _captured_capital_terms(session, metrics, model, later) == set()
    assert _event_balance_delta(candidate, later, **params)[0] == Decimal("5000000")


def test_known_source_principal_use_updates_cash_and_debt_independently(original):
    _, _, raw, cutoff, metrics = original

    def mutate(soup):
        cash = soup.find("ix:nonfraction", attrs={"id": "F_0cdcafb0-3ecf-46c0-aeb0-aac3041e221f"})
        repayment = deepcopy(cash)
        repayment["name"] = "us-gaap:RepaymentsOfLongTermDebt"
        repayment["scale"] = "0"
        repayment.string = "20000000"
        paragraph = soup.new_tag("p")
        paragraph.append(
            "On August 7, 2026, the Company used the offering proceeds to repay debt of $"
        )
        paragraph.append(repayment)
        soup.body.append(paragraph)

    source = deepcopy(metrics)
    source["debt_total"] = source["cash"] | {"value": "100000000", "end": "2026-06-30"}
    ledger = reconcile_current_capital(source, [inventory(raw, cutoff, mutate)], "0001720116")
    assert ledger["status"] == "supported"
    assert Decimal(ledger["deltas"]["cash"]) == Decimal("88600000")
    assert Decimal(ledger["deltas"]["debt_total"]) == Decimal("-20000000")
    assert ledger["deltas"]["current_shares"] == "0"


def test_parent_source_scope_can_omit_authenticated_cash_history_before_share_anchor():
    from quant_research.processing.inline_xbrl import primary_proof
    from tests.test_parent_earnings_source import _packet, source_scope

    packet, raws, _, _ = _packet()
    security, fundamental, documents, cutoff = source_scope()
    annual = next(raw for raw in raws if raw.provider_metadata["form"] == "10-K")
    # Exact annual cash observation; parent earnings does not need its cash amount.
    fundamental.metrics["cash"] = fundamental.metrics["cash"] | {
        "value": "438675000",
        "end": "2026-03-31",
        "accession": annual.provider_id,
    }
    _primary_current_capital(packet["facts"], fundamental.metrics, cutoff, raws)
    selected = authenticated_current_capital_documents(
        fundamental, documents, security.cik, cutoff, require_cash=False
    )
    current = next(raw for raw in raws if raw.provider_metadata["form"] == "10-Q")
    assert set(selected) == {current.provider_id}
    assert set(
        authenticated_current_capital_documents(fundamental, documents, security.cik, cutoff)
    ) == {annual.provider_id, current.provider_id}
    soup = BeautifulSoup(current.raw_bytes, "lxml")
    try:
        reproduced = primary_capital_transactions(
            soup, security.cik, primary_proof(current), cutoff, date(2026, 3, 31)
        )
    finally:
        soup.decompose()
    _authenticate_current_capital(
        fundamental.metrics, [reproduced], security.cik, cutoff, require_cash=False
    )
    with pytest.raises(ValueError, match="source does not reproduce"):
        _authenticate_current_capital(fundamental.metrics, [reproduced], security.cik, cutoff)


@pytest.mark.parametrize("damage", ["events", "delta", "both"])
def test_parent_deleted_post_anchor_issuance_still_reads_and_rejects_original(original, damage):
    from quant_research.processing.companyfacts.capital import current_capital_proforma_metrics

    native, facts, raw, cutoff, metrics = original
    source = deepcopy(metrics)
    # Actual June30 common-share fact from this same unmodified original. This explicit
    # older-anchor mechanism must see the August issuance even if copied proof deletes it.
    source["current_shares"] = source["current_shares"] | {
        "value": "14114395",
        "end": "2026-06-30",
        "concept": "CommonStockSharesOutstanding",
    }
    _primary_current_capital(facts, source, cutoff, [raw])
    source["sec_filing_evidence_manifest"] = deepcopy(
        native["fundamental"]["metrics"]["sec_filing_evidence_manifest"]
    )
    document = _clone(
        Document, next(d for d in native["documents"] if d["provider_id"] == raw.provider_id)
    )
    document.source = Source(
        name=raw.source_name, source_type=raw.source_type, evidence_tier=raw.evidence_tier
    )
    documents = {str(document.id): document}
    fundamental = FundamentalSnapshot(
        security_id=UUID(native["security"]["id"]), as_of=cutoff, metrics=source
    )
    selected = authenticated_current_capital_documents(
        fundamental, documents, "0001720116", cutoff, require_cash=False
    )
    assert set(selected) == {raw.provider_id}
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        reproduced = _current_capital_inventory(
            soup, document, source, "0001720116", cutoff, require_cash=False
        )
    finally:
        soup.decompose()
    assert reproduced is not None
    _authenticate_current_capital(source, [reproduced], "0001720116", cutoff, require_cash=False)
    if damage in {"events", "both"}:
        source["current_capital_reconciliation"]["events"] = []
    if damage in {"delta", "both"}:
        source["current_capital_reconciliation"]["deltas"]["current_shares"] = "0"
    source.pop("proforma_current_shares", None)
    source.update(
        current_capital_proforma_metrics(source, source["current_capital_reconciliation"], cutoff)
    )
    assert set(
        authenticated_current_capital_documents(
            fundamental, documents, "0001720116", cutoff, require_cash=False
        )
    ) == {raw.provider_id}
    with pytest.raises(ValueError, match="source does not reproduce"):
        _authenticate_current_capital(
            source, [reproduced], "0001720116", cutoff, require_cash=False
        )


def _transaction_context_mutation(soup, receipt, shape):
    context = soup.find("xbrli:context", attrs={"id": receipt["context_id"]})
    segment = context.find("xbrli:segment")
    if shape == "scenario":
        node = soup.new_tag("xbrli:scenario")
        node.append(soup.new_tag("unsupported:scope"))
        context.append(node)
    elif shape == "unknown_segment_child":
        segment.append(soup.new_tag("unsupported:scope"))
    elif shape == "nested_member":
        segment.find("xbrldi:explicitmember").append(soup.new_tag("unsupported:scope"))
    elif shape in {"nested_same_text", "nested_date"}:
        nodes = (
            segment.find_all("xbrldi:explicitmember")
            if shape == "nested_same_text"
            else context.find_all(["xbrli:instant", "xbrli:startdate", "xbrli:enddate"])
        )
        for item in nodes:
            node = soup.new_tag("span")
            node.string = item.get_text()
            item.clear()
            item.append(node)
    elif shape == "duplicate_segment":
        context.find("xbrli:entity").append(deepcopy(segment))
    elif shape == "misplaced_member":
        context.append(segment.find("xbrldi:explicitmember").extract())
    else:
        node = soup.new_tag(
            "dim2:typedmember",
            attrs={
                "xmlns:dim2": "http://xbrl.org/2006/xbrldi",
                "dimension": "us-gaap:StatementBusinessSegmentsAxis",
            },
        )
        node.append(soup.new_tag("unsupported:scope"))
        segment.append(node)


@pytest.mark.parametrize("role", ["cash_receipt", "share_receipt"])
@pytest.mark.parametrize(
    "shape",
    [
        "scenario",
        "unknown_segment_child",
        "nested_member",
        "nested_same_text",
        "nested_date",
        "duplicate_segment",
        "misplaced_member",
        "typed_alias",
    ],
)
def test_transaction_selected_context_inventory_is_exhaustive(original, role, shape):
    from quant_research.services.research_errors import ResearchReadinessError
    from tests.test_current_economic_components import _changed

    native, facts, raw, cutoff, metrics = original
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        _transaction_context_mutation(
            soup, metrics["current_capital_reconciliation"]["events"][0][role], shape
        )
        changed = _changed(raw, soup)
        result = normalize_companyfacts(facts, cutoff, primary_documents=[changed])
        ledger = result["current_capital_reconciliation"]
        assert ledger["status"] == "reconciliation_required"
        assert ledger["events"] == []
        assert selected_capital_metric(result, "cash")["value"] == result["cash"]["value"]
        document = _clone(
            Document, next(d for d in native["documents"] if d["provider_id"] == raw.provider_id)
        )
        document.sha256 = sha256(changed.raw_bytes).hexdigest()
        reproduced = _current_capital_inventory(soup, document, result, "0001720116", cutoff)
        assert reproduced is not None
        with pytest.raises(ResearchReadinessError, match="completed_capital_transaction"):
            _authenticate_current_capital(result, [reproduced], "0001720116", cutoff)
    finally:
        soup.decompose()


@pytest.mark.parametrize("shape", ["scenario", "nested_same_text"])
def test_invalid_original_aggregate_cannot_dilute_older_anchor_by_detail(original, shape):
    from tests.test_current_economic_components import _changed

    _, facts, raw, cutoff, metrics = original
    source = deepcopy(metrics)
    source = {key: value for key, value in source.items() if not key.startswith("proforma_")}
    # The exact same original June30 common shares precede the full August offering.
    source["current_shares"] = source["current_shares"] | {
        "value": "14114395",
        "end": "2026-06-30",
        "concept": "CommonStockSharesOutstanding",
    }
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        _transaction_context_mutation(
            soup, metrics["current_capital_reconciliation"]["events"][0]["share_receipt"], shape
        )
        _primary_current_capital(facts, source, cutoff, [_changed(raw, soup)])
    finally:
        soup.decompose()
    ledger = source["current_capital_reconciliation"]
    assert ledger["status"] == "reconciliation_required"
    assert ledger["events"] == []
    assert ledger["component_status"]["current_shares"] == "reconciliation_required"
    assert ledger["deltas"]["current_shares"] == "0"
    assert "proforma_current_shares" not in source


def test_gross_cash_tag_cannot_borrow_a_different_net_sentence(original):
    from tests.test_current_economic_components import _changed

    _, facts, raw, cutoff, metrics = original
    receipt = metrics["current_capital_reconciliation"]["events"][0]["cash_receipt"]
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        node = soup.find(
            "ix:nonfraction", attrs={"contextref": receipt["context_id"], "name": receipt["qname"]}
        )
        paragraph = node.find_parent("p")
        for item in list(paragraph.find_all(string=True)):
            value = str(item).replace(
                "Net proceeds to the Company", "Gross proceeds to the Company"
            )
            value = value.replace("after deducting", "before deducting")
            if value != str(item):
                item.replace_with(value)
        paragraph.append(
            " Net proceeds to the Company were approximately $100 million after deducting "
            "underwriting costs."
        )
        result = normalize_companyfacts(facts, cutoff, primary_documents=[_changed(raw, soup)])
    finally:
        soup.decompose()
    assert result["current_capital_reconciliation"]["status"] == "reconciliation_required"
    assert result["current_capital_reconciliation"]["events"] == []
    assert "proforma_cash" not in result


@pytest.mark.parametrize(
    ("clause", "supported", "tail"),
    [
        ("Net proceeds to the Company were approximately $", True, None),
        ("Net proceeds to the Company after underwriting fees were $", True, None),
        ("The net proceeds received by us were about $", True, None),
        ("Gross proceeds, not net proceeds to the Company were approximately $", False, None),
        ("Net proceeds to the Company, not gross proceeds, were approximately $", False, None),
        ("Not net proceeds to the Company were approximately $", False, None),
        ("No net proceeds to the Company were approximately $", False, None),
        ("Net proceeds to the Company were not approximately $", False, None),
        ("Net proceeds to the Company were expected to be approximately $", False, None),
        ("Net proceeds to the Company would be approximately $", False, None),
        ("If net proceeds to the Company were approximately $", False, None),
        (
            "Net proceeds to the Company were approximately $",
            False,
            " million, representing gross proceeds before underwriting costs.",
        ),
        (
            "Net proceeds to the Company were approximately $",
            False,
            " million, not the net proceeds to the Company.",
        ),
        (
            "Net proceeds to the Company were approximately $",
            False,
            " million, no net proceeds were received by the Company.",
        ),
        (
            "Net proceeds to the Company were approximately $",
            True,
            " million, after deducting underwriting costs. "
            "Gross proceeds from a separate sale were $10 million.",
        ),
        (
            "Net proceeds to the Company were approximately $",
            True,
            " million, after deducting underwriting costs; "
            "gross proceeds from a separate sale were $10 million.",
        ),
        (
            "Net proceeds to the Company were approximately $",
            False,
            " million, rather than the net proceeds to the Company.",
        ),
        (
            "Net proceeds to the Company were approximately $",
            False,
            " million, before deducting underwriting discounts and commissions "
            "and estimated offering expenses.",
        ),
    ],
)
def test_selected_proceeds_fact_requires_affirmative_net_clause(original, clause, supported, tail):
    from quant_research.services.research_errors import ResearchReadinessError
    from tests.test_current_economic_components import _changed

    native, facts, raw, cutoff, metrics = original
    receipt = metrics["current_capital_reconciliation"]["events"][0]["cash_receipt"]
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        node = soup.find(
            "ix:nonfraction", attrs={"contextref": receipt["context_id"], "name": receipt["qname"]}
        )
        paragraph = node.find_parent("p")
        for item in list(paragraph.find_all(string=True)):
            value = str(item).replace("Net proceeds to the Company were approximately $", clause)
            if tail is not None and str(item).startswith(" million, after deducting"):
                value = tail
            if "Gross proceeds, not net" in clause:
                value = value.replace("after deducting", "before deducting")
            if value != str(item):
                item.replace_with(value)
        changed = _changed(raw, soup)
        result = normalize_companyfacts(facts, cutoff, primary_documents=[changed])
        document = _clone(
            Document, next(d for d in native["documents"] if d["provider_id"] == raw.provider_id)
        )
        document.sha256 = sha256(changed.raw_bytes).hexdigest()
        reproduced = _current_capital_inventory(soup, document, result, "0001720116", cutoff)
        assert reproduced is not None
        ledger = result["current_capital_reconciliation"]
        if supported:
            assert ledger["status"] == "supported"
            assert len(ledger["events"]) == 1
            assert str(ledger["events"][0]["net_cash"]) == "108600000.0"
            assert selected_capital_metric(result, "cash")["value"] == "158572000.0"
            _authenticate_current_capital(result, [reproduced], "0001720116", cutoff)
        else:
            assert ledger["status"] == "reconciliation_required"
            assert ledger["events"] == []
            assert "proforma_cash" not in result
            with pytest.raises(ResearchReadinessError, match="completed_capital_transaction"):
                _authenticate_current_capital(result, [reproduced], "0001720116", cutoff)
            with pytest.raises(ValueError, match="source does not reproduce"):
                _authenticate_current_capital(metrics, [reproduced], "0001720116", cutoff)
    finally:
        soup.decompose()


@pytest.mark.parametrize(
    ("text", "scale", "decimals", "reproduces"),
    [
        # As DXC's "$2.0 billion" (scale 9, decimals -8) beside its exact 1,957 million.
        ("50.0", "6", "-5", True),
        ("50.1", "6", "-5", False),
        ("50.0", "6", None, False),
    ],
)
def test_rounded_narrative_duplicate_of_the_cash_anchor(
    original, text, scale, decimals, reproduces
):
    from quant_research.processing.inline_xbrl import inline_primary_number

    native, _, raw, cutoff, metrics = original
    cash = metrics["cash"]
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        exact = next(
            item
            for item in soup.find_all(
                "ix:nonfraction", attrs={"name": "us-gaap:" + cash["concept"]}
            )
            if inline_primary_number(item) == Decimal(cash["value"])
        )
        duplicate = soup.new_tag("ix:nonfraction")
        for key in ("contextref", "unitref", "name"):
            duplicate[key] = exact[key]
        duplicate["scale"] = scale
        if decimals is not None:
            duplicate["decimals"] = decimals
        duplicate.string = str(Decimal(text))
        exact.parent.append(duplicate)
        document = _clone(
            Document, next(d for d in native["documents"] if d["provider_id"] == raw.provider_id)
        )
        if reproduces:
            assert _current_capital_inventory(soup, document, metrics, "0001720116", cutoff)
        else:
            with pytest.raises(ValueError, match="reported anchor does not reproduce"):
                _current_capital_inventory(soup, document, metrics, "0001720116", cutoff)
    finally:
        soup.decompose()
