"""Actual ordinary source selection must reach each financial parser by role."""

import base64
import gzip
import json
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.services.sec_event_terms import financial_supplement_filings
from tests.test_sec_native_parent import fixture, original

CUTOFF = datetime(2026, 10, 14, 0, 15, tzinfo=UTC)
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


@lru_cache
def native_fixture():
    return json.loads(
        gzip.decompress(
            (Path(__file__).parent / "fixtures/ifrs_dispatch/native-r17.json.gz").read_bytes()
        )
    )


def native_raw(provider_id):
    row = next(
        r for r in native_fixture()["originals"] if r["metadata"]["provider_id"] == provider_id
    )
    meta = row["metadata"]
    body = gzip.decompress(base64.b64decode(row["original_gzip_base64"]))
    assert sha256(body).hexdigest() == row["raw_sha256"]
    return RawDocument.model_validate(
        {key: meta[key] for key in RawDocument.model_fields if key in meta}
        | {
            "title": meta.get("title") or f"SEC {meta['provider_id']}",
            # Stored representation proof is produced anew by the ordinary writer.
            "provider_metadata": {
                k: v
                for k, v in meta["provider_metadata"].items()
                if k != "_contextual_normalization_proof"
            },
            "raw_bytes": body,
            "source_type": SourceType[meta["source_type"]],
            "evidence_tier": EvidenceTier[meta["evidence_tier"]],
        }
    )


def pba_submission(raw):
    clock = native_fixture()["pba_clock"]
    return {
        "cik": "0001546066",
        "filings": {
            "recent": {
                "accessionNumber": [raw.provider_id],
                "form": ["40-F"],
                "primaryDocument": [raw.provider_metadata["primary_document"]],
                "acceptanceDateTime": [clock["api_accepted_at"]],
            }
        },
    }


def test_actual_pba_api_clock_preserves_reconciled_header_for_acquisition():
    raw = native_raw("0001546066-26-000014")
    result = financial_supplement_filings(pba_submission(raw), "0001546066", CUTOFF, raw)
    assert len(result) == 1
    assert result[0].accepted_at == raw.effective_at
    assert result[0].api_accepted_at == native_fixture()["pba_clock"]["api_accepted_at"]
    assert result[0].available_at == raw.published_at


@pytest.mark.parametrize("role", ["sec", "sec_report", "pdf_font_source"])
def test_actual_wpp_unrelated_pdf_does_not_select_eur_model(role):
    pdf = native_raw("0000876661-26-000316")
    if role == "sec_report":
        pdf = pdf.model_copy(
            update={
                "provider_metadata": pdf.provider_metadata
                | {"financial_source_role": "issuer_report"}
            }
        )
    if role == "pdf_font_source":
        pdf = pdf.model_copy(
            update={
                "source_type": SourceType.ISSUER_IR,
                "source_name": "issuer_ir",
                "provider_metadata": pdf.provider_metadata | {"financial_source_role": role},
            }
        )
    facts = json.loads(
        gzip.decompress(base64.b64decode(fixture("WPP")["companyfacts_gzip_base64"]))
    )
    fx = next(r for r in native_fixture()["originals"] if r["metadata"]["source_name"] == "ecb_fx")
    rate = native_raw(fx["metadata"]["provider_id"])
    rate = rate.model_copy(
        update={
            "provider_metadata": rate.provider_metadata
            | {"supplementary_document_id": fx["metadata"]["document_id"]}
        }
    )
    result = normalize_companyfacts(
        facts,
        CUTOFF,
        primary_documents=[
            native_raw("0001628280-26-019643"),
            original("WPP", "interim_primary"),
            pdf,
        ],
        supplementary_documents=[original("WPP", "interim_complete"), rate],
    )
    assert result["sec_native_parent_sources"]["currency"] == "GBP"
    assert result["parent_common_earnings"]["reason"] == "nonpositive_normalized_common_earnings"


