"""Authentic failed-sale financing: carrying debt, source incidence and ordinary callers."""

import gzip
import json
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from quant_research.db import models
from quant_research.db.session import Base
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.services.event_underwriting import event_underwritten_research_assumptions
from quant_research.services.fundamentals import (
    build_capital_structure,
    capital_inputs_are_compatible,
    persist_fundamentals,
)
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding
from tests.test_capital_balance_sheet_reconciliation import (
    CUTOFF,
    FIXTURES,
    changed_document,
    clone_row,
    documents,
    packet,
    source_store,
)

ACCESSION = "0001193125-26-337926"
EXPECTED = Decimal("66065000")


def current():
    return next(doc for doc in documents("PRDO") if doc.provider_id == ACCESSION)


def result(raw=None):
    return normalize_companyfacts(
        packet("PRDO")["facts"],
        CUTOFF,
        primary_documents=tuple(
            raw if raw is not None and doc.provider_id == ACCESSION else doc
            for doc in documents("PRDO")
        ),
    )


def item(soup, suffix):
    return next(
        tag
        for tag in soup.find_all("ix:nonfraction")
        if str(tag.get("name", "")).endswith(":" + suffix)
    )


def test_original_full_source_proves_complete_carrying_claim_once():
    metrics = result()
    debt = metrics["debt_total"]
    assert Decimal(debt["value"]) == EXPECTED
    assert debt["debt_basis"] == "carrying"
    assert set(debt["components"]) == {
        "FinanceLeaseLiabilityCurrent",
        "FinanceLeaseLiabilityNoncurrent",
        "prdo:SaleLeaseBackFinancing",
    }
    proof = debt["primary_reconciliation"]
    assert proof["raw_sha256"] == sha256(current().raw_bytes).hexdigest()
    assert proof["total_liabilities"] == "301082000"
    assert proof["principal_components"] == {}
    (note,) = proof["reconciled_note_components"]
    assert note["value"] == "57178000"
    values = [Decimal(row["cash_value"]) for row in note["schedule"]]
    assert sum(values[:6]) == values[6] == Decimal("151546000")
    assert values[6] + values[7] == values[8] == Decimal("43396000")
    assert values[8] + values[9] == values[10] == Decimal("57178000")
    assert metrics["finance_lease_claim_coverage"]["status"] == "included_in_debt"


def test_reparsed_source_noop_preserves_supported_claim():
    raw = current()
    assert (
        Decimal(
            result(changed_document(raw, BeautifulSoup(raw.raw_bytes, "lxml")))["debt_total"][
                "value"
            ]
        )
        == EXPECTED
    )


