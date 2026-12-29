"""Original-feed dependency regression and synthetic live/historical caller controls."""

import gzip
import json
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.sec import issuer_filing_manifest
from quant_research.db.models import Document, FundamentalSnapshot, Security
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.facts import XBRL_METRICS
from quant_research.processing.companyfacts.normalization import (
    normalize_companyfacts,
    primary_financial_reconciliation_accessions,
)
from quant_research.services.fundamentals import persist_fundamentals
from quant_research.services.sec_filing_evidence import persist_issuer_filing_manifest
from quant_research.storage import MemoryObjectStore
from tests.test_sec_filing_evidence import _clock_headers

FIXTURES = Path(__file__).parent / "fixtures/settlement_source_selection"
OLD_GAIN = "0001553350-18-000285"
OLD_CASH = "0001079973-24-001587"


@pytest.fixture
def packet() -> tuple[dict[str, Any], dict[str, Any], datetime]:
    metadata = json.loads((FIXTURES / "metadata.json").read_text())
    raw = gzip.decompress((FIXTURES / "DUOT-companyfacts-original.json.gz").read_bytes())
    assert sha256(raw).hexdigest() == metadata["logical_sha256"]
    return json.loads(raw), metadata, datetime.fromisoformat(metadata["source_cutoff"])


def _gain(facts: dict[str, Any], metadata: dict[str, Any], **changes: Any) -> None:
    fact = metadata["selected_facts"]["settlement"]["annual"]
    facts["facts"]["us-gaap"]["GainLossRelatedToLitigationSettlement"]["units"] = {
        "USD": [{k: v for k, v in fact.items() if k not in {"unit", "concept", "label"}} | changes]
    }


def _annual_flow(facts: dict[str, Any], metadata: dict[str, Any], **changes: Any) -> None:
    for concept in XBRL_METRICS["operating_cash_flow"]:
        facts["facts"]["us-gaap"].pop(concept, None)
    fact = metadata["selected_facts"]["operating_cash_flow"]["annual"]
    facts["facts"]["us-gaap"][fact["concept"]] = {
        "units": {
            changes.pop("unit", "USD"): [
                {k: v for k, v in fact.items() if k not in {"unit", "concept", "label"}} | changes
            ]
        }
    }


def test_original_feed_drops_only_unused_gain_preserving_selected_financial_sources(packet):
    facts, metadata, cutoff = packet
    assert primary_financial_reconciliation_accessions(facts, cutoff) == (
        set(metadata["expected_required_accessions"]) - {OLD_CASH}
    ) | {"0001079973-26-001151"}
    metrics = normalize_companyfacts(facts, cutoff)
    # The current Cash fact owns acquisition; without its original, old cash cannot stand in.
    assert "cash" not in metrics
    assert metrics["cash_primary_coverage"] == {
        "status": "primary_reconciliation_required",
        "reason": "newer_primary_cash_presentation_unreconciled",
        "accession": "0001079973-26-001151",
    }
    ocf = metrics["operating_cash_flow_ltm"]
    assert ocf["value"] == "5488279"
    assert {key: item["value"] for key, item in ocf["components"].items()} == {
        "annual": "-13748223",
        "current_ytd": "11360765",
        "prior_ytd": "-7875737",
    }
    assert {item["accession"] for item in ocf["components"].values()} == {
        "0001079973-26-000405",
        "0001079973-26-001151",
    }
    assert OLD_GAIN not in json.dumps(metrics)


@pytest.mark.parametrize(
    ("changes", "required"),
    [
        ({"end": "2025-12-31"}, True),
        ({"end": "2025-12-25"}, True),
        ({"end": "2025-12-24"}, False),
        ({"end": "2026-06-30"}, False),
        ({"end": "2025-06-30"}, False),  # LTM start is not current receipt start.
        ({"end": "2025-12-31", "filed": "2027-01-01"}, False),
        ({"end": "2025-12-31", "val": 0}, False),
        ({"end": "2025-12-31", "val": -64647}, False),
        ({"end": "2025-12-31", "form": "10-K/A"}, True),
    ],
)
def test_only_supported_prior_gain_is_a_receipt_dependency(packet, changes, required):
    facts, metadata, cutoff = packet
    _gain(facts, metadata, start="2025-01-01", **changes)
    assert (OLD_GAIN in primary_financial_reconciliation_accessions(facts, cutoff)) is required


