"""Authentic current-liability subtotal cannot become a second borrowing/claim."""

import gzip
import json
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from functools import lru_cache, partial
from hashlib import sha256
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.liabilities import (
    _primary_liability_rows,
    primary_liability_subtotal_review_required,
)
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.inline_xbrl import inline_primary_values, primary_contexts_and_units

FIXTURE = Path(__file__).parent / "fixtures/current_capital_reconciliation/INTU.json.gz"


@lru_cache
def packet():
    return json.loads(gzip.decompress(FIXTURE.read_bytes()))


def original():
    data = dict(packet()["documents"][0])
    body = data.pop("raw_text").encode()
    assert sha256(body).hexdigest() == data.pop("raw_sha256")
    return RawDocument.model_validate(data | {"raw_bytes": body})


def read_statement(soup):
    contexts, units = primary_contexts_and_units(soup)
    read = partial(
        inline_primary_values,
        period_end="2026-07-31",
        issuer_cik="0000896878",
        contexts=contexts,
        units=units,
        require_aggregate_context=True,
    )
    return _primary_liability_rows(soup, read)


def test_authentic_subtotal_retains_all_leaf_liabilities_once():
    soup = BeautifulSoup(original().raw_bytes, "lxml")
    try:
        statement = read_statement(soup)
        assert statement is not None
        _, rows, total = statement
        assert total == Decimal("17794000000")
        values = {concept: value for _, concept, value in rows}
        assert "intu:CurrentLiabilitiesBeforeCustomerFundDeposits" not in values
        assert values["intu:FundsPayableAndAmountsDueToCustomers"] == Decimal("5038000000")
        assert values["LongTermDebtCurrent"] == Decimal("1249000000")
        assert values["LongTermDebtNoncurrent"] == Decimal("6420000000")
        assert sum(values.values()) == total
    finally:
        soup.decompose()


def test_authentic_normalizer_recovers_classified_current_and_noncurrent_debt():
    metrics = normalize_companyfacts(
        packet()["facts"],
        datetime.fromisoformat(packet()["cutoff"]),
        primary_documents=(original(),),
    )
    debt = metrics["debt_total"]
    assert debt["primary_reconciliation"]["total_carrying_debt"] == "7669000000"
    assert debt["primary_reconciliation"]["total_liabilities"] == "17794000000"
    assert debt["primary_reconciliation"]["raw_sha256"] == packet()["documents"][0]["raw_sha256"]
    assert metrics["cash"]["value"] == "4705000000"
    receipt = metrics["primary_liability_statement_interpretation"]
    assert receipt["contract"] == "sec-current-liability-subtotal.v1"
    assert receipt["subtotals"][0]["subtotal_value"] == "5125000000"
    assert receipt["subtotals"][0]["following_liabilities"] == "5038000000"
    assert (
        receipt["primary_reconciliation"]["raw_sha256"]
        == debt["primary_reconciliation"]["raw_sha256"]
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "subtotal",
        "leaf",
        "current_total",
        "full_total",
        "duplicate",
        "unknown_label",
        "wrong_period",
        "wrong_unit",
        "hidden",
        "unbound_numeric",
        "signed_leaf",
        "unbound_subtotal_cell",
        "unbound_leaf_cell",
    ],
)
def test_subtotal_requires_complete_visible_same_scope_crossfoots(mutation):
    soup = BeautifulSoup(original().raw_bytes, "lxml")
    try:
        tag = soup.find(
            "ix:nonfraction", attrs={"name": "intu:CurrentLiabilitiesBeforeCustomerFundDeposits"}
        )
        assert tag is not None
        # The first source occurrence is current, corroborated by its explicit context.
        context = tag["contextref"]
        row = tag.find_parent("tr")
        assert row is not None
        if mutation in {"subtotal", "leaf", "current_total", "full_total", "signed_leaf"}:
            name = {
                "subtotal": "intu:CurrentLiabilitiesBeforeCustomerFundDeposits",
                "leaf": "us-gaap:AccountsPayableCurrent",
                "current_total": "us-gaap:LiabilitiesCurrent",
                "full_total": "us-gaap:Liabilities",
                "signed_leaf": "us-gaap:AccountsPayableCurrent",
            }[mutation]
            item = soup.find("ix:nonfraction", attrs={"name": name, "contextref": context})
            assert item is not None
            if mutation == "signed_leaf":
                item["sign"] = "-"
            else:
                item.string = "9,999"
        elif mutation == "duplicate":
            row.insert_after(BeautifulSoup(str(row), "lxml").find("tr"))
        elif mutation == "unknown_label":
            label = row.find("td")
            assert label is not None
            label.string = "Unclassified current obligation"
        elif mutation == "wrong_period":
            tag["contextref"] = "missing-context"
        elif mutation == "wrong_unit":
            tag["unitref"] = "missing-unit"
        elif mutation == "hidden":
            row["style"] = "display:none"
        elif mutation.startswith("unbound_") and mutation.endswith("_cell"):
            item = (
                tag
                if mutation == "unbound_subtotal_cell"
                else soup.find(
                    "ix:nonfraction",
                    attrs={"name": "us-gaap:AccountsPayableCurrent", "contextref": context},
                )
            )
            item.insert_after(" 999 ")
        elif mutation == "unbound_numeric":
            row.insert_before(
                BeautifulSoup(
                    "<table><tr><td>Unclassified obligation</td><td>25</td></tr></table>", "lxml"
                ).find("tr")
            )
        assert read_statement(soup) is None
    finally:
        soup.decompose()


