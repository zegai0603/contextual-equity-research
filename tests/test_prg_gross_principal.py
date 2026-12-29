"""Unchanged retained PRG originals; synthetic mutations test source boundaries only."""

import gzip
import json
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.debt import _whole_parent_gross_principal
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.inline_xbrl import primary_contexts_and_units
from quant_research.processing.normalize import normalize_document

FIXTURES = Path(__file__).parent / "fixtures/prg_gross_principal"


def _packet():
    packet = json.loads(gzip.decompress((FIXTURES / "packet.json.gz").read_bytes()))
    facts = json.loads(gzip.decompress((FIXTURES / "companyfacts.json.gz").read_bytes()))
    assert sha256(
        gzip.decompress((FIXTURES / "companyfacts.json.gz").read_bytes())
    ).hexdigest() == ("fd7e6b158ff623f735196b3b7f70761c76014a892a28c07dea74f65872d5aa30")
    raws = []
    for doc in packet["documents"]:
        body = gzip.decompress((FIXTURES / (doc["provider_id"] + ".raw.gz")).read_bytes())
        assert sha256(body).hexdigest() == doc["sha256"]
        raws.append(
            RawDocument(
                provider_id=doc["provider_id"],
                source_name="sec_edgar",
                source_type="sec",
                evidence_tier="tier_1_primary",
                canonical_url=doc["canonical_url"],
                title=doc["title"],
                content_type=doc["content_type"],
                raw_bytes=body,
                provider_metadata=doc["provider_metadata"],
                **{
                    key: datetime.fromisoformat(doc[key])
                    for key in ("published_at", "first_seen_at", "retrieved_at", "effective_at")
                },
            )
        )
    return facts, raws, datetime.fromisoformat(packet["cutoff"]), packet


def test_original_prg_whole_parent_principal_uses_full_retained_feed():
    facts, raws, cutoff, _ = _packet()
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=raws)
    debt = metrics["debt_total"]
    assert Decimal(debt["value"]) == Decimal("893678000")
    assert debt["debt_basis"] == "principal"
    proof = debt["primary_reconciliation"]
    assert Decimal(proof["total_carrying_debt"]) == Decimal("887064000")
    assert Decimal(proof["principal_less_carrying"]) == Decimal("6614000")
    assert len(proof["principal_components"]) == 1
    component = next(iter(proof["principal_components"].values()))
    assert len(component["principal_maturities"]) == 7
    assert Decimal(component["unamortized_issuance_costs"]["value"]) == Decimal("6614000")


@lru_cache(maxsize=1)
def _original_soup():
    facts, raws, _, _ = _packet()
    raw = next(r for r in raws if r.provider_id.endswith("000106"))
    return facts, raw, BeautifulSoup(raw.raw_bytes, "lxml")


def _proof(facts, raw, soup, *, carrying=Decimal("887064000")):
    contexts, units = primary_contexts_and_units(soup)
    return _whole_parent_gross_principal(
        soup,
        raw,
        facts,
        [("long-term debt, net", "LongTermDebtNoncurrent", carrying)],
        "2026-06-30",
        contexts,
        units,
    )


def _changed(raw, soup):
    body = str(soup).encode()
    metadata = deepcopy(raw.provider_metadata)
    metadata["_contextual_normalization_proof"]["raw_sha256"] = sha256(body).hexdigest()
    changed = raw.model_copy(update={"raw_bytes": body, "provider_metadata": metadata})
    metadata["_contextual_normalization_proof"]["normalized_text_sha256"] = sha256(
        normalize_document(changed).text.encode()
    ).hexdigest()
    return changed


def _tables(soup):
    leaves = [t for t in soup.find_all("table") if t.find("table") is None]
    return (
        next(t for t in leaves if "Total debt, net" in t.get_text()),
        next(t for t in leaves if "Total gross debt" in t.get_text()),
        next(
            t
            for t in leaves
            if t.find(
                attrs={
                    "name": "us-gaap:LongTermDebtMaturitiesRepaymentsOfPrincipal"
                    "InNextRollingTwelveMonths"
                }
            )
        ),
    )


