from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from hashlib import sha256
from time import monotonic
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.util import identity_key

from quant_research.clock import utc_datetime
from quant_research.clock import utc_now as clock_utc_now
from quant_research.db.models import (
    CapitalStructureSnapshot,
    FundamentalSnapshot,
    PriceBar,
    Security,
    SecurityEligibilitySnapshot,
)
from quant_research.domain.financials import MetricUnit
from quant_research.domain.source_schemas import MarketBar, RawDocument
from quant_research.payload_hash import hash_payload
from quant_research.processing.companyfacts import (
    COMPANYFACTS_CALCULATION_VERSION as _COMPANYFACTS_CALCULATION_VERSION,
)
from quant_research.processing.companyfacts.capital import selected_capital_metric
from quant_research.processing.companyfacts.normalization import (
    normalize_companyfacts as _normalize_companyfacts,
)
from quant_research.processing.share_basis import SHARE_ACTIONS_CONTRACT, reconcile_share_basis
from quant_research.services.dividend_currency import resolve_dividend_currencies
from quant_research.services.market_calendar import (
    daily_observation_available_at,
    is_us_equity_session,
    latest_completed_us_equity_session,
)
from quant_research.services.research_intents import (
    invalidate_trade_intents,
    lock_security_candidates,
    observe_held_security_change,
)
from quant_research.services.universe import capture_security_eligibility, eligibility_snapshots_at

CAPITAL_STRUCTURE_CALCULATION_VERSION = "static-capital-claims.v7"
BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION = "static-capital-claims-upper-bound.v2"
# A fundamentals row that only carries a newer market-wide corporate-action ledger forward.
SHARE_ACTIONS_RENEWAL = "share_actions_renewal"
SHARE_ACTIONS_RENEWAL_CONTRACT = "share-actions-renewal.v1"
SHARE_ACTIONS_RENEWAL_CHUNK = 100
# Evidence readers re-prove carried SEC facts at the renewal's as_of; bound that drift (the
# ECB reference rate, for one, must be at most five days old) and leave older facts to SEC.
SHARE_ACTIONS_RENEWAL_MAX_FACT_AGE = timedelta(days=5)
# A fundamentals row appended when an issuer's SEC inventory is reacquired unchanged on a later
# UTC day or session: it carries the last full normalization's facts, proven unchanged over the
# elapsed dates (services/filing_inventory_renewal.py).
SEC_INVENTORY_RENEWAL = "sec_inventory_renewal"
SEC_INVENTORY_RENEWAL_CONTRACT = "sec-inventory-renewal.v1"
# The roll-forward's drift bound, measured from the last full SEC normalization.
SEC_INVENTORY_RENEWAL_MAX_AGE = SHARE_ACTIONS_RENEWAL_MAX_FACT_AGE
LIQUIDITY_LOOKBACK_OBSERVATIONS = 20
CONSOLIDATED_FEED_PRIORITY = {
    "sip": 300,
    "databento_equs_summary_1d": 200,
}


def has_reported_noncontrolling_interests(fundamentals: FundamentalSnapshot | None) -> bool:
    coverage = fundamentals.metrics.get("noncontrolling_ownership") if fundamentals else None
    return isinstance(coverage, dict) and coverage.get("status") == "reported_interests"


def has_unreconciled_current_financing_claims(fundamentals: FundamentalSnapshot | None) -> bool:
    review = fundamentals.metrics.get("current_financing_claim_review") if fundamentals else None
    return isinstance(review, dict) and review.get("status") == "current_lease_split_unreconciled"


