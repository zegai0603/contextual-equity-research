"""Actual SEC excerpts exercise cash-capex producer and component authority.

Fixtures are source excerpts with disposable document bindings, not POLICY approvals.
Hostile variants are synthetic transformations; full original replays are separate.
"""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.cash_flow import PRIMARY_CASH_COMPONENTS_CONTRACT
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.reverse_cash_flows import select_cash_flows
from quant_research.services.coverage_authentication import (
    authenticated_component_periods,
    complete_economic_capex,
    resolved_capex_coverage,
)
from quant_research.services.sec_evidence_resolution import (
    _aggregate_capex_components,
    authenticate_primary_investing_capex,
    resolve_primary_investing_capex,
)
from tests.test_current_economic_components import _changed, _scope, _source_store

FIXTURES = Path(__file__).parent / "fixtures" / "current_investing_capex"
VALUES = {"UFPT": "10158000", "PRDO": "7373000", "HSTM": "30192000", "RPM": "219551000"}


def _packet(ticker):
    packet = json.loads((FIXTURES / f"{ticker}.json").read_text())
    raws = []
    for document in packet["documents"]:
        document.pop("fixture_source_sha256")
        document["raw_bytes"] = document.pop("raw_text").encode()
        raws.append(RawDocument.model_validate(document))
    return packet["companyfacts"], raws, datetime.fromisoformat(packet["as_of"])


def _screen(scope):
    security, fundamental, docs, cutoff = scope
    flows = select_cash_flows(fundamental.metrics)
    if flows is None:
        return None
    current = next(
        d
        for d in docs.values()
        if d.provider_id == fundamental.metrics[flows.selected_keys[1]]["accession"]
    )
    # This is only a truthful accessible periodic-document binding; no complete manifest
    # or issuer-wide claim/approval coverage is fabricated for the excerpt test.
    screen = {
        "authenticated_periodic_filing": {
            "accession": current.provider_id,
            "form": current.provider_metadata["form"],
            "issuer_cik": security.cik,
            "canonical_url": current.canonical_url,
            "accepted_at": current.published_at.isoformat(),
            "manifest_cutoff": cutoff.isoformat(),
            "linked_content": {"document_id": str(current.id)},
        }
    }
    return screen


def _resolve(scope, screen=None):
    security, fundamental, docs, cutoff = scope
    flows = select_cash_flows(fundamental.metrics)
    if flows is None:
        return None
    payload = fundamental.metrics[flows.selected_keys[1]]
    coverage = payload.get("coverage", {})
    if coverage.get("contract") == PRIMARY_CASH_COMPONENTS_CONTRACT:
        # These excerpts have no balance-sheet originals. Exercise the component
        # authority itself; full source/capital composition is tested with whole filings.
        sources = authenticated_component_periods(
            coverage, PRIMARY_CASH_COMPONENTS_CONTRACT, fundamental, docs, security.cik, cutoff
        )
        if not sources:
            return coverage
        authenticate_primary_investing_capex(
            coverage["periods"], sources, security.cik, object_store=_source_store(docs)
        )
        aggregate = _aggregate_capex_components(
            payload, payload["accession"], "10-Q", cutoff.date()
        )
        if aggregate is None:
            return coverage
        resolutions = {}
        for name, document in sources.items():
            period = coverage["periods"][name]
            parts = aggregate["periods"][name]
            if any(
                any(part[key] != period[key] for key in ("start", "end", "accession"))
                for part in parts
            ):
                return coverage
            resolution = resolve_primary_investing_capex(
                document.normalized_text,
                period,
                {part["component"]: Decimal(str(part["value"])) for part in parts},
            )
            if resolution is None:
                return coverage
            resolutions[name] = resolution
        return coverage | {
            "status": "source_reconciled_components",
            "primary_components_resolution": {
                "contract": PRIMARY_CASH_COMPONENTS_CONTRACT,
                "reproduced_ltm": True,
                "period_resolutions": resolutions,
            },
        }
    return resolved_capex_coverage(
        security,
        fundamental,
        flows,
        screen if screen is not None else _screen(scope),
        docs,
        cutoff,
        object_store=_source_store(docs),
    )


