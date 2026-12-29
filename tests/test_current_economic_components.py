"""Original SEC presentation excerpts exercise money producers and both readers."""

import gzip
import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from bs4 import BeautifulSoup

from quant_research.db.models import (
    CapitalStructureSnapshot,
    Document,
    FundamentalSnapshot,
    Security,
    Source,
)
from quant_research.domain.financials import FinancialMetric
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.facts import (
    financial_component_source_metrics,
    financial_source_metric,
)
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.normalize import normalize_document
from quant_research.processing.reverse_cash_flows import select_cash_flows
from quant_research.services.coverage_authentication import (
    complete_economic_capex,
    economic_sbc_is_authenticated,
    resolved_capex_coverage,
)
from quant_research.services.event_underwriting import (
    _bounded_liability_zero_interest_is_authenticated,
    _event_flow_inputs,
)
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.storage import MemoryObjectStore

FIXTURES = Path(__file__).parent / "fixtures" / "current_economic_components"
CAPITALIZED = (
    "EmployeeServiceShareBasedCompensationAllocationOfRecognizedPeriodCostsCapitalizedAmount"
)


def _packet(ticker="RDVT"):
    packet = json.loads((FIXTURES / f"{ticker}.json").read_text())
    raws = []
    for doc in packet["documents"]:
        doc.pop("fixture_source_sha256")
        doc["raw_bytes"] = doc.pop("raw_text").encode()
        raws.append(RawDocument.model_validate(doc))
    return packet["companyfacts"], raws, datetime.fromisoformat(packet["as_of"])


def _complete_packet():
    """Same RDVT accessions and clocks, with the whole originals the treasury gate reads."""
    facts, excerpts, cutoff = _packet()
    full = json.loads(
        gzip.decompress((FIXTURES.parent / "treasury_income" / "RDVT.json.gz").read_bytes())
    )
    originals = {item["document"]["provider_id"]: item for item in full["documents"]}
    raws = []
    for raw in excerpts:
        item = originals[raw.provider_id]["document"]
        body = originals[raw.provider_id]["raw_text"].encode()
        assert sha256(body).hexdigest() == item["sha256"]
        assert str(raw.canonical_url) == item["canonical_url"]
        raws.append(
            raw.model_copy(
                update={"raw_bytes": body, "provider_metadata": deepcopy(item["provider_metadata"])}
            )
        )
    return facts, raws, cutoff


def _changed(raw, soup):
    body = str(soup).encode()
    metadata = deepcopy(raw.provider_metadata)
    metadata["_contextual_normalization_proof"]["raw_sha256"] = sha256(body).hexdigest()
    result = raw.model_copy(update={"raw_bytes": body, "provider_metadata": metadata})
    metadata["_contextual_normalization_proof"]["normalized_text_sha256"] = sha256(
        normalize_document(result).text.encode()
    ).hexdigest()
    return result


def _scope(facts=None, raws=None, cutoff=None):
    if facts is None:
        facts, raws, cutoff = _packet()
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=raws)
    security = Security(id=uuid4(), ticker="RDVT", cik=str(facts["cik"]).zfill(10))
    source = Source(
        name="sec_edgar", source_type=raws[0].source_type, evidence_tier=raws[0].evidence_tier
    )
    docs, entries = {}, []
    for raw in raws:
        normalized = normalize_document(raw)
        doc = Document(
            id=uuid4(),
            source=source,
            provider_id=raw.provider_id,
            canonical_url=str(raw.canonical_url),
            title=raw.title,
            content_type=raw.content_type,
            object_key="source_excerpt/" + normalized.sha256 + "-" + raw.provider_id,
            sha256=normalized.sha256,
            simhash=normalized.simhash,
            market_session=normalized.market_session,
            normalized_text=normalized.text,
            normalized_text_sha256=sha256(normalized.text.encode()).hexdigest(),
            provider_metadata=deepcopy(raw.provider_metadata),
            published_at=raw.published_at,
            first_seen_at=raw.first_seen_at,
            retrieved_at=raw.retrieved_at,
            effective_at=raw.effective_at,
        )
        docs[str(doc.id)] = doc
        doc._fixture_raw_bytes = raw.raw_bytes
        entries.append(
            {
                "document_id": str(doc.id),
                "accession": raw.provider_id,
                "form": raw.provider_metadata["form"],
                "primary_document": raw.provider_metadata["primary_document"],
                "accepted_at": raw.published_at.isoformat(),
                "status": "persisted",
                "sha256": doc.sha256,
                "object_key": doc.object_key,
            }
        )
    # A disposable accessible document binding, not a fabricated issuer completeness proof.
    metrics["sec_filing_evidence_manifest"] = {"documents": entries, "issuer_cik": security.cik}
    return (
        security,
        FundamentalSnapshot(
            as_of=cutoff, metrics=metrics, calculation_version=COMPANYFACTS_CALCULATION_VERSION
        ),
        docs,
        cutoff,
    )


def _resolved(scope):
    security, fundamental, docs, cutoff = scope
    flows = select_cash_flows(fundamental.metrics)
    return resolved_capex_coverage(
        security, fundamental, flows, {}, docs, cutoff, object_store=_source_store(docs)
    )


def _source_store(documents):
    store = MemoryObjectStore()
    store.objects = {doc.object_key: doc._fixture_raw_bytes for doc in documents.values()}
    return store


@pytest.mark.parametrize("annual", [True, False])
def test_derived_capex_uses_authenticated_operating_period_shape(annual):
    scope = _scope()
    if annual:
        scope[1].metrics = {
            key: value for key, value in scope[1].metrics.items() if not key.endswith("_ltm")
        }
    flows = select_cash_flows(scope[1].metrics)
    capex = scope[1].metrics[flows.selected_keys[1]]
    assert capex["form"] == "calculated"
    assert capex["value"] == ("11156000" if annual else "12891000")
    assert complete_economic_capex(_resolved(scope))


@pytest.mark.parametrize(
    "damage",
    [
        "sum",
        "child_value",
        "child_period",
        "child_form",
        "child_accession",
        "child_currency",
        "selected_ltm",
        "extra_period",
        "missing_period",
        "operating_value",
    ],
)
def test_annual_capex_never_borrows_mismatched_aggregate_or_periods(damage):
    scope = _scope()
    metrics = scope[1].metrics = {
        key: value for key, value in scope[1].metrics.items() if not key.endswith("_ltm")
    }
    capex = metrics["capital_expenditure"]
    child = next(iter(capex["components"].values()))
    if damage == "sum":
        capex["value"] = str(Decimal(capex["value"]) + 1)
    elif damage == "child_value":
        child["value"] = str(Decimal(child["value"]) + 1)
    elif damage == "child_period":
        child["start"] = "2024-01-02"
    elif damage == "child_form":
        child["form"] = "10-Q"
    elif damage == "child_accession":
        child["accession"] = "0000123456-25-000001"
    elif damage == "child_currency":
        child["unit"] = "EUR"
    elif damage == "selected_ltm":
        metrics["operating_cash_flow_ltm"] = metrics.pop("operating_cash_flow")
        metrics["capital_expenditure_ltm"] = metrics.pop("capital_expenditure")
    elif damage == "extra_period":
        capex["coverage"]["periods"]["current_ytd"] = deepcopy(
            capex["coverage"]["periods"]["annual"]
        )
    elif damage == "missing_period":
        capex["coverage"]["periods"].pop("annual")
    elif damage == "operating_value":
        metrics["operating_cash_flow"]["value"] = str(
            Decimal(metrics["operating_cash_flow"]["value"]) + 1
        )
    assert not complete_economic_capex(_resolved(scope))


