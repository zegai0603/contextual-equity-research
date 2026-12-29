"""Original PATK cells and disposable scan controls; no native trade authority."""

import gzip
import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from bs4 import BeautifulSoup
from bs4.element import Tag
from sqlalchemy import select

from quant_research.db.models import DetectorRun, Document, Security
from quant_research.domain.enums import DetectorMaturity, DetectorType, EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing import inline_xbrl
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.inline_xbrl import primary_contexts_and_units, primary_signed_row
from quant_research.processing.normalize import _html_to_text, normalize_document
from quant_research.services import reverse_expectations_scan as scanner
from quant_research.services.detector_scan_context import assess_security_eligibility_at
from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
from quant_research.services.sec_evidence_resolution import (
    authenticated_parent_earnings_model,
    reproduce_primary_component_rows,
)
from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash
from quant_research.services.universe import capture_security_eligibility
from tests.test_parent_earnings_pipeline import original_case
from tests.test_parent_earnings_source import original_source_store


@lru_cache
def _originals():
    with gzip.open(Path(__file__).parent / "fixtures/parent-earnings/PATK-originals.json.gz") as f:
        fixture = json.load(f)
    packet = fixture["packet"]
    sources = {source["id"]: source for source in packet["sources"]}
    raws = []
    for document in fixture["raw_documents"]:
        source = sources[document["source_id"]]
        raw = RawDocument.model_validate(
            {key: value for key, value in document.items() if key in RawDocument.model_fields}
            | {
                "raw_bytes": document["raw_text"].encode(),
                "source_name": source["name"],
                "source_type": source["source_type"],
                "evidence_tier": source["evidence_tier"],
            }
        )
        assert sha256(raw.raw_bytes).hexdigest() == document["sha256"]
        raws.append(raw)
    return fixture, raws


@lru_cache
def _native_rows():
    fixture, raws = _originals()
    packet = fixture["packet"]
    proof = json.loads(
        packet["fundamental"]["metrics"]["parent_common_earnings"]["model"]["source_proof"][
            "location"
        ]
    )
    raw_by_accession = {raw.provider_id: raw for raw in raws}
    rows = []
    for period in proof["periods"]:
        raw = raw_by_accession[period["primary_proof"]["accession"]]
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        contexts, units = primary_contexts_and_units(soup)
        for source_row in period["sbc_expense_rows"]:
            if source_row["concept"] != "StockGrantedDuringPeriodValueSharebasedCompensation":
                continue
            row = next(
                tag.find_parent("tr")
                for tag in soup.find_all(
                    "ix:nonfraction",
                    attrs={
                        "name": "us-gaap:" + source_row["concept"],
                        "contextref": source_row["context_id"],
                    },
                )
                if _html_to_text(str(tag.find_parent("tr")).encode())[0]
                == source_row["source_line"]
            )
            rows.append((row, source_row, contexts, units))
    assert len(rows) == 3
    return rows


@pytest.mark.parametrize("period", range(3))
def test_original_sbc_cell_coordinates_match_canonical_source_and_selected_identity(period):
    fixture, _ = _originals()
    row, original, contexts, units = _native_rows()[period]
    parsed = primary_signed_row(
        row,
        original["concept"],
        fixture["packet"]["security"]["cik"],
        {original["context_id"]: contexts[original["context_id"]]},
        units,
    )
    assert parsed == original | {"column_index": 11}
    assert reproduce_primary_component_rows(original["source_line"], {"row": parsed})


