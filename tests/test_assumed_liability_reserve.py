"""Real current SEC operands; a conservative reserve is never a cash maximum."""

from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest

from quant_research.db.models import Document
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.normalize import normalize_document
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_policy import decision_sensitivity_contract
from quant_research.services.sec_obligation_resolution import (
    CLAIMS_GAP,
    authenticate_reserve_originals,
    claims_adjustment,
    resolve_cash_obligations,
)
from quant_research.storage import MemoryObjectStore
from tests.test_capital_balance_sheet_reconciliation import current, documents, packet

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
PERIOD = date(2026, 6, 30)


@pytest.fixture(scope="module")
def primary_metrics():
    return normalize_companyfacts(
        packet("YELP")["facts"],
        datetime.fromisoformat(packet("YELP")["cutoff"]),
        primary_documents=documents("YELP"),
    )


def inputs(primary_metrics):
    raw = current("YELP")
    normalized = normalize_document(raw)
    document = Document(
        id=uuid4(),
        provider_id=raw.provider_id,
        canonical_url=str(raw.canonical_url),
        normalized_text=normalized.text,
        sha256=sha256(raw.raw_bytes).hexdigest(),
        normalized_text_sha256=sha256(normalized.text.encode()).hexdigest(),
        provider_metadata=raw.provider_metadata,
        title=raw.title,
        content_type=raw.content_type,
        published_at=raw.published_at,
        first_seen_at=raw.first_seen_at,
        retrieved_at=raw.retrieved_at,
        effective_at=raw.effective_at,
    )
    document._related_sources = []
    for annual in documents("YELP"):
        if annual.provider_id == raw.provider_id:
            continue
        annual_text = normalize_document(annual).text
        document._related_sources.append(
            Document(
                id=uuid4(),
                provider_id=annual.provider_id,
                canonical_url=str(annual.canonical_url),
                normalized_text=annual_text,
                sha256=sha256(annual.raw_bytes).hexdigest(),
                normalized_text_sha256=sha256(annual_text.encode()).hexdigest(),
                provider_metadata=annual.provider_metadata,
                title=annual.title,
                content_type=annual.content_type,
                published_at=annual.published_at,
                first_seen_at=annual.first_seen_at,
                retrieved_at=annual.retrieved_at,
                effective_at=annual.effective_at,
            )
        )
    # The resolver consumes the completed manifest gate. Full manifest/source
    # authentication is independently exercised at publication and replay boundaries.
    screen = {
        "coverage_status": "complete",
        "manifest_hash_valid": True,
        "periodic_document_id": str(document.id),
        "issuer_cik": "0001345016",
        "matching_claim_documents": [],
        "manifest_hash": "authenticated-test-scope",
    }
    return document, deepcopy(primary_metrics), screen


def resolve(document, metrics, screen):
    return resolve_cash_obligations(
        screen,
        {str(item.id): item for item in [document, *document._related_sources]},
        PERIOD,
        currency="USD",
        capital_metrics=metrics,
    )


def test_original_keeps_debt_reserve_and_incremental_tax_assumption_distinct(primary_metrics):
    document, metrics, screen = inputs(primary_metrics)
    result = resolve(document, metrics, screen)
    assert result["status"] == "assumed_reserve"
    assert claims_adjustment(result) == Decimal("300062000")
    assert Decimal(result["liability_reserve_amount"]) == Decimal("214162000")
    assert Decimal(result["service_reserve_amount"]) == Decimal("30000000")
    assert Decimal(result["uncertain_tax_incremental_reserve_amount"]) == Decimal("55900000")
    assert Decimal(result["overlap_endpoint_amount"]) == Decimal("244162000")
    assert result["capital_source"]["reported_debt"] == "100000000"
    assert "upper_bound" not in result and "lower_bound" not in result
    holdbacks = [item for item in result["obligations"] if item["kind"] == "acquisition_holdbacks"]
    assert {item["subject"]: Decimal(item["current_nominal_amount"]) for item in holdbacks} == {
        "Hatch": Decimal("4500000"),
        "RepairPal": Decimal("7300000"),
    }
    assert all(item["purchase_date_fair_value_is_not_cash_maximum"] for item in holdbacks)
    sources = {str(item.id): item for item in [document, *document._related_sources]}
    for item in result["obligations"] + result["inventory"]:
        source = sources[item["document_id"]]
        assert (
            source.normalized_text[item["evidence_start"] : item["evidence_end"]]
            == item["evidence_text"]
        )
        assert item["document_sha256"] == source.sha256
    assert {item["kind"] for item in result["inventory"]} >= {
        "tax_benefit_scope",
        "repatriation_contingency",
        "uncertain_tax_cash",
        "ordinary_purchase_commitments",
        "ordinary_legal_risk",
        "ordinary_indemnities",
        "repurchase_activity",
        "repurchase_excise",
        "operating_leases",
    }
    assert metrics == primary_metrics


