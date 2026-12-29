"""Original financial facts, hostile copies and disposable admission controls only."""

import json
from copy import deepcopy
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import set_committed_value

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    FundamentalSnapshot,
    ResearchApproval,
    Security,
    ValuationRun,
)
from quant_research.domain.enums import DecisionType, DetectorMaturity
from quant_research.domain.research_schemas import PortfolioSnapshotInput, ResearchDecisionRequest
from quant_research.processing.companyfacts import parent_earnings
from quant_research.services import sec_evidence_resolution as reader
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_workflow import ResearchWorkflow
from tests.test_parent_earnings_pipeline import original_case
from tests.test_parent_earnings_source import (
    _alter_annual_other_income,
    _packet,
    original_source_store,
    source_scope,
)


def _read(scope, store=None):
    security, fundamentals, documents, cutoff = scope
    return reader.authenticated_parent_earnings_model(
        fundamentals,
        documents,
        security.cik,
        cutoff,
        object_store=store if store is not None else original_source_store(documents),
    )


def _shadow(name, where, uri):
    _, raws, _, _ = _packet()
    changed = []
    for raw in raws:
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        for fact in soup.find_all("ix:nonfraction", attrs={"name": "us-gaap:" + name}):
            target = fact if where == "fact" else fact.find_parent("table")
            target["xmlns:us-gaap"] = uri
        changed.append(raw.model_copy(update={"raw_bytes": str(soup).encode()}))
    return changed


@pytest.mark.parametrize("name", ["NetIncomeLoss", "OtherNonoperatingIncomeExpense"])
@pytest.mark.parametrize("where", ["fact", "table"])
def test_original_local_shadow_cannot_borrow_root_standard_authority(name, where):
    packet, _, cutoff, _ = _packet()
    result = parent_earnings._primary_parent_common_earnings(
        packet["facts"], cutoff, _shadow(name, where, "urn:not-fasb")
    )
    assert result["status"] == "unsupported"


@pytest.mark.parametrize("uri", ["", "urn:issuer-extension"])
def test_unbound_or_custom_standard_spelling_remains_unresolved(uri):
    packet, _, cutoff, _ = _packet()
    result = parent_earnings._primary_parent_common_earnings(
        packet["facts"], cutoff, _shadow("OtherNonoperatingIncomeExpense", "fact", uri)
    )
    assert result["status"] == "unsupported"


def test_nearest_valid_binding_wins_over_invalid_table_ancestor():
    packet, raws, cutoff, _ = _packet()
    changed = []
    for raw in raws:
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        for fact in soup.find_all("ix:nonfraction"):
            if str(fact.get("name") or "").startswith("us-gaap:"):
                fact["xmlns:us-gaap"] = "http://fasb.org/us-gaap/2025"
                table = fact.find_parent("table")
                if table is not None:
                    table["xmlns:us-gaap"] = "urn:shadowed-ancestor"
        changed.append(raw.model_copy(update={"raw_bytes": str(soup).encode()}))
    assert (
        parent_earnings._primary_parent_common_earnings(packet["facts"], cutoff, changed)["status"]
        == "supported"
    )


def test_full_aliased_statement_remains_an_explicit_existing_source_layout_limit():
    packet, raws, cutoff, _ = _packet()
    changed = []
    for raw in raws:
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        html = soup.find("html")
        html["xmlns:actual"] = html.attrs.pop("xmlns:us-gaap")
        for fact in soup.find_all("ix:nonfraction"):
            name = str(fact.get("name") or "")
            if name.startswith("us-gaap:"):
                fact["name"] = name.replace("us-gaap:", "actual:", 1)
        changed.append(raw.model_copy(update={"raw_bytes": str(soup).encode()}))
    result = parent_earnings._primary_parent_common_earnings(packet["facts"], cutoff, changed)
    assert result == {
        "status": "unsupported",
        "reason": "missing_source_attributed_common_earnings_periods",
    }


@pytest.mark.parametrize("qname", ["standard", "custom"])
def test_positive_income_tag_cannot_become_cost_through_negative_display(qname):
    packet, _, cutoff, _ = _packet()
    result = parent_earnings._primary_parent_common_earnings(
        packet["facts"],
        cutoff,
        _alter_annual_other_income(label="Other income, net", negative=True, qname=qname),
    )
    assert result["status"] == "unsupported"