def test_ltm_capex_cannot_fall_back_to_annual_children():
    scope = _scope()
    for component in scope[1].metrics["capital_expenditure_ltm"]["components"].values():
        component.pop("components")
    assert not complete_economic_capex(_resolved(scope))


def test_authentic_three_period_cash_and_compensation_reach_both_consumers():
    scope = _scope()
    security, fundamental, docs, cutoff = scope
    metrics = fundamental.metrics
    assert metrics["capital_expenditure_ltm"]["value"] == "12891000"
    assert set(metrics["capital_expenditure_ltm"]["components"]) == {
        "capital_expenditure_ppe",
        "capital_expenditure_software",
    }
    assert metrics["stock_based_compensation_ltm"]["value"] == "7363000"
    assert metrics["stock_based_compensation_capitalized_ltm"]["value"] == "1735000"
    assert metrics["stock_based_compensation_economic_ltm"]["value"] == "9098000"
    assert economic_sbc_is_authenticated(security, fundamental, docs, cutoff)
    coverage = _resolved(scope)
    assert complete_economic_capex(coverage)
    flows = select_cash_flows(metrics)
    assert flows.sbc_value == Decimal("9098000")
    assert flows.selected_keys[-1] == "stock_based_compensation_economic_ltm"
    values = _event_flow_inputs(
        fundamental, cutoff, capex_coverage=coverage, economic_sbc_authenticated=True
    )
    assert values[:3] == (Decimal("34083000"), Decimal("12891000"), Decimal("9098000"))
    assert values[0] - values[1] - values[2] == Decimal("12094000")
    metric = FinancialMetric.model_validate(
        {
            k: v
            for k, v in metrics[flows.selected_keys[-1]].items()
            if k in FinancialMetric.model_fields
        }
    )
    assert len(metric.source_metric_ids) == 2
    assert metric.cash_status.value == "non_cash"


def test_serializer_roundtrip_and_noop_mutation_are_positive_controls():
    facts, raws, cutoff = _packet()
    changed = [_changed(raw, BeautifulSoup(raw.raw_bytes, "lxml")) for raw in raws]
    scope = _scope(facts, changed, cutoff)
    assert economic_sbc_is_authenticated(scope[0], scope[1], scope[2], scope[3])
    assert complete_economic_capex(_resolved(scope))


@pytest.mark.parametrize(
    "damage",
    [
        "unknown_zero",
        "unknown_cash",
        "duplicate",
        "cash_sign",
        "cash_amount",
        "subtotal",
        "caption",
        "noncash_concept",
        "dimension",
        "unit",
        "period",
        "issuer",
        "hash",
        "future",
    ],
)
def test_cash_components_need_complete_signed_current_source(damage):
    facts, raws, cutoff = _packet()
    raw = raws[0]
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    item = soup.find(
        "ix:nonfraction",
        attrs={
            "name": "us-gaap:PaymentsForSoftware",
            "contextref": "C_45226293-418e-4b1a-bc09-98753bda439d",
        },
    )
    assert item is not None
    row = item.find_parent("tr")
    if damage.startswith("unknown"):
        new = deepcopy(row)
        new.find_all("td", recursive=False)[0].string = "Unclassified investment"
        for value in new.find_all("ix:nonfraction"):
            value.string = "0" if damage == "unknown_zero" else "7"
        row.insert_after(new)
    elif damage == "duplicate":
        row.insert_after(deepcopy(row))
    elif damage == "cash_sign":
        item.find_parent("td").string = "6,803"
        item = soup.new_tag(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:PaymentsForSoftware",
                "contextref": "C_45226293-418e-4b1a-bc09-98753bda439d",
                "unitref": "usd",
                "scale": "3",
            },
        )
        item.string = "6,803"
        row.find_all("td", recursive=False)[1].clear()
        row.find_all("td", recursive=False)[1].append(item)
    elif damage == "cash_amount":
        item.string = "6,804"
    elif damage == "subtotal":
        soup.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:NetCashProvidedByUsedInInvestingActivities",
                "contextref": "C_45226293-418e-4b1a-bc09-98753bda439d",
            },
        ).string = "6,972"
    elif damage == "caption":
        row.find_all("td", recursive=False)[0].string = "Noncash capitalized software"
    elif damage == "noncash_concept":
        item["name"] = "us-gaap:PaymentsToAcquireIntangibleAssets"
    elif damage == "dimension":
        context = soup.find("xbrli:context", id="C_45226293-418e-4b1a-bc09-98753bda439d")
        segment = soup.new_tag("xbrli:segment")
        member = soup.new_tag("xbrldi:explicitmember")
        member.string = "us-gaap:SoftwareMember"
        segment.append(member)
        context.find("xbrli:entity").append(segment)
    elif damage == "unit":
        item["unitref"] = "shares"
    elif damage == "period":
        soup.find("xbrli:context", id="C_45226293-418e-4b1a-bc09-98753bda439d").find(
            "xbrli:startdate"
        ).string = "2026-02-01"
    elif damage == "issuer":
        soup.find("xbrli:context", id="C_45226293-418e-4b1a-bc09-98753bda439d").find(
            "xbrli:identifier"
        ).string = "0000000001"
    changed = _changed(raw, soup)
    if damage == "hash":
        changed.provider_metadata["_contextual_normalization_proof"]["raw_sha256"] = "0" * 64
    if damage == "future":
        changed = changed.model_copy(update={"published_at": cutoff + timedelta(days=1)})
    result = normalize_companyfacts(facts, cutoff, primary_documents=[changed, *raws[1:]])
    assert result["capital_expenditure_ltm"]["coverage"]["status"] != "primary_components_proven"
    assert result["capital_expenditure_ltm"]["value"] == "12891000"