@pytest.mark.parametrize(
    "damage",
    [
        "source_hash",
        "source_url",
        "period",
        "currency",
        "duplicate_operand",
        "forged_amount",
        "debt_overlap",
        "old_liability_bound",
        "incomplete",
        "overflow",
        "unmatched_claim",
        "normalized_hash",
    ],
)
def test_reserve_rejects_unreconciled_source_context(primary_metrics, damage):
    document, metrics, screen = inputs(primary_metrics)
    debt = metrics["debt_total"]
    proof = debt["primary_reconciliation"]
    if damage == "source_hash":
        proof["raw_sha256"] = "0" * 64
    elif damage == "source_url":
        proof["source_url"] = "https://example.com/wrong-issuer"
    elif damage == "period":
        debt["end"] = "2025-12-31"
    elif damage == "currency":
        debt["currency"] = "CAD"
    elif damage == "duplicate_operand":
        proof["liability_rows"].append(proof["liability_rows"][0])
    elif damage == "forged_amount":
        proof["liability_rows"][0]["value"] = "1"
    elif damage == "debt_overlap":
        debt["components"]["OtherLiabilitiesNoncurrent"] = {}
    elif damage == "old_liability_bound":
        metrics["debt_upper_bound"] = {"upper_bound": "314162000"}
    elif damage == "incomplete":
        screen["coverage_status"] = "incomplete"
    elif damage == "overflow":
        screen["claim_match_overflow"] = True
    elif damage == "unmatched_claim":
        screen["matching_claim_documents"] = [{"document_id": str(document.id)}]
    elif damage == "normalized_hash":
        document.normalized_text_sha256 = "0" * 64
    assert resolve(document, metrics, screen)["status"] == "blocked"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            "$ 1.7 million and $ 2.8 million of holdbacks",
            "$ 1.7 million and $ 222.8 million of holdbacks",
        ),
        (
            "and $ 2.8 million, which is being held back",
            "and $ 2.8 billion, which is being held back",
        ),
        ("of Hatch were converted", "of AnotherCompany were converted"),
        ("as of June 30, 2026. Pursuant", "as of December 31, 2025. Pursuant"),
        ("payments are contingent on future service", "payments are payable in shares"),
        (
            "post-combination expenses rather than as part",
            "variable settlement rather than as part",
        ),
        (
            "6. ACQUISITIONS\n",
            "6. ACQUISITIONS\nThe undiscounted additional cash is $500 million.\n",
        ),
        (
            "not able to reasonably estimate the timing of future cash flows",
            "able to estimate the timing of future cash flows",
        ),
        ("future U.S. cash generation to be sufficient", "foreign remittances to be required"),
    ],
)
def test_unknown_or_changed_economics_never_reuse_reserve(primary_metrics, before, after):
    document, metrics, screen = inputs(primary_metrics)
    assert before in document.normalized_text
    document.normalized_text = document.normalized_text.replace(before, after)
    # Isolate parsing from the independent raw/digest authentication gate.
    document.normalized_text_sha256 = sha256(document.normalized_text.encode()).hexdigest()
    assert resolve(document, metrics, screen)["status"] == "blocked"


def test_assumed_sensitivity_keeps_actual_entry_hurdle_and_requires_matching_source(
    primary_metrics,
):
    document, metrics, screen = inputs(primary_metrics)
    resolution = resolve(document, metrics, screen)
    assumptions = {
        "common_equity_claims_resolution": resolution,
        "decision_sensitivities": [
            {
                "gap": CLAIMS_GAP,
                "status": "assumed_reserve",
                "source_resolution": resolution,
                "base_value_per_share": "40",
                "downside_value_per_share": "20",
            }
        ],
    }
    _, failures = decision_sensitivity_contract(
        assumptions,
        unresolved_gaps=[CLAIMS_GAP],
        current_price=Decimal("39"),
    )
    assert failures == ["decision_sensitivity_crosses_entry_ceiling:" + CLAIMS_GAP]
    assumptions["common_equity_claims_resolution"] = {}
    _, failures = decision_sensitivity_contract(
        assumptions,
        unresolved_gaps=[CLAIMS_GAP],
        current_price=Decimal("10"),
    )
    assert failures == ["invalid_decision_sensitivity:" + CLAIMS_GAP]