def test_original_raw_normalization_hashes_and_complete_earnings_readback_are_preserved():
    fixture, raws = _originals()
    packet = fixture["packet"]
    sources = {
        source["id"]: SimpleNamespace(
            **source
            | {
                "source_type": SourceType(source["source_type"]),
                "evidence_tier": EvidenceTier(source["evidence_tier"]),
            }
        )
        for source in packet["sources"]
    }
    docs = {
        document["id"]: SimpleNamespace(
            **document
            | {
                "source": sources[document["source_id"]],
                **{
                    key: datetime.fromisoformat(document[key])
                    for key in ("published_at", "first_seen_at", "retrieved_at", "effective_at")
                },
            }
        )
        for document in packet["documents"]
    }
    for raw in raws:
        native = next(d for d in docs.values() if d.provider_id == raw.provider_id)
        normalized = normalize_document(raw)
        assert normalized.text == native.normalized_text
        assert sha256(normalized.text.encode()).hexdigest() == native.normalized_text_sha256
    native = packet["fundamental"]
    fundamental = SimpleNamespace(
        **native
        | {
            "metrics": normalize_companyfacts(
                fixture["companyfacts"],
                datetime.fromisoformat(native["as_of"]),
                primary_documents=raws,
            )
            | {
                key: deepcopy(native["metrics"][key])
                for key in ("sec_filing_evidence_manifest", "share_actions_coverage")
            },
            "as_of": datetime.fromisoformat(native["as_of"]),
            "security_id": UUID(native["security_id"]),
            "calculation_version": COMPANYFACTS_CALCULATION_VERSION,
        }
    )
    assert fundamental.metrics["parent_common_earnings"]["status"] == "supported"
    cutoff = datetime.fromisoformat(packet["detector_cutoff"])
    model = authenticated_parent_earnings_model(
        fundamental,
        docs,
        packet["security"]["cik"],
        cutoff,
        object_store=original_source_store(docs),
    )
    assert model.earnings_bridge.output_metric.value == Decimal("144605000")
    # A new-generation label cannot authorize the old invalid column coordinates.
    proof = json.loads(model.source_proof.location)
    proof["periods"][0]["sbc_expense_rows"][-1]["column_index"] = 100
    fundamental.metrics["parent_common_earnings"]["model"]["source_proof"]["location"] = json.dumps(
        proof
    )
    with pytest.raises(ValueError, match="authenticated current source"):
        authenticated_parent_earnings_model(
            fundamental,
            docs,
            packet["security"]["cik"],
            cutoff,
            object_store=original_source_store(docs),
        )


def _row(markup, *, context="current", unit="iso4217:USD"):
    soup = BeautifulSoup(
        '<html xmlns:ixt="http://www.xbrl.org/inlineXBRL/transformation/2020-02-12" '
        'xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" '
        'xmlns:us-gaap="http://fasb.org/us-gaap/2024">'
        f"<body><table>{markup}</table></body></html>",
        "lxml",
    )
    return primary_signed_row(
        soup.find("tr"),
        "ShareBasedCompensation",
        "0000076605",
        {context: ("", "0000076605", True)},
        {"usd": unit},
    )


FACT = (
    '<ix:nonfraction name="us-gaap:ShareBasedCompensation" contextref="current" '
    'unitref="usd" format="ixt:num-dot-decimal" scale="3">25</ix:nonfraction>'
)


@pytest.mark.parametrize(
    "hidden",
    [
        "hidden",
        'style="display: none"',
        'style="visibility:hidden"',
        'style="DISPLAY:none!important"',
    ],
)
def test_hidden_cells_do_not_shift_visible_fact_or_choose_equal_amount(hidden):
    parsed = _row(f"<tr><td>SBC</td><td {hidden}></td><td>25</td><td>{FACT}</td></tr>")
    assert parsed["column_index"] == 2
    assert parsed["cash_value"] == "25000"
    assert parsed["source_line"] == "SBC | 25 | 25"
    assert reproduce_primary_component_rows(parsed["source_line"], {"row": parsed})


@pytest.mark.parametrize("where", ["fact", "cell", "row", "table"])
def test_hidden_selected_fact_or_ancestor_never_grants_financial_authority(where):
    markup = f"<tr><td>SBC</td><td>{FACT}</td></tr>"
    if where == "fact":
        markup = markup.replace("<ix:nonfraction ", "<ix:nonfraction hidden ")
    elif where == "cell":
        markup = markup.replace(f"<td>{FACT}", f'<td style="display:none">{FACT}')
    elif where == "row":
        markup = markup.replace("<tr>", "<tr hidden>")
    else:
        markup = f'<table style="visibility:hidden">{markup}</table>'
    assert _row(markup) is None


@pytest.mark.parametrize("damage", ["context", "unit", "nil", "namespace", "value"])
def test_original_numeric_and_identity_checks_remain_strict(damage):
    markup = f"<tr><td>SBC</td><td hidden></td><td>{FACT}</td></tr>"
    kwargs = {}
    if damage == "context":
        kwargs["context"] = "other"
    elif damage == "unit":
        kwargs["unit"] = "iso4217:EUR"
    elif damage == "nil":
        markup = markup.replace("<ix:nonfraction ", '<ix:nonfraction xsi:nil="true" ')
    elif damage == "namespace":
        markup = markup.replace("ixt:num-dot-decimal", "unknown:num-dot-decimal")
    else:
        markup = markup.replace('scale="3"', 'scale="99"')
    assert _row(markup, **kwargs) is None


