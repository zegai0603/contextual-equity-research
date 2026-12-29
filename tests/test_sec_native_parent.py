"""Authentic SEC-native statements; no production authority or financial seeding."""

import base64
import gzip
import json
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.sec_native_parent import (
    capital_statement,
    financial_exhibit,
    parent_statement,
)
from tests.helpers.historical_inputs import valuation_inputs

CUTOFF = datetime(2026, 10, 13, 22, tzinfo=UTC)
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


@lru_cache(maxsize=2)
def fixture(ticker):
    path = Path(__file__).parent / "fixtures/sec_native_parent" / f"{ticker}.json.gz"
    return json.loads(gzip.decompress(path.read_bytes()))


def original(ticker, name):
    row = fixture(ticker)[name]
    body = gzip.decompress(base64.b64decode(row["original_gzip_base64"]))
    assert sha256(body).hexdigest() == row["raw_sha256"]
    return RawDocument.model_validate(row["raw_document"] | {"raw_bytes": body})


def financial_body(ticker, period):
    primary = original(ticker, period + "_primary")
    if ticker == "WPP" and period == "annual":
        return primary.raw_bytes
    return financial_exhibit(
        primary, original(ticker, period + "_complete"), fixture(ticker)["issuer_cik"], CUTOFF
    )[0]


@pytest.mark.parametrize("ticker,expected", [("WPP", "-240000000"), ("PBA", "1652000000")])
def test_authentic_reported_common_bridge(ticker, expected):
    currency = "GBP" if ticker == "WPP" else "CAD"
    annual = BeautifulSoup(financial_body(ticker, "annual"), "lxml")
    interim = BeautifulSoup(financial_body(ticker, "interim"), "lxml")
    try:
        periods = (
            parent_statement(annual, currency, annual=True)["periods"]
            + parent_statement(interim, currency, annual=False)["periods"]
        )
        key = "parent" if ticker == "WPP" else "common"
        assert sum(
            Decimal(period["values"][key]) * sign
            for period, sign in zip(periods, (1, 1, -1), strict=True)
        ) == Decimal(expected)
        if ticker == "PBA":
            assert [p["values"]["preferred_and_tax"] for p in periods] == [
                "144000000",
                "64000000",
                "75000000",
            ]
    finally:
        annual.decompose()
        interim.decompose()


@pytest.mark.parametrize(
    "ticker,debt,lease", [("WPP", "5345000000", "1837000000"), ("PBA", "13213000000", "594000000")]
)
def test_authentic_capital_includes_overdraft_and_hybrid(ticker, debt, lease):
    soup = BeautifulSoup(financial_body(ticker, "interim"), "lxml")
    try:
        capital = capital_statement(soup, "GBP" if ticker == "WPP" else "CAD", "2026-06-30")[
            "values"
        ]
        assert capital["debt_total"] == debt
        assert Decimal(capital["lease_current"]) + Decimal(capital["lease_noncurrent"]) == Decimal(
            lease
        )
    finally:
        soup.decompose()


@pytest.mark.parametrize("damage", [None, "maturity_order", "balanced_category_mutation"])
def test_commitment_ledger_preserves_maturity_order_and_complete_category_crossfoot(damage):
    from quant_research.processing.sec_native_parent import _funding, _table

    soup = BeautifulSoup(financial_body("PBA", "interim"), "lxml")
    try:
        table = _table(soup, ("Payments Due By Period", "Construction commitments"))
        if damage == "maturity_order":
            for node in table.find_all(string=True):
                if str(node) == "Less than 1 year":
                    node.replace_with("After 5 years")
                elif str(node) == "After 5 years":
                    node.replace_with("Less than 1 year")
        elif damage == "balanced_category_mutation":
            for old, new in (("19,835", "19,836"), ("1,841", "1,842")):
                node = next(n for n in table.find_all(string=True) if str(n).strip() == old)
                node.replace_with(new)
        if damage:
            with pytest.raises(ValueError, match="commitment"):
                _funding(soup, "CAD", "2026-06-30")
        else:
            ledger = _funding(soup, "CAD", "2026-06-30")
            assert ledger["status"] == "required"
            assert ledger["reported_obligations"][-1]["values"] == [
                "33308",
                "2396",
                "3867",
                "4791",
                "22254",
            ]
    finally:
        soup.decompose()