def _parse_period_end(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def is_share_actions_renewal(fundamentals: FundamentalSnapshot) -> bool:
    """A row written by ``roll_forward_share_action_coverage``, not by an SEC refresh."""
    return SHARE_ACTIONS_RENEWAL in (fundamentals.metrics or {})


def sec_normalization_as_of(metrics: dict[str, Any], as_of: datetime) -> datetime | None:
    """When the SEC facts a row carries were last fully normalized; ``None`` if unreadable.

    Both renewal kinds copy earlier facts and record that normalization's ``base_as_of``; an
    unmarked row was normalized at its own ``as_of``.
    """
    for key in (SHARE_ACTIONS_RENEWAL, SEC_INVENTORY_RENEWAL):
        marker = metrics.get(key)
        if marker is None:
            continue
        try:
            return utc_datetime(datetime.fromisoformat(str(marker["base_as_of"])))
        except (KeyError, TypeError, ValueError):
            return None
    return utc_datetime(as_of)


def fundamental_decision_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    """Compare financial and evidence state without observation-only metadata."""

    result = {
        key: value
        for key, value in metrics.items()
        if key
        not in {
            "share_actions_coverage",
            "share_basis",
            SHARE_ACTIONS_RENEWAL,
            SEC_INVENTORY_RENEWAL,
        }
    }
    manifest = metrics.get("sec_filing_evidence_manifest")
    if isinstance(manifest, dict):
        compared_manifest = {
            key: value for key, value in manifest.items() if key not in {"cutoff", "manifest_hash"}
        }
        documents = manifest.get("documents")
        if isinstance(documents, list):
            compared_documents = []
            for entry in documents:
                if isinstance(entry, dict):
                    entry = {
                        key: value for key, value in entry.items() if key != "delivery_variation"
                    }
                receipt = entry.get("rejected_receipt") if isinstance(entry, dict) else None
                source = receipt.get("source") if isinstance(receipt, dict) else None
                if isinstance(receipt, dict) and isinstance(source, dict):
                    entry = entry | {
                        "rejected_receipt": receipt
                        | {
                            "source": {
                                key: value
                                for key, value in source.items()
                                if key not in {"first_seen_at", "retrieved_at"}
                            }
                        }
                    }
                compared_documents.append(entry)
            compared_manifest["documents"] = compared_documents
        result["sec_filing_evidence_manifest"] = compared_manifest
    coverage = metrics.get("share_actions_coverage", {})
    result["share_actions"] = sorted(
        (
            {
                key: value
                for key, value in action.items()
                if key not in {"retrieved_at", "source_reference"}
            }
            for action in coverage.get("actions", [])
        ),
        key=lambda action: str(action.get("id", "")),
    )
    basis = metrics.get("share_basis", {})
    result["share_basis_state"] = {
        key: basis.get(key) for key in ("status", "shares", "factor", "source_accession", "reason")
    }
    return result


def _same_financial_inputs(
    latest: FundamentalSnapshot,
    metrics: dict[str, Any],
    *,
    price_as_of: datetime | None,
    as_of: datetime,
) -> bool:
    old = {k: v for k, v in latest.metrics.items() if k != "sec_filing_evidence_manifest"}
    new = {k: v for k, v in metrics.items() if k != "sec_filing_evidence_manifest"}
    if old == new:
        return True
    previous = old.pop("share_actions_coverage", None)
    incoming = new.pop("share_actions_coverage", None)
    old_basis = old.pop("share_basis", None)
    new_basis = new.pop("share_basis", None)
    if old != new or not isinstance(previous, dict) or not isinstance(incoming, dict):
        return False

    def clock(value: object) -> datetime:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("unknown_action_clock")
        return parsed.astimezone(UTC)

    try:
        cutoff = clock(as_of)
        observed = clock(previous["observed_at"])
        renewed = clock(incoming["observed_at"])
        reference = str(previous["source_reference"])
        renewed_reference = str(incoming["source_reference"])
        reference_pattern = r"alpaca_corporate_actions/([0-9a-f]{2})/([0-9a-f]{64})-" + re.escape(
            f"{previous['start']}:{previous['end']}"
        )
        sources = [
            re.fullmatch(reference_pattern, value) for value in (reference, renewed_reference)
        ]
        if (
            any(source is None or not source[2].startswith(source[1]) for source in sources)
            or previous.get("contract") != "share-actions.v1"
            or previous.get("complete") is not True
            or previous.get("source") != "alpaca_corporate_actions"
            or previous.get("availability_basis") != "observed"
            or previous.get("coverage_scope") != "complete_provider_pagination_snapshot"
            or previous.get("query_date_basis") != "provider_process_date"
            or not observed <= utc_datetime(latest.as_of) <= cutoff
            or not observed <= renewed <= cutoff
            or observed.date() != renewed.date()
            or renewed.date() != cutoff.date()
            or date.fromisoformat(str(previous["end"])) > cutoff.date()
            or {
                k: v
                for k, v in previous.items()
                if k not in {"observed_at", "actions", "source_reference"}
            }
            != {
                k: v
                for k, v in incoming.items()
                if k not in {"observed_at", "actions", "source_reference"}
            }
        ):
            return False
        before, after = previous["actions"], incoming["actions"]
        if not isinstance(before, list) or not isinstance(after, list) or len(before) != len(after):
            return False
        seen: set[str] = set()
        for left, right in zip(before, after, strict=True):
            if not isinstance(left, dict) or not isinstance(right, dict):
                return False
            identity = left.get("id")
            old_clock, new_clock = clock(left["retrieved_at"]), clock(right["retrieved_at"])
            if (
                not isinstance(identity, str)
                or not identity
                or identity in seen
                or left.get("source_reference") != f"{reference}#{identity}"
                or right.get("source_reference") != f"{renewed_reference}#{identity}"
                or not old_clock <= observed
                or not old_clock <= new_clock <= renewed
                or {k: v for k, v in left.items() if k not in {"retrieved_at", "source_reference"}}
                != {k: v for k, v in right.items() if k not in {"retrieved_at", "source_reference"}}
            ):
                return False
            seen.add(identity)
        if price_as_of is None or any(
            not isinstance(basis, dict) or basis.get("status") != "ok"
            for basis in (old_basis, new_basis)
        ):
            return False
        # Renew SEC coverage only; the original action clocks must remain independently usable.
        return all(
            reconcile_share_basis(
                selected_capital_metric(metrics, "current_shares"),
                coverage,
                price_as_of=price_as_of,
                as_of=cutoff,
            )
            == basis
            for coverage, basis in ((previous, old_basis), (incoming, new_basis))
        )
    except (KeyError, TypeError, ValueError):
        return False


def _same_manifest_observation(previous: object, incoming: object) -> bool:
    """Treat a repeated incomplete manifest as the same observation.

    An incomplete manifest proves no coverage (every reader requires ``complete``), so its
    retry ``cutoff`` and the hash over it carry nothing a new snapshot row would preserve.
    """
    if previous == incoming:
        return True
    if (
        not isinstance(previous, dict)
        or not isinstance(incoming, dict)
        or previous.get("complete") is not False
        or incoming.get("complete") is not False
    ):
        return False
    return _stable_incomplete_manifest(previous) == _stable_incomplete_manifest(incoming)


def _stable_incomplete_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Drop the fetch clocks that every retry of an incomplete manifest restamps."""
    stable = {k: v for k, v in manifest.items() if k not in {"cutoff", "manifest_hash"}}
    documents = manifest.get("documents")
    if isinstance(documents, list):
        stable["documents"] = [
            entry
            | {
                "delivery_variation": {
                    k: v
                    for k, v in entry["delivery_variation"].items()
                    if k not in {"first_seen_at", "retrieved_at"}
                }
            }
            if isinstance(entry, dict) and isinstance(entry.get("delivery_variation"), dict)
            else entry
            for entry in documents
        ]
    return stable


def _apply_depositary_receipt(
    session: Session,
    security: Security,
    receipt: object,
    documents: Iterable[RawDocument],
    as_of: datetime,
) -> None:
    """Apply a reproduced listing entitlement at its truthful observation cutoff."""
    if not isinstance(receipt, dict) or receipt.get("status") != "supported":
        return
    proof = receipt.get("source_proof", {})
    try:
        ratio = Decimal(str(receipt["ordinary_per_ads"]))
        observed = datetime.fromisoformat(receipt["observed_at"])
        originals = [
            raw
            for raw in documents
            if raw.provider_id == proof["accession"]
            and sha256(raw.raw_bytes).hexdigest() == proof["raw_sha256"]
            and str(raw.canonical_url) == proof["canonical_url"]
        ]
        if (
            receipt.get("ticker") != security.ticker
            or receipt.get("issuer_cik") != str(security.cik).zfill(10)
            or not ratio.is_finite()
            or ratio <= 0
            or observed.utcoffset() is None
            or not observed <= as_of
            or len(originals) != 1
        ):
            raise ValueError("depositary receipt listing or source differs")
        raw = originals[0]
        if (
            raw.source_name != "sec_edgar"
            or raw.provider_metadata.get("form") not in {"20-F", "20-F/A", "40-F", "40-F/A"}
            or raw.provider_metadata.get("issuer_cik") != receipt["issuer_cik"]
            or max(raw.published_at, raw.effective_at, raw.first_seen_at, raw.retrieved_at)
            != observed
            or any(
                datetime.fromisoformat(proof[key]) != getattr(raw, key)
                for key in ("published_at", "first_seen_at", "retrieved_at")
            )
        ):
            raise ValueError("depositary receipt observation differs")
        from quant_research.processing.ifrs_parent_earnings import annual_ifrs_parent

        reproduced: dict[str, Any] | None
        if receipt.get("contract") == "sec-native-listing.v1":
            from quant_research.processing.sec_native_parent import annual_listing

            reproduced = annual_listing(raw, security.cik or "", as_of)
        else:
            reproduced = annual_ifrs_parent(raw, security.cik or "", as_of).get(
                "depositary_receipt"
            )
        if reproduced != receipt:
            raise ValueError("depositary receipt does not reproduce from original")
    except (KeyError, TypeError, InvalidOperation) as error:
        raise ValueError("invalid depositary receipt") from error
    source = f"sec-ads:{proof['accession']}:{proof['raw_sha256']}"
    if security.adr_ratio is not None and security.adr_ratio != ratio:
        raise ValueError("depositary receipt conflicts with recorded entitlement")
    if security.adr_ratio_as_of is not None and utc_datetime(security.adr_ratio_as_of) >= observed:
        return
    if (security.security_type, security.adr_ratio, security.adr_ratio_source) == (
        "adr",
        ratio,
        source,
    ):
        return
    if security.security_type != "adr" or security.adr_ratio != ratio:
        security.market_cap = security.market_cap_as_of = security.market_cap_source = None
    security.security_type = "adr"
    security.adr_ratio = ratio
    security.adr_ratio_source = source
    security.adr_ratio_as_of = observed
    capture_security_eligibility(session, security, captured_at=as_of)


def persist_fundamentals(
    session: Session,
    security: Security,
    companyfacts: dict[str, Any],
    as_of: datetime,
    raw_object_key: str | None = None,
    filing_evidence_manifest: dict[str, object] | None = None,
    share_actions_coverage: dict[str, Any] | None = None,
    primary_filing_documents: Iterable[RawDocument] = (),
    supplementary_filing_documents: Iterable[RawDocument] = (),
) -> FundamentalSnapshot:
    if isinstance(primary_filing_documents, Iterator):
        primary_filing_documents = tuple(primary_filing_documents)
    if isinstance(supplementary_filing_documents, Iterator):
        supplementary_filing_documents = tuple(supplementary_filing_documents)
    metrics = _normalize_companyfacts(
        companyfacts,
        as_of,
        primary_documents=primary_filing_documents,
        supplementary_documents=supplementary_filing_documents,
    )
    _apply_depositary_receipt(
        session, security, metrics.get("depositary_receipt"), primary_filing_documents, as_of
    )
    supplementary_sources = [
        {
            "document_id": raw.provider_metadata["supplementary_document_id"],
            "provider_id": raw.provider_id,
            "source_name": raw.source_name,
            "source_type": raw.source_type.value,
            "raw_sha256": sha256(raw.raw_bytes).hexdigest(),
            "canonical_url": str(raw.canonical_url),
            "form": raw.provider_metadata.get("form"),
            "issuer_cik": raw.provider_metadata.get("issuer_cik"),
            "published_at": utc_datetime(raw.published_at).isoformat(),
            "first_seen_at": utc_datetime(raw.first_seen_at).isoformat(),
            "retrieved_at": utc_datetime(raw.retrieved_at).isoformat(),
            "effective_at": utc_datetime(raw.effective_at).isoformat(),
            **(
                {"document_identity_sha256": raw.provider_metadata["document_identity_sha256"]}
                if "document_identity_sha256" in raw.provider_metadata
                else {}
            ),
            **(
                {"component_proof_sha256": hash_payload(raw.provider_metadata["sec_component"])}
                if "sec_component" in raw.provider_metadata
                else {}
            ),
        }
        for raw in supplementary_filing_documents
        if raw.provider_metadata.get("supplementary_document_id")
    ]
    if supplementary_sources:
        metrics["supplementary_source_documents"] = {
            "contract": "supplementary-financial-sources.v1",
            "documents": sorted(supplementary_sources, key=lambda entry: entry["provider_id"]),
        }
    if filing_evidence_manifest is not None:
        metrics["sec_filing_evidence_manifest"] = filing_evidence_manifest
    if share_actions_coverage is not None:
        metrics["share_actions_coverage"] = resolve_dividend_currencies(
            share_actions_coverage,
            ticker=security.ticker,
            issuer_cik=security.cik or "",
            primary_documents=primary_filing_documents,
            cutoff=as_of,
        )
    if security.eligibility_price_as_of is not None:
        metrics["share_basis"] = reconcile_share_basis(
            selected_capital_metric(metrics, "current_shares"),
            share_actions_coverage,
            price_as_of=security.eligibility_price_as_of,
            as_of=as_of,
        )
    period_ends = [
        parsed
        for value in metrics.values()
        if "value" in value and value.get("end")
        for parsed in [_parse_period_end(value.get("end"))]
        if parsed is not None
    ]
    cache_digest = raw_object_key.rsplit("/", 1)[-1].split("-", 1)[0] if raw_object_key else None
    source_document_ids = ([f"companyfacts_sha256:{cache_digest}"] if cache_digest else []) + [
        value["accession"] for value in metrics.values() if value.get("accession")
    ]
    latest = latest_fundamental_snapshot(session, security.id)
    # A renewal row carries earlier facts: a real refresh always appends an unmarked row, which
    # also restarts the renewal age from this normalization.
    reusable = (
        latest is not None
        and not is_share_actions_renewal(latest)
        and SEC_INVENTORY_RENEWAL not in latest.metrics
    )
    if (
        latest is not None
        and reusable
        and utc_datetime(latest.as_of) <= utc_datetime(as_of)
        and latest.calculation_version == _COMPANYFACTS_CALCULATION_VERSION
        and latest.source_document_ids == source_document_ids
        and isinstance(filing_evidence_manifest, dict)
        and latest.metrics.get("sec_filing_evidence_manifest") != filing_evidence_manifest
        and _same_financial_inputs(
            latest, metrics, price_as_of=security.eligibility_price_as_of, as_of=as_of
        )
    ):
        from quant_research.services.filing_coverage import persist_filing_coverage

        if persist_filing_coverage(session, latest, filing_evidence_manifest, as_of):
            return latest
    if (
        latest is not None
        and reusable
        and utc_datetime(latest.as_of) <= utc_datetime(as_of)
        and latest.calculation_version == _COMPANYFACTS_CALCULATION_VERSION
        and (
            latest.metrics == metrics
            or (
                fundamental_decision_metrics(latest.metrics)
                == fundamental_decision_metrics(metrics)
                # Retain the full new coverage observation even when decision inputs match.
                and _same_manifest_observation(
                    latest.metrics.get("sec_filing_evidence_manifest"),
                    metrics.get("sec_filing_evidence_manifest"),
                )
                and latest.metrics.get("share_actions_coverage", {}).get("end")
                == metrics.get("share_actions_coverage", {}).get("end")
                and latest.metrics.get("share_basis", {}).get("price_as_of")
                == metrics.get("share_basis", {}).get("price_as_of")
            )
        )
    ):
        return latest
    snapshot = FundamentalSnapshot(
        security_id=security.id,
        as_of=as_of,
        period_end=max(period_ends, default=None),
        fiscal_period="latest_available",
        metrics=metrics,
        source_document_ids=source_document_ids,
        calculation_version=_COMPANYFACTS_CALCULATION_VERSION,
    )
    session.add(snapshot)
    session.flush()
    if latest is not None and fundamental_decision_metrics(
        latest.metrics
    ) != fundamental_decision_metrics(metrics):
        _record_decision_input_change(
            session,
            security=security,
            reason="fundamental_snapshot_changed",
            observed_hash=hash_payload(
                {
                    "security_id": str(security.id),
                    "prior_fundamental_snapshot_id": str(latest.id),
                    "fundamental_snapshot_id": str(snapshot.id),
                    "as_of": as_of.isoformat(),
                    "metrics": metrics,
                }
            ),
            observed={
                "security_id": str(security.id),
                "prior_fundamental_snapshot_id": str(latest.id),
                "fundamental_snapshot_id": str(snapshot.id),
                "fundamental_as_of": as_of.isoformat(),
                "fundamental_calculation_version": snapshot.calculation_version,
            },
            event_at=as_of,
        )
    return snapshot


def _value(metrics: dict[str, Any], name: str, default: Decimal = Decimal("0")) -> Decimal:
    item = metrics.get(name)
    return Decimal(str(item["value"])) if item else default


def _monetary_unit(metrics: dict[str, Any], name: str) -> str | None:
    item = metrics.get(name)
    if not isinstance(item, dict):
        return None
    if item.get("unit") == MetricUnit.CURRENCY.value:
        return str(item.get("currency")) if item.get("currency") else None
    return str(item.get("unit")) if item.get("unit") else None


def capital_debt_assumption(fundamentals: FundamentalSnapshot) -> dict[str, Any] | None:
    """Use the reconciled liability envelope only as an explicit worst-case assumption."""

    metrics = fundamentals.metrics
    bound = metrics.get("debt_upper_bound")
    coverage = metrics.get("debt_balance_sheet_coverage", {})
    cash = metrics.get("cash", {})
    if (
        fundamentals.calculation_version != _COMPANYFACTS_CALCULATION_VERSION
        or "debt_total" in metrics
        or not isinstance(bound, dict)
        or not isinstance(coverage, dict)
        or not isinstance(cash, dict)
        or bound.get("status") != "bounded_unclassified_liabilities"
        or bound.get("reason")
        != "includes_all_liabilities_not_proven_nonborrowings;not_reported_debt"
        or bound.get("currency") != "USD"
        or _monetary_unit(metrics, "cash") != "USD"
        or bound.get("period_end") != cash.get("end")
        or coverage.get("status") != "no_separately_presented_borrowings"
    ):
        return None
    proof = bound.get("primary_reconciliation")
    rows = bound.get("unclassified_liabilities")
    if (
        not isinstance(proof, dict)
        or proof != coverage.get("primary_reconciliation")
        or proof.get("contract") != "sec-primary-financial-presentation.v1"
        or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", str(proof.get("accession", "")))
        or proof.get("accession") != cash.get("accession")
        or not re.fullmatch(r"[a-f0-9]{64}", str(proof.get("raw_sha256", "")))
        or not isinstance(rows, list)
    ):
        return None
    accession = str(proof["accession"])
    if not re.fullmatch(
        rf"https://www\.sec\.gov/Archives/edgar/data/\d+/{accession.replace('-', '')}/[^/?#]+",
        str(proof.get("source_url", "")),
    ):
        return None
    try:
        period = date.fromisoformat(str(bound["period_end"]))
        accepted = datetime.fromisoformat(str(proof["accepted_at"]))
        as_of = fundamentals.as_of
        if as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=UTC)
        if accepted.tzinfo is None or accepted > as_of or period > accepted.date():
            return None
        upper = Decimal(str(bound["upper_bound"]))
        amounts = [Decimal(str(row["value"])) for row in rows]
        liability_rows = coverage["liability_rows"]
        liabilities = [Decimal(str(row["value"])) for row in liability_rows]
        total = Decimal(str(coverage["total_liabilities"]))
        if (
            any(
                not value.is_finite() or value < 0
                for value in [upper, total, *amounts, *liabilities]
            )
            or sum(amounts, Decimal(0)) != upper
            or sum(liabilities, Decimal(0)) != total
            or upper > total
            or any(not row.get("label") or not row.get("concept") for row in rows)
        ):
            return None
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    return {
        "value": str(upper),
        "lower_bound": "0",
        "upper_bound": str(upper),
        "status": "assumed",
        "assumption_label": (
            "All unclassified balance-sheet liabilities treated as debt; "
            f"source-supported interval USD 0 to {upper}; not reported debt"
        ),
        "end": period.isoformat(),
        "unit": "USD",
        "currency": "USD",
        "accession": accession,
        "primary_reconciliation": proof,
        "unclassified_liabilities": rows,
        "source_metric_id": "debt_upper_bound",
        "evidence_hash": hash_payload({"bound": bound, "coverage": coverage}),
    }


CASH_INTEREST_ASSESSMENT_CONTRACT = "untagged-cash-interest-assessment.v1"
ASSUMED_ZERO_INTEREST_ADD_BACK = "assumed_zero_add_back"
UNTAGGED_CASH_INTEREST_LABEL = (
    "No cash-interest-paid fact is tagged for the selected period although reported debt is "
    "outstanding. US GAAP classifies interest paid in operating cash flow, so it stays "
    "deducted and no after-tax interest is added back; the unlevered cash flow is understated, "
    "not measured."
)
_CONSOLIDATED_GAAP_OCF_CONCEPTS = frozenset(
    {
        "NetCashProvidedByUsedInOperatingActivities",
        "LTM(NetCashProvidedByUsedInOperatingActivities)",
    }
)


def paid_interest_retained_in_reported_ocf(metrics: dict[str, Any], operating_key: str) -> bool:
    """Consolidated US-GAAP operating cash flow, which already deducts interest paid.

    IFRS filers may classify interest paid in financing or investing activities, and a
    continuing-operations cash-flow statement need not carry consolidated interest.
    """
    operating = metrics.get(operating_key)
    framework = metrics.get("financial_reporting_framework")
    return (
        isinstance(operating, dict)
        and operating.get("concept") in _CONSOLIDATED_GAAP_OCF_CONCEPTS
        and operating.get("gaap_status") == "gaap"
        and operating.get("accounting_basis") is None
        and not metrics.get("financial_reporting_coverage")
        and (
            framework is None
            or (isinstance(framework, dict) and framework.get("framework") == "us-gaap")
        )
        and not any(
            key.startswith(("interest_paid_operating", "interest_paid_financing"))
            for key in metrics
        )
    )


def untagged_cash_interest_assessment(
    fundamentals: FundamentalSnapshot, operating_key: str
) -> dict[str, Any] | None:
    """Explicit zero interest add-back for reported debt without a cash-interest-paid tag.

    None when no assumption is needed: the selected period tags interest paid, or no
    reported debt is outstanding. Otherwise the receipt is ``assumed_zero_add_back`` (with
    the debt source) or ``unresolved`` with the reason the fallback does not apply.
    """
    metrics = fundamentals.metrics
    suffix = "_ltm" if operating_key.endswith("_ltm") else ""
    interest_key = "interest_paid" + suffix
    debt = selected_capital_metric(metrics, "debt_total")
    debt_metric = (
        "proforma_debt_total" if debt is metrics.get("proforma_debt_total") else "debt_total"
    )
    try:
        debt_value = Decimal(str(debt.get("value"))) if debt else None
    except (InvalidOperation, ValueError):
        debt_value = None
    if debt_value is not None and not debt_value.is_finite():
        debt_value = None
    bounded = capital_debt_assumption(fundamentals)
    operating = metrics.get(operating_key)
    operating_payload = operating if isinstance(operating, dict) else {}
    interest = metrics.get(interest_key)
    if (bounded is None and (debt_value is None or not debt_value > 0)) or (
        isinstance(interest, dict)
        and isinstance(operating, dict)
        and (interest.get("start"), interest.get("end"))
        == (operating.get("start"), operating.get("end"))
    ):
        return None
    receipt: dict[str, Any] = {
        "contract": CASH_INTEREST_ASSESSMENT_CONTRACT,
        "interest_metric": interest_key,
        "operating_cash_flow_metric": operating_key,
    }
    if interest_key in metrics:
        reason = "cash_interest_period_differs_from_operating_cash_flow"
    elif bounded is not None:
        reason = "debt_is_an_assumed_liability_bound"
    elif not isinstance(operating, dict) or not paid_interest_retained_in_reported_ocf(
        metrics, operating_key
    ):
        # IFRS may classify interest paid outside operating activities; continuing-operation
        # cash flow need not carry consolidated interest.
        reason = "operating_cash_flow_not_consolidated_us_gaap"
    elif (
        debt_value is None
        or debt.get("status") not in {"reported", "derived"}
        or _monetary_unit({debt_metric: debt}, debt_metric) != "USD"
        or not debt.get("accession")
    ):
        reason = "reported_debt_source_unavailable"
    else:
        return receipt | {
            "status": ASSUMED_ZERO_INTEREST_ADD_BACK,
            "after_tax_interest_add_back": "0",
            "interest_classification": "operating_activities_us_gaap",
            "assumption_label": UNTAGGED_CASH_INTEREST_LABEL,
            "operating_cash_flow": {
                key: operating_payload.get(key) for key in ("concept", "accession", "start", "end")
            },
            "debt_source": {
                "metric": debt_metric,
                **{
                    key: debt.get(key)
                    for key in ("metric_id", "concept", "accession", "end", "value", "status")
                },
            },
        }
    return receipt | {"status": "unresolved", "reason": reason}


def cash_interest_assessment_supports_valuation(
    assessment: object, debt: Decimal | None = None
) -> bool:
    """The exact zero-add-back receipt, optionally bound to the capital debt being valued."""
    if not isinstance(assessment, dict):
        return False
    source = assessment.get("debt_source")
    try:
        sourced_debt = Decimal(str(source.get("value"))) if isinstance(source, dict) else None
    except (InvalidOperation, ValueError):
        return False
    return (
        assessment.get("contract") == CASH_INTEREST_ASSESSMENT_CONTRACT
        and assessment.get("status") == ASSUMED_ZERO_INTEREST_ADD_BACK
        and assessment.get("after_tax_interest_add_back") == "0"
        and assessment.get("interest_classification") == "operating_activities_us_gaap"
        and assessment.get("assumption_label") == UNTAGGED_CASH_INTEREST_LABEL
        and sourced_debt is not None
        and sourced_debt.is_finite()
        and sourced_debt > 0
        and (debt is None or sourced_debt == debt)
    )


def eligibility_market_cap(price: Decimal, shares: Decimal) -> Decimal:
    """Cent-scale like the stored column, so an unchanged close never looks new; rounding down
    keeps the minimum-market-cap gate conservative. Live and historical replay share this."""
    return (price * shares).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def _priced_share_basis(
    security: Security,
    metrics: dict[str, Any],
    as_of: datetime,
    refusal: list[str] | None = None,
) -> tuple[dict[str, Any], Decimal] | None:
    """The share basis and listed shares at the eligibility close; mutates nothing."""
    share_quality = metrics.get("share_count_quality", {})
    if security.eligibility_price is None or security.eligibility_price_as_of is None:
        _refuse(refusal, "eligibility_price_unavailable")
        return None
    if share_quality.get("status") != "ok":
        _refuse(refusal, "share_count_quality_not_ok")
        return None
    basis = reconcile_share_basis(
        selected_capital_metric(metrics, "current_shares"),
        metrics.get("share_actions_coverage"),
        price_as_of=security.eligibility_price_as_of,
        as_of=as_of,
    )
    if basis["status"] != "ok":
        _refuse(refusal, f"share_basis_{basis.get('reason') or basis['status']}")
        return None
    listed_shares = listed_share_count(security, Decimal(basis["shares"]))
    if listed_shares is None:
        _refuse(refusal, "listed_share_count_unavailable")
        return None
    return basis, listed_shares


def _apply_market_cap(
    security: Security,
    metrics: dict[str, Any],
    as_of: datetime,
    refusal: list[str] | None = None,
) -> Decimal | None:
    """Price a sourced share count independently of debt/valuation completeness."""
    priced = _priced_share_basis(security, metrics, as_of, refusal)
    if priced is None:
        return None
    basis, listed_shares = priced
    price = security.eligibility_price
    assert price is not None
    eligibility_shares = listed_share_count(
        security, Decimal(basis.get("eligibility_lower_shares", basis["shares"]))
    )
    assert eligibility_shares is not None
    market_cap = eligibility_market_cap(price, eligibility_shares)
    security.market_cap = market_cap
    # The eligibility observation is point-in-time at the consolidated close. The
    # calculation/snapshot timestamp remains separately available on the capital snapshot.
    security.market_cap_as_of = security.eligibility_price_as_of
    share_basis = (
        "sec_companyfacts_current_shares_adr_adjusted"
        if security.security_type.lower() == "adr"
        else "sec_companyfacts_current_shares"
    )
    price_basis = (
        "consolidated"
        if security.liquidity_feed in {"sip", "databento_equs_summary_1d"}
        else security.liquidity_feed or "unknown"
    )
    security.market_cap_source = f"{share_basis}_x_{price_basis}_close"
    if "share_precision" in basis:
        security.market_cap_source += "_assumed_precision_lower_bound"
    return listed_shares


def _share_fact_current(shares: dict[str, Any], price_as_of: datetime | None) -> bool:
    """The current normalizer's rule: outstanding shares filed and at most 370 days old."""
    fact = selected_capital_metric({"current_shares": shares}, "current_shares")
    try:
        end, filed = _parse_period_end(fact.get("end")), _parse_period_end(fact.get("filed"))
    except (TypeError, ValueError):
        return False  # one malformed stored fact skips that issuer, never the whole pass
    return (
        price_as_of is not None
        and end is not None
        and filed is not None
        and end <= filed <= price_as_of.date()
        and (price_as_of.date() - end).days <= 370
    )


def _latest_fundamental_ranks(security_ids: Iterable[Any], as_of: datetime) -> Any:
    """Each security's fundamentals ranked newest first (rank 1 is current at ``as_of``)."""
    return (
        select(
            FundamentalSnapshot.id,
            func.row_number()
            .over(
                partition_by=FundamentalSnapshot.security_id,
                order_by=(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc()),
            )
            .label("rank"),
        )
        .where(
            FundamentalSnapshot.security_id.in_(list(security_ids)),
            FundamentalSnapshot.as_of <= as_of,
        )
        .subquery()
    )


def refresh_cached_market_caps(
    session: Session,
    securities: Sequence[Security],
    *,
    as_of: datetime,
    action_coverage: dict[str, Any],
    actions_by_symbol: dict[str, list[dict[str, Any]]],
) -> int:
    """Reuse the cycle's stored action ledger; never refetch issuer fundamentals."""
    action_hash = _action_ledger_digest(action_coverage)
    if action_hash is None:
        return 0
    targets = {
        s.id: s
        for s in securities
        if s.liquidity_feed in CONSOLIDATED_FEED_PRIORITY
        and s.eligibility_price is not None
        and s.eligibility_price > 0
        and s.eligibility_price_as_of is not None
        and utc_datetime(s.eligibility_price_as_of) <= utc_datetime(as_of)
        and (s.adr_ratio_as_of is None or utc_datetime(s.adr_ratio_as_of) <= utc_datetime(as_of))
    }
    if not targets:
        return 0
    snapshots = eligibility_snapshots_at(session, list(targets), as_of=as_of)
    ranked = _latest_fundamental_ranks(targets, as_of)
    # Read only the two share fields, not every issuer's full filing payload.
    rows = session.execute(
        select(
            FundamentalSnapshot.id,
            FundamentalSnapshot.security_id,
            FundamentalSnapshot.metrics["current_shares"],
            FundamentalSnapshot.metrics["share_count_quality"],
            FundamentalSnapshot.metrics["proforma_current_shares"],
            FundamentalSnapshot.metrics["current_capital_reconciliation"],
        )
        .join(ranked, ranked.c.id == FundamentalSnapshot.id)
        # Any normalizer version: the share fact is re-proven below by share-count quality and
        # the share-basis contract, and valuation/approval still require the current version.
        # Requiring the current version here dropped every issuer from eligibility on each bump.
        .where(ranked.c.rank == 1)
    )
    refreshed = 0
    for snapshot_id, security_id, shares, quality, proforma, capital_review in rows:
        security = targets[security_id]
        if not isinstance(shares, dict) or not isinstance(quality, dict):
            continue
        if not _share_fact_current(shares, security.eligibility_price_as_of):
            continue  # an older normalizer's count must still meet today's freshness rule
        before = (
            security.market_cap,
            utc_datetime(security.market_cap_as_of) if security.market_cap_as_of else None,
        )
        previous_source = security.market_cap_source
        metrics = {
            "current_shares": shares,
            "proforma_current_shares": proforma,
            "current_capital_reconciliation": capital_review,
            "share_count_quality": quality,
            "share_actions_coverage": action_coverage
            | {
                "actions": actions_by_symbol.get(security.ticker, []),
            },
        }
        if _apply_market_cap(security, metrics, as_of) is None:
            continue
        assert security.market_cap_as_of is not None
        # Both immutable inputs fit in the existing provenance field (110 chars).
        # No new fundamental/capital version is needed merely to reprice shares.
        security.market_cap_source = f"consolidated:{snapshot_id.hex}:{action_hash}"
        snapshot = snapshots.get(security_id)
        snapshot_stale = (
            snapshot is None
            or any(
                getattr(snapshot, field) != getattr(security, field)
                for field in ("market_cap", "eligibility_price", "avg_daily_dollar_volume")
            )
            or any(
                getattr(snapshot, field) is None
                or utc_datetime(getattr(snapshot, field)) != utc_datetime(getattr(security, field))
                for field in ("market_cap_as_of", "eligibility_price_as_of", "liquidity_as_of")
                if snapshot is not None and getattr(security, field) is not None
            )
        )
        if (
            before != (security.market_cap, utc_datetime(security.market_cap_as_of))
            or "consolidated" not in (previous_source or "")
            or snapshot_stale
        ):
            capture_security_eligibility(session, security, captured_at=as_of)
            refreshed += 1
        else:
            security.market_cap_source = previous_source
    return refreshed


def _action_ledger_digest(action_coverage: dict[str, Any]) -> str | None:
    """The 64-hex content digest that keys the market-wide ledger's immutable original."""
    digest = str(action_coverage.get("source_reference", "")).rsplit("/", 1)[-1].split("-", 1)[0]
    return digest if re.fullmatch(r"[a-f0-9]{64}", digest) else None


def _comparable_action(action: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in action.items()
        if key not in {"retrieved_at", "source_reference", "currency_resolution"}
    }


_LEDGER_IDENTITY_KEYS = (
    "contract",
    "complete",
    "source",
    "coverage_scope",
    "query_date_basis",
    "availability_basis",
)


def valid_action_ledger(action_coverage: dict[str, Any], cutoff: datetime) -> bool:
    """A complete, observed market-wide action ledger receipt known by ``cutoff``."""
    reference = action_coverage.get("source_reference")
    try:
        observed = datetime.fromisoformat(str(action_coverage["observed_at"]))
        start = date.fromisoformat(str(action_coverage["start"]))
        end = date.fromisoformat(str(action_coverage["end"]))
        return (
            observed.utcoffset() is not None
            and action_coverage.get("contract") == SHARE_ACTIONS_CONTRACT
            and action_coverage.get("complete") is True
            and action_coverage.get("source") == "alpaca_corporate_actions"
            and action_coverage.get("coverage_scope") == "complete_provider_pagination_snapshot"
            and action_coverage.get("query_date_basis") == "provider_process_date"
            and action_coverage.get("availability_basis") == "observed"
            and isinstance(reference, str)
            and _action_ledger_digest(action_coverage) is not None
            and start <= end <= utc_datetime(observed).date()
            and utc_datetime(observed) <= utc_datetime(cutoff)
        )
    except (KeyError, TypeError, ValueError):
        return False


def ledger_matches_coverage(coverage: object, ledger: dict[str, Any]) -> bool:
    """The stored coverage came from the same kind of complete ledger as ``ledger``."""
    return isinstance(coverage, dict) and all(
        coverage.get(key) == ledger.get(key) for key in _LEDGER_IDENTITY_KEYS
    )


def carry_currency_proofs(
    coverage: dict[str, Any], provider_actions: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Unchanged provider rows keep the source-proven currency ``coverage`` already attached."""
    prior_actions = {
        str(action.get("id")): action
        for action in coverage.get("actions", [])
        if isinstance(action, dict)
    }
    actions = []
    for action in provider_actions:
        prior = prior_actions.get(str(action.get("id")))
        if (
            prior is not None
            and "currency_resolution" in prior
            and _comparable_action(prior) == _comparable_action(action)
        ):
            action = action | {"currency_resolution": prior["currency_resolution"]}
        actions.append(action)
    return actions


def renewed_share_action_coverage(
    share_fact: dict[str, Any],
    coverage: dict[str, Any],
    basis: object,
    ledger: dict[str, Any],
    provider_actions: Sequence[dict[str, Any]],
    *,
    eligibility_at: datetime,
    price_dates: set[datetime],
    cutoff: datetime,
) -> tuple[dict[str, Any], dict[str, Any]] | str:
    """Carry ``ledger`` onto stored coverage only when no share-basis decision input changes.

    Returns the renewed coverage and the share basis priced at ``eligibility_at``, or the
    refusal reason. Unchanged provider rows keep their source-proven currency; a new, changed
    or aged-out action, a changed share basis or a refused reader price clock is a refusal.
    """
    if not isinstance(basis, dict) or basis.get("status") != "ok":
        return "base_share_basis_not_ok"
    renewed = ledger | {"actions": carry_currency_proofs(coverage, provider_actions)}
    # The stored basis is priced at eligibility; every reader's price clock must agree.
    new_bases = {
        at: reconcile_share_basis(share_fact, renewed, price_as_of=at, as_of=cutoff)
        for at in price_dates | {eligibility_at}
    }
    refused = next((item for item in new_bases.values() if item["status"] != "ok"), None)
    if refused is not None:
        return f"new_share_basis_{refused.get('reason') or refused['status']}"
    if any(
        (item.get("shares"), item.get("factor")) != (basis.get("shares"), basis.get("factor"))
        for item in new_bases.values()
    ):
        return "share_basis_changed"
    new_basis = new_bases[eligibility_at]
    if fundamental_decision_metrics(
        {"share_actions_coverage": coverage, "share_basis": basis}
    ) != fundamental_decision_metrics(
        {"share_actions_coverage": renewed, "share_basis": new_basis}
    ):
        return "share_actions_changed"
    return renewed, new_basis


def _carry_filing_coverage(
    session: Session, base: FundamentalSnapshot, renewal: FundamentalSnapshot
) -> None:
    """Keep the base's latest filing-coverage cutoff on a renewal that copies its manifest.

    Observations are keyed by snapshot, so without this the renewal would fall back to the
    manifest's original cutoff and discard every later equivalent renewal of the base.
    """
    from quant_research.services.filing_coverage import (
        filing_coverage_observation,
        persist_filing_coverage,
    )
    from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

    manifest = renewal.metrics.get("sec_filing_evidence_manifest")
    observed_at = utc_datetime(renewal.as_of)
    try:
        observation = filing_coverage_observation(base, observed_at, use_cache=False)
    except ValueError:
        return  # An unreconciled base observation is never carried.
    if observation is None or not isinstance(manifest, dict):
        return
    carried = manifest | {"cutoff": observation["cutoff"]}
    carried["manifest_hash"] = issuer_filing_manifest_hash(carried)
    persist_filing_coverage(session, renewal, carried, observed_at)


def roll_forward_share_action_coverage(
    session: Session,
    securities: Sequence[Security],
    *,
    as_of: datetime,
    action_coverage: dict[str, Any],
    actions_by_symbol: dict[str, list[dict[str, Any]]],
    deadline: float | None = None,
) -> dict[str, Any]:
    """Carry the pass's complete market-wide action ledger onto unchanged fundamentals.

    Coverage otherwise advances only when an issuer's SEC facts are refreshed, so after
    each session close most latest snapshots end before the new price date and every
    share-basis reader refuses them. A renewal is written only when the stored coverage no
    longer reconciles at the security's current price dates, the new ledger reconciles to the
    same shares and factor, and no decision metric changes; anything else (a split, a new or
    aged-out action, a changed basis, SEC facts older than the renewal bound) is left to the
    full SEC refresh. The new row copies the latest row's facts and sources, is marked
    ``share_actions_renewal`` and never counts as an SEC refresh. Existing rows are never
    modified. Each chunk of writes is committed; a deadline leaves the remainder unwritten.
    """
    result: dict[str, Any] = {
        "status": "completed",
        "checked": 0,
        "current": 0,
        "written": 0,
        "skipped": {},
    }
    skipped: dict[str, int] = result["skipped"]

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    cutoff = utc_datetime(as_of)
    reference = action_coverage.get("source_reference")
    if not valid_action_ledger(action_coverage, cutoff):
        return result | {"status": "ledger_invalid"}
    end = date.fromisoformat(str(action_coverage["end"]))
    ledger = {key: value for key, value in action_coverage.items() if key != "actions"}

    def price_clock(value: datetime | None) -> datetime | None:
        return utc_datetime(value) if value is not None and utc_datetime(value) <= cutoff else None

    targets = {
        security.id: security
        for security in securities
        if price_clock(security.eligibility_price_as_of) is not None
    }
    if not targets:
        return result
    ranked = _latest_fundamental_ranks(targets, cutoff)
    # Narrow read as in reconcile_stale_capital_structures; full rows load only to be renewed.
    rows = session.execute(
        select(
            FundamentalSnapshot.id,
            FundamentalSnapshot.security_id,
            FundamentalSnapshot.as_of,
            FundamentalSnapshot.metrics["current_shares"],
            FundamentalSnapshot.metrics["proforma_current_shares"],
            FundamentalSnapshot.metrics["current_capital_reconciliation"]["component_status"],
            FundamentalSnapshot.metrics["share_actions_coverage"],
            FundamentalSnapshot.metrics["share_basis"],
            FundamentalSnapshot.metrics[SHARE_ACTIONS_RENEWAL],
            FundamentalSnapshot.metrics[SEC_INVENTORY_RENEWAL],
        )
        .join(ranked, ranked.c.id == FundamentalSnapshot.id)
        .where(
            ranked.c.rank == 1,
            FundamentalSnapshot.calculation_version == _COMPANYFACTS_CALCULATION_VERSION,
        )
    ).all()

    def write(pending: list[tuple[Any, dict[str, Any], dict[str, Any], str]]) -> None:
        if not pending:
            return
        identities = [item[0] for item in pending]
        held = {
            identity
            for identity in identities
            if identity_key(FundamentalSnapshot, identity) in session.identity_map
        }
        bases = {
            row.id: row
            for row in session.scalars(
                select(FundamentalSnapshot).where(FundamentalSnapshot.id.in_(identities))
            )
        }
        loaded = [row for identity, row in bases.items() if identity not in held]
        written: list[tuple[FundamentalSnapshot, FundamentalSnapshot]] = []
        for snapshot_id, renewed, new_basis, facts_as_of in pending:
            base = bases[snapshot_id]
            prior = base.metrics.get(SHARE_ACTIONS_RENEWAL)
            metrics = base.metrics | {
                "share_actions_coverage": renewed,
                "share_basis": new_basis,
                SHARE_ACTIONS_RENEWAL: {
                    "contract": SHARE_ACTIONS_RENEWAL_CONTRACT,
                    # The SEC-written row whose facts every renewal in a chain carries.
                    "base_fundamental_snapshot_id": (
                        prior["base_fundamental_snapshot_id"]
                        if isinstance(prior, dict)
                        else str(base.id)
                    ),
                    "base_as_of": facts_as_of,
                    "previous_fundamental_snapshot_id": str(base.id),
                    "source_reference": reference,
                },
            }
            # Already proven on the narrow fields; this guards the full-row invariant itself.
            if fundamental_decision_metrics(base.metrics) != fundamental_decision_metrics(metrics):
                skip("decision_metrics_changed")
                continue
            renewal = FundamentalSnapshot(
                security_id=base.security_id,
                as_of=cutoff,
                period_end=base.period_end,
                fiscal_period=base.fiscal_period,
                metrics=metrics,
                source_document_ids=list(base.source_document_ids),
                calculation_version=base.calculation_version,
            )
            session.add(renewal)
            loaded.append(renewal)
            written.append((base, renewal))
            result["written"] += 1
        session.flush()
        for base, renewal in written:
            _carry_filing_coverage(session, base, renewal)
        session.commit()
        # Do not retain every issuer's full filing payload across chunks.
        for row in loaded:
            session.expunge(row)

    pending: list[tuple[Any, dict[str, Any], dict[str, Any], str]] = []
    for (
        snapshot_id,
        security_id,
        snapshot_at,
        shares,
        proforma,
        status,
        coverage,
        basis,
        marker,
        carried,
    ) in sorted(rows, key=lambda row: str(row[1])):
        if deadline is not None and monotonic() >= deadline:
            # Earlier chunks are committed; the unwritten remainder waits for the next pass.
            return result | {"status": "deadline_reached"}
        result["checked"] += 1
        security = targets[security_id]
        try:
            old_end = date.fromisoformat(str(coverage["end"]))
        except (KeyError, TypeError, ValueError):
            skip("base_coverage_unrecognized")
            continue
        if old_end >= end:
            result["current"] += 1
            continue
        if not ledger_matches_coverage(coverage, ledger):
            skip("base_coverage_unrecognized")
            continue
        share_fact = selected_capital_metric(
            {
                "current_shares": shares,
                "proforma_current_shares": proforma,
                "current_capital_reconciliation": {"component_status": status},
            },
            "current_shares",
        )
        eligibility_at = price_clock(security.eligibility_price_as_of)
        assert eligibility_at is not None
        # Every price clock a share-basis reader uses: eligibility and current capital.
        price_dates = {eligibility_at}
        if (market_at := price_clock(security.market_data_as_of)) is not None:
            price_dates.add(market_at)
        if all(
            reconcile_share_basis(share_fact, coverage, price_as_of=at, as_of=cutoff)["status"]
            == "ok"
            for at in price_dates
        ):
            # Still valid at today's prices: a renewal would only churn snapshot identity.
            result["current"] += 1
            continue
        if not isinstance(basis, dict) or basis.get("status") != "ok":
            skip("base_share_basis_not_ok")
            continue
        if utc_datetime(snapshot_at) >= cutoff:
            skip("base_not_before_cutoff")
            continue
        # Follow either renewal marker back to the last full SEC normalization.
        facts_at = sec_normalization_as_of(
            {SHARE_ACTIONS_RENEWAL: marker, SEC_INVENTORY_RENEWAL: carried}, snapshot_at
        )
        if facts_at is None:
            skip("base_renewal_unrecognized")
            continue
        if cutoff - facts_at > SHARE_ACTIONS_RENEWAL_MAX_FACT_AGE:
            skip("base_sec_facts_too_old")
            continue
        renewal = renewed_share_action_coverage(
            share_fact,
            coverage,
            basis,
            ledger,
            actions_by_symbol.get(security.ticker, []),
            eligibility_at=eligibility_at,
            price_dates=price_dates,
            cutoff=cutoff,
        )
        if isinstance(renewal, str):
            skip(renewal)
            continue
        renewed, new_basis = renewal
        pending.append((snapshot_id, renewed, new_basis, facts_at.isoformat()))
        if len(pending) >= SHARE_ACTIONS_RENEWAL_CHUNK:
            write(pending)
            pending = []
    write(pending)
    return result


def _refuse(refusal: list[str] | None, reason: str) -> None:
    if refusal is not None:
        refusal.append(reason)


def _ledger_marker(ledger: dict[str, Any]) -> str:
    return "current_capital_sha256:" + hash_payload(ledger)


def capital_lineage_marker(fundamentals: FundamentalSnapshot) -> str | None:
    """The source id binding a capital row to this snapshot's current-capital ledger."""
    ledger = fundamentals.metrics.get("current_capital_reconciliation")
    return _ledger_marker(ledger) if isinstance(ledger, dict) else None


def build_capital_structure(
    session: Session,
    security: Security,
    fundamentals: FundamentalSnapshot,
    as_of: datetime,
    *,
    refusal: list[str] | None = None,
) -> CapitalStructureSnapshot | None:
    """Store the capital claims of one fundamentals snapshot; ``refusal`` collects why not."""
    if (
        fundamentals.metrics.get("finance_lease_claim_coverage", {}).get("status")
        == "primary_reconciliation_required"
    ):
        _refuse(refusal, "finance_lease_primary_reconciliation_required")
        return None
    listed_shares = _apply_market_cap(security, fundamentals.metrics, as_of, refusal)
    if listed_shares is None:
        return None
    price = security.eligibility_price
    assert price is not None
    market_cap = price * listed_shares
    capture_security_eligibility(session, security, captured_at=as_of, reuse_identical=True)
    monetary_metrics = (
        "cash",
        "debt_total",
        "debt_noncurrent",
        "debt_current",
        "operating_cash_flow",
        "capital_expenditure",
        "interest_paid",
    )
    monetary_units = {
        unit
        for name in monetary_metrics
        if (unit := _monetary_unit(fundamentals.metrics, name)) is not None
    }
    # Alpaca prices and the US-listed share count produce a USD market cap. Do
    # not silently combine that with CNY/EUR/other reporting-currency facts.
    # ADRs can be enabled later when a point-in-time FX conversion is stored.
    if monetary_units - {"USD"}:
        _refuse(refusal, "non_usd_monetary_units")
        return None
    debt_assumption = capital_debt_assumption(fundamentals)
    # A source-proven envelope is stored under a distinct version; no reported
    # debt metric is manufactured from missing taxonomy tags.
    if "cash" not in fundamentals.metrics or (
        "debt_total" not in fundamentals.metrics and debt_assumption is None
    ):
        _refuse(refusal, "cash_or_debt_unavailable")
        return None
    ledger = fundamentals.metrics.get("current_capital_reconciliation")
    if fundamentals.calculation_version == _COMPANYFACTS_CALCULATION_VERSION and not isinstance(
        ledger, dict
    ):
        _refuse(refusal, "current_capital_ledger_missing")
        return None
    if isinstance(ledger, dict) and (
        not isinstance(ledger.get("component_status"), dict)
        or ledger["component_status"].get("current_shares") != "supported"
    ):
        _refuse(refusal, "ledger_current_shares_unsupported")
        return None
    cash = Decimal(str(selected_capital_metric(fundamentals.metrics, "cash")["value"]))
    debt = (
        Decimal(debt_assumption["value"])
        if debt_assumption is not None
        else Decimal(str(selected_capital_metric(fundamentals.metrics, "debt_total")["value"]))
    )
    version = (
        BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION
        if debt_assumption is not None
        else CAPITAL_STRUCTURE_CALCULATION_VERSION
    )
    sources = sorted(set(fundamentals.source_document_ids))
    if (marker := capital_lineage_marker(fundamentals)) is not None:
        sources.append(marker)
    if debt_assumption is not None:
        sources = sorted(
            set(sources)
            | {
                debt_assumption["accession"],
                f"debt_upper_bound_sha256:{debt_assumption['evidence_hash']}",
            }
        )
    latest = session.scalar(
        select(CapitalStructureSnapshot)
        .where(CapitalStructureSnapshot.security_id == security.id)
        .order_by(CapitalStructureSnapshot.as_of.desc())
    )
    if (
        latest is not None
        and latest.calculation_version == version
        and latest.current_shares == listed_shares
        and latest.cash == cash
        and latest.debt == debt
        and latest.other_senior_claims == 0
        and latest.source_document_ids == sources
    ):
        return latest
    snapshot = CapitalStructureSnapshot(
        security_id=security.id,
        as_of=as_of,
        price=price,
        current_shares=listed_shares,
        market_cap=market_cap,
        cash=cash,
        debt=debt,
        other_senior_claims=Decimal("0"),
        enterprise_value=market_cap + debt - cash,
        source_document_ids=sources,
        calculation_version=version,
    )
    session.add(snapshot)
    session.flush()
    if latest is not None:
        _record_decision_input_change(
            session,
            security=security,
            reason="capital_structure_snapshot_changed",
            observed_hash=hash_payload(
                {
                    "security_id": str(security.id),
                    "prior_capital_structure_snapshot_id": str(latest.id),
                    "capital_structure_snapshot_id": str(snapshot.id),
                    "as_of": as_of.isoformat(),
                    "current_shares": str(listed_shares),
                    "cash": str(cash),
                    "debt": str(debt),
                }
            ),
            observed={
                "security_id": str(security.id),
                "prior_capital_structure_snapshot_id": str(latest.id),
                "capital_structure_snapshot_id": str(snapshot.id),
                "capital_structure_as_of": as_of.isoformat(),
                "capital_structure_calculation_version": snapshot.calculation_version,
            },
            event_at=as_of,
        )
    return snapshot


def liquid_fundamental_securities(session: Session) -> list[Security]:
    """The listed common equity the daily fundamental refresh maintains."""
    return list(
        session.scalars(
            select(Security).where(
                Security.active_to.is_(None),
                Security.security_type.in_(["common_stock", "adr"]),
                Security.eligibility_price >= 2,
                Security.avg_daily_dollar_volume >= 5_000_000,
            )
        )
    )


def reconcile_stale_capital_structures(
    session: Session,
    securities: Sequence[Security],
    *,
    as_of: datetime,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Rebuild capital from each latest snapshot whose ledger no capital row carries yet.

    Persisting fundamentals builds capital once, against the eligibility price of that
    moment; a decline then (no priced share basis, say) left the prior capital row in
    place with an older ledger, so lineage stayed unreconciled until the issuer's facts
    changed again. Only a missing ledger hash triggers a build, so a repeat run changes
    nothing and never invalidates trade intents for an unchanged capital row. Shares are
    priced from the snapshot's own action ledger, as every consumer re-proves them.
    """
    targets = {security.id: security for security in securities}
    result: dict[str, Any] = {
        "checked": 0,
        "current": 0,
        "stale": 0,
        "rebuildable": 0,
        "rebuilt": 0,
        "declined": {},
        "stale_security_ids": [],
        "dry_run": dry_run,
    }
    if not targets:
        return result
    ranked_capital = (
        select(
            CapitalStructureSnapshot.id,
            func.row_number()
            .over(
                partition_by=CapitalStructureSnapshot.security_id,
                order_by=(
                    CapitalStructureSnapshot.as_of.desc(),
                    CapitalStructureSnapshot.id.desc(),
                ),
            )
            .label("rank"),
        )
        .where(
            CapitalStructureSnapshot.security_id.in_(targets),
            CapitalStructureSnapshot.as_of <= as_of,
        )
        .subquery()
    )
    capital_sources = dict(
        session.execute(
            select(
                CapitalStructureSnapshot.security_id, CapitalStructureSnapshot.source_document_ids
            )
            .join(ranked_capital, ranked_capital.c.id == CapitalStructureSnapshot.id)
            .where(ranked_capital.c.rank == 1)
        )
        .tuples()
        .all()
    )
    ranked = _latest_fundamental_ranks(targets, as_of)
    # Read only the ledger and share fields; a full filing payload loads only for an
    # issuer whose shares price now and whose ledger no capital row carries.
    rows = session.execute(
        select(
            FundamentalSnapshot.id,
            FundamentalSnapshot.security_id,
            FundamentalSnapshot.metrics["current_capital_reconciliation"],
            FundamentalSnapshot.metrics["current_shares"],
            FundamentalSnapshot.metrics["proforma_current_shares"],
            FundamentalSnapshot.metrics["share_count_quality"],
            FundamentalSnapshot.metrics["share_actions_coverage"],
        )
        .join(ranked, ranked.c.id == FundamentalSnapshot.id)
        .where(
            ranked.c.rank == 1,
            FundamentalSnapshot.calculation_version == _COMPANYFACTS_CALCULATION_VERSION,
        )
    ).all()
    declined: dict[str, int] = result["declined"]

    def decline(reason: str) -> None:
        declined[reason] = declined.get(reason, 0) + 1

    for snapshot_id, security_id, ledger, shares, proforma, quality, coverage in sorted(
        rows, key=lambda row: str(row[1])
    ):
        if not isinstance(ledger, dict):
            continue  # no ledger: capital lineage cannot be bound, nothing to rebuild
        result["checked"] += 1
        if _ledger_marker(ledger) in (capital_sources.get(security_id) or []):
            result["current"] += 1
            continue
        result["stale"] += 1
        if len(result["stale_security_ids"]) < 25:
            result["stale_security_ids"].append(str(security_id))
        refusal: list[str] = []
        priced = _priced_share_basis(
            targets[security_id],
            {
                "current_shares": shares,
                "proforma_current_shares": proforma,
                "current_capital_reconciliation": ledger,
                "share_count_quality": quality if isinstance(quality, dict) else {},
                "share_actions_coverage": coverage,
            },
            as_of,
            refusal,
        )
        if priced is None:
            decline(refusal[0])
            continue
        result["rebuildable"] += 1
        if dry_run:
            continue
        fundamentals = session.get(FundamentalSnapshot, snapshot_id)
        assert fundamentals is not None
        # A decline or error rolls back the market-cap and eligibility writes it made.
        savepoint = session.begin_nested()
        try:
            capital = build_capital_structure(
                session, targets[security_id], fundamentals, as_of, refusal=refusal
            )
        except Exception as error:
            savepoint.rollback()
            decline(f"error_{type(error).__name__}")
            continue
        if capital is None:
            savepoint.rollback()
            decline(refusal[0] if refusal else "unknown")
            continue
        savepoint.commit()
        result["rebuilt"] += 1
    return result


def _record_decision_input_change(
    session: Session,
    *,
    security: Security,
    reason: str,
    observed_hash: str,
    observed: dict[str, Any],
    event_at: datetime,
) -> None:
    """Invalidate same-security entry authority and flag held paper positions atomically."""

    lock_security_candidates(session, security.id)
    invalidate_trade_intents(
        session,
        security_id=security.id,
        reason=reason,
        observed_hash=observed_hash,
        details=observed,
    )
    observe_held_security_change(
        session,
        security_id=security.id,
        trigger=reason,
        observed=observed,
        event_at=event_at,
        decision="review",
    )


@dataclass(frozen=True)
class CurrentCapitalBridge:
    price: Decimal
    market_cap: Decimal
    enterprise_value: Decimal


def capital_inputs_are_compatible(
    snapshot: CapitalStructureSnapshot,
    fundamentals: FundamentalSnapshot,
    *,
    require_cash: bool = True,
) -> bool:
    """Do not resurrect old normalized claims when a newer filing bridge is unavailable."""

    if (
        fundamentals.metrics.get("finance_lease_claim_coverage", {}).get("status")
        == "primary_reconciliation_required"
    ):
        return False

    ledger = fundamentals.metrics.get("current_capital_reconciliation")
    if fundamentals.calculation_version == _COMPANYFACTS_CALCULATION_VERSION and not isinstance(
        ledger, dict
    ):
        return False
    if isinstance(ledger, dict) and (
        not isinstance(ledger.get("component_status"), dict)
        or any(
            ledger["component_status"].get(key) != "supported"
            for key in (
                ("cash", "debt_total", "current_shares") if require_cash else ("current_shares",)
            )
        )
        or capital_lineage_marker(fundamentals) not in (snapshot.source_document_ids or [])
    ):
        return False
    bounded = snapshot.calculation_version == BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION
    if (
        snapshot.calculation_version.startswith("static-capital-claims-upper-bound.")
        and not bounded
    ):
        return False
    debt_assumption = capital_debt_assumption(fundamentals) if bounded else None
    if bounded and (
        debt_assumption is None
        or snapshot.other_senior_claims != 0
        or debt_assumption["accession"] not in (snapshot.source_document_ids or [])
        or f"debt_upper_bound_sha256:{debt_assumption['evidence_hash']}"
        not in (snapshot.source_document_ids or [])
    ):
        return False
    for value, prefix, version in (
        (fundamentals, "sec-companyfacts.", _COMPANYFACTS_CALCULATION_VERSION),
        (snapshot, "static-capital-claims.", CAPITAL_STRUCTURE_CALCULATION_VERSION),
    ):
        if value.calculation_version.startswith(prefix) and value.calculation_version != version:
            return False
    if fundamentals.calculation_version == _COMPANYFACTS_CALCULATION_VERSION:
        for key, expected in (("cash", snapshot.cash), ("debt_total", snapshot.debt)):
            metric = (
                debt_assumption
                if key == "debt_total" and bounded
                else selected_capital_metric(fundamentals.metrics, key)
            )
            if not isinstance(metric, dict) or "value" not in metric:
                return False
            try:
                observed = Decimal(str(metric["value"]))
                if not observed.is_finite() or observed != expected:
                    return False
            except (InvalidOperation, TypeError, ValueError):
                return False
    return True


def current_capital_bridge(
    snapshot: CapitalStructureSnapshot,
    security: Security,
    fundamentals: FundamentalSnapshot | None,
    *,
    require_cash: bool = True,
) -> CurrentCapitalBridge | None:
    """Join static filing claims to the latest point-in-time market observation."""

    if security.last_price is None or security.market_data_as_of is None or fundamentals is None:
        return None
    if not capital_inputs_are_compatible(snapshot, fundamentals, require_cash=require_cash):
        return None
    basis = reconcile_share_basis(
        selected_capital_metric(fundamentals.metrics, "current_shares"),
        fundamentals.metrics.get("share_actions_coverage"),
        price_as_of=security.market_data_as_of,
        as_of=clock_utc_now(),
    )
    if (
        basis["status"] != "ok"
        or listed_share_count(security, Decimal(basis["shares"])) != snapshot.current_shares
    ):
        return None
    return capital_bridge_at_price(snapshot, security.last_price)


def capital_bridge_at_price(
    snapshot: CapitalStructureSnapshot, price: Decimal
) -> CurrentCapitalBridge:
    """Revalue static filing claims at an explicitly selected point-in-time price."""

    market_cap = price * snapshot.current_shares
    return CurrentCapitalBridge(
        price=price,
        market_cap=market_cap,
        enterprise_value=(
            market_cap + snapshot.debt + snapshot.other_senior_claims - snapshot.cash
        ),
    )


def listed_share_count(security: Security, reported_shares: Decimal) -> Decimal | None:
    """Convert issuer ordinary shares to US-listed shares when an ADR ratio is explicit.

    ``adr_ratio`` is defined as underlying ordinary shares represented by one ADR. A
    missing ratio is not guessed because doing so can move a security across the market-cap
    gate by an order of magnitude.
    """

    if security.security_type.lower() != "adr":
        return reported_shares
    if (
        security.adr_ratio is None
        or security.adr_ratio <= 0
        or security.adr_ratio_as_of is None
        or not security.adr_ratio_source
    ):
        return None
    return reported_shares / security.adr_ratio


def refresh_universe_liquidity_from_market_bars(
    session: Session,
    securities_by_ticker: dict[str, Security],
    bars: list[MarketBar],
    *,
    feed: str,
    lookback_observations: int = LIQUIDITY_LOOKBACK_OBSERVATIONS,
    observed_at: datetime | None = None,
) -> int:
    """Apply an already-fetched page set without an N+1 query per security."""

    observed = utc_datetime(observed_at or clock_utc_now())
    normalized_feed = feed.strip().lower()
    grouped: dict[str, list[MarketBar]] = {}
    for bar in bars:
        if bar.feed == normalized_feed and bar.ticker in securities_by_ticker:
            grouped.setdefault(bar.ticker, []).append(bar)
    if not grouped:
        return 0
    # Include earlier captures in this transaction before admitting an overlapping page.
    session.flush()
    newer_captures = set(
        session.scalars(
            select(SecurityEligibilitySnapshot.security_id)
            .where(
                SecurityEligibilitySnapshot.security_id.in_(
                    [securities_by_ticker[ticker].id for ticker in grouped]
                ),
                SecurityEligibilitySnapshot.captured_at >= observed,
                SecurityEligibilitySnapshot.liquidity_as_of.is_not(None),
                SecurityEligibilitySnapshot.eligibility_price_as_of.is_not(None),
            )
            .distinct()
        )
    )
    refreshed = 0
    for ticker, ticker_bars in grouped.items():
        security = securities_by_ticker[ticker]
        if security.id in newer_captures:
            continue
        observations = sorted(ticker_bars, key=lambda item: item.timestamp, reverse=True)
        if (
            _apply_liquidity_observations(
                security,
                observations,
                feed=normalized_feed,
                lookback_observations=lookback_observations,
                observed_at=observed,
            )
            is not None
        ):
            assert security.liquidity_as_of is not None
            capture_security_eligibility(
                session,
                security,
                captured_at=clock_utc_now(),
            )
            refreshed += 1
    return refreshed


def _apply_liquidity_observations(
    security: Security,
    bars: Sequence[PriceBar | MarketBar],
    *,
    feed: str,
    lookback_observations: int,
    observed_at: datetime,
) -> Decimal | None:
    completed = latest_completed_us_equity_session(observed_at)
    distinct_by_session: dict[date, PriceBar | MarketBar] = {}
    for bar in sorted(bars, key=lambda item: item.timestamp, reverse=True):
        timestamp = utc_datetime(bar.timestamp)
        available_at = daily_observation_available_at(timestamp, delay_seconds=bar.delay_seconds)
        if (
            not is_us_equity_session(timestamp.date())
            or timestamp.date() > completed
            or available_at > observed_at
        ):
            continue
        if (
            isinstance(bar, PriceBar)
            and not available_at <= utc_datetime(bar.created_at) <= observed_at
        ):
            continue
        distinct_by_session.setdefault(timestamp.date(), bar)
    observations = list(distinct_by_session.values())[:lookback_observations]
    if len(observations) < lookback_observations:
        # A partial or omitted current generation must not erase the last audited
        # observations. The eligibility freshness gate will fail them closed once
        # they are older than the latest completed session.
        return None
    newest = observations[0]
    incoming_key = (
        utc_datetime(newest.timestamp),
        CONSOLIDATED_FEED_PRIORITY.get(feed, 0),
    )
    existing_timestamps = [
        value
        for value in (security.liquidity_as_of, security.eligibility_price_as_of)
        if value is not None
    ]
    adv = sum((bar.close * bar.volume for bar in observations), Decimal("0")) / len(observations)
    if existing_timestamps:
        existing_key = (
            max(utc_datetime(value) for value in existing_timestamps),
            CONSOLIDATED_FEED_PRIORITY.get(security.liquidity_feed or "", 0),
        )
        incomplete_existing = any(
            utc_datetime(value).date() > completed for value in existing_timestamps
        )
        if incoming_key < existing_key and not (
            incomplete_existing and utc_datetime(newest.timestamp).date() == completed
        ):
            return None
        if incoming_key == existing_key and (
            security.eligibility_price == newest.close
            and security.avg_daily_dollar_volume == adv
            and security.liquidity_observation_count == len(observations)
        ):
            return None
    security.liquidity_feed = feed
    security.liquidity_observation_count = len(observations)
    security.liquidity_as_of = newest.timestamp
    security.avg_daily_dollar_volume = adv
    security.eligibility_price = newest.close
    security.eligibility_price_as_of = newest.timestamp
    return adv


def is_stale_normalizer(calculation_version: str) -> bool:
    """An earlier production normalizer; other names are fixture namespaces, as in
    capital_inputs_are_compatible."""
    return (
        calculation_version.startswith("sec-companyfacts.")
        and calculation_version != _COMPANYFACTS_CALCULATION_VERSION
    )


def latest_fundamental_snapshot(
    session: Session, security_id: object, *, as_of: datetime | None = None
) -> FundamentalSnapshot | None:
    statement = select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security_id)
    if as_of is not None:
        statement = statement.where(FundamentalSnapshot.as_of <= as_of)
    return session.scalar(statement.order_by(FundamentalSnapshot.as_of.desc()))


def utc_now() -> datetime:
    return clock_utc_now()