@pytest.mark.parametrize(
    "change",
    [
        "missing_bucket",
        "duplicate_bucket",
        "reordered_buckets",
        "unknown_bucket",
        "untagged_bucket",
        "changed_maturity",
        "wrong_interest_direction",
        "changed_interest",
        "changed_present_value",
        "missing_residual",
        "changed_residual",
        "changed_total",
        "duplicate_note",
        "conflicting_total",
        "operating_lease",
        "successful_sale",
        "negated_financing",
        "conditional_financing",
        "contradictory_financing",
        "asset_instead",
        "already_in_parent",
        "separate_containment_contradiction",
        "prior_context",
        "dimensioned",
        "issuer",
        "wrong_date_caption",
        "missing_footer",
        "foreign_currency",
        "divided_unit",
        "unknown_unit_namespace",
        "unknown_transform",
        "transform_namespace",
        "nil",
        "nil_namespace",
        "sign",
        "scale",
        "custom_namespace",
        "balance_namespace",
        "balance_display_sign",
        "missing_custom_namespace",
    ],
)
def test_disclosed_financing_with_broken_source_proof_never_certifies_partial_debt(change):
    raw = current()
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    total = item(soup, "FailedSaleLeasebackLiability")
    table = total.find_parent("table")
    rows = [r for r in table.find_all("tr") if r.find("ix:nonfraction")]
    first = rows[0].find("ix:nonfraction")
    narrative = next(
        p
        for p in soup.find_all("p")
        if "A financing obligation liability was recognized" in p.get_text()
    )
    if change == "missing_bucket":
        rows[0].decompose()
    elif change == "duplicate_bucket":
        rows[0].insert_after(deepcopy(rows[0]))
    elif change == "reordered_buckets":
        rows[1].insert_after(rows[0].extract())
    elif change == "unknown_bucket":
        first["name"] = "prdo:UnknownMaturity"
    elif change == "untagged_bucket":
        extra = deepcopy(rows[0])
        extra.find("ix:nonfraction").unwrap()
        table.append(extra)
    elif change in {
        "changed_maturity",
        "changed_interest",
        "changed_present_value",
        "changed_residual",
        "changed_total",
    }:
        index = {
            "changed_maturity": 0,
            "changed_interest": 7,
            "changed_present_value": 8,
            "changed_residual": 9,
            "changed_total": 10,
        }[change]
        rows[index].find("ix:nonfraction").string = "1"
    elif change == "wrong_interest_direction":
        rows[7].replace_with(
            BeautifulSoup(str(rows[7]).replace("(", "").replace(")", ""), "lxml").find("tr")
        )
    elif change == "missing_residual":
        rows[9].decompose()
    elif change == "duplicate_note":
        table.insert_after(deepcopy(table))
    elif change == "conflicting_total":
        copy = deepcopy(total)
        copy.string = "1"
        soup.find("body").append(copy)
    elif change in {
        "operating_lease",
        "successful_sale",
        "negated_financing",
        "conditional_financing",
        "contradictory_financing",
    }:
        text = " ".join(narrative.stripped_strings)
        if change == "operating_lease":
            text = text.replace("failed sale leaseback", "operating lease")
        elif change == "successful_sale":
            text = text.replace("failed sale leaseback", "successful sale leaseback")
        elif change == "negated_financing":
            text = text.replace("liability was recognized", "liability was not recognized")
        elif change == "conditional_financing":
            text = "If the transaction fails, " + text
        else:
            text += " This obligation is already included in finance leases."
        narrative.clear()
        narrative.append(text)
    elif change in {"asset_instead", "already_in_parent"}:
        parent = item(soup, "SaleLeaseBackFinancing").find_parent("tr")
        parent.find("td").clear()
        parent.find("td").append(
            "Right of use asset"
            if change == "asset_instead"
            else "Borrowings including sale leaseback financing"
        )
    elif change == "separate_containment_contradiction":
        paragraph = soup.new_tag("p")
        paragraph.string = (
            "The failed sale leaseback liability is included in finance lease liabilities."
        )
        soup.find("body").append(paragraph)
    elif change in {"prior_context", "dimensioned", "issuer"}:
        if change == "prior_context":
            first["contextref"] = "C_e6805113-c81f-4916-b1e0-af22627530bf"
        else:
            context = deepcopy(soup.find("xbrli:context", attrs={"id": first["contextref"]}))
            context["id"] = "adverse-context"
            if change == "dimensioned":
                context.find("xbrli:entity").append(soup.new_tag("xbrli:segment"))
            else:
                context.find("xbrli:identifier").string = "9999999999"
            soup.find("body").append(context)
            first["contextref"] = "adverse-context"
    elif change == "wrong_date_caption":
        p = next(
            p
            for p in table.find_all_previous("p", limit=6)
            if "Future minimum lease payments" in p.get_text()
        )
        p.clear()
        p.append(
            "Future minimum lease payments for failed sale-leaseback financing transactions "
            "as of June 30, 2025 are as follows:"
        )
    elif change == "missing_footer":
        for text in table.parent.find_all(
            string=lambda s: s and "Liabilities remaining for the year ending" in s
        ):
            text.replace_with("Unspecified period")
    elif change in {"foreign_currency", "divided_unit", "unknown_unit_namespace"}:
        unit = deepcopy(soup.find("xbrli:unit", attrs={"id": "U_USD"}))
        unit["id"] = "adverse-unit"
        if change == "foreign_currency":
            unit.find("xbrli:measure").string = "iso4217:EUR"
        elif change == "unknown_unit_namespace":
            unit["xmlns:iso4217"] = "urn:unknown"
        else:
            unit.clear()
            unit.append(soup.new_tag("xbrli:divide"))
        soup.find("body").append(unit)
        first["unitref"] = "adverse-unit"
    elif change == "unknown_transform":
        first["format"] = "ixt:unknown-number"
    elif change == "transform_namespace":
        first["xmlns:ixt"] = "urn:unknown"
    elif change == "nil":
        first["xsi:nil"] = "true"
    elif change == "nil_namespace":
        first["xsi:nil"] = "false"
        first["xmlns:xsi"] = "urn:unknown"
    elif change == "sign":
        first["sign"] = "-"
    elif change == "scale":
        first["scale"] = "999"
    elif change == "custom_namespace":
        first["xmlns:prdo"] = "urn:unknown"
    elif change == "balance_namespace":
        item(soup, "SaleLeaseBackFinancing")["xmlns:prdo"] = "urn:unknown"
    elif change == "balance_display_sign":
        cell = item(soup, "SaleLeaseBackFinancing").find_parent("td")
        cell.insert(0, "(")
        cell.append(")")
    elif change == "missing_custom_namespace":
        del soup.find("html")["xmlns:prdo"]
    else:
        raise AssertionError(change)
    metrics = result(changed_document(raw, soup))
    assert "debt_total" not in metrics
    assert (
        metrics["debt_balance_sheet_coverage"]["reason"]
        == "failed_sale_financing_reconciliation_required"
    )
    assert metrics["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


@pytest.mark.parametrize("change", ["hash", "clock", "future"])
def test_failed_sale_does_not_use_unauthenticated_primary_source(change):
    raw = current()
    if change == "hash":
        raw = raw.model_copy(update={"raw_bytes": raw.raw_bytes + b"<!--changed-->"})
    elif change == "clock":
        raw = raw.model_copy(
            update={
                "provider_metadata": raw.provider_metadata
                | {"header_accepted_at": "2026-01-01T00:00:00+00:00"}
            }
        )
    else:
        raw = raw.model_copy(update={"published_at": CUTOFF.replace(year=2030)})
    metrics = result(raw)
    assert Decimal(metrics.get("debt_total", {}).get("value", "0")) != EXPECTED
    assert metrics["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


@pytest.mark.parametrize("missing_financing_note", [False, True])
def test_full_source_to_persist_capital_and_ordinary_callers(missing_financing_note):
    data = json.loads(gzip.decompress((FIXTURES / "native-inputs.json.gz").read_bytes()))
    manifest = json.loads(gzip.decompress((FIXTURES / "PRDO-native-manifest.json.gz").read_bytes()))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for source in (data, manifest):
            for model_name, rows in source["rows"].items():
                model = getattr(models, model_name)
                for row in rows:
                    if source is data or db.get(model, UUID(row["id"])) is None:
                        db.add(clone_row(model, row))
        db.commit()
        db.expire_all()
        ids = data["cases"]["PRDO"]
        security = db.get(models.Security, UUID(ids["security_id"]))
        original = db.get(models.FundamentalSnapshot, UUID(ids["fundamental_id"]))
        original_metrics = deepcopy(original.metrics)
        old_capital = db.get(models.CapitalStructureSnapshot, UUID(ids["capital_id"]))
        old_debt = old_capital.debt
        candidate = db.get(models.Candidate, UUID(ids["candidate_ids"][0]))
        docs = documents("PRDO")
        if missing_financing_note:
            raw = current()
            soup = BeautifulSoup(raw.raw_bytes, "lxml")
            item(soup, "FailedSaleLeasebackLiability").find_parent("table").decompose()
            docs = tuple(
                changed_document(raw, soup) if doc.provider_id == ACCESSION else doc for doc in docs
            )
        fresh = persist_fundamentals(
            db,
            security,
            packet("PRDO")["facts"],
            CUTOFF,
            raw_object_key=packet("PRDO")["companyfacts_key"],
            filing_evidence_manifest=original.metrics["sec_filing_evidence_manifest"],
            share_actions_coverage=original.metrics.get("share_actions_coverage"),
            primary_filing_documents=docs,
        )
        capital = build_capital_structure(db, security, fresh, CUTOFF)
        db.flush()
        if missing_financing_note:
            assert capital is None
            assert "debt_total" not in fresh.metrics
            assert not capital_inputs_are_compatible(old_capital, fresh)
        else:
            assert capital is not None
            assert capital.id != old_capital.id
            assert capital.debt == EXPECTED
            assert fresh.metrics["debt_total"]["debt_basis"] == "carrying"
            assert capital_inputs_are_compatible(capital, fresh)
            assert not capital_inputs_are_compatible(old_capital, fresh)
            assert build_capital_structure(db, security, fresh, CUTOFF).id == capital.id
            store = source_store(db, "PRDO")
            with pytest.raises(ResearchReadinessError) as error:
                event_underwritten_research_assumptions(db, candidate, security, object_store=store)
            # The captured candidate still carries the old restructuring route;
            # taxonomy repair is separate from this source/capital contract.
            assert "incompatible_capital" not in str(error.value)
            reasons = []
            finding = build_reverse_expectations_finding(
                db, security, CUTOFF, unavailable_input_reasons=reasons, object_store=store
            )
            assert "capital_source_lineage_unreconciled" not in reasons
            assert finding is not None
            # PRDO tags no paid interest; its consolidated US-GAAP OCF retains
            # it, so the bridge takes a recorded zero add-back instead of holding.
            preliminary = finding.preliminary_valuation
            assert preliminary["untagged_cash_interest"] == "assumed_zero_add_back"
            assert preliminary["after_tax_interest_added_back"] == "0"
            assert preliminary["debt"] == str(EXPECTED)
            assert not reasons
        assert original.metrics == original_metrics
        assert old_capital.debt == old_debt == Decimal("8887000")
        db.rollback()
    engine.dispose()