@pytest.mark.parametrize("ticker", ["WPP", "PBA"])
@pytest.mark.parametrize("damage", ["currency", "period", "extra_amount", "hidden", "extra_row"])
def test_statement_scope_refuses_ambiguous_source(ticker, damage):
    soup = BeautifulSoup(financial_body(ticker, "interim"), "lxml")
    currency = "GBP" if ticker == "WPP" else "CAD"
    from quant_research.processing.sec_native_parent import _table

    table = _table(
        soup,
        ("Costs of services", "Equity holders of the parent")
        if ticker == "WPP"
        else (
            "Cost of sales",
            "Earnings attributable to common shareholders, net of preferred share dividends",
        ),
    )
    try:
        if damage in {"currency", "period"}:
            needle = "£m" if ticker == "WPP" else "($ millions, except per share amounts)"
            if damage == "period":
                needle = "2026"
            node = next(n for n in table.find_all(string=True) if needle in n)
            node.replace_with(
                str(node).replace(needle, "USD" if damage == "currency" else "2024", 1)
            )
        else:
            row = next(
                r for r in table.find_all("tr") if r.get_text(" ", strip=True).startswith("Revenue")
            )
            if damage == "hidden":
                row["style"] = "display:none"
            elif damage == "extra_amount":
                cell = next(
                    c
                    for c in row.find_all("td")
                    if "6,373" in c.get_text() or "4,258" in c.get_text()
                )
                cell.append(" 999 ")
            else:
                new = soup.new_tag("tr")
                for value in ["Unbound income", *(["1"] * (2 if ticker == "WPP" else 4))]:
                    cell = soup.new_tag("td")
                    cell.string = value
                    new.append(cell)
                row.insert_after(new)
        with pytest.raises(ValueError):
            parent_statement(soup, currency, annual=False)
    finally:
        soup.decompose()


@pytest.mark.parametrize("ticker", ["WPP", "PBA"])
@pytest.mark.parametrize(
    "damage", ["issuer", "future", "primary_body", "part_type", "duplicate_part"]
)
def test_linked_original_requires_exact_source_relationship(ticker, damage):
    primary = original(ticker, "interim_primary")
    complete = original(ticker, "interim_complete")
    issuer = fixture(ticker)["issuer_cik"]
    if damage == "issuer":
        issuer = "0000000001"
    elif damage == "future":
        primary = primary.model_copy(update={"retrieved_at": datetime(2027, 1, 1, tzinfo=UTC)})
    elif damage == "primary_body":
        primary = primary.model_copy(
            update={"raw_bytes": primary.raw_bytes.replace(b"Copyright", b"Copywrong", 1)}
        )
    elif damage == "part_type":
        complete = complete.model_copy(
            update={
                "raw_bytes": complete.raw_bytes.replace(b"<TYPE>EX-2", b"<TYPE>EX-3", 1)
                if ticker == "WPP"
                else complete.raw_bytes.replace(b"<TYPE>EX-99.1", b"<TYPE>EX-99.9", 1)
            }
        )
    else:
        from quant_research.processing.normalize import sec_submission_documents

        part = next(sec_submission_documents(complete.raw_bytes))
        complete = complete.model_copy(
            update={
                "raw_bytes": complete.raw_bytes + complete.raw_bytes[slice(*part.document_span)]
            }
        )
    with pytest.raises(ValueError):
        financial_exhibit(primary, complete, issuer, CUTOFF)