@lru_cache
def normalized():
    return normalize_companyfacts(
        packet()["facts"],
        datetime.fromisoformat(packet()["cutoff"]),
        primary_documents=(original(),),
    )


def test_ordinary_writer_creates_compatible_capital_and_retains_customer_claim(session):
    from sqlalchemy import select

    from quant_research.db.models import Security
    from quant_research.services.fundamentals import (
        build_capital_structure,
        capital_inputs_are_compatible,
        persist_fundamentals,
    )
    from tests.share_basis_support import share_basis_metrics

    security = session.scalar(select(Security))
    cutoff = datetime.fromisoformat(packet()["cutoff"])
    security.ticker, security.cik = "INTU", "0000896878"
    security.eligibility_price = Decimal("305.99")
    security.eligibility_price_as_of = cutoff
    action = share_basis_metrics(cutoff)["share_actions_coverage"]
    fund = persist_fundamentals(
        session,
        security,
        packet()["facts"],
        cutoff,
        primary_filing_documents=(original(),),
        share_actions_coverage=action,
    )
    capital = build_capital_structure(session, security, fund, cutoff)
    assert capital is not None and capital_inputs_are_compatible(capital, fund)
    assert capital.debt == Decimal("7669000000")
    assert capital.cash == Decimal("4705000000")
    assert capital.current_shares == Decimal("267236000")
    rows = fund.metrics["primary_liability_statement_interpretation"]["liability_rows"]
    assert (
        next(row for row in rows if row["concept"] == "intu:FundsPayableAndAmountsDueToCustomers")[
            "value"
        ]
        == "5038000000"
    )
    # Capital writer proof does not confer completeness on the controlled source inventory.
    assert "sec_filing_evidence_manifest" not in fund.metrics


@pytest.mark.parametrize(
    "scope",
    [
        "legacy_missing",
        "new_receipt",
        "existing_debt",
        "different_period",
        "different_issuer",
        "future_source",
        "unsupported_source",
    ],
)
def test_only_authenticated_new_subtotal_shape_reopens_legacy_missing_debt(scope):
    from datetime import timedelta

    metrics = deepcopy(normalized())
    metrics.pop("debt_total")
    if scope != "new_receipt":
        metrics.pop("primary_liability_statement_interpretation")
    raw, facts = original(), packet()["facts"]
    cutoff = datetime.fromisoformat(packet()["cutoff"])
    if scope == "existing_debt":
        metrics["debt_total"] = normalized()["debt_total"]
    elif scope == "different_period":
        metrics["cash"]["end"] = "2026-01-31"
    elif scope == "different_issuer":
        facts = facts | {"cik": "0000000001"}
    elif scope == "future_source":
        cutoff = raw.published_at - timedelta(seconds=1)
    elif scope == "unsupported_source":
        raw = raw.model_copy(
            update={
                "raw_bytes": raw.raw_bytes.replace(
                    b"CurrentLiabilitiesBefore", b"UnclassifiedLiabilitiesBefore"
                )
            }
        )
    assert primary_liability_subtotal_review_required(facts, metrics, raw, cutoff) is (
        scope == "legacy_missing"
    )


@pytest.mark.parametrize(
    "change", ["none", "missing", "subtotal", "claim", "source_hash", "period", "duplicate"]
)
def test_current_capital_readback_reproduces_complete_subtotal_receipt(change):
    from types import SimpleNamespace

    from quant_research.services.sec_evidence_resolution import (
        _authenticate_current_capital,
        _current_capital_inventory,
    )

    metrics = deepcopy(normalized())
    declared = metrics["primary_liability_statement_interpretation"]
    if change == "missing":
        metrics.pop("primary_liability_statement_interpretation")
    elif change == "subtotal":
        declared["subtotals"][0]["subtotal_value"] = "1"
    elif change == "claim":
        declared["liability_rows"] = [
            row
            for row in declared["liability_rows"]
            if row["concept"] != "intu:FundsPayableAndAmountsDueToCustomers"
        ]
    elif change == "source_hash":
        declared["primary_reconciliation"]["raw_sha256"] = "f" * 64
    elif change == "period":
        declared["period_end"] = "2025-07-31"
    elif change == "duplicate":
        declared["liability_rows"].append(deepcopy(declared["liability_rows"][0]))
    raw = original()
    document = SimpleNamespace(
        provider_id=raw.provider_id,
        canonical_url=str(raw.canonical_url),
        published_at=raw.published_at,
        sha256=sha256(raw.raw_bytes).hexdigest(),
    )
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        cutoff = datetime.fromisoformat(packet()["cutoff"])
        if change != "none":
            with pytest.raises(ValueError, match="subtotal interpretation does not reproduce"):
                _current_capital_inventory(soup, document, metrics, "0000896878", cutoff)
        else:
            inventory = _current_capital_inventory(soup, document, metrics, "0000896878", cutoff)
            _authenticate_current_capital(metrics, [inventory], "0000896878", cutoff)
    finally:
        soup.decompose()
