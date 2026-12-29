"""A known capital gap stays a refusal; it must not become a system error."""

from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import pytest

from quant_research.clock import utc_now
from quant_research.db.models import (
    Candidate,
    CapitalStructureSnapshot,
    Document,
    EvidenceItem,
    FundamentalSnapshot,
    Security,
    Source,
)
from quant_research.domain.enums import DetectorType
from quant_research.payload_hash import hash_payload
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.capital import selected_capital_metric
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.services.autonomous_research import AutonomousResearchPolicy
from quant_research.services.fundamentals import (
    CAPITAL_STRUCTURE_CALCULATION_VERSION,
    capital_inputs_are_compatible,
)
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash
from quant_research.services.sec_obligation_resolution import candidate_claims_resolution
from tests.test_capital_balance_sheet_reconciliation import documents, packet
from tests.test_current_capital_reconciliation import _clone
from tests.test_period_repurchase_corroboration import FIXTURE

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


@pytest.fixture(scope="module")
def source_packet():
    cutoff = datetime.fromisoformat(FIXTURE["as_of"])
    metrics = normalize_companyfacts(
        packet("YELP")["facts"], cutoff, primary_documents=documents("YELP")
    )
    metrics["sec_filing_evidence_manifest"] = FIXTURE["fundamentals"]["metrics"][
        "sec_filing_evidence_manifest"
    ]
    sources = {item["id"]: item for item in FIXTURE["sources"]}
    native = {
        "security": FIXTURE["security"],
        "fundamental": FIXTURE["fundamentals"],
        "documents": [d | {"source": sources[d["source_id"]]} for d in FIXTURE["documents"]],
    }
    return native, metrics, cutoff


@pytest.fixture
def held_inputs(source_packet):
    native, metrics, cutoff = source_packet
    fund = _clone(FundamentalSnapshot, native["fundamental"])
    fund.metrics = deepcopy(metrics)
    fund.as_of = cutoff
    fund.calculation_version = COMPANYFACTS_CALCULATION_VERSION
    capital = CapitalStructureSnapshot(id=uuid4(), security_id=fund.security_id)
    security = _clone(Security, native["security"])
    documents = [_clone(Document, data) for data in native["documents"]]
    for document, data in zip(documents, native["documents"], strict=True):
        document.source = _clone(Source, data["source"])
    candidate = Candidate(
        id=uuid4(), security_id=security.id, detector_type=DetectorType.REVERSE_EXPECTATIONS
    )
    evidence = EvidenceItem(
        id=uuid4(),
        candidate_id=candidate.id,
        provenance={
            "fundamental_snapshot_id": str(uuid4()),
            "capital_structure_snapshot_id": str(capital.id),
        },
    )
    # Controlled financial hold with real original-source metadata. This does not
    # claim the authentic YELP repurchase is unresolved; EXE is separately replayed.
    ledger = fund.metrics["current_capital_reconciliation"]
    ledger.update(
        status="reconciliation_required",
        reason="completed_capital_transaction_terms_unreconciled",
        unresolved=["completed transaction requires cash reconciliation"],
    )
    ledger["component_status"]["cash"] = "reconciliation_required"
    session = Mock()
    session.get.return_value = security
    session.scalars.side_effect = [[evidence], documents]
    session.scalar.side_effect = [fund, capital]
    return session, candidate, fund, capital, evidence, documents


def resolve(inputs):
    session, candidate, fund, capital, *_ = inputs
    return candidate_claims_resolution(
        session, candidate, fundamental_snapshot=fund, capital_structure=capital
    )


def test_known_hold_refuses_without_mutating_old_authority(held_inputs):
    session, _, fund, capital, evidence, _ = held_inputs
    before = deepcopy(evidence.provenance)
    assert not capital_inputs_are_compatible(capital, fund)
    with pytest.raises(ResearchReadinessError, match="current_capital_reconciliation_required"):
        resolve(held_inputs)
    assert evidence.provenance == before
    session.add.assert_not_called()
    session.commit.assert_not_called()


def test_ordinary_preparation_reports_financial_hold_without_writers(held_inputs):
    session, candidate, _, _, evidence, _ = held_inputs
    before = deepcopy(evidence.provenance)
    workflow, prepared, blocked = Mock(), [], []
    AutonomousResearchPolicy(session, None, None)._prepare_candidate(
        candidate, None, workflow, prepared, blocked
    )
    assert prepared == []
    assert len(blocked) == 1
    assert blocked[0]["category"] == "financial_eligibility"
    assert blocked[0]["reason"].startswith("current_capital_reconciliation_required:")
    assert workflow.mock_calls == []  # No snapshot, risk, approval, or intent writer.
    assert evidence.provenance == before
    session.add.assert_not_called()
    session.commit.assert_not_called()
    session.rollback.assert_called_once()