def producer(ticker):
    from quant_research.processing.sec_native_parent import sec_native_parent_metrics
    from tests.test_issuer_financial_sources import originals

    fx = originals()[-1]
    fx = fx.model_copy(
        update={
            "provider_metadata": fx.provider_metadata
            | {"supplementary_document_id": "test-fx-original"}
        }
    )

    return sec_native_parent_metrics(
        fixture(ticker)["issuer_cik"],
        CUTOFF,
        [original(ticker, p + "_primary") for p in ("annual", "interim")],
        [fx]
        + [
            original(ticker, p + "_complete")
            for p in ("annual", "interim")
            if p + "_complete" in fixture(ticker)
        ],
    )


@pytest.mark.parametrize("position", ["before_text", "after_text"])
def test_primary_delivery_envelope_consumes_all_visible_material(position):
    primary = original("PBA", "interim_primary")
    marker = b"<TEXT>" if position == "before_text" else b"</TEXT>"
    replacement = (
        b"<p>Unbound visible assertion</p>" + marker
        if position == "before_text"
        else marker + b"<p>Unbound visible assertion</p>"
    )
    changed = primary.raw_bytes.replace(marker, replacement, 1)
    assert changed != primary.raw_bytes
    with pytest.raises(ValueError, match="primary document envelope"):
        financial_exhibit(
            primary.model_copy(update={"raw_bytes": changed}),
            original("PBA", "interim_complete"),
            fixture("PBA")["issuer_cik"],
            CUTOFF,
        )


@pytest.mark.parametrize("ticker", ["WPP", "PBA"])
def test_complete_source_forecast_capital_listing_and_hold(ticker):
    metrics = producer(ticker)
    coverage = metrics["parent_common_earnings"]
    assert metrics["ifrs_funding_review"]["status"] == "required"
    if ticker == "WPP":
        assert coverage["status"] == "unsupported"
        assert coverage["reason"] == "nonpositive_normalized_common_earnings"
        assert coverage["reported_common_rolling"] == "-240000000"
        assert metrics["depositary_receipt"]["ordinary_per_ads"] == "5"
        assert metrics["current_shares"]["value"] == "1078802358"
        assert metrics["equity_currency_translation"]["source_currency"] == "GBP"
    else:
        bridge = coverage["model"]["earnings_bridge"]
        assert bridge["starting_metric"]["value"] == "1652000000"
        assert bridge["output_metric"]["value"] == "1104000000"
        assert bridge["output_metric"]["status"] == "assumed"
        assert [r["value"] for r in coverage["forecast_reserves"]] == [
            "251000000",
            "114000000",
            "25000000",
            "11000000",
            "7000000",
            "130000000",
            "4000000",
            "1000000",
            "5000000",
        ]
        assert metrics["share_count_quality"]["status"] == "ok"
        assert metrics["current_shares"]["value"] == "581556000"
        assert metrics["current_shares"]["status"] == "assumed"
        assert "depositary_receipt" not in metrics
        assert metrics["listed_security_source"]["security_type"] == "common_stock"
        assert metrics["equity_currency_translation"]["source_currency"] == "CAD"