@pytest.mark.parametrize(
    "changes",
    [
        {"unit": "EUR"},
        {"start": None},
        {"start": "2026-12-31", "end": "2026-01-01"},
        {"start": "2027-01-01", "end": "2027-12-31", "filed": "2026-09-01"},
        {"form": "8-K"},
    ],
)
def test_unknown_or_incoherent_flow_cannot_remove_requirement(packet, changes):
    facts, metadata, cutoff = packet
    _annual_flow(facts, metadata, **changes)
    assert OLD_GAIN in primary_financial_reconciliation_accessions(facts, cutoff)


def test_malformed_date_keeps_existing_fail_closed_parser_boundary(packet):
    facts, metadata, cutoff = packet
    _annual_flow(facts, metadata, start="invalid")
    with pytest.raises(ValueError, match="Invalid isoformat"):
        primary_financial_reconciliation_accessions(facts, cutoff)


def test_missing_flow_and_naive_or_local_future_clock_preserve_requirement(packet):
    facts, metadata, cutoff = packet
    assert OLD_GAIN in primary_financial_reconciliation_accessions(
        facts, cutoff.replace(tzinfo=None)
    )
    _annual_flow(facts, metadata, start="2025-10-11", end="2026-10-10")
    assert OLD_GAIN in primary_financial_reconciliation_accessions(
        facts, datetime.fromisoformat("2026-10-10T00:30:00+08:00")
    )
    for concept in XBRL_METRICS["operating_cash_flow"]:
        facts["facts"]["us-gaap"].pop(concept, None)
    assert OLD_GAIN in primary_financial_reconciliation_accessions(facts, cutoff)


@pytest.mark.parametrize("form", ["10-K", "10-K/A"])
def test_annual_only_flow_retains_aligned_gain(packet, form):
    facts, metadata, cutoff = packet
    _annual_flow(facts, metadata, form=form)
    _gain(facts, metadata, start="2024-01-01", end="2024-12-31")
    assert OLD_GAIN in primary_financial_reconciliation_accessions(facts, cutoff)


def test_independent_source_role_retains_same_accession(packet):
    facts, metadata, cutoff = packet
    gain = metadata["selected_facts"]["settlement"]["annual"]
    # The independent spend has unknown duration, so obsolete gain scope cannot dismiss it.
    facts["facts"]["us-gaap"]["PaymentsToAcquireProductiveAssets"] = {
        "units": {"USD": [{k: v for k, v in gain.items() if k not in {"unit", "concept", "start"}}]}
    }
    assert OLD_GAIN in primary_financial_reconciliation_accessions(facts, cutoff)


@pytest.mark.parametrize("ticker", ["CRI", "GIII", "XRAY", "HNI", "WEC"])
def test_existing_source_derived_sibling_selectors_are_unchanged(packet, ticker):
    _, metadata, _ = packet
    sibling = json.loads(
        (FIXTURES.parent / "current_financial_source_normalization" / f"{ticker}.json").read_text()
    )
    assert primary_financial_reconciliation_accessions(
        sibling["companyfacts"], datetime.fromisoformat(sibling["as_of"])
    ) == set(metadata["sibling_expected"][ticker])


def _live_inputs(session: Session, packet):
    facts, metadata, cutoff = packet
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    security.cik = metadata["issuer_cik"]
    manifest = issuer_filing_manifest(
        metadata["submissions"],
        security.cik,
        cutoff,
        required_accessions=primary_financial_reconciliation_accessions(facts, cutoff),
    )
    headers = _clock_headers(security, manifest, cutoff)
    for filing in manifest.filings:
        if filing.form in {"3", "4", "5"}:
            headers[filing.accession] = headers[filing.accession].model_copy(
                update={
                    "raw_bytes": headers[filing.accession].raw_bytes.replace(b"FILER:", b"ISSUER:")
                }
            )
    bodies = {
        filing.accession: headers[filing.accession].model_copy(
            update={
                "canonical_url": (
                    f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/"
                    f"{filing.accession.replace('-', '')}/{filing.primary_document}"
                ),
                "raw_bytes": (
                    f"<html><p>Synthetic authentication fixture {filing.accession}.</p></html>"
                ).encode(),
                "provider_metadata": headers[filing.accession].provider_metadata
                | {
                    "primary_document": filing.primary_document,
                    "primary_document_resolved": True,
                },
            }
        )
        for filing in manifest.filings
    }
    return security, manifest, headers, bodies