@pytest.mark.parametrize(
    "damage",
    [
        "missing_current",
        "missing_prior",
        "missing_annual",
        "inclusive",
        "amount",
        "capitalized_sign",
        "expense",
        "context",
        "duplicate",
        "amortization",
    ],
)
def test_capitalized_compensation_requires_complete_nonoverlapping_period_cost(damage):
    facts, raws, cutoff = _packet()
    target = raws[1] if damage == "missing_annual" else raws[0]
    soup = BeautifulSoup(target.raw_bytes, "lxml")
    context = (
        "C_e0ba7098-79f5-4f97-9234-c5f13abf8e94"
        if damage == "missing_prior"
        else "C_45226293-418e-4b1a-bc09-98753bda439d"
    )
    candidates = soup.find_all("ix:nonfraction", attrs={"name": "us-gaap:" + CAPITALIZED})
    selected = (
        [i for i in candidates if i.get("contextref") == context]
        if target is raws[0]
        else candidates
    )
    assert selected
    if damage.startswith("missing"):
        for item in selected:
            item.decompose()
    elif damage == "inclusive":
        total = soup.find(
            "ix:nonfraction",
            attrs={
                "name": (
                    "us-gaap:SharebasedCompensationArrangementBySharebasedPaymentAwardCompensationCost1"
                ),
                "contextref": context,
            },
        )
        total.string = "4,286"
    elif damage == "amount":
        selected[0].string = "889"
    elif damage == "capitalized_sign":
        selected[0]["sign"] = "-"
    elif damage == "expense":
        soup.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:ShareBasedCompensation",
                "contextref": "C_45226293-418e-4b1a-bc09-98753bda439d",
            },
        ).string = "5,174"
    elif damage == "context":
        selected[0]["contextref"] = "C_e0ba7098-79f5-4f97-9234-c5f13abf8e94"
    elif damage == "duplicate":
        row = next(
            item.find_parent("tr")
            for item in selected
            if "Capitalized in intangible assets" in item.find_parent("tr").get_text()
        )
        row.insert_after(deepcopy(row))
    else:
        for item in selected:
            item["name"] = "us-gaap:AmortizationOfIntangibleAssets"
    altered = _changed(target, soup)
    changed = [altered if raw is target else raw for raw in raws]
    scope = _scope(facts, changed, cutoff)
    assert not economic_sbc_is_authenticated(*scope)
    assert scope[1].metrics["stock_based_compensation_economic_coverage_ltm"]["status"] == "partial"
    with pytest.raises(ResearchReadinessError, match="economic_sbc_source_reconciliation"):
        _event_flow_inputs(scope[1], cutoff, capex_coverage=_resolved(scope))


@pytest.mark.parametrize("name", ["annual", "current_ytd", "prior_ytd"])
@pytest.mark.parametrize(
    "damage", ["hash", "clock", "issuer", "missing_document", "period", "missing_period"]
)
def test_economic_period_proofs_bind_accessible_immutable_sources(name, damage):
    scope = _scope()
    security, fundamental, docs, cutoff = scope
    coverage = fundamental.metrics["stock_based_compensation_economic_coverage_ltm"]
    period = coverage["periods"][name]
    proof = period["primary_reconciliation"]
    if damage == "hash":
        proof["raw_sha256"] = "0" * 64
    elif damage == "clock":
        proof["accepted_at"] = (cutoff + timedelta(days=1)).isoformat()
    elif damage == "period":
        period["start"] = "2026-02-01"
    elif damage == "missing_period":
        del coverage["periods"][name]
    else:
        document = next(doc for doc in docs.values() if doc.provider_id == period["accession"])
        if damage == "missing_document":
            del docs[str(document.id)]
        else:
            document.provider_metadata["issuer_cik"] = "0000000001"
    assert not economic_sbc_is_authenticated(*scope)


def test_raw_capitalized_signal_cannot_be_hidden_by_missing_companyfacts_metric():
    facts, raws, cutoff = _packet()
    del facts["facts"]["us-gaap"][CAPITALIZED]
    scope = _scope(facts, raws, cutoff)
    assert scope[1].metrics["stock_based_compensation_economic_coverage_ltm"]["status"] == "partial"
    assert not economic_sbc_is_authenticated(*scope)


def _expense_only_packet():
    facts, raws, cutoff = _packet()
    del facts["facts"]["us-gaap"][CAPITALIZED]
    changed = []
    for raw in raws:
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        for table in soup.find_all("table"):
            if table.parent is None:
                continue
            if table.find(attrs={"name": "us-gaap:NetCashProvidedByUsedInOperatingActivities"}):
                for item in table.find_all(
                    "ix:nonfraction", attrs={"name": "us-gaap:" + CAPITALIZED}
                ):
                    if item.parent is not None:
                        item.find_parent("tr").decompose()
            elif table.find(attrs={"name": "us-gaap:" + CAPITALIZED}):
                table.decompose()
        changed.append(_changed(raw, soup))
    return facts, changed, cutoff


def test_clean_expense_only_contract_does_not_require_invented_capitalized_zero():
    facts, changed, cutoff = _expense_only_packet()
    scope = _scope(facts, changed, cutoff)
    assert "stock_based_compensation_capitalized_ltm" not in scope[1].metrics
    assert "stock_based_compensation_economic_coverage_ltm" not in scope[1].metrics
    assert economic_sbc_is_authenticated(*scope)
    assert select_cash_flows(scope[1].metrics).sbc_value == Decimal("7363000")
    assert _event_flow_inputs(scope[1], cutoff, capex_coverage=_resolved(scope))[2] == Decimal(
        "7363000"
    )


def test_historical_capitalized_row_beside_current_expense_is_not_a_current_signal():
    facts, raws, cutoff = _expense_only_packet()
    annual = raws[1]
    soup = BeautifulSoup(annual.raw_bytes, "lxml")
    prior_context = next(
        context["id"]
        for context in soup.find_all("xbrli:context")
        if context.find("xbrli:startdate")
        and context.find("xbrli:startdate").get_text() == "2024-01-01"
        and not context.find("xbrldi:explicitmember")
    )
    expense = soup.find(
        attrs={
            "name": "us-gaap:ShareBasedCompensation",
            "contextref": "C_207424cf-460e-4a15-acda-acbbee86beaa",
        }
    )
    note = soup.new_tag("table")
    note.append(deepcopy(expense.find_parent("tr")))
    row = deepcopy(expense.find_parent("tr"))
    row.find_all("td", recursive=False)[0].string = "Capitalized in intangible assets"
    for item in row.find_all("ix:nonfraction"):
        item["name"] = "us-gaap:" + CAPITALIZED
        item["contextref"] = prior_context
    note.append(row)
    soup.body.append(note)
    scope = _scope(facts, [raws[0], _changed(annual, soup)], cutoff)
    assert "stock_based_compensation_economic_coverage_ltm" not in scope[1].metrics
    assert economic_sbc_is_authenticated(*scope)
    assert select_cash_flows(scope[1].metrics).sbc_value == Decimal("7363000")


def test_authentic_whole_parent_gross_debt_is_used_once():
    facts, raws, cutoff = _packet("WGO")
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=raws)
    debt = metrics["debt_total"]
    assert debt["value"] == "450000000.0" and debt["debt_basis"] == "principal"
    proof = debt["primary_reconciliation"]
    assert proof["total_carrying_debt"] == "442900000.0"
    assert proof["principal_less_carrying"] == "7100000.0"
    assert len(next(iter(proof["principal_components"].values()))["principal_maturities"]) == 8


