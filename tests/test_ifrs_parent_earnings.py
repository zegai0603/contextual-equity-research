"""Authentic visible IFRS operands; these controls do not write native research."""

import gzip
import json
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.ifrs_parent_earnings import (
    _funding_review,
    annual_ifrs_parent,
    primary_ifrs_parent_earnings,
    visible_ifrs_interim,
)

FIXTURE = Path(__file__).parent / "fixtures/ifrs_parent_earnings"
CUTOFF = datetime(2026, 10, 13, 10, tzinfo=UTC)
ISSUER = "0000924613"
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


def annual():
    row = json.loads((FIXTURE / "annual-metadata.json").read_text())
    body = gzip.decompress((FIXTURE / "annual.html.gz").read_bytes())
    assert sha256(body).hexdigest() == row["sha256"]
    return RawDocument.model_validate(
        {k: v for k, v in row.items() if k in RawDocument.model_fields} | {"raw_bytes": body}
    )


def interim():
    receipt = json.loads((FIXTURE / "interim-receipt.json").read_text())
    body = (FIXTURE / "interim.pdf").read_bytes()
    assert sha256(body).hexdigest() == receipt["sha256"]
    observed = datetime.fromisoformat(receipt["retrieved_at"])
    public = datetime(2026, 7, 23, 5, tzinfo=UTC)
    return RawDocument(
        provider_id="issuer-release:ab18958ec1c0c553eba11cebbde4aba98",
        source_name="nasdaq_issuer_release",
        source_type=SourceType.ISSUER_IR,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=receipt["url"],
        title="Nokia Corporation Half Year Financial Report 2026",
        raw_bytes=body,
        content_type="application/pdf",
        published_at=public,
        effective_at=public,
        first_seen_at=observed,
        retrieved_at=observed,
        provider_metadata={
            "issuer_cik": ISSUER,
            "report_period_end": "2026-06-30",
            "financial_source_role": "issuer_report",
        },
    )


def test_authentic_annual_ifrs_parent_and_full_scope_statement():
    result = annual_ifrs_parent(annual(), ISSUER, CUTOFF)
    assert result["values"]["parent"] == "651000000"
    assert result["values"]["nci"] == "9000000"
    assert result["values"]["other_operating"] == "154000000"
    assert sum(map(int, result["financing_cost_components"].values())) == 282000000


def test_visible_reported_interim_columns_and_rounding_crossfoot():
    result = visible_ifrs_interim(interim(), ISSUER, CUTOFF)
    current, prior = result["periods"]
    assert current["values"]["parent"] == "88000000"
    assert prior["values"]["parent"] == "31000000"
    assert current["values"]["other_operating"] == "-19000000"
    assert current["values"]["continuing"] == "131000000"
    assert current["values"]["pretax"] == "274000000"
    assert current["values"]["tax"] == "-144000000"


def test_forecast_uses_full_parent_scope_and_each_positive_component_once():
    result = primary_ifrs_parent_earnings(ISSUER, CUTOFF, [annual(), interim()])
    model = result["model"]
    bridge = model["earnings_bridge"]
    assert bridge["starting_metric"]["value"] == "708000000"
    assert bridge["output_metric"]["value"] == "51000000"
    assert bridge["output_metric"]["status"] == "assumed"
    assert bridge["output_metric"]["period_type"] == "forecast"
    assert [a["amount"] for a in bridge["adjustments"]] == [
        "-22000000",
        "-278000000",
        "-55000000",
        "-13000000",
        "-7000000",
        "-282000000",
    ]
    proof = json.loads(model["source_proof"]["location"])
    assert proof["forecast_policy"]["zero_net_finance_sensitivity"] == "333000000"
    assert proof["forecast_policy"]["selected_before_price"] is True


def test_unchanged_originals_keep_forecast_clock_and_named_funding_uncertainty():
    first = primary_ifrs_parent_earnings(ISSUER, CUTOFF, [annual(), interim()])
    assert (
        primary_ifrs_parent_earnings(ISSUER, CUTOFF + timedelta(days=1), [annual(), interim()])
        == first
    )
    review = first["funding_review"]
    assert review["status"] == "required"
    assert review["reason"] == "mandatory_funding_terms_unresolved"
    amounts = {row["name"]: row for row in review["observed_commitments"]}
    assert amounts["Investment commitments"]["value"] == "222000000"
    assert amounts["Declared ordinary dividend"]["per_share"] == "0.04"
    assert "Q1 2029" in review["visible_disclosures"][1]["text"]
    bridge = first["model"]["earnings_bridge"]
    rows = {row["metric_name"]: row for row in bridge["source_metrics"]}
    assert rows["reported_hedged_item_loss"]["value"] == "-31000000"
    assert rows["negative_hedged_item"]["status"] == "derived"


@pytest.fixture(scope="module")
def funding_pages():
    return visible_ifrs_interim(interim(), ISSUER, CUTOFF)["pages"]


def test_funding_interpretation_requires_the_whole_supported_report(funding_pages):
    raw = interim().raw_bytes
    proof = {"raw_sha256": sha256(raw).hexdigest()}
    assert _funding_review(funding_pages, proof, date(2026, 6, 30))["reason"] == (
        "mandatory_funding_terms_unresolved"
    )
    additional = "NXP Chandler purchase price and annual rent are now disclosed."
    revised = funding_pages + [additional]
    proof = {"raw_sha256": sha256(raw + additional.encode()).hexdigest()}
    review = _funding_review(revised, proof, date(2026, 6, 30))
    assert review["status"] == "required"
    assert review["reason"] == "current_funding_review_unsupported"
    assert "undisclosed" not in review["explanation"]