def test_live_manifest_and_fresh_version_persistence_leave_old_receipt_immutable(session, packet):
    facts, metadata, cutoff = packet
    security, manifest, headers, bodies = _live_inputs(session, packet)
    old_metrics = {"sec_filing_evidence_manifest": deepcopy(metadata["captured_manifest"])}
    old = FundamentalSnapshot(
        security_id=security.id,
        as_of=cutoff - timedelta(seconds=1),
        metrics=deepcopy(old_metrics),
        calculation_version="sec-companyfacts.v16",
        source_document_ids=[OLD_GAIN],
        fiscal_period="latest_available",
    )
    session.add(old)
    session.flush()
    store = MemoryObjectStore()
    payload = persist_issuer_filing_manifest(
        session, store, security, manifest, bodies, clock_headers=headers
    )
    assert payload["complete"] is True, payload
    expected = set(metadata["captured_manifest"]["listed_accessions"]) - {OLD_GAIN, OLD_CASH}
    assert set(payload["listed_accessions"]) == expected
    assert payload["latest_periodic_accession"] == "0001079973-26-001151"
    assert payload["manifest_hash"] != old_metrics["sec_filing_evidence_manifest"]["manifest_hash"]
    assert set(payload["clock_sources"]) == expected
    assert all(item["status"] == "persisted" for item in payload["documents"])
    current = persist_fundamentals(
        session,
        security,
        facts,
        cutoff,
        filing_evidence_manifest=payload,
        raw_object_key=f"sec_companyfacts/e7/{metadata['logical_sha256']}-0001396536",
    )
    assert current.id != old.id and current.calculation_version == COMPANYFACTS_CALCULATION_VERSION
    assert OLD_GAIN not in current.source_document_ids
    assert OLD_CASH not in current.source_document_ids
    assert "cash" not in current.metrics
    assert current.metrics["cash_primary_coverage"]["accession"] == "0001079973-26-001151"
    assert current.metrics["operating_cash_flow_ltm"]["value"] == "5488279"
    assert (
        persist_fundamentals(
            session,
            security,
            facts,
            cutoff,
            filing_evidence_manifest=payload,
            raw_object_key=f"sec_companyfacts/e7/{metadata['logical_sha256']}-0001396536",
        ).id
        == current.id
    )
    session.refresh(old)
    assert old.metrics == old_metrics and old.calculation_version == "sec-companyfacts.v16"


@pytest.mark.parametrize("bad_source", ["hash", "clock"])
def test_current_required_authentication_failure_still_blocks_manifest(session, packet, bad_source):
    _, _, cutoff = packet
    security, manifest, headers, bodies = _live_inputs(session, packet)
    store = MemoryObjectStore()
    first = persist_issuer_filing_manifest(
        session, store, security, manifest, bodies, clock_headers=headers
    )
    assert first["complete"] is True, first
    target = manifest.latest_periodic_accession
    original = bodies[target]
    if bad_source == "hash":
        bodies[target] = original.model_copy(update={"raw_bytes": b"Different replacement bytes."})
    else:
        headers[target] = headers[target].model_copy(
            update={
                "raw_bytes": headers[target].raw_bytes.replace(b"20260819", b"20270101"),
            }
        )
    second = persist_issuer_filing_manifest(
        session, store, security, manifest, bodies, clock_headers=headers
    )
    assert second["complete"] is False
    assert target in second["incomplete_reason"]
    if bad_source == "hash":
        assert any(
            d["accession"] == target and d["status"] == "unresolved" for d in second["documents"]
        )
    else:
        assert target not in second["clock_sources"]
    assert session.scalar(select(Document).where(Document.provider_id == target)) is not None