@pytest.mark.parametrize(
    "damage",
    [
        "missing_instrument",
        "missing_zero_instruments",
        "missing_fee",
        "missing_subtotal",
        "unknown_zero_note",
        "unknown_zero_activity",
        "unknown_zero_after_total",
        "duplicate_instrument",
        "duplicate_group",
        "group_role",
        "duplicate_dimension",
        "extra_axis",
        "typed_dimension",
        "member_shadow",
        "axis_shadow",
        "dimension_namespace",
        "fact_shadow",
        "fair_value",
        "nil",
        "hidden_principal",
        "instrument_sign",
        "fee_sign",
        "net_value",
        "gross_value",
        "activity_series",
        "missing_slot",
        "duplicate_slot",
        "unknown_zero_slot",
        "wrong_slot",
        "slot_nil",
        "slot_format",
        "slot_transform_shadow",
        "slot_sign",
        "slot_hidden",
        "unit",
        "unit_shadow",
        "divide_unit",
        "issuer",
        "instant",
        "duration",
        "context_duplicate",
        "gross_narrative",
        "raw_hash",
        "public_clock",
        "extra_borrowing",
        "finance_lease",
        "subset_parent",
    ],
)
def test_original_hierarchy_rejects_incomplete_or_misbound_principal(damage):
    original_facts, raw, original = _original_soup()
    facts, soup = deepcopy(original_facts), deepcopy(original)
    note, activity, schedule = _tables(soup)
    instrument = note.find(
        attrs={"contextref": "c-182", "name": "us-gaap:DebtInstrumentCarryingAmount"}
    )
    fee = note.find(attrs={"contextref": "c-188", "name": "us-gaap:DeferredFinanceCostsNet"})
    slot = schedule.find(
        attrs={"name": "us-gaap:LongTermDebtMaturitiesRepaymentsOfPrincipalInRollingYearThree"}
    )
    first_slot = schedule.find("ix:nonfraction")
    if damage == "missing_instrument":
        instrument.find_parent("tr").decompose()
    elif damage == "missing_zero_instruments":
        for table in (note, activity):
            table.find(
                attrs={"contextref": "c-184", "name": "us-gaap:DebtInstrumentCarryingAmount"}
            ).find_parent("tr").decompose()
    elif damage == "missing_fee":
        fee.find_parent("tr").decompose()
    elif damage == "missing_subtotal":
        note.find(attrs={"contextref": "c-190", "name": "us-gaap:LongTermDebt"}).find_parent(
            "tr"
        ).decompose()
    elif damage.startswith("unknown_zero"):
        table = (
            schedule
            if damage == "unknown_zero_slot"
            else activity
            if damage == "unknown_zero_activity"
            else note
        )
        row = deepcopy(first_slot.find_parent("tr"))
        row.find_all("td", recursive=False)[0].string = "Unclassified financial obligation"
        if damage == "unknown_zero_after_total":
            table.append(row)
        else:
            table.find("tr").insert_after(row)
    elif damage == "duplicate_instrument":
        instrument.find_parent("tr").insert_after(deepcopy(instrument.find_parent("tr")))
    elif damage == "duplicate_group":
        row = next(r for r in note.find_all("tr") if r.get_text(strip=True) == "Corporate debt")
        row.insert_after(deepcopy(row))
    elif damage == "group_role":
        soup.find("xbrli:context", id="c-182").find(
            "xbrldi:explicitmember"
        ).string = "us-gaap:SecuredDebtMember"
    elif damage in {
        "duplicate_dimension",
        "extra_axis",
        "typed_dimension",
        "member_shadow",
        "axis_shadow",
        "dimension_namespace",
    }:
        context = soup.find("xbrli:context", id="c-182")
        member = context.find_all("xbrldi:explicitmember")[-1]
        if damage == "duplicate_dimension":
            member.insert_after(deepcopy(member))
        elif damage == "extra_axis":
            member["dimension"] = "us-gaap:StatementBusinessSegmentsAxis"
        elif damage == "typed_dimension":
            member.name = "xbrldi:typedmember"
        elif damage == "member_shadow":
            member["xmlns:prg"] = "urn:unrelated-entity"
        elif damage == "axis_shadow":
            member["xmlns:us-gaap"] = "urn:unrelated-standard"
        else:
            member["xmlns:xbrldi"] = "urn:unrelated-dimensions"
    elif damage == "fact_shadow":
        instrument["xmlns:us-gaap"] = "urn:unrelated-standard"
    elif damage == "fair_value":
        instrument["name"] = "us-gaap:LongTermDebtFairValue"
    elif damage == "nil":
        instrument["xsi:nil"] = "true"
    elif damage == "hidden_principal":
        instrument["style"] = "display:none"
    elif damage == "instrument_sign":
        instrument["sign"] = "-"
    elif damage == "fee_sign":
        fee["sign"] = "-"
    elif damage in {"net_value", "gross_value"}:
        table = note if damage == "net_value" else activity
        table.find(
            attrs={
                "contextref": "c-3",
                "name": "us-gaap:LongTermDebt"
                if damage == "net_value"
                else "us-gaap:DebtInstrumentCarryingAmount",
            }
        ).string = "1"
    elif damage == "activity_series":
        soup.find("xbrli:context", id="c-242").find_all("xbrldi:explicitmember")[
            -1
        ].string = "prg:PPF2025AFacilityMember"
    elif damage == "missing_slot":
        first_slot.find_parent("tr").decompose()
    elif damage == "duplicate_slot":
        first_slot.find_parent("tr").insert_after(deepcopy(first_slot.find_parent("tr")))
    elif damage == "wrong_slot":
        slot["name"] = "us-gaap:LongTermDebtMaturitiesRepaymentsOfPrincipalInRollingYearTwo"
    elif damage == "slot_nil":
        first_slot["xsi:nil"] = "true"
    elif damage == "slot_format":
        first_slot["format"] = "ixt:num-dot-decimal"
    elif damage == "slot_transform_shadow":
        first_slot["xmlns:ixt"] = "urn:unrelated-transform"
    elif damage == "slot_sign":
        slot["sign"] = "-"
    elif damage == "slot_hidden":
        slot.find_parent("td")["style"] = "display:none"
    elif damage in {"unit", "unit_shadow", "divide_unit"}:
        if damage == "unit":
            instrument["unitref"] = "shares"
        elif damage == "unit_shadow":
            soup.find("xbrli:unit", id="usd").find("xbrli:measure")["xmlns:iso4217"] = (
                "urn:unrelated-currency"
            )
        else:
            soup.find("xbrli:unit", id="usd").find("xbrli:measure").name = "xbrli:divide"
    elif damage in {"issuer", "instant", "duration", "context_duplicate"}:
        context = soup.find("xbrli:context", id="c-3")
        if damage == "issuer":
            context.find("xbrli:identifier").string = "0000000001"
        elif damage == "instant":
            context.find("xbrli:instant").string = "2025-06-30"
        elif damage == "duration":
            context.find("xbrli:instant").name = "xbrli:enddate"
        else:
            context.insert_after(deepcopy(context))
    elif damage == "gross_narrative":
        paragraph = activity.parent.find_previous_sibling()
        paragraph.string = "Activity balances are fair values and include issuance costs."
    elif damage in {"extra_borrowing", "finance_lease"}:
        facts["facts"]["us-gaap"][
            "ShortTermBorrowings" if damage == "extra_borrowing" else "FinanceLeaseLiability"
        ] = {
            "units": {
                "USD": [
                    {
                        "accn": raw.provider_id,
                        "end": "2026-06-30",
                        "val": 1000,
                        "filed": "2026-07-29",
                        "form": "10-Q",
                    }
                ]
            }
        }
    changed = _changed(raw, soup)
    if damage == "raw_hash":
        changed.provider_metadata["_contextual_normalization_proof"]["raw_sha256"] = "0" * 64
    elif damage == "public_clock":
        changed.provider_metadata["header_accepted_at"] = "2026-07-28T22:43:28+00:00"
    assert not _proof(
        facts,
        changed,
        soup,
        carrying=Decimal("595510000") if damage == "subset_parent" else Decimal("887064000"),
    )