def test_split_negative_parenthesis_uses_exact_visible_next_cell():
    fact = FACT.replace('scale="3"', 'scale="3" sign="-"')
    parsed = _row(f"<tr><td>SBC</td><td>({fact}</td><td hidden></td><td>)</td></tr>")
    assert parsed["cash_value"] == "-25000"
    assert reproduce_primary_component_rows(parsed["source_line"], {"row": parsed})


@pytest.mark.parametrize(
    "name",
    [
        "tr",
        "td",
        "th",
        "table",
        "tbody",
        "body",
        "html",
        "div",
        "span",
        "p",
        "h1",
        "header",
        "ix:nonfraction",
    ],
)
def test_visibility_projection_preserves_valid_original_ancestor_structure(name):
    assert not inline_xbrl.primary_hidden_element(Tag(name=name))
    for attrs in (
        {"hidden": ""},
        {"style": "display:none"},
        {"style": "visibility:hidden!important"},
    ):
        assert inline_xbrl.primary_hidden_element(Tag(name=name, attrs=attrs))


@pytest.mark.parametrize(
    "name", ["head", "title", "script", "style", "noscript", "svg", "ix:hidden", "ix:header"]
)
def test_normalizer_excluded_ancestors_remain_hidden(name):
    assert inline_xbrl.primary_hidden_element(Tag(name=name))


def test_projection_cache_is_bounded_and_keys_include_all_changed_attributes():
    inline_xbrl._primary_hidden_projection.cache_clear()
    element = Tag(name="td", attrs={"data-test": "first"})
    assert not inline_xbrl.primary_hidden_element(element)
    assert not inline_xbrl.primary_hidden_element(element)
    assert inline_xbrl._primary_hidden_projection.cache_info().hits == 1
    element["style"] = "display:none"
    assert inline_xbrl.primary_hidden_element(element)
    for key in range(300):
        assert not inline_xbrl.primary_hidden_element(Tag(name="td", attrs={"data-test": str(key)}))
    assert inline_xbrl._primary_hidden_projection.cache_info().currsize == 256


def test_scan_containment_does_not_hide_unrelated_value_errors(session, monkeypatch):
    security, fundamental, capital, _, cutoff = original_case(session)
    docs = {str(d.id): d for d in session.scalars(select(Document))}
    inputs = ReverseExpectationsInputs(
        fundamental,
        capital,
        (security.last_price, security.market_data_as_of, None),
        DetectorMaturity.MATURE,
        docs,
    )

    def unrelated_error(*_args, **_kwargs):
        raise ValueError("unrelated calculation failure")

    monkeypatch.setattr(scanner, "claims_coverage_screen", unrelated_error)
    with pytest.raises(ValueError, match="unrelated calculation failure"):
        scanner.build_reverse_expectations_finding(
            session,
            security,
            cutoff,
            inputs=inputs,
            object_store=session.info.get("original_source_store"),
        )