@pytest.mark.parametrize("ticker", VALUES)
def test_source_cash_capex_components_reproduce_all_period_lineage(ticker):
    scope = _scope(*_packet(ticker))
    payload = scope[1].metrics["capital_expenditure_ltm"]
    assert payload["value"] == VALUES[ticker]
    assert payload["currency"] == "USD"
    assert payload["status"] == "derived"
    assert set(payload["source_metric_ids"]) == {
        p["metric_id"] for p in payload["components"].values()
    }
    coverage = _resolve(scope)
    assert complete_economic_capex(coverage)
    if ticker == "RPM":
        assert coverage["status"] == "issuer_reported_total"
        resolution = coverage["issuer_reported_total_resolution"]
        assert resolution["unclassified_investing_rows"]
        assert {r["period"] for r in resolution["productive_asset_source_periods"]} == {
            "annual",
            "current_ytd",
            "prior_ytd",
        }
    else:
        assert coverage["status"] == "source_reconciled_components"
        assert set(coverage["primary_components_resolution"]["period_resolutions"]) == {
            "annual",
            "current_ytd",
            "prior_ytd",
        }
    for component in payload["components"].values():
        periods = component["components"]
        assert Decimal(component["value"]) == (
            Decimal(periods["annual"]["value"])
            + Decimal(periods["current_ytd"]["value"])
            - Decimal(periods["prior_ytd"]["value"])
        )
        for period in periods.values():
            assert period["source"]["document"] == period["accession"]
            assert period["primary_reconciliation"]["cash_flow_classification"] == "investing"


@pytest.mark.parametrize("ticker", ["UFPT", "PRDO", "HSTM"])
def test_component_excerpts_cannot_supply_full_current_capital_authority(ticker):
    security, fundamental, docs, cutoff = scope = _scope(*_packet(ticker))
    assert fundamental.metrics.get("cash") is None
    assert fundamental.metrics.get("current_shares") is None
    # Absent share authority is rejected before any capital source is read.
    with pytest.raises(ValueError, match="^current capital share source structure differs$"):
        resolved_capex_coverage(
            security,
            fundamental,
            select_cash_flows(fundamental.metrics),
            _screen(scope),
            docs,
            cutoff,
            object_store=_source_store(docs),
        )


@pytest.mark.parametrize("ticker", VALUES)
def test_clean_serialization_preserves_positive_controls(ticker):
    facts, raws, cutoff = _packet(ticker)
    changed = [_changed(raw, BeautifulSoup(raw.raw_bytes, "lxml")) for raw in raws]
    assert complete_economic_capex(_resolve(_scope(facts, changed, cutoff)))


@pytest.mark.parametrize("ticker", ["UFPT", "PRDO", "HSTM"])
@pytest.mark.parametrize("period", ["annual", "current_ytd", "prior_ytd"])
@pytest.mark.parametrize(
    "damage", ["hash", "proof_deleted", "row_deleted", "classification", "aggregate"]
)
def test_every_component_period_is_authenticated_and_reproduced(ticker, period, damage):
    scope = _scope(*_packet(ticker))
    metrics = scope[1].metrics
    payload = metrics["capital_expenditure_ltm"]
    proof = payload["coverage"]["periods"][period]
    if damage == "hash":
        proof["primary_reconciliation"]["raw_sha256"] = "0" * 64
    elif damage == "proof_deleted":
        del payload["coverage"]["periods"][period]
    elif damage == "row_deleted":
        proof["investing_rows"].pop()
    elif damage == "classification":
        proof["investing_rows"][0]["classification"] = "unsupported_classification"
    else:
        component = next(iter(payload["components"].values()))
        component["components"][period]["value"] = str(
            Decimal(component["components"][period]["value"]) + 1
        )
    if damage in {"row_deleted", "classification"}:
        with pytest.raises(ValueError, match="original capex (?:row inventory|fact identity)"):
            _resolve(scope)
    else:
        assert not complete_economic_capex(_resolve(scope))