def test_noop_source_serialization_preserves_exact_principal_and_signed_fees():
    facts, raw, soup = _original_soup()
    proof = _proof(facts, _changed(raw, soup), soup)
    component = proof["LongTermDebtNoncurrent"]
    assert component["value"] == "893678000"
    assert component["carrying_value"] == "887064000"
    fees = component["unamortized_issuance_costs"]
    assert fees["cash_value"] == "-6614000"
    assert sorted(Decimal(r["value"]) for r in fees["components"].values()) == [
        Decimal("2124000"),
        Decimal("4490000"),
    ]


def _clone(session, model, payload):
    from datetime import date
    from uuid import UUID

    from sqlalchemy import Date, DateTime, Enum, Numeric, Uuid

    values = deepcopy(payload)
    values.pop("embedding", None)  # recorded before the column was dropped
    for column in model.__table__.columns:
        value = values.get(column.key)
        if value is None:
            continue
        kind = column.type
        if isinstance(kind, Uuid):
            values[column.key] = UUID(value)
        elif isinstance(kind, DateTime):
            values[column.key] = datetime.fromisoformat(value)
        elif isinstance(kind, Date):
            values[column.key] = date.fromisoformat(value)
        elif isinstance(kind, Numeric):
            values[column.key] = Decimal(value)
        elif isinstance(kind, Enum) and kind.enum_class is not None:
            values[column.key] = kind.enum_class(value)
    record = model(**values)
    session.add(record)
    session.flush()
    return record