@pytest.mark.parametrize(
    "defect",
    [
        "missing_receipt",
        "old_producer",
        "future_fundamental",
        "wrong_contract",
        "supported",
        "wrong_reason",
        "empty_unresolved",
        "malformed_unresolved",
        "missing_component",
        "unknown_component",
        "unhashable_component",
        "no_component_hold",
        "wrong_cik",
        "wrong_issuer",
        "anchor_value",
        "anchor_nonfinite",
        "anchor_unit",
        "anchor_currency",
        "anchor_date",
        "anchor_accession",
        "anchor_concept",
        "anchor_missing",
        "missing_source",
        "wrong_source_hash",
        "wrong_source_clock",
        "extra_source",
        "missing_manifest_hash",
        "rehashed_manifest_source",
        "rehashed_manifest_clock",
        "rehashed_past_clock",
        "future_observation",
        "missing_document",
    ],
)
def test_unestablished_hold_preserves_integrity_failure(held_inputs, defect):
    session, _, fund, capital, evidence, documents = held_inputs
    before = deepcopy(evidence.provenance)
    metrics = fund.metrics
    ledger = metrics["current_capital_reconciliation"]
    manifest = metrics["sec_filing_evidence_manifest"]
    entry = next(e for e in manifest["documents"] if e["accession"] == metrics["cash"]["accession"])
    if defect == "missing_receipt":
        metrics.pop("current_capital_reconciliation")
    elif defect == "future_fundamental":
        fund.as_of = utc_now() + timedelta(days=1)
    elif defect == "old_producer":
        fund.calculation_version = "sec-companyfacts.v0"
    elif defect in {"wrong_contract", "supported", "wrong_reason"}:
        ledger[
            {"wrong_contract": "contract", "supported": "status", "wrong_reason": "reason"}[defect]
        ] = "unsupported"
    elif defect in {"empty_unresolved", "malformed_unresolved"}:
        ledger["unresolved"] = [] if defect == "empty_unresolved" else [None]
    elif defect == "missing_component":
        ledger["component_status"].pop("debt_total")
    elif defect in {"unknown_component", "unhashable_component"}:
        ledger["component_status"]["cash"] = "unknown" if defect == "unknown_component" else []
    elif defect == "no_component_hold":
        ledger["component_status"] = dict.fromkeys(ledger["component_status"], "supported")
    elif defect == "wrong_cik":
        ledger["issuer_cik"] = "0000000001"
    elif defect == "wrong_issuer":
        capital.security_id = uuid4()
    elif defect == "anchor_value":
        ledger["anchors"]["cash"]["value"] = "1"
    elif defect.startswith("anchor_"):
        field, value = {
            "anchor_nonfinite": ("value", "NaN"),
            "anchor_unit": ("unit", "shares"),
            "anchor_currency": ("currency", "EUR"),
            "anchor_date": ("end", "2100-01-01"),
            "anchor_accession": ("accession", "invalid"),
            "anchor_concept": ("concept", ""),
            "anchor_missing": ("value", None),
        }[defect]
        metrics["cash"][field] = ledger["anchors"]["cash"][field] = value
    elif defect == "missing_source":
        ledger["source_inventory"] = []
    elif defect in {"wrong_source_hash", "wrong_source_clock"}:
        ledger["source_inventory"][0][
            "raw_sha256" if defect == "wrong_source_hash" else "accepted_at"
        ] = "wrong"
    elif defect == "extra_source":
        ledger["source_inventory"].append(deepcopy(ledger["source_inventory"][0]))
    elif defect == "missing_manifest_hash":
        manifest.pop("manifest_hash")
    elif defect == "rehashed_manifest_source":
        entry["sha256"] = entry["fetch_provenance"]["raw_sha256"] = "0" * 64
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    elif defect == "rehashed_manifest_clock":
        entry["accepted_at"] = entry["public_available_at"] = "2100-01-01T00:00:00+00:00"
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    elif defect == "rehashed_past_clock":
        wrong = (datetime.fromisoformat(entry["accepted_at"]) - timedelta(days=1)).isoformat()
        entry["accepted_at"] = entry["public_available_at"] = wrong
        entry["fetch_provenance"]["accepted_at"] = wrong
        entry["fetch_provenance"]["published_at"] = wrong
        manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
    elif defect == "future_observation":
        next(d for d in documents if str(d.id) == entry["document_id"]).retrieved_at = (
            fund.as_of + timedelta(seconds=1)
        )
    elif defect == "missing_document":
        session.scalars.side_effect = [[evidence], []]
    with pytest.raises(ValueError, match="stale|issuer"):
        resolve(held_inputs)
    assert evidence.provenance == before
    session.add.assert_not_called()


def test_compatible_capital_with_stale_claims_is_still_integrity_error(held_inputs, source_packet):
    _, _, fund, capital, *_ = held_inputs
    fund.metrics = deepcopy(source_packet[1])
    capital.calculation_version = CAPITAL_STRUCTURE_CALCULATION_VERSION
    capital.cash = Decimal(selected_capital_metric(fund.metrics, "cash")["value"])
    capital.debt = Decimal(selected_capital_metric(fund.metrics, "debt_total")["value"])
    capital.source_document_ids = [
        "current_capital_sha256:" + hash_payload(fund.metrics["current_capital_reconciliation"])
    ]
    assert capital_inputs_are_compatible(capital, fund)
    with pytest.raises(ValueError, match="stale"):
        resolve(held_inputs)


def test_current_duplicate_authorities_are_not_reclassified(held_inputs):
    session, _, fund, capital, evidence, _ = held_inputs
    evidence.provenance.update(
        fundamental_snapshot_id=str(fund.id), capital_structure_snapshot_id=str(capital.id)
    )
    session.scalars.side_effect = [[evidence, evidence]]
    with pytest.raises(ValueError, match="ambiguous"):
        resolve(held_inputs)
    session.add.assert_not_called()
