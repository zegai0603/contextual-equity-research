"""Original current SEC sources: strict lease/debt incidence and actual capital callers."""

import gzip
import json
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from quant_research.db import models
from quant_research.db.session import Base
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.inline_xbrl import inline_primary_number
from quant_research.processing.valuation import ReverseDCFOutOfBoundsError
from quant_research.services.event_underwriting import event_underwritten_research_assumptions
from quant_research.services.fundamentals import (
    build_capital_structure,
    capital_inputs_are_compatible,
    persist_fundamentals,
)
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding
from quant_research.storage import MemoryObjectStore

FIXTURES = Path(__file__).parent / "fixtures" / "current_capital_reconciliation"
CUTOFF = datetime.fromisoformat("2026-10-09T09:54:10.093635+00:00")
EXPECTED = {"GFF": "1267635000", "UFPT": "117319000", "KR": "16997000000"}
ACCESSIONS = {
    "GFF": "0001628280-26-053536",
    "UFPT": "0001628280-26-054428",
    "KR": "0001104659-26-108926",
    "YELP": "0001345016-26-000066",
}


@lru_cache
def packet(ticker):
    return json.loads(gzip.decompress((FIXTURES / f"{ticker}.json.gz").read_bytes()))


def documents(ticker):
    result = []
    for data in packet(ticker)["documents"]:
        data = deepcopy(data)
        data["raw_bytes"] = data.pop("raw_text").encode()
        assert sha256(data["raw_bytes"]).hexdigest() == data.pop("raw_sha256")
        result.append(RawDocument.model_validate(data))
    return tuple(result)


def current(ticker):
    return next(d for d in documents(ticker) if d.provider_id == ACCESSIONS[ticker])


def changed_document(raw, soup, *, rebind=True):
    content = str(soup).encode()
    metadata = deepcopy(raw.provider_metadata)
    if rebind:
        metadata["_contextual_normalization_proof"]["raw_sha256"] = sha256(content).hexdigest()
    return raw.model_copy(update={"raw_bytes": content, "provider_metadata": metadata})


def result(ticker, raw=None, facts=None):
    docs = tuple(
        raw if d.provider_id == ACCESSIONS[ticker] and raw else d for d in documents(ticker)
    )
    return normalize_companyfacts(facts or packet(ticker)["facts"], CUTOFF, primary_documents=docs)


@pytest.mark.parametrize("ticker", EXPECTED)
def test_original_sources_prove_exact_debt_once(ticker):
    metrics = result(ticker)
    assert metrics["debt_total"]["value"] == EXPECTED[ticker]
    proof = metrics["debt_total"]["primary_reconciliation"]
    assert proof["raw_sha256"] == sha256(current(ticker).raw_bytes).hexdigest()
    if ticker in {"GFF", "UFPT"}:
        assert metrics["finance_lease_claim_coverage"]["status"] == "included_in_debt"
    if ticker == "UFPT":
        assert (
            metrics["debt_total"]["components"]["FinanceLeaseLiabilityCurrent"]["value"] == "14000"
        )
    if ticker == "KR":
        contained = proof["reconciled_note_components"]
        assert {x["concept"]: x["value"] for x in contained} == {
            "LongTermDebtCurrent": "1452000000",
            "LongTermDebtNoncurrent": "13915000000",
        }


def test_drawn_revolver_replaces_liability_bound_in_actual_capital():
    data = packet("YELP")
    cutoff = datetime.fromisoformat(data["cutoff"])
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        security = clone_row(models.Security, data["security"])
        db.add(security)
        fundamental = persist_fundamentals(
            db,
            security,
            data["facts"],
            cutoff,
            raw_object_key=data["companyfacts_key"],
            filing_evidence_manifest=data["filing_evidence_manifest"],
            share_actions_coverage=data["share_actions_coverage"],
            primary_filing_documents=documents("YELP"),
        )
        debt = fundamental.metrics.get("debt_total", {})
        assert debt.get("value") == "100000000"
        assert set(debt["components"]) == {"LongTermLineOfCredit"}
        assert (
            debt["primary_reconciliation"]["raw_sha256"]
            == sha256(current("YELP").raw_bytes).hexdigest()
        )
        assert "debt_upper_bound" not in fundamental.metrics
        assert "interest_paid_ltm" not in fundamental.metrics
        capital = build_capital_structure(db, security, fundamental, cutoff)
        assert capital is not None and capital.debt == Decimal("100000000")
        assert capital.cash == Decimal("68892000")
        assert capital.current_shares == Decimal("54263621")
        assert capital_inputs_are_compatible(capital, fundamental)
        assert build_capital_structure(db, security, fundamental, cutoff).id == capital.id
        db.rollback()
    engine.dispose()