def test_full_original_normalization_persistence_capital_and_current_consumers(session):
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.db.models import (
        CapitalStructureSnapshot,
        Document,
        FundamentalSnapshot,
        PriceBar,
        Security,
        Source,
    )
    from quant_research.processing.reverse_cash_flows import select_cash_flows
    from quant_research.services.coverage_authentication import resolved_capex_coverage
    from quant_research.services.event_underwriting import _event_flow_inputs
    from quant_research.services.fundamentals import (
        CAPITAL_STRUCTURE_CALCULATION_VERSION,
        build_capital_structure,
        capital_inputs_are_compatible,
        current_capital_bridge,
        persist_fundamentals,
    )
    from quant_research.services.research_errors import ResearchReadinessError
    from quant_research.services.research_recovery import research_filing_coverage_due_ids
    from quant_research.services.reverse_expectations_scan import (
        REVERSE_EXPECTATIONS_CALCULATION_VERSION,
        build_reverse_expectations_finding,
    )
    from quant_research.storage import MemoryObjectStore

    facts, raws, cutoff, packet = _packet()
    with use_clock(SimulationClock(cutoff)):
        security = _clone(session, Security, packet["security"])
        old = _clone(session, FundamentalSnapshot, packet["fundamental"])
        old_capital = _clone(session, CapitalStructureSnapshot, packet["capital"])
        _clone(session, PriceBar, packet["price_bar"])
        source = _clone(session, Source, packet["sources"][0])
        documents = {}
        store = MemoryObjectStore()
        for payload, raw in zip(packet["documents"], raws, strict=True):
            doc = _clone(session, Document, payload)
            assert doc.source_id == source.id
            documents[str(doc.id)] = doc
            store.objects[doc.object_key] = raw.raw_bytes
        session.commit()
        assert old.id.hex == "d42f794e75384f389c301ecd57764be7"
        assert old_capital.debt == Decimal("887064000")
        assert not capital_inputs_are_compatible(old_capital, old)  # exact v17 renewal
        assert security.id in research_filing_coverage_due_ids(
            session, cutoff, security_ids={security.id}
        )
        from datetime import timedelta
        from uuid import uuid4

        from sqlalchemy import select

        from quant_research.db.models import (
            ApprovedTradeIntentRecord,
            Candidate,
            PaperExecutionRecord,
            ResearchApproval,
            TradeIntentInvalidation,
        )
        from quant_research.domain.enums import ApprovalMode, DecisionType

        # Synthetic private ledger records exercise invalidation; they are not PRG approvals.
        candidate = Candidate(
            security_id=security.id,
            feature_snapshot_id=uuid4(),
            gross_score=0,
            penalty_score=0,
            final_score=0,
            bucket="invalidation_control",
            score_components={},
            why_surfaced="Synthetic invalidation control",
            first_rejection="Source audit only",
        )
        session.add(candidate)
        session.flush()
        approval = ResearchApproval(
            candidate_id=candidate.id,
            research_snapshot_id=uuid4(),
            risk_proposal_id=uuid4(),
            decision=DecisionType.APPROVE,
            approval_mode=ApprovalMode.NORMAL,
            reviewer="mechanism-test",
            typed_ticker="PRG",
            input_hash="a" * 64,
            rationale="Synthetic ledger only; never claims source-qualified approval",
        )
        session.add(approval)
        session.flush()
        intent = ApprovedTradeIntentRecord(
            approval_id=approval.id,
            security_id=security.id,
            maximum_notional=Decimal("30.48"),
            entry_ceiling=Decimal("30.48"),
            expires_at=cutoff + timedelta(hours=1),
            price_timestamp=cutoff,
            risk_constraints={},
        )
        session.add(intent)
        session.flush()
        pending = PaperExecutionRecord(
            trade_intent_id=intent.id,
            client_order_id="synthetic-prg-pending-buy",
            symbol="PRG",
            quantity=1,
            limit_price=Decimal("30.48"),
            worst_case_notional=Decimal("30.48"),
            request_hash="b" * 64,
            status="submission_pending",
        )
        session.add(pending)
        session.flush()
        fresh = persist_fundamentals(
            session,
            security,
            facts,
            cutoff,
            raw_object_key="sec_companyfacts/fd/fd7e6b158ff623f735196b3b7f70761c76014a892a28c07dea74f65872d5aa30-0001808834",
            filing_evidence_manifest=packet["fundamental"]["metrics"][
                "sec_filing_evidence_manifest"
            ],
            share_actions_coverage=packet["fundamental"]["metrics"]["share_actions_coverage"],
            primary_filing_documents=raws,
        )
        assert fresh.id != old.id and fresh.calculation_version == COMPANYFACTS_CALCULATION_VERSION
        assert Decimal(fresh.metrics["debt_total"]["value"]) == Decimal("893678000")
        capital = build_capital_structure(session, security, fresh, cutoff)
        assert capital is not None and capital.id != old_capital.id
        assert capital.debt == Decimal("893678000") and capital.cash == old_capital.cash
        assert capital.current_shares == old_capital.current_shares
        assert capital.calculation_version == CAPITAL_STRUCTURE_CALCULATION_VERSION
        assert old_capital.calculation_version == "static-capital-claims.v6"
        session.flush()
        reasons = set(
            session.scalars(
                select(TradeIntentInvalidation.reason).where(
                    TradeIntentInvalidation.trade_intent_id == intent.id
                )
            )
        )
        assert reasons == {"fundamental_snapshot_changed", "capital_structure_snapshot_changed"}
        assert pending.status == "submission_pending" and pending.filled_quantity == 0
        assert intent.status == "approved"  # append-only invalidation, no history rewrite

        assert not capital_inputs_are_compatible(old_capital, fresh)
        assert capital_inputs_are_compatible(capital, fresh)
        bridge = current_capital_bridge(capital, security, fresh)
        assert bridge is not None
        assert (
            bridge.enterprise_value
            == security.last_price * capital.current_shares + capital.debt - capital.cash
        )
        flows = select_cash_flows(fresh.metrics)
        coverage = resolved_capex_coverage(
            security, fresh, flows, {}, documents, cutoff, object_store=store
        )
        assert coverage["status"] != "complete"  # independent authentic productive-spend gap
        with pytest.raises(ResearchReadinessError, match="incomplete_economic_capex"):
            _event_flow_inputs(fresh, cutoff, capex_coverage=coverage)
        finding = build_reverse_expectations_finding(session, security, cutoff, object_store=store)
        assert (
            finding is not None
            and finding.calculation_version == REVERSE_EXPECTATIONS_CALCULATION_VERSION
        )
        assert finding.missing_core_evidence  # current claims/capex cannot turn into a target
        from quant_research.processing.companyfacts.facts import financial_source_metric
        from quant_research.services.research_valuation import prepare_valuation_contract
        from tests.trade_ready_support import _valuation_assumptions

        typed_debt = financial_source_metric(fresh.metrics["debt_total"])
        assert typed_debt.value == capital.debt
        # A synthetic forecast is a publication boundary control, not a PRG target.
        with pytest.raises(ValueError, match="capex"):
            prepare_valuation_contract(
                _valuation_assumptions(security),
                current_price=security.last_price,
                capital_structure=capital,
                current_capital=bridge,
                readiness=[],
                fundamental_snapshot=fresh,
                session=session,
                filing_documents_by_id=documents,
                object_store=store,
                decision_as_of=cutoff,
            )
        session.commit()
        session.expire_all()
        assert (
            session.get(FundamentalSnapshot, old.id).metrics["debt_total"]["value"] == "887064000"
        )
        assert session.get(CapitalStructureSnapshot, old_capital.id).debt == Decimal("887064000")


