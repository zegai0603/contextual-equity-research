"""Settle claim keyword hits with the amounts the issuer tagged in the same filing.

A hit in the tagged periodic filing is dismissed only when the tags answer its family: zero
preferred outstanding, a tagged contingent-consideration balance or a tagged TRA liability.
Tagged non-zero amounts become senior-claim deductions whether or not any text mentions them.
Hits in later filings, and families the filing does not tag, stay for the untagged fallback.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from quant_research.processing.tagged_claims import TAGGED_SENIOR_CLAIMS_CONTRACT

UNTAGGED_CLAIM_HAIRCUT = Decimal("0.10")
_PREFERRED_TERMS = {"preferred stock", "preferred shares"}
# Deferred consideration is a fixed payable that the contingent-consideration tag does not cover.
_CONTINGENT_TERMS = {
    "contingent consideration",
    "earnout",
    "earn-out",
    "performance-based consideration",
}
_TRA_TERMS = {"tax receivable agreement"}


def current_tagged_claims(
    metrics: dict[str, Any], accession: str | None, issuer_cik: str | None
) -> dict[str, Any] | None:
    tags = metrics.get("tagged_senior_claims")
    if (
        not isinstance(tags, dict)
        or tags.get("contract") != TAGGED_SENIOR_CLAIMS_CONTRACT
        or not accession
        or tags.get("accession") != accession
        or tags.get("issuer_cik") != (issuer_cik or "").zfill(10)
        or tags.get("currency") != "USD"
        or not isinstance(tags.get("families"), dict)
    ):
        return None
    return tags


def _status(tags: dict[str, Any], family: str) -> str:
    return str((tags["families"].get(family) or {}).get("status") or "untagged")


def _amount(tags: dict[str, Any], family: str) -> Decimal:
    return Decimal(str((tags["families"].get(family) or {}).get("amount") or "0"))


def tagged_dismissal_reason(term: str, tags: dict[str, Any]) -> str | None:
    term = term.casefold()
    if term in _PREFERRED_TERMS:
        if _status(tags, "preferred") == "tagged_zero" and _status(tags, "temporary_equity") in {
            "tagged_zero",
            "untagged",
        }:
            return "tagged_zero_preferred_outstanding"
        if "tagged_amount" in {_status(tags, "preferred"), _status(tags, "temporary_equity")}:
            return "tagged_preferred_deducted"
    if term in _CONTINGENT_TERMS:
        payable = _status(tags, "contingent_consideration_liability")
        if payable in {"tagged_zero", "tagged_amount"}:
            return "tagged_contingent_consideration_deducted"
        # Contingent consideration owed is booked at fair value; a filing that tags only a
        # receivable (an earnout owed to the issuer for a sale) reports no payable to deduct.
        if payable == "untagged" and _status(tags, "contingent_consideration_asset") == (
            "tagged_amount"
        ):
            return "tagged_contingent_consideration_receivable"
    if term in _TRA_TERMS and _status(tags, "tra_liability") in {"tagged_zero", "tagged_amount"}:
        return "tagged_tra_liability_deducted"
    return None


def tagged_claim_obligations(
    tags: dict[str, Any], period_end: str, periodic_document: Any
) -> list[dict[str, Any]]:
    """One deduction per tagged family; preferred and mezzanine equity count once, at the larger."""
    items = (
        ("tagged_preferred", ("preferred", "temporary_equity")),
        ("tagged_contingent_consideration", ("contingent_consideration_liability",)),
        ("tagged_tra_liability", ("tra_liability",)),
    )
    obligations = []
    for kind, families in items:
        amount = max(_amount(tags, family) for family in families)
        if amount <= 0:
            continue
        obligations.append(
            {
                "kind": kind,
                "lower_bound": str(amount),
                "upper_bound": str(amount),
                "unit": "USD",
                "period_end": period_end,
                "ownership": "issuer_reported_balance",
                "balance_sheet_incidence": "tagged_balance_outside_reported_debt",
                "document_id": str(periodic_document.id),
                "accession": tags["accession"],
                "document_sha256": periodic_document.sha256,
                "source_url": periodic_document.canonical_url,
                "evidence_start": 0,
                "evidence_end": 0,
                "tagged_facts": {family: tags["families"][family]["facts"] for family in families},
                "timing_assumption": "tagged_balance_deducted_once_no_tax_benefit",
            }
        )
    return obligations