@pytest.mark.parametrize("annual", [False, True])
@pytest.mark.parametrize(
    "paragraph",
    [
        "The Company has an additional $500 million acquisition holdback payable to former owners.",
        "The Company owes a $500.1 million holdback to former owners.",
    ],
)
def test_every_current_and_annual_holdback_paragraph_requires_disposition(
    primary_metrics, annual, paragraph
):
    document, metrics, screen = inputs(primary_metrics)
    target = document._related_sources[0] if annual else document
    target.normalized_text += "\n" + paragraph
    target.normalized_text_sha256 = sha256(target.normalized_text.encode()).hexdigest()
    assert resolve(document, metrics, screen)["status"] == "blocked"


@pytest.mark.parametrize(
    "original",
    [
        "does not believe that the final outcome of any claims arising in the ordinary "
        "course of business will have a material effect",
        "does not believe that the outcome of any claims under the indemnification "
        "arrangements will have a material effect",
    ],
)
def test_legal_assessment_requires_the_actual_negative_materiality_assertion(
    primary_metrics, original
):
    document, metrics, screen = inputs(primary_metrics)
    assert original in document.normalized_text
    document.normalized_text = document.normalized_text.replace(
        original, "does not believe that it can estimate the loss and expects a material effect"
    )
    document.normalized_text_sha256 = sha256(document.normalized_text.encode()).hexdigest()
    assert resolve(document, metrics, screen)["status"] == "blocked"


@pytest.mark.parametrize("annual", [False, True])
@pytest.mark.parametrize("heading", ["Indemnification Agreements", "Revolving Credit Facility"])
def test_separate_material_legal_obligation_is_not_covered_by_benign_boilerplate(
    primary_metrics, annual, heading
):
    document, metrics, screen = inputs(primary_metrics)
    target = document._related_sources[0] if annual else document
    target.normalized_text = target.normalized_text.replace(
        "\n" + heading + "\n",
        "\nThe Company has agreed to pay $500 million in damages to settle a lawsuit "
        "during the next quarter.\n" + heading + "\n",
    )
    target.normalized_text_sha256 = sha256(target.normalized_text.encode()).hexdigest()
    assert resolve(document, metrics, screen)["status"] == "blocked"


def test_appended_exceptional_payment_does_not_inherit_ordinary_purchase_disposition(
    primary_metrics,
):
    document, metrics, screen = inputs(primary_metrics)
    document.normalized_text = document.normalized_text.replace(
        "is expected to be paid within the next 12 months.",
        "is expected to be paid within the next 12 months. The Company also owes "
        "$500 million in settlement damages.",
    )
    document.normalized_text_sha256 = sha256(document.normalized_text.encode()).hexdigest()
    assert resolve(document, metrics, screen)["status"] == "blocked"


@pytest.mark.parametrize(
    "defect", [None, "current_text", "annual_text", "body_hash", "missing", "capability"]
)
def test_reserve_reproduces_exact_legal_text_from_retained_originals(primary_metrics, defect):
    document, metrics, screen = inputs(primary_metrics)
    resolution = resolve(document, metrics, screen)
    rows = {str(item.id): item for item in [document, *document._related_sources]}
    raw_by_accession = {item.provider_id: item for item in documents("YELP")}
    store = MemoryObjectStore()
    for item in rows.values():
        item.object_key = store.put_immutable(
            "sec_edgar", item.provider_id, raw_by_accession[item.provider_id].raw_bytes
        )
    if defect in {"current_text", "annual_text"}:
        target = document if defect == "current_text" else document._related_sources[0]
        target.normalized_text += "\nForged source sentence."
        target.normalized_text_sha256 = sha256(target.normalized_text.encode()).hexdigest()
    elif defect == "body_hash":
        store.objects[document.object_key] += b"changed"
    elif defect == "missing":
        del store.objects[document._related_sources[0].object_key]
    if defect:
        with pytest.raises((ValueError, ResearchReadinessError)):
            authenticate_reserve_originals(
                resolution, rows, object_store=object() if defect == "capability" else store
            )
    else:
        authenticate_reserve_originals(resolution, rows, object_store=store)