@pytest.mark.parametrize("damage", ["source_hash", "accepted_header", "future_release"])
def test_full_feed_does_not_acquire_principal_from_unavailable_original(damage):
    from datetime import timedelta

    facts, raws, cutoff, _ = _packet()
    current = next(r for r in raws if r.provider_id.endswith("000106"))
    if damage == "source_hash":
        changed = current.model_copy(update={"raw_bytes": current.raw_bytes + b"<!--changed-->"})
    elif damage == "accepted_header":
        changed = current.model_copy(
            update={
                "provider_metadata": current.provider_metadata
                | {"header_accepted_at": "2026-07-28T22:43:28+00:00"}
            }
        )
    else:
        changed = current.model_copy(update={"published_at": cutoff + timedelta(days=1)})
    metrics = normalize_companyfacts(
        facts, cutoff, primary_documents=[r if r is not current else changed for r in raws]
    )
    assert metrics.get("debt_total", {}).get("value") != "893678000"


@pytest.mark.parametrize(
    "damage",
    [
        "heading_positive",
        "heading_zero",
        "heading_unknown_dimension",
        "coupon_usd",
        "coupon_namespace",
        "coupon_pure_namespace",
        "coupon_measure_namespace",
        "coupon_nil",
        "duplicate_fact_id",
    ],
)
def test_group_headings_and_coupon_metadata_cannot_hide_current_financial_facts(damage):
    facts, raw, original = _original_soup()
    soup = deepcopy(original)
    note, _, _ = _tables(soup)
    coupon = note.find(
        attrs={"name": "us-gaap:DebtInstrumentInterestRateStatedPercentage", "contextref": "c-182"}
    )
    if damage.startswith("heading"):
        heading = next(r for r in note.find_all("tr") if r.get_text(strip=True) == "Corporate debt")
        item = deepcopy(
            note.find(attrs={"name": "us-gaap:DebtInstrumentCarryingAmount", "contextref": "c-182"})
        )
        item["id"] = "synthetic-heading-fact"
        item.string = "0" if damage == "heading_zero" else "600000"
        if damage == "heading_unknown_dimension":
            item["name"] = "prg:UnknownFinancialObligation"
        heading.find("td").append(item)
    elif damage == "coupon_usd":
        coupon["unitref"] = "usd"
    elif damage == "coupon_namespace":
        coupon["xmlns:us-gaap"] = "urn:unrelated-standard"
    elif damage == "coupon_pure_namespace":
        soup.find("xbrli:unit", id="number")["xmlns:xbrli"] = "urn:unrelated-unit"
    elif damage == "coupon_measure_namespace":
        soup.find("xbrli:unit", id="number").find("xbrli:measure")["xmlns:xbrli"] = (
            "urn:unrelated-unit"
        )
    elif damage == "coupon_nil":
        coupon["xsi:nil"] = "true"
    else:
        fact = note.find(
            attrs={"name": "us-gaap:DebtInstrumentCarryingAmount", "contextref": "c-182"}
        )
        coupon["id"] = fact["id"]
    assert not _proof(facts, _changed(raw, soup), soup)