@pytest.mark.parametrize(
    "damage",
    [
        "gross",
        "fees",
        "net",
        "fair_value",
        "missing_slot",
        "duplicate",
        "unknown_zero",
        "extra_debt",
        "lease",
        "unit",
        "period",
        "duration",
        "issuer",
        "hash",
        "wrong_zero_format",
        "sign",
    ],
)
def test_gross_debt_requires_whole_parent_and_exact_principal_schedule(damage):
    facts, raws, cutoff = _packet("WGO")
    raw = raws[0]
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    maturity = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:LongTermDebtMaturitiesRepaymentsOfPrincipalInYearTwo"},
    )
    note = next(
        t
        for t in soup.find_all("table")
        if t.find(attrs={"name": "us-gaap:DeferredFinanceCostsNet"})
    )
    if damage in {"gross", "fees", "net"}:
        concept = {
            "gross": "DebtInstrumentCarryingAmount",
            "fees": "DeferredFinanceCostsNet",
            "net": "LongTermDebt",
        }[damage]
        note.find(attrs={"name": "us-gaap:" + concept, "contextref": "c-6"}).string = "1"
    elif damage == "fair_value":
        note.find(attrs={"name": "us-gaap:DebtInstrumentCarryingAmount", "contextref": "c-6"})[
            "name"
        ] = "us-gaap:LongTermDebtFairValue"
    elif damage == "missing_slot":
        maturity.find_parent("tr").decompose()
    elif damage == "duplicate":
        maturity.find_parent("tr").insert_after(deepcopy(maturity.find_parent("tr")))
    elif damage == "unknown_zero":
        row = deepcopy(maturity.find_parent("tr"))
        row.find_all("td", recursive=False)[0].string = "Unclassified zero obligation"
        row.find("ix:nonfraction").string = "0"
        maturity.find_parent("tr").insert_after(row)
    elif damage == "extra_debt":
        facts["facts"]["us-gaap"]["ShortTermBorrowings"] = {
            "units": {
                "USD": [
                    {
                        "accn": raw.provider_id,
                        "end": "2026-05-30",
                        "val": 1000,
                        "filed": "2026-06-25",
                        "form": "10-Q",
                    }
                ]
            }
        }
    elif damage == "lease":
        facts["facts"]["us-gaap"]["FinanceLeaseLiability"] = {
            "units": {
                "USD": [
                    {
                        "accn": raw.provider_id,
                        "end": "2026-05-30",
                        "val": 1000,
                        "filed": "2026-06-25",
                        "form": "10-Q",
                    }
                ]
            }
        }
    elif damage == "unit":
        maturity["unitref"] = "shares"
    elif damage == "period":
        maturity["contextref"] = "c-7"
    elif damage == "duration":
        c = soup.find("xbrli:context", id="c-6")
        c.find("xbrli:instant").name = "xbrli:enddate"
        start = soup.new_tag("xbrli:startdate")
        start.string = "2026-01-01"
        c.find("xbrli:period").append(start)
    elif damage == "issuer":
        soup.find("xbrli:context", id="c-6").find("xbrli:identifier").string = "0000000001"
    elif damage == "wrong_zero_format":
        soup.find(
            attrs={"name": "us-gaap:LongTermDebtMaturitiesRepaymentsOfPrincipalAfterYearFive"}
        )["format"] = "ixt:num-dot-decimal"
    elif damage == "sign":
        maturity["sign"] = "-"
    changed = _changed(raw, soup)
    if damage == "hash":
        changed.provider_metadata["_contextual_normalization_proof"]["raw_sha256"] = "0" * 64
    result = normalize_companyfacts(facts, cutoff, primary_documents=[changed])
    assert result.get("debt_total", {}).get("debt_basis") != "principal"


@pytest.mark.parametrize(
    "damage",
    [
        "coverage_deleted",
        "capitalized_only",
        "expense_ltm",
        "capitalized_ltm",
        "copied_period_amounts",
        "text",
        "missing_source_line",
    ],
)
def test_altered_economic_lineage_holds_both_readers(damage):
    from quant_research.services.reverse_expectations_scan import _assess_reverse_quality

    scope = _scope()
    security, fundamental, docs, cutoff = scope
    metrics = fundamental.metrics
    if damage in {"coverage_deleted", "capitalized_only"}:
        del metrics["stock_based_compensation_economic_coverage_ltm"]
        if damage == "capitalized_only":
            del metrics["stock_based_compensation_economic_ltm"]
    elif damage in {"expense_ltm", "capitalized_ltm"}:
        key = (
            "stock_based_compensation_ltm"
            if damage == "expense_ltm"
            else "stock_based_compensation_capitalized_ltm"
        )
        metrics[key]["value"] = str(Decimal(metrics[key]["value"]) + 1000)
        economic = metrics["stock_based_compensation_economic_ltm"]
        economic["value"] = str(Decimal(economic["value"]) + 1000)
        economic["components"]["reported_expense" if damage == "expense_ltm" else "capitalized"][
            "value"
        ] = metrics[key]["value"]
    elif damage == "text":
        next(iter(docs.values())).normalized_text += "tamper"
    elif damage == "missing_source_line":
        metrics["stock_based_compensation_economic_coverage_ltm"]["periods"]["current_ytd"]["rows"][
            "capitalized"
        ].pop("source_line")
    else:
        # Same sum in the copied proof cannot replace the actual displayed financial cell.
        period = metrics["stock_based_compensation_economic_coverage_ltm"]["periods"]["current_ytd"]
        period["rows"]["capitalized"]["value"] = "889000"
        period["rows"]["total"]["value"] = "5175000"
        metrics["stock_based_compensation_capitalized_ltm"]["components"]["current_ytd"][
            "value"
        ] = "889000"
        metrics["stock_based_compensation_capitalized_ltm"]["value"] = "1736000"
        metrics["stock_based_compensation_economic_ltm"]["components"]["capitalized"]["value"] = (
            "1736000"
        )
        metrics["stock_based_compensation_economic_ltm"]["value"] = "9099000"
    authenticated = economic_sbc_is_authenticated(*scope)
    assert not authenticated
    with pytest.raises(ResearchReadinessError, match="economic_sbc_source_reconciliation"):
        _event_flow_inputs(
            fundamental,
            cutoff,
            capex_coverage=_resolved(scope),
            economic_sbc_authenticated=authenticated,
        )
    quality = _assess_reverse_quality(
        fundamental,
        CapitalStructureSnapshot(cash=Decimal(0), debt=Decimal(0), other_senior_claims=Decimal(0)),
        select_cash_flows(metrics),
        has_source_bounded_sbc_treatment=authenticated,
        common_equity_claims_review_required=False,
        capex_coverage=_resolved(scope),
    )
    assert quality.cash_bridge_unreconciled


def _typed_economic(scope):
    payload = scope[1].metrics["stock_based_compensation_economic_ltm"]
    return FinancialMetric.model_validate(
        {k: v for k, v in payload.items() if k in FinancialMetric.model_fields}
        | {
            "source": {
                "document": payload["accession"],
                "location": json.dumps(payload, sort_keys=True),
            }
        }
    )