@pytest.mark.parametrize(
    "damage",
    [
        "divide",
        "product",
        "namespace",
        "missing_namespace",
        "duplicate",
        "nil",
        "unknown_zero",
        "unknown_nonzero",
        "untagged",
        "wrong_caption",
        "wrong_sign",
        "future",
        "unknown_financial_scope",
        "financial_amount",
        "financial_period",
    ],
)
def test_hostile_source_does_not_clear_cash_component_coverage(damage):
    facts, raws, cutoff = _packet("HSTM")
    index = next(i for i, raw in enumerate(raws) if raw.provider_metadata["form"] == "10-Q")
    raw = raws[index]
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    period = normalize_companyfacts(facts, cutoff, primary_documents=raws)[
        "operating_cash_flow_ltm"
    ]["components"]["current_ytd"]
    context = next(
        c["id"]
        for c in soup.find_all("xbrli:context")
        if c.find("xbrli:startdate") is not None
        and c.find("xbrli:startdate").get_text() == period["start"]
        and c.find("xbrli:enddate").get_text() == period["end"]
        and c.find("xbrli:segment") is None
    )
    item = soup.find(
        "ix:nonfraction", attrs={"name": "us-gaap:PaymentsForSoftware", "contextref": context}
    )
    row = item.find_parent("tr")
    unit = soup.find("xbrli:unit", attrs={"id": item["unitref"]})
    if damage == "divide":
        measure = deepcopy(unit.find("xbrli:measure"))
        unit.clear()
        divide = soup.new_tag("xbrli:divide")
        numerator = soup.new_tag("xbrli:unitnumerator")
        numerator.append(measure)
        denominator = soup.new_tag("xbrli:unitdenominator")
        denominator.append(soup.new_tag("xbrli:measure"))
        denominator.find("xbrli:measure").string = "xbrli:shares"
        divide.extend([numerator, denominator])
        unit.append(divide)
    elif damage == "product":
        unit.append(deepcopy(unit.find("xbrli:measure")))
    elif damage == "duplicate":
        unit.insert_after(deepcopy(unit))
    elif damage in {"namespace", "missing_namespace"}:
        prefix = unit.find("xbrli:measure").get_text().split(":")[0]
        if damage == "namespace":
            soup.html[f"xmlns:{prefix}"] = "https://invalid.example/currency"
        else:
            del soup.html[f"xmlns:{prefix}"]
    elif damage == "nil":
        item["xsi:nil"] = "true"
    elif damage == "untagged":
        item.unwrap()
    elif damage == "wrong_caption":
        row.find_all("td", recursive=False)[
            0
        ].string = "Payments associated with acquired businesses"
    elif damage == "wrong_sign":
        item["sign"] = "-"
    elif damage.startswith("unknown_"):
        added = deepcopy(row)
        added.find_all("td", recursive=False)[0].string = "Unclassified investing payment"
        tag = added.find("ix:nonfraction", attrs={"contextref": context})
        tag["name"] = "hstm:UnknownInvestingPayment"
        tag.string = "0" if damage == "unknown_zero" else "1"
        tag["sign"] = ""
        row.insert_after(added)
    elif damage == "future":
        raws[index] = raw.model_copy(update={"published_at": cutoff + timedelta(seconds=1)})
        assert not complete_economic_capex(_resolve(_scope(facts, raws, cutoff)))
        return
    else:
        for p in soup.find_all(["p", "div"]):
            if p.find(["p", "div", "table"]) is not None:
                continue
            text = " ".join(p.stripped_strings)
            if damage == "unknown_financial_scope" and "measurement alternative" in text:
                p.clear()
                p.append("These amounts represent physical operating assets.")
            if (
                damage in {"financial_amount", "financial_period"}
                and "Net cash used in investing activities was" in text
            ):
                p.clear()
                p.append(
                    text.replace("$2.6 million", "$9.6 million")
                    if damage == "financial_amount"
                    else text.replace(
                        "During the six months ended June 30, 2026",
                        "During the six months ended June 30, 2024",
                    )
                )
    raws[index] = _changed(raw, soup)
    assert not complete_economic_capex(_resolve(_scope(facts, raws, cutoff)))