@pytest.mark.parametrize("issuer", ["PRG", "WGO", "GFF"])
@pytest.mark.parametrize(
    "damage",
    [
        "noop",
        "unit",
        "measure",
        "context",
        "instant",
        "identifier",
        "inline",
        "standard_qname",
        "missing_standard_qname",
        "canonical_segment",
        "aliased_segment",
        "canonical_scenario",
        "aliased_scenario",
    ],
)
def test_original_shared_monetary_element_namespaces(issuer, damage):
    if issuer == "PRG":
        facts, raws, cutoff, _ = _packet()
        raw = next(r for r in raws if r.provider_id.endswith("000106"))
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        fact = soup.find(
            "ix:nonfraction",
            attrs={"contextref": "c-182", "name": "us-gaap:DebtInstrumentCarryingAmount"},
        )
        changed_document = _changed
        expected, basis = "893678000", "principal"
    elif issuer == "WGO":
        from tests.test_current_economic_components import (
            _changed as changed_document,
        )
        from tests.test_current_economic_components import (
            _packet as sibling_packet,
        )

        facts, raws, cutoff = sibling_packet("WGO")
        raw = raws[0]
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        fact = soup.find(
            "ix:nonfraction",
            attrs={"contextref": "c-6", "name": "us-gaap:DebtInstrumentCarryingAmount"},
        )
        expected, basis = "450000000", "principal"
    else:
        from tests.test_capital_balance_sheet_reconciliation import (
            CUTOFF,
            changed_document,
            current,
            documents,
            packet,
        )

        facts = packet("GFF")["facts"]
        raws, cutoff = documents("GFF"), CUTOFF
        raw = current("GFF")
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        fact = soup.find("ix:nonfraction", id="f-1374")
        expected, basis = "1267635000", "carrying"
    context = soup.find("xbrli:context", id=fact["contextref"])
    unit = soup.find("xbrli:unit", id=fact["unitref"])
    nodes = {
        "unit": unit,
        "measure": unit.find("xbrli:measure"),
        "context": context,
        "instant": context.find("xbrli:instant"),
        "identifier": context.find("xbrli:identifier"),
        "inline": fact,
        "standard_qname": fact,
        "missing_standard_qname": fact,
    }
    if damage.endswith(("segment", "scenario")):
        local = damage.partition("_")[2]
        scope = soup.new_tag(("inst:" if damage.startswith("aliased") else "xbrli:") + local)
        scope["xmlns:inst"] = "http://www.xbrl.org/2003/instance"
        member = soup.new_tag(
            "xbrldi:explicitmember", attrs={"dimension": "us-gaap:StatementBusinessSegmentsAxis"}
        )
        member["xmlns:xbrldi"] = "http://xbrl.org/2006/xbrldi"
        member.string = "issuer:UnknownSubsidiaryMember"
        scope.append(member)
        (context.find("xbrli:entity") if local == "segment" else context).append(scope)
    elif damage != "noop":
        prefix = (
            "us-gaap" if "standard_qname" in damage else "ix" if damage == "inline" else "xbrli"
        )
        nodes[damage]["xmlns:" + prefix] = (
            "" if damage == "missing_standard_qname" else "urn:foreign-source-instance"
        )
    changed = changed_document(raw, soup)
    metrics = normalize_companyfacts(
        facts,
        cutoff,
        primary_documents=[changed if r.provider_id == raw.provider_id else r for r in raws],
    )
    debt = metrics.get("debt_total", {})
    reproduced = (
        Decimal(debt.get("value", "-1")) == Decimal(expected)
        and debt.get("debt_basis") == basis
        and debt.get("primary_reconciliation", {}).get("raw_sha256")
        == sha256(changed.raw_bytes).hexdigest()
    )
    if issuer == "GFF":
        reproduced = (
            reproduced and metrics["finance_lease_claim_coverage"]["status"] == "included_in_debt"
        )
    assert reproduced if damage == "noop" else not reproduced