@pytest.mark.parametrize(
    "damage",
    [
        "context_entity",
        "context_period",
        "context_duplicate",
        "unit",
        "namespace",
        "exhibit_shadow",
    ],
)
def test_primary_resources_cannot_change_linked_numeric_authority(damage):
    from quant_research.processing.sec_native_parent import native_parent_sources

    ticker = "WPP"
    primary = original(ticker, "interim_primary")
    complete = original(ticker, "interim_complete")
    soup = BeautifulSoup(primary.raw_bytes, "lxml")
    context = soup.find("xbrli:context", id="c-1")
    if damage == "context_entity":
        context.find("xbrli:identifier").string = "0000000001"
    elif damage == "context_period":
        context.find("xbrli:startdate").string = "2026-02-01"
    elif damage == "context_duplicate":
        context.insert_after(BeautifulSoup(str(context), "lxml").find("xbrli:context"))
    elif damage == "unit":
        soup.find("xbrli:unit", id="gbp").find("xbrli:measure").string = "iso4217:USD"
    elif damage == "namespace":
        soup.find("html")["xmlns:xbrli"] = "https://wrong.example/instance"
    if damage == "exhibit_shadow":
        body = complete.raw_bytes.replace(b"<XBRL>\n", b"<XBRL>\n" + str(context).encode(), 1)
        complete = complete.model_copy(update={"raw_bytes": body})
    else:
        # Replace resources in both authenticated primary delivery roles, preserving linkage.
        if damage == "context_duplicate":
            old = primary.raw_bytes
            marker = b'<xbrli:context id="c-1">'
            start = old.index(marker)
            end = old.index(b"</xbrli:context>", start) + len(b"</xbrli:context>")
            changed = old[:end] + old[start:end] + old[end:]
        elif damage in {"context_entity", "context_period"}:
            old = primary.raw_bytes
            start = old.index(b'<xbrli:context id="c-1">')
            end = old.index(b"</xbrli:context>", start) + len(b"</xbrli:context>")
            changed = old[:start] + str(context).encode() + old[end:]
        elif damage == "unit":
            changed = primary.raw_bytes.replace(b"iso4217:GBP", b"iso4217:USD")
        else:
            changed = primary.raw_bytes.replace(
                b'xmlns:xbrli="http://www.xbrl.org/2003/instance"',
                b'xmlns:xbrli="https://wrong.example/instance"',
            )
        assert changed != primary.raw_bytes
        # The complete primary carries the same actual XML resources.
        old = primary.raw_bytes
        from quant_research.processing.sec_native_parent import _primary_content

        original_content, _ = _primary_content(
            old, primary.provider_metadata["form"], primary.provider_metadata["primary_document"]
        )
        changed_content, _ = _primary_content(
            changed,
            primary.provider_metadata["form"],
            primary.provider_metadata["primary_document"],
        )
        assert original_content in complete.raw_bytes
        complete = complete.model_copy(
            update={"raw_bytes": complete.raw_bytes.replace(original_content, changed_content, 1)}
        )
        primary = primary.model_copy(update={"raw_bytes": changed})
    soup.decompose()
    with pytest.raises(ValueError):
        native_parent_sources(
            fixture(ticker)["issuer_cik"],
            CUTOFF,
            [original(ticker, "annual_primary"), primary],
            [complete],
        )


@pytest.mark.parametrize(
    "body",
    [
        b"<XBRL><XBRL>x</XBRL></XBRL>",
        b"prefix<XBRL>x</XBRL>",
        b"<XBRL>x</XBRL>suffix",
        b"<DOCUMENT><TYPE>6-K\n<FILENAME>a.htm\n<TEXT>x</TEXT></DOCUMENT>junk",
    ],
)
def test_delivery_unwrap_never_discards_unbound_material(body):
    from quant_research.processing.sec_native_parent import _primary_content

    with pytest.raises(ValueError):
        _primary_content(body, "6-K", "a.htm")