def _reverse_arguments(scope):
    # Synthetic capital for a component/typed-bridge test, not an authentic approval claim.
    return dict(
        security_id=scope[0].id,
        as_of=scope[3],
        reference_price=Decimal(15),
        selected_shares=Decimal(20000000),
        market_cap=Decimal(300000000),
        enterprise_value=Decimal(300000000),
        cash=Decimal(0),
        debt=Decimal(0),
        other_senior_claims=Decimal(0),
        operating_cash_flow=Decimal(34083000),
        capital_expenditure=Decimal(12891000),
        capital_expenditure_source=financial_source_metric(
            scope[1].metrics["capital_expenditure_ltm"]
        ),
        capital_expenditure_source_metrics=financial_component_source_metrics(
            scope[1].metrics["capital_expenditure_ltm"], scope[3]
        ),
        interest_paid=Decimal(0),
        stock_based_compensation=Decimal(9098000),
        stock_based_compensation_source=_typed_economic(scope),
        stock_based_compensation_source_metrics=financial_component_source_metrics(
            scope[1].metrics["stock_based_compensation_economic_ltm"], scope[3]
        ),
    )


def test_typed_economic_source_is_published_in_reverse_cash_bridges():
    from quant_research.processing.reverse_expectations import reverse_expectations_finding

    scope = _scope()
    finding = reverse_expectations_finding(**_reverse_arguments(scope))
    bridges = finding.preliminary_valuation["cash_flow_bridges"]
    sources = [
        metric
        for bridge in bridges
        for metric in bridge["source_metrics"]
        if metric["value"] == "9098000"
    ]
    assert sources
    for source in sources:
        payload = json.loads(source["source"]["location"])
        assert payload["value"] == "9098000" and len(payload["components"]) == 2
        assert len(source["source_metric_ids"]) == 2
    scenario = finding.preliminary_valuation["valuation_contract"]
    assert Decimal(scenario["selected_cash_flow"]["value"]) == Decimal("12094000")


CAPEX_LINEAGE_DAMAGE = (
    "all_markers_removed",
    "cash_label_changed",
    "root_removed",
    "dependency_removed",
    "dependency_tampered",
    "bridges_removed",
    "bridge_dependency_removed",
    "disconnected_cash",
)


def _damage_capex_lineage(scenario, damage):
    changed = scenario.model_dump(mode="json")
    snapshot = changed["source_assumption_snapshot"]
    if damage in {"all_markers_removed", "cash_label_changed"}:
        for key in ("economic_capex_source", "economic_capex_metric", "economic_capex_coverage"):
            snapshot.pop(key, None)
        if damage == "cash_label_changed":
            changed["selected_cash_flow"]["cash_status"] = "non_cash"
    elif damage == "root_removed":
        snapshot.pop("economic_capex_source")
    elif damage.startswith("dependency_"):
        source = json.loads(snapshot["economic_capex_source"])
        if damage == "dependency_removed":
            source["source_metrics"].pop()
        else:
            source["source_metrics"][-1]["value"] = "1"
        snapshot["economic_capex_source"] = json.dumps(source)
    elif damage == "bridges_removed":
        snapshot.pop("cash_flow_bridges")
    elif damage == "bridge_dependency_removed":
        bridges = json.loads(snapshot["cash_flow_bridges"])
        root = json.loads(snapshot["economic_capex_source"])["selected_metric"]
        leaf_id = root["source_metric_ids"][0]
        for bridge in bridges:
            bridge["source_metrics"] = [
                metric for metric in bridge["source_metrics"] if metric["metric_id"] != leaf_id
            ]
        snapshot["cash_flow_bridges"] = json.dumps(bridges)
    else:
        changed["selected_cash_flow"]["metric_id"] = "disconnected-cash"
    return type(scenario).model_validate(changed)


@pytest.mark.parametrize("damage", [None, *CAPEX_LINEAGE_DAMAGE])
def test_reverse_published_capex_readback_requires_complete_source_tree(damage):
    """Authentic source costs, synthetic capital; no POLICY approval is claimed."""
    from quant_research.domain.financials import ValuationScenario
    from quant_research.processing.reverse_expectations import reverse_expectations_finding
    from quant_research.services.research_valuation import _validate_capex_source_lineage

    scope = _scope()
    finding = reverse_expectations_finding(**_reverse_arguments(scope))
    scenario = ValuationScenario.model_validate(finding.preliminary_valuation["valuation_contract"])
    if damage:
        with pytest.raises(ValueError, match="capex"):
            _validate_capex_source_lineage(_damage_capex_lineage(scenario, damage), scope[1])
    else:
        _validate_capex_source_lineage(scenario, scope[1])
        source = json.loads(scenario.source_assumption_snapshot["economic_capex_source"])
        assert source["selected_metric"]["status"] == "derived"
        assert source["selected_metric"]["value"] == "12891000"
        assert len(source["source_metrics"]) == 8


@pytest.mark.parametrize("sibling", ["manual_cash", "earnings"])
def test_capex_reader_preserves_sibling_valuation_evidence_contracts(sibling):
    from quant_research.domain.financials import CashStatus, ValuationScenario
    from quant_research.processing.reverse_expectations import reverse_expectations_finding
    from quant_research.services.research_valuation import _validate_capex_source_lineage

    scope = _scope()
    finding = reverse_expectations_finding(**_reverse_arguments(scope))
    scenario = _damage_capex_lineage(
        ValuationScenario.model_validate(finding.preliminary_valuation["valuation_contract"]),
        "all_markers_removed",
    )
    if sibling == "manual_cash":
        scenario = scenario.model_copy(update={"scenario_id": "manual-asset-contract"})
    else:
        scenario = scenario.model_copy(
            update={
                "scenario_id": "parent-common-earnings-contract",
                "selected_cash_flow": scenario.selected_cash_flow.model_copy(
                    update={"cash_status": CashStatus.NON_CASH}
                ),
            }
        )
    _validate_capex_source_lineage(scenario, scope[1])


@pytest.mark.parametrize(
    "damage",
    ["amount", "unit", "currency", "cash", "future_day", "future_instant", "naive_instant"],
)
def test_typed_capex_bridge_rejects_money_and_clock_mismatch(damage):
    from quant_research.processing.reverse_expectations import reverse_expectations_finding

    scope = _scope()
    kwargs = _reverse_arguments(scope)
    metric = kwargs["capital_expenditure_source"]
    changes = {
        "amount": {"value": Decimal(12891001)},
        "unit": {"unit": "shares"},
        "currency": {"currency": "EUR"},
        "cash": {"cash_status": "non_cash"},
        "future_day": {"as_of": (scope[3] + timedelta(days=1)).date()},
        "future_instant": {"as_of": scope[3] + timedelta(seconds=1)},
        "naive_instant": {"as_of": scope[3].replace(tzinfo=None)},
    }[damage]
    kwargs["capital_expenditure_source"] = metric.model_copy(update=changes)
    with pytest.raises(ValueError, match="capex"):
        reverse_expectations_finding(**kwargs)