@pytest.mark.parametrize(
    "damage",
    ["unknown_segment_element", "alternate_explicit", "alternate_typed", "nested_unknown_element"],
)
def test_prg_selected_segment_inventory_is_exhaustive(damage):
    facts, raw, original = _original_soup()
    soup = deepcopy(original)
    segment = soup.find("xbrli:context", id="c-182").find("xbrli:segment")
    if damage == "unknown_segment_element":
        segment.append(soup.new_tag("prg:unknown-context-scope"))
    elif damage == "nested_unknown_element":
        segment.find("xbrldi:explicitmember").append(soup.new_tag("prg:unknown-member-scope"))
    else:
        member = deepcopy(segment.find("xbrldi:explicitmember"))
        member["xmlns:dim2"] = "http://xbrl.org/2006/xbrldi"
        member.name = "dim2:typedmember" if damage == "alternate_typed" else "dim2:explicitmember"
        member["dimension"] = "us-gaap:StatementBusinessSegmentsAxis"
        member.string = "prg:UnknownSubsidiaryMember"
        segment.append(member)
    changed = _changed(raw, soup)
    assert not _proof(facts, changed, soup)
    _, raws, cutoff, _ = _packet()
    metrics = normalize_companyfacts(
        facts,
        cutoff,
        primary_documents=[changed if r.provider_id == raw.provider_id else r for r in raws],
    )
    assert metrics.get("debt_total", {}).get("debt_basis") != "principal"