@pytest.mark.parametrize("prefix", ["us-gaap", "actual"])
def test_source_negative_standard_income_remains_cost_with_opposite_display(prefix):
    packet, _, cutoff, _ = _packet()
    raws = _alter_annual_other_income(label="Other income, net", qname="standard")
    changed = []
    for raw in raws:
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        for fact in soup.find_all(
            "ix:nonfraction",
            attrs={"name": "us-gaap:OtherNonoperatingIncomeExpense", "contextref": "c-1"},
        ):
            fact["sign"] = "-"
            fact["name"] = prefix + ":OtherNonoperatingIncomeExpense"
            fact["xmlns:" + prefix] = "http://fasb.org/us-gaap/2025"
        changed.append(raw.model_copy(update={"raw_bytes": str(soup).encode()}))
    result = parent_earnings._primary_parent_common_earnings(packet["facts"], cutoff, changed)
    assert result["status"] == "supported"
    assert Decimal(result["model"]["earnings_bridge"]["output_metric"]["value"]) == 350718000


@pytest.mark.parametrize("damage", ["concept", "value", "both", "omitted_income"])
def test_copied_fact_changes_fail_before_economic_classification(monkeypatch, damage):
    raws = _alter_annual_other_income(label="Other income, net", negative=True, qname="standard")
    # A pre-repair apparently supported proof, not an admissible current model.
    with monkeypatch.context() as old:
        old.setattr(parent_earnings, "primary_earnings_other_income_ambiguous", lambda *_: False)
        scope = source_scope(raws)
    fundamentals = scope[1]
    model = deepcopy(fundamentals.metrics["parent_common_earnings"]["model"])
    proof = json.loads(model["source_proof"]["location"])
    row = next(
        r
        for r in proof["periods"][0]["income_rows"]
        if r["concept"] == "OtherNonoperatingIncomeExpense"
    )
    if damage in {"concept", "both"}:
        row["concept"] = "synthetic:OtherNonoperatingIncomeExpense"
    if damage in {"value", "both"}:
        row["value"] = "-" + row["value"].lstrip("-")
    if damage == "omitted_income":
        proof["periods"][0]["income_rows"].remove(row)
    model["source_proof"]["location"] = json.dumps(proof)
    fundamentals.metrics["parent_common_earnings"]["model"] = model
    with pytest.raises(ValueError, match="authenticated current source"):
        _read(scope)


def test_bound_actual_income_source_is_named_normalization_hold(monkeypatch):
    with monkeypatch.context() as old:
        old.setattr(parent_earnings, "primary_earnings_other_income_ambiguous", lambda *_: False)
        scope = source_scope(_alter_annual_other_income(negative=True, qname="standard"))
    with pytest.raises(ResearchReadinessError, match="parent_earnings_normalization_unresolved"):
        _read(scope)


@pytest.mark.parametrize(
    "error,reason",
    [
        (TimeoutError("deadline"), "deadline"),
        (FileNotFoundError("missing"), "missing"),
        (PermissionError("access_denied"), "access_denied"),
        (OSError("logical_byte_limit"), "logical_byte_limit"),
        (OSError("stored_byte_limit"), "stored_byte_limit"),
        (OSError("transport"), "transport"),
    ],
)
def test_bounded_source_unavailability_grants_no_model(error, reason):
    class Unavailable:
        def get_immutable_for_decision(self, *args, **kwargs):
            raise error

    with pytest.raises(ResearchReadinessError, match="original_source_unavailable:" + reason):
        _read(source_scope(), Unavailable())


def test_missing_capability_never_falls_back_to_unbounded_or_native_store():
    class OldStore:
        def get_immutable(self, key):
            pytest.fail("unbounded fallback")

    with pytest.raises(ResearchReadinessError, match="unavailable:capability"):
        _read(source_scope(), OldStore())


def test_exact_originals_are_read_once_and_strict_hash_is_independent():
    scope = source_scope()
    store = original_source_store(scope[2])
    calls = []
    original = store.get_immutable_for_decision

    def read(key, **kwargs):
        calls.append(key)
        assert kwargs["maximum_bytes"] == 100_000_000
        assert 0 < kwargs["timeout_seconds"] <= 10
        return original(key, **kwargs)

    store.get_immutable_for_decision = read
    assert _read(scope, store).earnings_bridge.output_metric.value == Decimal("350718000")
    assert len(calls) == len(set(calls)) == 2
    store.get_immutable_for_decision = lambda *a, **kw: b"altered original"
    with pytest.raises(ValueError, match="authenticated current source"):
        _read(scope, store)