@pytest.mark.parametrize(
    "damage", ["capital_date_order", "current_report_currency", "additional_borrowing_class"]
)
def test_current_parent_source_refuses_unbound_capital_scope(damage):
    from quant_research.processing.sec_native_parent import _table, _text, native_parent_sources

    ticker = "PBA"
    issuer = fixture(ticker)["issuer_cik"]
    primary = original(ticker, "interim_primary")
    complete = original(ticker, "interim_complete")
    body, _ = financial_exhibit(primary, complete, issuer, CUTOFF)
    soup = BeautifulSoup(body, "lxml")
    table = _table(soup, ("Cash and cash equivalents", "Total equity", "Non-current liabilities"))
    if damage == "capital_date_order":
        first = next(n for n in table.find_all(string=True) if str(n).strip() == "June 30, 2026")
        second = next(
            n for n in table.find_all(string=True) if str(n).strip() == "December 31, 2025"
        )
        first.replace_with("December 31, 2025")
        second.replace_with("June 30, 2026")
    elif damage == "current_report_currency":
        node = next(
            n for n in soup.find_all(string=True) if "expressed in Canadian dollars" in str(n)
        )
        node.replace_with(
            str(node).replace("expressed in Canadian dollars", "expressed in U.S. dollars")
        )
    else:
        row = next(r for r in table.find_all("tr") if _text(r).startswith("Other liabilities"))
        node = next(n for n in row.find_all(string=True) if "Other liabilities" in str(n))
        node.replace_with(str(node).replace("Other liabilities", "Additional secured borrowings"))
    changed = str(soup).encode()
    soup.decompose()
    assert changed != body and complete.raw_bytes.count(body) == 1
    complete = complete.model_copy(
        update={"raw_bytes": complete.raw_bytes.replace(body, changed, 1)}
    )
    with pytest.raises(ValueError):
        native_parent_sources(
            issuer,
            CUTOFF,
            [original(ticker, "annual_primary"), primary],
            [original(ticker, "annual_complete"), complete],
        )


@pytest.mark.parametrize(
    "damage", [None, "duplicate", "filename", "future", "foreign", "missing_index"]
)
def test_required_annual_40f_exhibit_discovery_is_source_bound(damage):
    from quant_research.services.sec_event_terms import financial_supplement_filings

    raw = original("PBA", "annual_primary")
    issuer = fixture("PBA")["issuer_cik"]
    row = {
        "accessionNumber": raw.provider_id,
        "form": "40-F",
        "primaryDocument": raw.provider_metadata["primary_document"],
        "acceptanceDateTime": raw.effective_at.isoformat(),
    }
    recent = {k: [v] for k, v in row.items()}
    submissions = {"cik": issuer, "filings": {"recent": recent}}
    if damage == "duplicate":
        recent = {k: v * 2 for k, v in recent.items()}
        submissions["filings"]["recent"] = recent
    elif damage == "filename":
        recent["primaryDocument"][0] = "other.htm"
    elif damage == "future":
        recent["acceptanceDateTime"][0] = "2027-01-01T00:00:00+00:00"
    elif damage == "foreign":
        submissions["cik"] = "0000000001"
    elif damage == "missing_index":
        raw = raw.model_copy(
            update={"raw_bytes": raw.raw_bytes.replace(b"pba-20251231_d2.htm", b"pba-missing.htm")}
        )
    result = financial_supplement_filings(submissions, issuer, CUTOFF, raw)
    if damage == "missing_index":
        # A renamed link still requires the complete original; its reader refuses absence.
        assert [x.accession for x in result] == [raw.provider_id]
        with pytest.raises(ValueError):
            financial_exhibit(raw, original("PBA", "annual_complete"), issuer, CUTOFF)
    elif damage is None:
        assert [x.accession for x in result] == [raw.provider_id]
    else:
        assert result == ()


def test_historical_missing_fx_preserves_native_ledger_without_usd_valuation():
    from types import SimpleNamespace
    from uuid import uuid4

    from quant_research.processing.sec_native_parent import sec_native_parent_metrics
    from quant_research.services.research_errors import ResearchReadinessError

    metrics = sec_native_parent_metrics(
        fixture("PBA")["issuer_cik"],
        CUTOFF,
        [original("PBA", p + "_primary") for p in ("annual", "interim")],
        [original("PBA", p + "_complete") for p in ("annual", "interim")],
    )
    assert metrics["cash"]["currency"] == "CAD"
    assert metrics["ifrs_reported_capital"]["values"]["hybrid_notes"] == "1022000000"
    assert "equity_currency_translation" not in metrics
    with pytest.raises(ResearchReadinessError, match="fx_source_unavailable"):
        valuation_inputs(SimpleNamespace(security_id=uuid4()), metrics, Decimal(40), CUTOFF)