@pytest.mark.parametrize(
    "damage",
    ["amount", "unit", "currency", "cash", "future_day", "future_instant", "naive_instant"],
)
def test_typed_economic_source_rejects_money_and_clock_mismatch(damage):
    from quant_research.processing.reverse_expectations import reverse_expectations_finding

    scope = _scope()
    kwargs = _reverse_arguments(scope)
    metric = kwargs["stock_based_compensation_source"]
    changes = {
        "amount": {"value": Decimal(9098001)},
        "unit": {"unit": "shares"},
        "currency": {"currency": "EUR"},
        "cash": {"cash_status": "cash"},
        "future_day": {"as_of": (scope[3] + timedelta(days=1)).date()},
        "future_instant": {"as_of": scope[3] + timedelta(seconds=1)},
        "naive_instant": {"as_of": scope[3].replace(tzinfo=None)},
    }[damage]
    kwargs["stock_based_compensation_source"] = metric.model_copy(update=changes)
    with pytest.raises(ValueError, match="SBC source"):
        reverse_expectations_finding(**kwargs)


def test_nil_maturity_is_unknown_instead_of_an_explicit_zero():
    facts, raws, cutoff = _packet("WGO")
    soup = BeautifulSoup(raws[0].raw_bytes, "lxml")
    soup.find(attrs={"name": "us-gaap:LongTermDebtMaturitiesRepaymentsOfPrincipalAfterYearFive"})[
        "xsi:nil"
    ] = "true"
    changed = _changed(raws[0], soup)
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=[changed])
    assert metrics["debt_total"].get("debt_basis") != "principal"


@pytest.mark.parametrize(
    "damage", [None, "raw_feed_conflict", "missing_period", "nil", "ltm_cancellation"]
)
def test_source_backed_explicit_zero_additions_keep_reported_expense(damage):
    facts, raws, cutoff = _packet()
    for values in facts["facts"]["us-gaap"][CAPITALIZED]["units"].values():
        for value in values:
            value["val"] = 1000 if damage == "ltm_cancellation" and value["form"] == "10-Q" else 0
    changed = []
    for raw in raws:
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        for table in soup.find_all("table"):
            if table.parent is None:
                continue
            if table.find(
                attrs={
                    "name": "us-gaap:"
                    "SharebasedCompensationArrangementBySharebasedPaymentAwardCompensationCost1"
                }
            ):
                table.decompose()
        for item in soup.find_all("ix:nonfraction", attrs={"name": "us-gaap:" + CAPITALIZED}):
            item.string = "1" if damage == "ltm_cancellation" and raw is raws[0] else "0"
        if raw is raws[0]:
            target = soup.find(
                "ix:nonfraction",
                attrs={
                    "name": "us-gaap:" + CAPITALIZED,
                    "contextref": "C_45226293-418e-4b1a-bc09-98753bda439d",
                },
            )
            if damage == "raw_feed_conflict":
                target.string = "1"
            elif damage == "missing_period":
                target.decompose()
            elif damage == "nil":
                target["xsi:nil"] = "true"
        changed.append(_changed(raw, soup))
    scope = _scope(facts, changed, cutoff)
    assert scope[1].metrics["stock_based_compensation_capitalized_ltm"]["value"] == "0"
    authenticated = economic_sbc_is_authenticated(*scope)
    if damage:
        assert not authenticated
        with pytest.raises(ResearchReadinessError, match="economic_sbc_source_reconciliation"):
            _event_flow_inputs(
                scope[1],
                cutoff,
                capex_coverage=_resolved(scope),
                economic_sbc_authenticated=authenticated,
            )
    else:
        assert authenticated
        assert "stock_based_compensation_economic_ltm" not in scope[1].metrics
        assert _event_flow_inputs(
            scope[1],
            cutoff,
            capex_coverage=_resolved(scope),
            economic_sbc_authenticated=authenticated,
        )[2] == Decimal("7363000")


@pytest.mark.parametrize("namespace", [None, "https://example.invalid/transform"])
def test_dash_zero_requires_the_original_transform_namespace(namespace):
    facts, raws, cutoff = _packet("WGO")
    soup = BeautifulSoup(raws[0].raw_bytes, "lxml")
    assert soup.html["xmlns:ixt"] == "http://www.xbrl.org/inlineXBRL/transformation/2020-02-12"
    if namespace is None:
        del soup.html["xmlns:ixt"]
    else:
        soup.html["xmlns:ixt"] = namespace
    result = normalize_companyfacts(facts, cutoff, primary_documents=[_changed(raws[0], soup)])
    assert result.get("debt_total", {}).get("debt_basis") != "principal"


def test_bound_with_three_authentic_zero_paid_interest_periods_is_not_reported_borrowing():
    from quant_research.services.fundamentals import capital_debt_assumption

    scope = _scope()
    assumption = capital_debt_assumption(scope[1])
    assert assumption and Decimal(assumption["upper_bound"]) == Decimal("4894000")
    assert "debt_total" not in scope[1].metrics
    assert _bounded_liability_zero_interest_is_authenticated(*scope)
    assert (
        _event_flow_inputs(
            scope[1], scope[3], capex_coverage=_resolved(scope), economic_sbc_authenticated=True
        )[3]
        == 0
    )


def test_zero_interest_proof_does_not_depend_on_software_or_capitalized_compensation():
    facts, raws, cutoff = _expense_only_packet()
    del facts["facts"]["us-gaap"]["PaymentsForSoftware"]
    changed = []
    for raw in raws:
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        for item in soup.find_all("ix:nonfraction", attrs={"name": "us-gaap:PaymentsForSoftware"}):
            if item.parent is not None:
                item.find_parent("tr").decompose()
        changed.append(_changed(raw, soup))
    # Synthetic source transform isolates the zero-interest fast path, not capex eligibility.
    scope = _scope(facts, changed, cutoff)
    assert set(scope[1].metrics["capital_expenditure_ltm"]["components"]) == {
        "capital_expenditure_ppe"
    }
    assert "stock_based_compensation_economic_coverage_ltm" not in scope[1].metrics
    assert _bounded_liability_zero_interest_is_authenticated(*scope)


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "nil",
        "namespace",
        "format",
        "negative",
        "nonfinite",
        "concept",
        "unit",
        "period",
        "duplicate",
        "caption",
        "hash",
        "future",
        "feed_conflict",
    ],
)
def test_explicit_zero_paid_interest_requires_actual_coherent_source(damage):
    facts, raws, cutoff = _packet()
    soup = BeautifulSoup(raws[0].raw_bytes, "lxml")
    item = soup.find(
        attrs={
            "name": "us-gaap:InterestPaid",
            "contextref": "C_45226293-418e-4b1a-bc09-98753bda439d",
        }
    )
    if damage == "missing":
        item.decompose()
    elif damage == "nil":
        item["xsi:nil"] = "true"
    elif damage == "namespace":
        soup.html["xmlns:ixt"] = "https://example.invalid/transform"
    elif damage == "format":
        item["format"] = "ixt:num-dot-decimal"
    elif damage == "negative":
        item.string = "1"
        item["sign"] = "-"
    elif damage == "nonfinite":
        item.string = "NaN"
    elif damage == "concept":
        item["name"] = "us-gaap:InterestExpense"
    elif damage == "unit":
        item["unitref"] = "wrong-unit"
    elif damage == "period":
        item["contextref"] = "C_e0ba7098-79f5-4f97-9234-c5f13abf8e94"
    elif damage == "duplicate":
        item.find_parent("tr").insert_after(deepcopy(item.find_parent("tr")))
    elif damage == "caption":
        item.find_parent("tr").find_all("td", recursive=False)[0].string = "Interest accrued"
    elif damage == "feed_conflict":
        for value in facts["facts"]["us-gaap"]["InterestPaid"]["units"]["USD"]:
            if value.get("start") == "2026-01-01":
                value["val"] = 1000
    changed = _changed(raws[0], soup)
    if damage == "hash":
        changed.provider_metadata["_contextual_normalization_proof"]["raw_sha256"] = "0" * 64
    elif damage == "future":
        changed = changed.model_copy(update={"published_at": cutoff + timedelta(seconds=1)})
    scope = _scope(facts, [changed, raws[1]], cutoff)
    assert not _bounded_liability_zero_interest_is_authenticated(*scope)