@pytest.mark.parametrize("period", ["annual", "current_ytd", "prior_ytd"])
@pytest.mark.parametrize(
    "damage",
    [
        "missing_document",
        "future_clock",
        "wrong_issuer",
        "blank_claim",
        "subtotal",
        "normalized_text",
    ],
)
def test_authenticated_component_reader_rejects_source_identity_and_interval_damage(period, damage):
    scope = _scope(*_packet("PRDO"))
    screen = _screen(scope)
    security, fundamental, docs, cutoff = scope
    proof = fundamental.metrics["capital_expenditure_ltm"]["coverage"]["periods"][period]
    document = next(doc for doc in docs.values() if doc.provider_id == proof["accession"])
    if damage == "missing_document":
        del docs[str(document.id)]
    elif damage == "future_clock":
        proof["primary_reconciliation"]["accepted_at"] = (cutoff + timedelta(seconds=1)).isoformat()
    elif damage == "wrong_issuer":
        security.cik = "0000000001"
    elif damage == "blank_claim":
        target = proof["investing_rows"][0]
        proof["investing_rows"].remove(target)
        proof["comparative_blank_rows"].append(
            {"source_line": target["source_line"], "column_index": target["column_index"]}
        )
    elif damage == "subtotal":
        proof["cash_subtotal"]["cash_value"] = "0"
    else:
        document.normalized_text = document.normalized_text.replace(
            proof["source_lines"][0], "Unrelated statement", 1
        )
    if damage in {"blank_claim", "subtotal"}:
        with pytest.raises(ValueError, match="original capex (?:row inventory|fact identity)"):
            _resolve(scope, screen)
    else:
        assert not complete_economic_capex(_resolve(scope, screen))


@pytest.mark.parametrize("damage", ["duplicate_context", "duplicate_statement", "comparative_cash"])
def test_selected_statement_ambiguity_cannot_authenticate_component_coverage(damage):
    facts, raws, cutoff = _packet("PRDO")
    index = next(i for i, raw in enumerate(raws) if raw.provider_metadata["form"] == "10-Q")
    soup = BeautifulSoup(raws[index].raw_bytes, "lxml")
    item = soup.find("ix:nonfraction", attrs={"name": "us-gaap:PaymentsForCapitalImprovements"})
    context = soup.find("xbrli:context", attrs={"id": item["contextref"]})
    table = item.find_parent("table")
    if damage == "duplicate_context":
        context.insert_after(deepcopy(context))
    elif damage == "duplicate_statement":
        table.insert_after(deepcopy(table))
    else:
        selected_column = (
            item.find_parent("tr").find_all("td", recursive=False).index(item.find_parent("td"))
        )
        row = next(
            row
            for row in table.find_all("tr")
            if row.find(
                "ix:nonfraction",
                attrs={"name": "prdo:ProceedsFromBusinessAcquisition"},
            )
        )
        assert not row.find_all("td", recursive=False)[selected_column].find("ix:nonfraction")
        row.find_all("td", recursive=False)[selected_column].string = "854"
    raws[index] = _changed(raws[index], soup)
    assert not complete_economic_capex(_resolve(_scope(facts, raws, cutoff)))


@pytest.mark.parametrize("ticker", VALUES)
@pytest.mark.parametrize("damage", ["child_ltm", "annual_plus", "annual_minus"])
def test_complete_capex_reproduces_child_ltm_and_annual_source_scalar(ticker, damage):
    scope = _scope(*_packet(ticker))
    payload = scope[1].metrics["capital_expenditure_ltm"]
    child = next(iter(payload["components"].values()))
    delta = Decimal("-1000000") if damage == "annual_minus" else Decimal("1000000")
    child["value"] = str(Decimal(child["value"]) + delta)
    if damage != "child_ltm":
        annual = child["components"]["annual"]
        annual["value"] = str(Decimal(annual["value"]) + delta)
        payload["value"] = str(Decimal(payload["value"]) + delta)
    assert not complete_economic_capex(_resolve(scope))