def _cached_case(session, monkeypatch, *, hostile=False):
    # Synthetic eligible price/NAV exercise admission; never a natural trade proof.
    with monkeypatch.context() as legacy:
        if hostile:
            legacy.setattr(
                parent_earnings, "primary_earnings_other_income_ambiguous", lambda *_: False
            )
            legacy.setattr(reader, "primary_earnings_other_income_ambiguous", lambda *_: False)
        security, fundamental, capital, candidate, cutoff = original_case(
            session,
            price=Decimal("30"),
            raws=_alter_annual_other_income(negative=True, qname="standard") if hostile else None,
        )
        store = session.info["original_source_store"]
        workflow = ResearchWorkflow(session, object_store=store)
        with use_clock(SimulationClock(cutoff)):
            assumptions = lineage_aware_research_assumptions(
                session, candidate, security, object_store=store
            )
            snapshot = workflow.create_research_snapshot(candidate.id, assumptions)
            assert snapshot.readiness_failures == []
            workflow.ingest_portfolio(
                PortfolioSnapshotInput(as_of=cutoff, nav=Decimal("100000"), cash=Decimal("100000"))
            )
            risk = workflow.create_risk_proposal(candidate.id)
            assert risk.readiness_failures == []
    return workflow, candidate, snapshot, cutoff


@pytest.mark.parametrize("policy", [False, True])
@pytest.mark.parametrize("waiver", [False, True])
def test_new_cached_approval_reauthenticates_even_with_unchanged_ids_and_waiver(
    session, monkeypatch, policy, waiver
):
    workflow, candidate, snapshot, cutoff = _cached_case(session, monkeypatch, hostile=True)
    with (
        use_clock(SimulationClock(cutoff)),
        pytest.raises(ResearchReadinessError, match="normalization_unresolved"),
    ):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="Disposable cached-boundary control",
                typed_ticker="ENS",
                waived_gates={
                    "parent_earnings_normalization_unresolved": "cannot waive source authority"
                }
                if waiver
                else {},
            ),
            policy=policy,
        )
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0


@pytest.mark.parametrize("channel", ["research_child", "published_child", "both_children"])
def test_stripped_one_earnings_channel_cannot_switch_to_general_admission(
    session, monkeypatch, channel
):
    workflow, candidate, research, cutoff = _cached_case(session, monkeypatch)
    if channel in {"research_child", "both_children"}:
        payload = deepcopy(research.payload)
        payload["assumptions"]["valuation_contract"]["scenario"][
            "parent_earnings_capitalization"
        ] = None
        set_committed_value(research, "payload", payload)
    if channel in {"published_child", "both_children"}:
        valuation = session.get(ValuationRun, research.valuation_run_id)
        inputs = deepcopy(valuation.inputs)
        inputs["scenario"]["parent_earnings_capitalization"] = None
        set_committed_value(valuation, "inputs", inputs)
    with use_clock(SimulationClock(cutoff)), pytest.raises((ValueError, ResearchReadinessError)):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE, rationale="Stripped control", typed_ticker="ENS"
            ),
        )
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


def test_current_source_admission_and_active_intent_idempotence(session, monkeypatch):
    workflow, candidate, research, cutoff = _cached_case(session, monkeypatch)
    request = ResearchDecisionRequest(
        decision=DecisionType.APPROVE, rationale="Disposable positive admission", typed_ticker="ENS"
    )
    with use_clock(SimulationClock(cutoff)):
        approval, intent = workflow.decide(candidate.id, request)
        assert intent is not None and not intent.executable
        monkeypatch.setattr(
            workflow.decisions,
            "_authenticate_new_earnings_approval",
            lambda *_: pytest.fail("old active authority readjudicated"),
        )
        reused, reused_intent = workflow.decide(candidate.id, request)
    assert reused.id == approval.id and reused_intent.id == intent.id
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 1