@pytest.mark.parametrize(
    "damage",
    [
        "coverage_deleted",
        "reported_debt",
        "negative",
        "nonfinite",
        "unit",
        "concept",
        "cancellation",
        "row",
        "clock",
        "hash",
        "missing_document",
    ],
)
def test_zero_interest_reader_rejects_copied_or_inapplicable_evidence(damage):
    scope = _scope()
    security, fundamental, docs, cutoff = scope
    metric = fundamental.metrics["interest_paid_ltm"]
    coverage = fundamental.metrics["interest_paid_zero_coverage_ltm"]
    if damage == "coverage_deleted":
        del fundamental.metrics["interest_paid_zero_coverage_ltm"]
    elif damage == "reported_debt":
        fundamental.metrics["debt_total"] = {"value": "1", "unit": "currency", "currency": "USD"}
    elif damage in {"negative", "nonfinite", "unit", "concept"}:
        metric[
            {"negative": "value", "nonfinite": "value", "unit": "currency", "concept": "concept"}[
                damage
            ]
        ] = {
            "negative": "-1",
            "nonfinite": "NaN",
            "unit": "EUR",
            "concept": "LTM(InterestExpense)",
        }[damage]
    elif damage == "cancellation":
        metric["components"]["current_ytd"]["value"] = "1"
        metric["components"]["prior_ytd"]["value"] = "1"
    else:
        period = coverage["periods"]["current_ytd"]
        if damage == "row":
            period["rows"]["interest_paid"]["source_line"] = "Cash paid for interest | 0"
        elif damage == "clock":
            period["primary_reconciliation"]["accepted_at"] = (
                cutoff + timedelta(seconds=1)
            ).isoformat()
        elif damage == "hash":
            period["primary_reconciliation"]["raw_sha256"] = "0" * 64
        else:
            document = next(doc for doc in docs.values() if doc.provider_id == period["accession"])
            del docs[str(document.id)]
    assert not _bounded_liability_zero_interest_is_authenticated(*scope)


def test_zero_interest_does_not_authenticate_an_unrelated_liability_bound_source():
    scope = _scope()
    metrics = scope[1].metrics
    metrics["debt_upper_bound"]["primary_reconciliation"]["raw_sha256"] = "0" * 64
    metrics["debt_balance_sheet_coverage"]["primary_reconciliation"]["raw_sha256"] = "0" * 64
    assert not _bounded_liability_zero_interest_is_authenticated(*scope)


@pytest.mark.parametrize("invalid", [None, [], "bad"])
@pytest.mark.parametrize("field", ["fetch_provenance", "manifest"])
def test_malformed_component_binding_is_false_for_boolean_readers(invalid, field):
    scope = _scope()
    assert economic_sbc_is_authenticated(*scope)
    assert _bounded_liability_zero_interest_is_authenticated(*scope)
    metrics = scope[1].metrics
    if field == "manifest":
        metrics["sec_filing_evidence_manifest"] = invalid
    else:
        metrics["sec_filing_evidence_manifest"]["documents"][0][field] = invalid
    assert not economic_sbc_is_authenticated(*scope)
    assert not _bounded_liability_zero_interest_is_authenticated(*scope)
    with pytest.raises((ValueError, ResearchReadinessError)):
        resolved_capex_coverage(
            scope[0],
            scope[1],
            select_cash_flows(metrics),
            {},
            scope[2],
            scope[3],
            object_store=_source_store(scope[2]),
            review_cash=True,
        )


@pytest.mark.parametrize("invalid", [None, [], "bad"])
def test_malformed_sbc_source_does_not_abort_reverse_scan_sibling(session, invalid):
    """Real source readers plus synthetic market/action inputs exercise scan isolation."""
    from sqlalchemy import select

    from quant_research.clock import SimulationClock, use_clock
    from quant_research.domain.enums import DetectorMaturity
    from quant_research.payload_hash import hash_payload
    from quant_research.services.fundamentals import (
        BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION,
        capital_debt_assumption,
    )
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
    from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding
    from tests import trade_ready_support
    from tests.share_basis_support import share_basis_metrics

    security, fundamental, docs, cutoff = _scope()
    security.name = "RDVT source mechanism control"
    security.exchange = "NASDAQ"
    security.active_from = cutoff.replace(year=2020).date()
    security.last_price = Decimal("10")
    security.market_data_as_of = cutoff
    fundamental.security_id = security.id
    fundamental.source_document_ids = list(docs)
    fundamental.fiscal_period = "Q2"
    fundamental.period_end = datetime.fromisoformat(fundamental.metrics["cash"]["end"]).date()
    fundamental.metrics["share_actions_coverage"] = share_basis_metrics(cutoff)[
        "share_actions_coverage"
    ]
    fundamental.metrics["sec_filing_evidence_manifest"]["listed_accessions"] = [
        doc.provider_id for doc in docs.values()
    ]
    session.add_all([security, fundamental])
    session.flush()
    with use_clock(SimulationClock(cutoff)):
        bound = capital_debt_assumption(fundamental)
        assert bound is not None
        shares = Decimal(fundamental.metrics["current_shares"]["value"])
        cash = Decimal(fundamental.metrics["cash"]["value"])
        debt = Decimal(bound["value"])
        capital = CapitalStructureSnapshot(
            security_id=security.id,
            as_of=cutoff,
            price=security.last_price,
            current_shares=shares,
            cash=cash,
            debt=debt,
            other_senior_claims=Decimal(0),
            market_cap=security.last_price * shares,
            enterprise_value=security.last_price * shares + debt - cash,
            calculation_version=BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION,
            source_document_ids=[
                bound["accession"],
                "debt_upper_bound_sha256:" + bound["evidence_hash"],
                "current_capital_sha256:"
                + hash_payload(fundamental.metrics["current_capital_reconciliation"]),
            ],
        )
        assert economic_sbc_is_authenticated(security, fundamental, docs, cutoff)
        fundamental.metrics["sec_filing_evidence_manifest"]["documents"][0]["fetch_provenance"] = (
            invalid
        )
        sibling = trade_ready_support._security(session)
        sibling.market_data_as_of = cutoff
        trade_ready_support._capital_structure(session, sibling)
        sibling_capital = session.scalar(
            select(CapitalStructureSnapshot).where(
                CapitalStructureSnapshot.security_id == sibling.id
            )
        )
        sibling_fundamental = session.scalar(
            select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == sibling.id)
        )
        sibling_docs = {str(doc.id): doc for doc in session.scalars(select(Document))}
        assert economic_sbc_is_authenticated(sibling, sibling_fundamental, sibling_docs, cutoff)
        store = _source_store(docs)
        store.objects.update(trade_ready_support._fixture_store(session).objects)
        findings = []
        reasons = []
        for issuer, facts, claims, documents in (
            (security, fundamental, capital, docs),
            (sibling, sibling_fundamental, sibling_capital, sibling_docs),
        ):
            findings.append(
                build_reverse_expectations_finding(
                    session,
                    issuer,
                    cutoff,
                    inputs=ReverseExpectationsInputs(
                        fundamentals=facts,
                        capital=claims,
                        price=(issuer.last_price, cutoff, None),
                        maturity=DetectorMaturity.EXPERIMENTAL,
                        filing_documents_by_id=documents,
                    ),
                    object_store=store,
                    unavailable_input_reasons=reasons,
                )
            )
    assert findings[0] is not None
    assert findings[0].preliminary_valuation["status"] == "blocked_unreconciled_cash_bridge"
    bridge = next(e for e in findings[0].evidence if e.evidence_type == "sec_xbrl_cash_flow_bridge")
    assert bridge.provenance["capital_expenditure_coverage"]["reason"] == (
        "economic_capex_original_source_unreconciled"
    )
    assert findings[1] is not None
    sibling_bridge = next(
        e for e in findings[1].evidence if e.evidence_type == "sec_xbrl_cash_flow_bridge"
    )
    assert complete_economic_capex(sibling_bridge.provenance["capital_expenditure_coverage"])