@pytest.mark.parametrize(
    "defect",
    [
        "none",
        "hash",
        "namespace",
        "issuer",
        "period",
        "dimension",
        "crossfoot",
        "duplicate",
        "capacity",
        "extra_borrowing",
    ],
)
def test_drawn_revolver_requires_exact_authenticated_consolidated_liability(defect):
    raw = current("YELP")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    item = soup.find("ix:nonfraction", attrs={"name": "us-gaap:LongTermLineOfCredit"})
    assert item.get_text(strip=True) == "100,000"
    context = soup.find("xbrli:context", id=item["contextref"])
    assert context.find("xbrli:instant").get_text() == "2026-06-30"
    facts = deepcopy(packet("YELP")["facts"])
    if defect == "namespace":
        item["xmlns:us-gaap"] = "https://fasbXorg/us-gaap/2026"
    elif defect == "issuer":
        context.find("xbrli:identifier").string = "0000000001"
    elif defect == "period":
        context.find("xbrli:instant").string = "2025-06-30"
    elif defect == "dimension":
        context.append(soup.new_tag("xbrli:scenario"))
    elif defect == "crossfoot":
        item.string = "99,000"
    elif defect == "duplicate":
        row = item.find_parent("tr")
        row.insert_after(deepcopy(row))
    elif defect == "capacity":
        item["name"] = "us-gaap:LineOfCreditFacilityRemainingBorrowingCapacity"
    elif defect == "extra_borrowing":
        facts["facts"]["us-gaap"]["CommercialPaper"] = {
            "units": {
                "USD": [
                    {
                        "accn": raw.provider_id,
                        "end": "2026-06-30",
                        "val": 1000000,
                        "filed": "2026-08-07",
                        "form": "10-Q",
                        "fp": "Q2",
                        "fy": 2026,
                    }
                ]
            }
        }
    metrics = result("YELP", changed_document(raw, soup, rebind=defect != "hash"), facts)
    assert (metrics.get("debt_total", {}).get("value") == "100000000") is (defect == "none")


@pytest.mark.parametrize(
    "label,concept",
    [
        (
            "Revolving credit facility available capacity",
            "LineOfCreditFacilityRemainingBorrowingCapacity",
        ),
        ("Revolving credit facility commitment", "LineOfCreditFacilityMaximumBorrowingCapacity"),
        ("Revolving credit facility interest payable", "InterestPayableCurrent"),
        ("Revolving credit facility issuance costs", "DeferredFinanceCostsNoncurrentNet"),
        ("Revolving credit facility", "issuer:LongTermLineOfCredit"),
    ],
)
def test_credit_facility_description_does_not_make_unrelated_amounts_borrowings(label, concept):
    from quant_research.processing.companyfacts.liabilities import _is_primary_borrowing_row

    assert not _is_primary_borrowing_row(label, concept)


@pytest.mark.parametrize("ticker", EXPECTED)
def test_whole_source_mutation_harness_preserves_noop_positive(ticker):
    raw = current(ticker)
    assert (
        result(ticker, changed_document(raw, BeautifulSoup(raw.raw_bytes, "lxml")))["debt_total"][
            "value"
        ]
        == EXPECTED[ticker]
    )