@pytest.mark.parametrize("damage", ["absent", "timing", "price", "duplicate", "empty"])
def test_funding_reason_never_invents_terms_for_changed_reports(funding_pages, damage):
    pages = list(funding_pages)
    heading = "Nokia acquires further U.S. optical manufacturing capacity"
    index = next(i for i, page in enumerate(pages) if heading in page)
    if damage == "absent":
        pages[index] = pages[index].replace(heading, "Updated manufacturing capacity")
    elif damage == "timing":
        pages[index] = pages[index].replace("2027", "2037").replace("2029", "2039")
    elif damage == "price":
        pages[index] = pages[index].replace("Nokia remains on track", "Price EUR 50m; on track")
    elif damage == "duplicate":
        pages.append(pages[index])
    else:
        pages = []
    proof = {"raw_sha256": sha256(interim().raw_bytes).hexdigest()}
    review = _funding_review(pages, proof, date(2026, 6, 30))
    assert review["status"] == "required"
    assert review["reason"] == "current_funding_review_unsupported"
    assert not any(term in review["explanation"] for term in ("NXP", "2027", "2029", "undisclosed"))


@pytest.mark.parametrize("text", ["8 659", "8\u00a0659"])
def test_authenticated_dot_decimal_transform_accepts_official_digit_separators(text):
    from bs4 import BeautifulSoup

    from quant_research.processing.inline_xbrl import inline_primary_number

    soup = BeautifulSoup(
        f"""<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
        xmlns:ixt="http://www.xbrl.org/inlineXBRL/transformation/2022-02-16">
        <ix:nonFraction format="ixt:num-dot-decimal" scale="6">{text}</ix:nonFraction></html>""",
        "lxml",
    )
    assert inline_primary_number(soup.find("ix:nonfraction")) == 8659000000


@pytest.mark.parametrize(
    "text,transform,namespace",
    [
        ("8\t659", "num-dot-decimal", "2022-02-16"),
        ("8\n659", "num-dot-decimal", "2022-02-16"),
        ("8 659.", "num-dot-decimal", "2022-02-16"),
        ("8e3", "num-dot-decimal", "2022-02-16"),
        ("-8 659", "num-dot-decimal", "2022-02-16"),
        ("8 659", "num-comma-decimal", "2022-02-16"),
        ("8 659", "num-dot-decimal", "2099-99-99"),
    ],
)
def test_separator_support_does_not_accept_other_transforms_or_numeric_scope(
    text, transform, namespace
):
    from bs4 import BeautifulSoup

    from quant_research.processing.inline_xbrl import inline_primary_number

    soup = BeautifulSoup(
        f"""<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
        xmlns:ixt="http://www.xbrl.org/inlineXBRL/transformation/{namespace}">
        <ix:nonFraction format="ixt:{transform}" scale="6">{text}</ix:nonFraction></html>""",
        "lxml",
    )
    assert inline_primary_number(soup.find("ix:nonfraction")) is None


@pytest.mark.parametrize("cell", ["(-5)", "(5", "5)", "--5", "NaN", "5e3"])
def test_visible_numbers_reject_ambiguous_or_nonfinite_signs(cell):
    from quant_research.processing.ifrs_parent_earnings import _pdf_number

    with pytest.raises(ValueError):
        _pdf_number(cell)


@pytest.mark.parametrize("change", ["disposal_period", "income_inventory", "plan_heading"])
def test_visible_layout_requires_bound_dates_rows_and_column_incidence(monkeypatch, change):
    # Component-level layout adverses; original-byte authentication has separate controls.
    from types import SimpleNamespace

    import quant_research.processing.ifrs_parent_earnings as parser

    pages = parser.visible_ifrs_interim(interim(), ISSUER, CUTOFF)["pages"]
    if change == "disposal_period":
        index = next(i for i, p in enumerate(pages) if "Results of discontinued operations" in p)
        head, tail = pages[index].split("Results of discontinued operations", 1)
        pages[index] = (
            head + "Results of discontinued operations" + tail.replace("Q1-Q2'26", "Q1-Q2'24", 1)
        )
    elif change == "income_inventory":
        index = next(i for i, p in enumerate(pages) if "Consolidated income statement" in p)
        row = next(
            line for line in pages[index].splitlines() if line.strip().startswith("Gross profit")
        )
        pages[index] = pages[index].replace(
            row, row + "\nUnclassified operating grant  10  10  10  10  10  10  10  10", 1
        )
    else:
        index = next(
            i
            for i, p in enumerate(pages)
            if p.startswith("Comparable to reported") and "Gain on defined benefit" in p
        )
        pages[index] = pages[index].replace("Financial", "Unidentified")
    monkeypatch.setattr(
        parser,
        "PdfReader",
        lambda _: SimpleNamespace(
            is_encrypted=False,
            pages=[SimpleNamespace(extract_text=lambda text=p, **_: text) for p in pages],
        ),
    )
    with pytest.raises(ValueError):
        parser.visible_ifrs_interim(interim(), ISSUER, CUTOFF)