@pytest.mark.parametrize("policy", [False, True])
@pytest.mark.parametrize("waiver", [False, True])
def test_new_cached_earnings_subject_mismatch_is_nonwaivable(session, monkeypatch, policy, waiver):
    workflow, candidate, _, cutoff = _cached_case(session, monkeypatch)
    session.get(Security, candidate.security_id).cik = "0000000999"
    with (
        use_clock(SimulationClock(cutoff)),
        pytest.raises(
            ResearchReadinessError, match="parent_earnings_new_approval_source_unreconciled"
        ),
    ):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="Actual subject cannot be waived",
                typed_ticker="ENS",
                waived_gates={"parent_earnings_new_approval_source_unreconciled": "No override"}
                if waiver
                else {},
            ),
            policy=policy,
        )
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0


def test_new_earnings_cannot_borrow_a_foreign_fundamental_snapshot(session, monkeypatch):
    workflow, candidate, research, cutoff = _cached_case(session, monkeypatch)
    original = session.get(
        FundamentalSnapshot, UUID(research.payload["input_lineage"]["fundamental_snapshot_id"])
    )
    foreign = Security(
        id=uuid4(),
        ticker="FOREIGN",
        name="Foreign source identity control",
        cik="0000000999",
        exchange="NYSE",
        active_from=cutoff.replace(year=2020).date(),
    )
    snapshot = FundamentalSnapshot(
        id=uuid4(),
        security_id=foreign.id,
        as_of=original.as_of,
        fiscal_period=original.fiscal_period,
        period_end=original.period_end,
        calculation_version=original.calculation_version,
        source_document_ids=original.source_document_ids,
        metrics=deepcopy(original.metrics),
    )
    session.add_all([foreign, snapshot])
    session.flush()
    payload = deepcopy(research.payload)
    payload["input_lineage"]["fundamental_snapshot_id"] = str(snapshot.id)
    set_committed_value(research, "payload", payload)
    with (
        use_clock(SimulationClock(cutoff)),
        pytest.raises(
            ResearchReadinessError,
            match="research_not_based_on_latest_fundamental_snapshot",
        ),
    ):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="Foreign source cannot supply authority",
                typed_ticker="ENS",
            ),
        )
    with pytest.raises(
        ResearchReadinessError, match="parent_earnings_new_approval_requires_current_fundamentals"
    ):
        workflow.decisions._authenticate_new_earnings_approval(candidate, research)
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


@pytest.mark.parametrize("entries", [None, "bad", {}, [None], ["bad"]])
def test_new_cached_earnings_contains_malformed_document_inventory(session, monkeypatch, entries):
    workflow, candidate, research, cutoff = _cached_case(session, monkeypatch)
    fundamental = session.get(
        FundamentalSnapshot, UUID(research.payload["input_lineage"]["fundamental_snapshot_id"])
    )
    fundamental.metrics["sec_filing_evidence_manifest"]["documents"] = entries
    with (
        use_clock(SimulationClock(cutoff)),
        pytest.raises(
            ResearchReadinessError, match="parent_earnings_new_approval_source_unreconciled"
        ),
    ):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="Malformed source is not approval authority",
                typed_ticker="ENS",
            ),
        )
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


@pytest.mark.parametrize("policy", [False, True])
def test_new_admission_corruption_is_named_and_unwaivable_without_changing_strict_reader(
    session, monkeypatch, policy
):
    workflow, candidate, research, cutoff = _cached_case(session, monkeypatch)
    store = workflow.object_store
    monkeypatch.setattr(store, "get_immutable_for_decision", lambda *a, **kw: b"corrupted")
    with (
        use_clock(SimulationClock(cutoff)),
        pytest.raises(ResearchReadinessError, match="new_approval_source_unreconciled") as held,
    ):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="Corruption cannot be waived",
                typed_ticker="ENS",
                waived_gates={"parent_earnings_new_approval_source_unreconciled": "ignored"},
            ),
            policy=policy,
        )
    assert isinstance(held.value.__cause__, ValueError)
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