@pytest.mark.parametrize("ticker", EXPECTED)
@pytest.mark.parametrize("change", ["hash", "clock", "future"])
def test_capital_new_source_contract_requires_hash_and_full_clock(ticker, change):
    raw = current(ticker)
    if change == "hash":
        raw = raw.model_copy(update={"raw_bytes": raw.raw_bytes + b"\n<!-- changed -->"})
    elif change == "clock":
        raw = raw.model_copy(
            update={
                "provider_metadata": raw.provider_metadata
                | {"header_accepted_at": "2026-01-01T00:00:00+00:00"}
            }
        )
    else:
        raw = raw.model_copy(update={"published_at": CUTOFF.replace(year=2030)})
    metrics = result(ticker, raw)
    assert (
        metrics.get("debt_total", {}).get("primary_reconciliation", {}).get("raw_sha256")
        != sha256(raw.raw_bytes).hexdigest()
    )
    if ticker in {"GFF", "UFPT"}:
        assert (
            metrics["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"
        )
    else:
        assert "debt_total" not in metrics


@pytest.mark.parametrize(
    "change",
    [
        "untagged_dash",
        "unknown_format",
        "local_transform_namespace",
        "nil",
        "malformed_nil",
        "nil_namespace",
        "bad_sign",
        "scale",
        "missing_unit",
        "divided_unit",
        "foreign_unit",
        "unit_namespace",
        "issuer",
        "period",
        "dimension",
        "conflict",
    ],
)
def test_gff_zero_is_exact_current_authenticated_fact(change):
    raw = current("GFF")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    item = soup.find("ix:nonfraction", attrs={"id": "f-1374"})
    assert item.get_text(strip=True) == "—"
    if change == "untagged_dash":
        del item["format"]
    elif change == "unknown_format":
        item["format"] = "ixt:unknown-zero"
    elif change == "local_transform_namespace":
        item["xmlns:ixt"] = "urn:wrong"
    elif change in {"nil", "malformed_nil", "nil_namespace"}:
        item["xsi:nil"] = (
            "true" if change == "nil" else "invalid" if change == "malformed_nil" else "false"
        )
        if change == "nil_namespace":
            item["xmlns:xsi"] = "urn:wrong"
    elif change == "bad_sign":
        item["sign"] = "--"
    elif change == "scale":
        item["scale"] = "999999"
    elif change == "missing_unit":
        item["unitref"] = "missing"
    elif change in {"divided_unit", "foreign_unit", "unit_namespace"}:
        unit = soup.find("xbrli:unit", attrs={"id": "usd"})
        if change == "divided_unit":
            measure = unit.find("xbrli:measure")
            measure.wrap(soup.new_tag("xbrli:divide"))
        elif change == "foreign_unit":
            unit.find("xbrli:measure").string = "iso4217:EUR"
        else:
            unit["xmlns:iso4217"] = "urn:wrong"
    elif change in {"issuer", "period", "dimension"}:
        context = soup.find("xbrli:context", attrs={"id": item["contextref"]})
        if change == "issuer":
            context.find("xbrli:identifier").string = "0000000001"
        elif change == "period":
            context.find("xbrli:instant").string = "2025-06-30"
        else:
            context.append(soup.new_tag("xbrli:scenario"))
    elif change == "conflict":
        conflict = deepcopy(item)
        conflict.string = "2"
        del conflict["format"]
        item.insert_after(conflict)
    metrics = result("GFF", changed_document(raw, soup))
    assert metrics["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


@pytest.mark.parametrize(
    "change", ["asset", "wrong_currentness", "missing", "extra", "duplicate", "parent", "conflict"]
)
def test_ufpt_liability_split_is_complete_unique_and_matches_parent(change):
    raw = current("UFPT")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    item = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:FinanceLeaseLiabilityCurrent", "contextref": "c-3"},
    )
    row = item.find_parent("tr")
    table = row.find_parent("table")
    if change == "asset":
        row.find("td").string = "Finance right-of-use assets - current"
    elif change == "wrong_currentness":
        row.find("td").string = "Finance lease liabilities - long-term"
    elif change == "missing":
        row.decompose()
    elif change == "extra":
        extra = deepcopy(row)
        extra.find("td").string = "Other lease liabilities - current"
        row.insert_after(extra)
    elif change == "duplicate":
        table.insert_after(deepcopy(table))
    elif change == "parent":
        parent = soup.find(
            "ix:nonfraction", attrs={"name": "ufpt:LeasesLiabilityCurrent", "contextref": "c-3"}
        )
        parent.string = "4,740"
    else:
        conflict = deepcopy(item)
        conflict.string = "15"
        item.insert_after(conflict)
    metrics = result("UFPT", changed_document(raw, soup))
    assert metrics["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


@pytest.mark.parametrize(
    "change",
    [
        "exclusion",
        "currentness",
        "missing",
        "duplicate",
        "subtotal",
        "parent_caption",
        "parent_qname",
        "noncurrent_fact",
        "extra_borrowing",
    ],
)
def test_kr_containment_requires_explicit_full_note_and_all_claims(change):
    raw = current("KR")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    facts = deepcopy(packet("KR")["facts"])
    item = soup.find("ix:nonfraction", attrs={"name": "us-gaap:LongTermDebtCurrent"})
    row = item.find_parent("tr")
    table = row.find_parent("table")
    if change == "exclusion":
        for text in table.find_all(string=lambda t: t and "excluding obligations" in t):
            text.replace_with(text.replace("excluding", "including"))
    elif change == "currentness":
        row.find("td").string = "Less noncurrent portion"
    elif change == "missing":
        row.decompose()
    elif change == "duplicate":
        table.insert_after(deepcopy(table))
    elif change == "subtotal":
        item.string = "1,451"
    elif change in {"parent_caption", "parent_qname"}:
        parent = soup.find(
            "ix:nonfraction", attrs={"name": "kr:LongTermDebtAndFinanceLeaseCurrent"}
        )
        if change == "parent_caption":
            parent.find_parent("tr").find("td").string = "Current debt excluding finance leases"
        else:
            parent["name"] = "kr:OtherDebtCurrent"
    elif change == "noncurrent_fact":
        for entry in facts["facts"]["us-gaap"]["LongTermDebtNoncurrent"]["units"]["USD"]:
            if entry["accn"] == raw.provider_id and entry["end"] == "2026-08-15":
                entry["val"] += 1
    else:
        template = deepcopy(facts["facts"]["us-gaap"]["LongTermDebtCurrent"]["units"]["USD"][-1])
        template.update(accn=raw.provider_id, end="2026-08-15", val=1000000, filed="2026-09-18")
        facts["facts"]["us-gaap"]["CommercialPaper"] = {"units": {"USD": [template]}}
    metrics = result("KR", changed_document(raw, soup), facts)
    assert "debt_total" not in metrics


@pytest.mark.parametrize(
    "text,attrs,expected",
    [
        ("—", {"format": "ixt:fixed-zero", "scale": "3"}, "0"),
        ("0", {"sign": "-", "scale": "3"}, "0"),
        ("12", {"scale": "3"}, "12000"),
        ("12", {"sign": "-"}, "-12"),
        ("(12)", {}, "-12"),
        ("(12", {}, None),
        ("12)", {}, None),
        ("(12)", {"sign": "-"}, None),
        ("(-12)", {}, None),
        ("(+12)", {}, None),
        ("Infinity", {}, None),
        ("NaN", {}, None),
        ("1e999999", {}, None),
        ("—", {}, None),
        ("", {"format": "ixt:fixed-zero"}, None),
    ],
)
def test_shared_number_reader_handles_only_exact_finite_supported_numbers(text, attrs, expected):
    soup = BeautifulSoup(
        '<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" xmlns:ixt="http://www.xbrl.org/inlineXBRL/transformation/2020-02-12"><ix:nonfraction/></html>',
        "lxml",
    )
    item = soup.find("ix:nonfraction")
    item.string = text
    item.attrs.update(attrs)
    actual = inline_primary_number(item)
    assert actual == (Decimal(expected) if expected is not None else None)


@pytest.mark.parametrize(
    "local_namespace",
    ["http://www.xbrl.org/inlineXBRL/transformation/2020-02-12", "urn:unknown-transform"],
)
def test_paginated_balance_join_preserves_nearest_original_namespace(local_namespace):
    from tests.test_current_financial_source_normalization import _packet

    facts, docs, cutoff = _packet("HNI")
    raw = docs[0]
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    item = next(
        tag
        for tag in soup.find_all("ix:nonfraction", attrs={"name": "us-gaap:LongTermDebtCurrent"})
        if tag.get_text(strip=True) == "18.1"
    )
    soup.find("html")["xmlns:local"] = "http://www.xbrl.org/inlineXBRL/transformation/2020-02-12"
    item.find_parent("table")["xmlns:local"] = local_namespace
    item["format"] = "local:num-dot-decimal"
    metrics = normalize_companyfacts(
        facts, cutoff, primary_documents=(changed_document(raw, soup),)
    )
    if local_namespace.startswith("http:"):
        assert metrics["debt_total"]["value"] == "1387300000.0"
    else:
        assert "debt_total" not in metrics


def clone_row(model, payload):
    values = {}
    for column in model.__table__.columns:
        value = payload[column.key]
        if value is not None:
            typ = column.type.python_type
            if typ in (date, datetime):
                value = typ.fromisoformat(value)
            elif typ in (Decimal, UUID):
                value = typ(value)
            elif getattr(column.type, "enum_class", None):
                value = column.type.enum_class(value)
        values[column.key] = value
    return model(**values)


def source_store(session, ticker):
    """Original fixture bytes only; ordinary source readers cannot fall back to native storage."""
    originals = {sha256(raw.raw_bytes).hexdigest(): raw.raw_bytes for raw in documents(ticker)}
    store = MemoryObjectStore()
    for document in session.scalars(
        select(models.Document).where(models.Document.sha256.in_(originals))
    ):
        store.objects[document.object_key] = originals[document.sha256]
    return store


@pytest.mark.parametrize("ticker", EXPECTED)
def test_original_sources_reach_actual_capital_and_ordinary_readers(ticker):
    data = json.loads(gzip.decompress((FIXTURES / "native-inputs.json.gz").read_bytes()))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for model_name, rows in data["rows"].items():
            for row in rows:
                db.add(clone_row(getattr(models, model_name), row))
        db.commit()
        db.expire_all()
        ids = data["cases"][ticker]
        security = db.get(models.Security, UUID(ids["security_id"]))
        original = db.get(models.FundamentalSnapshot, UUID(ids["fundamental_id"]))
        original_metrics = deepcopy(original.metrics)
        old_capital = db.get(models.CapitalStructureSnapshot, UUID(ids["capital_id"]))
        old_debt = old_capital.debt
        candidate = db.get(models.Candidate, UUID(ids["candidate_ids"][0]))
        facts = packet(ticker)
        fresh = persist_fundamentals(
            db,
            security,
            facts["facts"],
            CUTOFF,
            raw_object_key=facts["companyfacts_key"],
            filing_evidence_manifest=original.metrics.get("sec_filing_evidence_manifest"),
            share_actions_coverage=original.metrics.get("share_actions_coverage"),
            primary_filing_documents=documents(ticker),
        )
        capital = build_capital_structure(db, security, fresh, CUTOFF)
        db.flush()
        assert capital is not None
        assert capital.id != old_capital.id
        assert capital.debt == Decimal(EXPECTED[ticker])
        assert capital_inputs_are_compatible(capital, fresh)
        assert build_capital_structure(db, security, fresh, CUTOFF).id == capital.id
        store = source_store(db, ticker)
        try:
            event_underwritten_research_assumptions(db, candidate, security, object_store=store)
        except ResearchReadinessError as error:
            assert "incompatible_capital" not in str(error)
        reasons = []
        try:
            finding = build_reverse_expectations_finding(
                db, security, CUTOFF, unavailable_input_reasons=reasons, object_store=store
            )
        except ReverseDCFOutOfBoundsError:
            # The actual UFPT price requires growth outside the unchanged model bounds.
            assert ticker == "UFPT"
            finding = None
        assert "capital_source_lineage_unreconciled" not in reasons
        if finding is not None:
            assert (
                finding.preliminary_valuation.get("status")
                != "blocked_unreconciled_finance_lease_claims"
            )
        assert original.metrics == original_metrics
        assert old_capital.debt == old_debt
        db.rollback()
    engine.dispose()