async def test_event_publication_keeps_derived_economic_source_tree_and_bound_endpoints(session):
    """Synthetic event/market/action ledger tests publication, not an authentic approval."""
    from sqlalchemy import select

    from quant_research.clock import SimulationClock, use_clock
    from quant_research.db.models import ValuationRun
    from quant_research.domain.financials import ValuationScenario
    from quant_research.processing.share_basis import reconcile_share_basis
    from quant_research.services.event_underwriting import event_underwritten_research_assumptions
    from quant_research.services.fundamentals import build_capital_structure, current_capital_bridge
    from quant_research.services.research_valuation import (
        _validate_capex_source_lineage,
        prepare_valuation_contract,
    )
    from quant_research.services.research_workflow import ResearchWorkflow
    from tests.event_candidate_support import event_candidate
    from tests.share_basis_support import share_basis_metrics
    from tests.test_event_underwriting import _raw_document

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    scope = _scope(*_complete_packet())
    security.market_data_as_of = scope[3]
    security.eligibility_price_as_of = scope[3]
    security.liquidity_as_of = scope[3]
    security.cik = scope[0].cik
    fundamental = scope[1]
    fundamental.security_id = security.id
    fundamental.fiscal_period = "Q2"
    fundamental.period_end = datetime.fromisoformat(fundamental.metrics["cash"]["end"]).date()
    fundamental.source_document_ids = list(scope[2])
    fundamental.metrics["share_actions_coverage"] = share_basis_metrics(scope[3])[
        "share_actions_coverage"
    ]
    fundamental.metrics["share_basis"] = reconcile_share_basis(
        fundamental.metrics["current_shares"],
        fundamental.metrics["share_actions_coverage"],
        price_as_of=security.market_data_as_of,
        as_of=scope[3],
    )
    session.add_all(list(scope[2].values()) + [fundamental])
    session.flush()
    capital = build_capital_structure(session, security, fundamental, scope[3])
    assert capital and capital.debt == Decimal("4894000")
    session.commit()
    with use_clock(SimulationClock(scope[3])):
        day = security.market_data_as_of.strftime("%B %-d, %Y")
        event = _raw_document(
            "economic-tree-publication",
            "Test Systems (NASDAQ: TEST) completed a share repurchase of $100,000 "
            f"for 1,000 shares effective {day}.",
        ).model_copy(
            update={
                key: scope[3]
                for key in ("published_at", "first_seen_at", "retrieved_at", "effective_at")
            }
        )
        store = _source_store(scope[2])
        candidate = await event_candidate(session, store, event)
        assert candidate is not None
        assumptions = event_underwritten_research_assumptions(
            session, candidate, security, object_store=store
        )
        scenario = assumptions["valuation_contract"]["scenario"]
        published = json.loads(
            scenario["source_assumption_snapshot"]["economic_compensation_source"]
        )
        assert published["fundamental_snapshot_id"] == str(fundamental.id)
        assert published["selected_metric"]["status"] == "derived"
        assert published["selected_metric"]["value"] == "9098000"
        assert len(published["selected_metric"]["source_metric_ids"]) == 2
        assert len(financial_component_source_metrics(published["selected_metric"], scope[3])) == 8
        treasury = json.loads(scenario["source_assumption_snapshot"]["treasury_income_assessment"])
        assert treasury["status"] == "assumed" and Decimal(treasury["value"]) == 1511000
        # CFO 34.083m - capex 12.891m - economic SBC 9.098m - assumed treasury income 1.511m.
        assert Decimal(assumptions["sensitivities"]["base_fcff"]) == Decimal("10583000")
        assert Decimal(assumptions["sensitivities"]["base_after_tax_interest_addback"]) == 0
        lower, upper = assumptions["sensitivities"]["debt_endpoints"]
        assert Decimal(lower["base_equity_value"]) - Decimal(upper["base_equity_value"]) == Decimal(
            "4894000"
        )
        snapshot = ResearchWorkflow(session, object_store=store).create_research_snapshot(
            candidate.id, assumptions
        )
        valuation = session.get(ValuationRun, snapshot.valuation_run_id)
        assert valuation is not None
        assert (
            valuation.outputs["source_assumption_snapshot"]["economic_compensation_source"]
            == scenario["source_assumption_snapshot"]["economic_compensation_source"]
        )
        assert (
            valuation.outputs["source_assumption_snapshot"]["economic_capex_source"]
            == scenario["source_assumption_snapshot"]["economic_capex_source"]
        )
        readback = ValuationScenario.model_validate(
            scenario
            | {"source_assumption_snapshot": valuation.outputs["source_assumption_snapshot"]}
        )
        _validate_capex_source_lineage(readback, fundamental)
        for damage in CAPEX_LINEAGE_DAMAGE:
            changed = deepcopy(assumptions)
            changed["valuation_contract"]["scenario"] = _damage_capex_lineage(
                readback, damage
            ).model_dump(mode="json")
            with pytest.raises(ValueError, match="capex"):
                prepare_valuation_contract(
                    changed,
                    current_price=security.last_price,
                    capital_structure=capital,
                    current_capital=current_capital_bridge(capital, security, fundamental),
                    readiness=[],
                    fundamental_snapshot=fundamental,
                )