@pytest.mark.parametrize("damage", ["corruption", "actual_subject"])
def test_policy_contains_corrupt_cached_earnings_and_approves_valid_cash_sibling(
    session, monkeypatch, damage
):
    from quant_research.services.autonomous_research import AutonomousResearchPolicy
    from tests import trade_ready_support

    workflow, candidate, _, cutoff = _cached_case(session, monkeypatch)

    # A distinct synthetic cash-model sibling tests the real POLICY loop, not native eligibility.
    sibling_security = trade_ready_support._security(session)
    sibling_security.market_data_as_of = cutoff.replace(hour=4, minute=0, second=0)
    with use_clock(SimulationClock(cutoff)):
        trade_ready_support._capital_structure(session, sibling_security)
        cash_objects = session.info["cash_source_store"].objects
        workflow.object_store.objects.update(cash_objects)
        sibling = workflow.record_finding(
            trade_ready_support._finding(sibling_security, DetectorMaturity.MATURE)
        )
        snapshot = workflow.create_research_snapshot(
            sibling.id, trade_ready_support._valuation_assumptions(sibling_security)
        )
        assert snapshot.readiness_failures == []
        assert workflow.create_risk_proposal(sibling.id).readiness_failures == []
        if damage == "corruption":
            monkeypatch.setattr(
                workflow.object_store,
                "get_immutable_for_decision",
                lambda key, **kwargs: cash_objects.get(key, b"corrupt"),
            )
        else:
            session.get(Security, candidate.security_id).cik = "0000000999"
        policy = AutonomousResearchPolicy(session, None, None, object_store=workflow.object_store)
        approved, blocked = policy.approve_ready_candidates()
    assert len(approved) == 1
    assert blocked == [
        {
            "candidate_id": str(candidate.id),
            "ticker": "ENS",
            "reason": "parent_earnings_new_approval_source_unreconciled",
        }
    ]
    approvals = list(session.scalars(select(ResearchApproval)))
    assert [approval.candidate_id for approval in approvals] == [sibling.id]
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 1
    # Nullable ordinary shapes do not make the family discriminator crash or create earnings.
    payload = deepcopy(snapshot.payload)
    payload["assumptions"] = {
        "valuation_contract": {"scenario": None},
        "common_equity_claims_resolution": None,
    }
    set_committed_value(snapshot, "payload", payload)
    workflow.decisions._authenticate_new_earnings_approval(sibling, snapshot)


def test_new_admission_does_not_swallow_unrelated_runtime_errors(session, monkeypatch):
    workflow, candidate, _, cutoff = _cached_case(session, monkeypatch)

    def unrelated(*args):
        raise RuntimeError("unrelated implementation failure")

    monkeypatch.setattr(workflow.decisions, "_authenticate_new_earnings_approval", unrelated)
    with use_clock(SimulationClock(cutoff)), pytest.raises(RuntimeError, match="unrelated"):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE, rationale="Isolation control", typed_ticker="ENS"
            ),
        )
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0


@pytest.mark.parametrize(
    "key,value",
    [
        ("valuation_contract", None),
        ("valuation_contract", {"scenario": None}),
        ("common_equity_claims_resolution", None),
    ],
)
def test_known_earnings_null_shapes_are_domain_holds_not_attribute_errors(
    session, monkeypatch, key, value
):
    workflow, candidate, research, cutoff = _cached_case(session, monkeypatch)
    payload = deepcopy(research.payload)
    payload["assumptions"][key] = value
    set_committed_value(research, "payload", payload)
    with use_clock(SimulationClock(cutoff)):
        if key == "common_equity_claims_resolution":
            # Independent published source context retains authority; absence is not zero claims.
            workflow.decisions._authenticate_new_earnings_approval(candidate, research)
        else:
            with pytest.raises(ValueError):
                workflow.decisions._authenticate_new_earnings_approval(candidate, research)


def test_parser_time_does_not_consume_original_io_budget(monkeypatch):
    scope = source_scope()
    store = original_source_store(scope[2])
    elapsed = [0.0]
    timeouts = []
    original_read = store.get_immutable_for_decision
    original_parse = reader.primary_earnings_source_rows

    def read(key, **kwargs):
        timeouts.append(kwargs["timeout_seconds"])
        elapsed[0] += 1
        return original_read(key, **kwargs)

    def parse(*args):
        elapsed[0] += 30
        return original_parse(*args)

    monkeypatch.setattr(reader, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(reader, "primary_earnings_source_rows", parse)
    store.get_immutable_for_decision = read
    assert _read(scope, store).earnings_bridge.output_metric.value == Decimal("350718000")
    assert timeouts == [10, 10]