@pytest.mark.parametrize(
    "node_name",
    [
        "context",
        "entity",
        "identifier",
        "period",
        "instant",
        "startdate",
        "enddate",
        "unit",
        "measure",
    ],
)
@pytest.mark.parametrize(
    "binding", ["http://www.xbrl.org/2003/instance", "urn:foreign-instance", ""]
)
def test_shared_context_and_unit_namespace_bound_at_each_original_element(node_name, binding):
    soup = BeautifulSoup(
        '<html xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:iso4217="http://www.xbrl.org/2003/iso4217">'
        '<xbrli:context id="point"><xbrli:entity>'
        "<xbrli:identifier>0001808834</xbrli:identifier></xbrli:entity>"
        "<xbrli:period><xbrli:instant>2026-06-30</xbrli:instant></xbrli:period></xbrli:context>"
        '<xbrli:context id="duration"><xbrli:entity>'
        "<xbrli:identifier>0001808834</xbrli:identifier></xbrli:entity>"
        "<xbrli:period><xbrli:startdate>2026-01-01</xbrli:startdate><xbrli:enddate>2026-06-30</xbrli:enddate></xbrli:period></xbrli:context>"
        '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit></html>',
        "lxml",
    )
    node = soup.find("xbrli:" + node_name)
    node["xmlns:xbrli"] = binding
    contexts, units = primary_contexts_and_units(soup)
    accepted = binding == "http://www.xbrl.org/2003/instance"
    if node_name in {"unit", "measure"}:
        assert (units.get("usd") == "iso4217:USD") == accepted
        assert contexts["point"] == ("2026-06-30", "0001808834", True)
    elif node_name in {"startdate", "enddate"}:
        assert ("duration" in contexts) == accepted
        assert contexts["point"] == ("2026-06-30", "0001808834", True)
    else:
        assert ("point" in contexts) == accepted
        assert contexts["duration"] == ("", "0001808834", True)


@pytest.mark.parametrize(
    "binding",
    [
        "http://www.xbrl.org/2008/inlineXBRL",
        "http://www.xbrl.org/2013/inlineXBRL",
        "urn:foreign-inline",
        "",
    ],
)
@pytest.mark.parametrize("local", [False, True])
def test_shared_inline_number_uses_nearest_original_element_binding(binding, local):
    from quant_research.processing.inline_xbrl import inline_primary_number

    soup = BeautifulSoup(
        '<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL">'
        '<div><ix:nonfraction scale="3" sign="-">12</ix:nonfraction></div></html>',
        "lxml",
    )
    item = soup.find("ix:nonfraction")
    (item if local else item.parent)["xmlns:ix"] = binding
    assert inline_primary_number(item) == (
        Decimal("-12000") if binding.startswith("http:") else None
    )


@pytest.mark.parametrize(
    "binding",
    ["http://fasb.org/us-gaap/2026", "https://fasb.org/us-gaap/2025", "urn:foreign-taxonomy", ""],
)
@pytest.mark.parametrize("local", [False, True])
def test_shared_standard_fact_qname_uses_nearest_original_binding(binding, local):
    from quant_research.processing.inline_xbrl import inline_primary_number

    soup = BeautifulSoup(
        '<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" xmlns:us-gaap="http://fasb.org/us-gaap/2026">'
        '<div><ix:nonfraction name="us-gaap:DebtInstrumentCarryingAmount" scale="3">'
        "12</ix:nonfraction></div></html>",
        "lxml",
    )
    item = soup.find("ix:nonfraction")
    (item if local else item.parent)["xmlns:us-gaap"] = binding
    assert inline_primary_number(item) == (Decimal("12000") if binding.startswith("http") else None)


def test_custom_fact_keeps_existing_separate_role_contract():
    from quant_research.processing.inline_xbrl import inline_primary_number

    soup = BeautifulSoup(
        '<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL">'
        '<ix:nonfraction name="custom:Amount" scale="3">12</ix:nonfraction></html>',
        "lxml",
    )
    assert inline_primary_number(soup.find("ix:nonfraction")) == Decimal("12000")


@pytest.mark.parametrize(
    "role", ["entity", "identifier", "period", "instant", "startdate", "enddate"]
)
def test_unsupported_context_role_alias_is_not_monetary_authority(role):
    soup = BeautifulSoup(
        '<html xmlns:xbrli="http://www.xbrl.org/2003/instance">'
        '<xbrli:context id="selected"><xbrli:entity>'
        "<xbrli:identifier>0001808834</xbrli:identifier></xbrli:entity>"
        "<xbrli:period><xbrli:instant>2026-06-30</xbrli:instant><xbrli:startdate>2026-01-01</xbrli:startdate>"
        "<xbrli:enddate>2026-06-30</xbrli:enddate></xbrli:period></xbrli:context></html>",
        "lxml",
    )
    node = soup.find("xbrli:" + role)
    node.name = "inst:" + role
    node["xmlns:inst"] = "http://www.xbrl.org/2003/instance"
    assert "selected" not in primary_contexts_and_units(soup)[0]