def test_invalid_earnings_proof_is_named_and_scan_still_processes_authenticated_sibling(
    session, monkeypatch
):
    broken, fundamental, capital, _, cutoff = original_case(session)
    broken.ticker = "BROKEN"
    session.flush()
    existing_docs = {str(d.id): d for d in session.scalars(select(Document))}
    from tests.test_parent_earnings_source import source_scope

    def sibling_scope(raws=None):
        security, facts, documents, as_of = source_scope(raws)
        manifest = facts.metrics["sec_filing_evidence_manifest"]
        by_accession = {d.provider_id: d for d in existing_docs.values()}
        for entry in manifest["documents"]:
            entry["document_id"] = str(by_accession[entry["accession"]].id)
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
        facts.source_document_ids = list(existing_docs)
        return security, facts, existing_docs, as_of

    monkeypatch.setattr("tests.test_parent_earnings_pipeline.source_scope", sibling_scope)
    sibling, sibling_fundamental, sibling_capital, _, _ = original_case(session)
    cutoff += timedelta(
        hours=2
    )  # Disposable after-close selection; original source clocks stay fixed.
    session.scalar(
        select(Security).where(Security.ticker == "TEST")
    ).active_to = cutoff.date().replace(year=2025)
    cases = [(broken, fundamental, capital), (sibling, sibling_fundamental, sibling_capital)]
    selected = {}
    for security, facts, cap in cases:
        security.sector = "Industrials"  # Declared unit-test eligibility, not native source proof.
        security.market_cap, security.market_cap_as_of = cap.market_cap, cap.as_of
        security.market_cap_source = "fixture_sec_shares_x_consolidated_close"
        security.liquidity_as_of = security.market_data_as_of
        security.liquidity_feed, security.liquidity_observation_count = "sip", 20
        security.eligibility_price = security.last_price
        security.eligibility_price_as_of = security.market_data_as_of
        eligibility = capture_security_eligibility(session, security, captured_at=cutoff)
        assessment = assess_security_eligibility_at(security, eligibility, cutoff)
        assert assessment.eligible, assessment.as_payload()
        selected[security.id] = ReverseExpectationsInputs(
            facts,
            cap,
            (security.last_price, security.market_data_as_of, None),
            DetectorMaturity.MATURE,
            {},
        )
    # Retained Documents are already flushed by original_case.
    docs = {str(d.id): d for d in session.scalars(select(Document))}
    selected = {
        key: ReverseExpectationsInputs(
            value.fundamentals, value.capital, value.price, value.maturity, docs
        )
        for key, value in selected.items()
    }
    metrics = deepcopy(fundamental.metrics)
    proof = json.loads(metrics["parent_common_earnings"]["model"]["source_proof"]["location"])
    proof["periods"][0]["sbc_expense_rows"][0]["column_index"] = 100
    metrics["parent_common_earnings"]["model"]["source_proof"]["location"] = json.dumps(proof)
    original_fundamental = fundamental
    fundamental = SimpleNamespace(
        **{
            column.name: getattr(fundamental, column.name)
            for column in fundamental.__table__.columns
        }
        | {"metrics": metrics}
    )
    session.flush()
    selected[broken.id] = ReverseExpectationsInputs(
        fundamental, capital, selected[broken.id].price, DetectorMaturity.MATURE, docs
    )
    reasons = []
    assert (
        scanner.build_reverse_expectations_finding(
            session,
            broken,
            cutoff,
            inputs=selected[broken.id],
            unavailable_input_reasons=reasons,
            object_store=session.info.get("original_source_store"),
        )
        is None
    )
    assert reasons == ["parent_earnings_source_reproduction_unreconciled"]
    with pytest.raises(ValueError):
        authenticated_parent_earnings_model(
            fundamental, docs, broken.cik, cutoff, object_store=original_source_store(docs)
        )
    monkeypatch.setattr(
        scanner,
        "preload_reverse_expectations_inputs",
        lambda _session, requests, **_kwargs: [
            selected.get(security.id) for security, _ in requests
        ],
    )
    visited = {}
    build = scanner.build_reverse_expectations_finding

    def inspect_sibling(*args, **kwargs):
        finding = build(*args, **kwargs)
        visited[args[1].id] = finding
        return finding

    monkeypatch.setattr(scanner, "build_reverse_expectations_finding", inspect_sibling)
    run = DetectorRun(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        detector_version=scanner.REVERSE_EXPECTATIONS_CALCULATION_VERSION,
        as_of=cutoff,
        universe_as_of=cutoff,
        input_manifest={},
        status="running",
        maturity_status=DetectorMaturity.MATURE,
    )
    session.add(run)
    session.flush()
    scanner.run_reverse_expectations_scan(
        session, cutoff, run, object_store=session.info.get("original_source_store")
    )
    assert broken.id in visited, run.input_manifest
    assert sibling.id in visited, run.input_manifest
    assert visited[broken.id] is None
    assert visited[sibling.id].preliminary_valuation["status"] == "source_supported"
    assert run.input_manifest["reverse_inputs_unavailable_count"] == 1
    assert run.input_manifest["reverse_inputs_unavailable"] == [
        {
            "security_id": str(broken.id),
            "reasons": ["parent_earnings_source_reproduction_unreconciled"],
        }
    ]
    assert (
        original_fundamental.metrics["parent_common_earnings"]["model"]["source_proof"]["location"]
        != fundamental.metrics["parent_common_earnings"]["model"]["source_proof"]["location"]
    )