@pytest.mark.parametrize(
    "damage",
    [
        "header",
        "public",
        "missing_header",
        "header_naive",
        "effective_naive",
        "published_future",
        "observed_future",
        "reversed_observation",
        "public_before_header",
        "api_future",
        "api_naive",
        "filename",
        "form",
        "issuer",
        "duplicate",
        "mixed_duplicate",
    ],
)
def test_40f_hint_refuses_changed_identity_or_unreconciled_clocks(damage):
    raw = native_raw("0001546066-26-000014")
    submissions = pba_submission(raw)
    recent = submissions["filings"]["recent"]
    metadata = dict(raw.provider_metadata)
    if damage == "header":
        metadata["header_accepted_at"] = (raw.effective_at + timedelta(seconds=1)).isoformat()
    elif damage == "public":
        metadata["public_available_at"] = (raw.published_at + timedelta(seconds=1)).isoformat()
    elif damage == "missing_header":
        metadata.pop("header_accepted_at")
    elif damage == "header_naive":
        metadata["header_accepted_at"] = raw.effective_at.replace(tzinfo=None).isoformat()
    elif damage == "effective_naive":
        raw = raw.model_copy(update={"effective_at": raw.effective_at.replace(tzinfo=None)})
    elif damage == "published_future":
        raw = raw.model_copy(update={"published_at": CUTOFF + timedelta(seconds=1)})
        metadata["public_available_at"] = raw.published_at.isoformat()
    elif damage == "observed_future":
        raw = raw.model_copy(update={"retrieved_at": CUTOFF + timedelta(seconds=1)})
    elif damage == "reversed_observation":
        raw = raw.model_copy(update={"first_seen_at": raw.retrieved_at + timedelta(seconds=1)})
    elif damage == "public_before_header":
        raw = raw.model_copy(update={"published_at": raw.effective_at - timedelta(seconds=1)})
        metadata["public_available_at"] = raw.published_at.isoformat()
    elif damage == "api_future":
        recent["acceptanceDateTime"][0] = (CUTOFF + timedelta(seconds=1)).isoformat()
    elif damage == "api_naive":
        recent["acceptanceDateTime"][0] = raw.effective_at.replace(tzinfo=None).isoformat()
    elif damage == "filename":
        recent["primaryDocument"][0] = "another.htm"
    elif damage == "form":
        recent["form"][0] = "6-K"
    elif damage == "issuer":
        submissions["cik"] = "0000000001"
    else:
        submissions["filings"]["recent"] = {k: v * 2 for k, v in recent.items()}
        if damage == "mixed_duplicate":
            submissions["filings"]["recent"]["primaryDocument"][1] = "another.htm"
    raw = raw.model_copy(update={"provider_metadata": metadata})
    assert financial_supplement_filings(submissions, "0001546066", CUTOFF, raw) == ()


def test_historical_reconstruction_preserves_api_clock_without_backdating_it():
    from quant_research.adapters.sec import indexed_submission_filing
    from tests.helpers.historical_inputs import public_reconstruction_financial_document

    captured = native_raw("0001546066-26-000014")
    api_at = datetime.fromisoformat(
        native_fixture()["pba_clock"]["api_accepted_at"].replace("Z", "+00:00")
    )
    raw = public_reconstruction_financial_document(captured, api_at)
    selected = financial_supplement_filings(pba_submission(raw), "0001546066", api_at, raw)
    assert len(selected) == 1
    assert selected[0].accepted_at == captured.effective_at
    assert selected[0].api_accepted_at == native_fixture()["pba_clock"]["api_accepted_at"]
    indexed = indexed_submission_filing("0001546066", selected[0])
    assert indexed.filed_date.isoformat() == "2026-02-26"
    assert raw.provider_metadata["captured_retrieved_at"] == captured.retrieved_at.isoformat()
    assert (
        financial_supplement_filings(
            pba_submission(raw), "0001546066", api_at - timedelta(seconds=1), raw
        )
        == ()
    )


def test_actual_pba_selected_annual_reaches_writer_and_original_replay(session, monkeypatch):
    from quant_research.processing.sec_native_parent import financial_exhibit
    from quant_research.services.issuer_financial_evidence import (
        authenticated_sec_native_parent_metrics,
    )
    from tests import test_sec_native_parent_readback as connected

    annual = native_raw("0001546066-26-000014")
    selected = financial_supplement_filings(pba_submission(annual), "0001546066", CUTOFF, annual)
    assert len(selected) == 1
    complete = original("PBA", "annual_complete")
    assert selected[0].accession == complete.provider_id
    financial_exhibit(annual, complete, "0001546066", CUTOFF)
    monkeypatch.setattr(connected, "CUTOFF", CUTOFF)
    monkeypatch.setattr(
        connected,
        "original",
        lambda ticker, name: annual if name == "annual_primary" else original(ticker, name),
    )
    rate = next(
        r for r in native_fixture()["originals"] if r["metadata"]["source_name"] == "ecb_fx"
    )
    monkeypatch.setattr(
        connected, "originals", lambda: [native_raw(rate["metadata"]["provider_id"])]
    )
    fund, docs, store, security = connected.source_scope(session, "PBA")
    reproduced = authenticated_sec_native_parent_metrics(
        fund, docs, security.cik, CUTOFF, object_store=store
    )
    assert reproduced["sec_native_parent_sources"]["currency"] == "CAD"
    assert reproduced["parent_common_earnings"]["reported_common_rolling"] == "1652000000"
    assert reproduced["parent_common_earnings"]["status"] == "supported"
    assert reproduced["ifrs_funding_review"]["status"] == "required"
    assert reproduced["current_shares"]["share_precision"]["estimate"] == "581555000"


@pytest.mark.parametrize("damage", ["foreign_issuer", "wrong_currency"])
def test_issuer_report_role_does_not_bypass_nokia_parser_identity(damage):
    from quant_research.processing.ifrs_parent_earnings import primary_ifrs_parent_earnings
    from tests.test_ifrs_parent_earnings import ISSUER, annual, interim

    report = interim()
    annual_source = annual()
    if damage == "foreign_issuer":
        report = report.model_copy(
            update={"provider_metadata": report.provider_metadata | {"issuer_cik": "0000806968"}}
        )
    else:
        annual_source = annual_source.model_copy(
            update={"raw_bytes": annual_source.raw_bytes.replace(b"iso4217:EUR", b"iso4217:GBP")}
        )
    with pytest.raises(ValueError):
        primary_ifrs_parent_earnings(ISSUER, CUTOFF, [annual_source, report])