@pytest.mark.parametrize("period", ["annual", "current_ytd", "prior_ytd"])
@pytest.mark.parametrize(
    "damage", ["missing", "column", "scale", "value", "sign", "context", "line"]
)
def test_productive_asset_period_requires_exact_signed_source_cell(period, damage):
    scope = _scope(*_packet("RPM"))
    selected = scope[1].metrics["capital_expenditure_ltm"]["components"][
        "capital_expenditure_reported_total"
    ]["components"][period]
    proof = selected["primary_reconciliation"]
    row = proof["source_row"]
    if damage == "missing":
        proof.pop("source_row")
    else:
        key, value = {
            "column": ("column_index", 0),
            "scale": ("scale", "1"),
            "value": ("value", "1"),
            "sign": ("cash_value", row["value"]),
            "context": ("context_id", "different_context"),
            "line": ("source_line", "Capital expenditures | 1"),
        }[damage]
        row[key] = value
    assert not complete_economic_capex(_resolve(scope))


@pytest.mark.parametrize(
    "extra",
    [
        "caption_only",
        "zero",
        "intangible",
        "software",
        "real_estate",
        "improvements",
        "property_net",
        "custom_property_net",
        "custom_zero",
        "custom_invalid",
        "prior",
    ],
)
@pytest.mark.parametrize("form", ["10-K", "10-Q"])
def test_broad_total_cannot_hide_separate_known_productive_cash_spending(extra, form):
    facts, raws, cutoff = _packet("RPM")
    index = next(i for i, raw in enumerate(raws) if raw.provider_metadata["form"] == form)
    raw = raws[index]
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    subtotal = soup.find(
        "ix:nonfraction", attrs={"name": "us-gaap:NetCashProvidedByUsedInInvestingActivities"}
    ).find_parent("tr")
    label = subtotal.find_all("td", recursive=False)[0]
    label.clear()
    label.append("Net cash used in investing activities")
    if extra != "caption_only":
        row = deepcopy(
            soup.find(
                "ix:nonfraction", attrs={"name": "us-gaap:PaymentsToAcquireProductiveAssets"}
            ).find_parent("tr")
        )
        label = row.find_all("td", recursive=False)[0]
        label.clear()
        label.append("Purchases of licenses")
        selected = 1 if extra == "prior" else 0
        zero = extra in {"zero", "custom_zero"}
        prefix = "us-gaap:"
        if extra.startswith("custom_"):
            prefix = next(
                key.removeprefix("xmlns:") + ":"
                for key, value in soup.find("html").attrs.items()
                if key.startswith("xmlns:") and "rpm" in str(value).lower()
            )
        for position, cell in enumerate(row.find_all("ix:nonfraction")):
            cell["name"] = prefix + {
                "software": "PaymentsToDevelopSoftware",
                "real_estate": "PaymentsToAcquireRealEstate",
                "improvements": "PaymentsForCapitalImprovements",
                "property_net": "PaymentsToAcquirePropertyAndEquipmentNet",
                "custom_property_net": "PaymentsToAcquirePropertyAndEquipmentNet",
                "custom_zero": "PaymentsToAcquirePropertyAndEquipmentNet",
                "custom_invalid": "PaymentsToAcquirePropertyAndEquipmentNet",
            }.get(extra, "PaymentsToAcquireIntangibleAssets")
            cell.string = "1,000" if position == selected and not zero else "0"
            if extra == "custom_invalid":
                cell["unitref"] = "unresolved_unit"
        if not zero:
            cell = subtotal.find_all("ix:nonfraction")[selected]
            cell.string = f"{int(cell.get_text().replace(',', '')) + 1000:,}"
        subtotal.insert_before(row)
    raws[index] = _changed(raw, soup)
    scope = _scope(facts, raws, cutoff)
    if extra in {"caption_only", "zero", "custom_zero"} or (form == "10-K" and extra == "prior"):
        assert complete_economic_capex(_resolve(scope))
    else:
        assert not complete_economic_capex(_resolve(scope))
        assert scope[1].metrics["capital_expenditure_total_coverage"]["status"] == "partial"
