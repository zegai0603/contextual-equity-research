"""Reacquire SEC inventory without repeating unchanged financial source processing.

On the day of the last write, an unchanged inventory renews a thin coverage observation of
that row. On a later UTC day, or after the session's share basis moved, it appends one
``sec_inventory_renewal`` row carrying the same SEC facts with the pass's action ledger.

Normalization is a function of the companyfacts bytes, the inventory's documents and
``as_of``. With identical bytes and documents (all published before the last write), ``as_of``
moves the output only where it is compared with a source date: XBRL fact ``start``/``end``/
``filed`` dates admitted on or before the cutoff, the 370-day age limit on the current share
count, and dates stated in filing text or inline XBRL contexts (transaction effective dates,
dividend declarations, subsequent-event repurchases, debt offering months). The cross-session
path therefore refuses when any such date falls in the elapsed window, when the facts were last
fully normalized more than ``SEC_INVENTORY_RENEWAL_MAX_AGE`` ago, and for IFRS or external-FX
issuers, whose ECB reference rate must be at most five days old.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from time import monotonic
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from quant_research.adapters.issuer_financials import ISSUER_DISTRIBUTORS
from quant_research.adapters.sec import SecIssuerFiling, issuer_filing_manifest
from quant_research.clock import utc_datetime
from quant_research.db.models import DeadLetter, Document, FundamentalSnapshot, Security
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.capital import selected_capital_metric
from quant_research.processing.companyfacts.cash_presentation import (
    primary_cash_reconciliation_accession,
)
from quant_research.processing.companyfacts.facts import CURRENT_SHARE_CONCEPTS
from quant_research.processing.companyfacts.liabilities import (
    primary_liability_subtotal_review_required,
)
from quant_research.processing.companyfacts.normalization import (
    primary_financial_reconciliation_accessions,
)
from quant_research.processing.share_basis import reconcile_share_basis
from quant_research.services.fundamentals import (
    SEC_INVENTORY_RENEWAL,
    SEC_INVENTORY_RENEWAL_CONTRACT,
    SEC_INVENTORY_RENEWAL_MAX_AGE,
    SHARE_ACTIONS_RENEWAL,
    _same_financial_inputs,
    carry_currency_proofs,
    fundamental_decision_metrics,
    is_share_actions_renewal,
    ledger_matches_coverage,
    renewed_share_action_coverage,
    sec_normalization_as_of,
    valid_action_ledger,
)
from quant_research.services.pipeline_documents import has_current_normalization_proof
from quant_research.services.sec_event_terms import (
    associated_earnings_filing,
    financial_supplement_filings,
    referenced_event_filings,
)
from quant_research.services.sec_filing_evidence import (
    document_identity_sha256,
    filing_source_document_ids,
    issuer_filing_manifest_hash,
    manifest_entry_authentication_failure,
)


def _clock(value: object) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("unknown source clock")
    return parsed.astimezone(UTC)


# ``_share_count_metrics`` drops a current share count more than 370 days past its period end.
_CURRENT_SHARE_MAX_AGE = timedelta(days=370)
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def _refused(refusal: list[str] | None, reason: str) -> None:
    if refusal is not None:
        refusal.append(reason)


def sec_authority(session: Session, base: FundamentalSnapshot) -> FundamentalSnapshot | None:
    """The SEC-written row whose facts ``base`` carries: itself, or a share renewal's base."""
    if not is_share_actions_renewal(base):
        return base
    marker = base.metrics[SHARE_ACTIONS_RENEWAL]
    try:
        authority = session.get(
            FundamentalSnapshot, UUID(str(marker["base_fundamental_snapshot_id"]))
        )
    except (KeyError, TypeError, ValueError):
        return None
    copied = {"share_actions_coverage", "share_basis", SHARE_ACTIONS_RENEWAL}
    if (
        authority is None
        or is_share_actions_renewal(authority)
        or authority.security_id != base.security_id
        or authority.calculation_version != base.calculation_version
        or authority.source_document_ids != base.source_document_ids
        or utc_datetime(authority.as_of) > utc_datetime(base.as_of)
        # The roll-forward copies every other key; anything else is not that copy.
        or {k: v for k, v in authority.metrics.items() if k not in copied}
        != {k: v for k, v in base.metrics.items() if k not in copied}
    ):
        return None
    return authority


def _thin_renewal(
    base: FundamentalSnapshot,
    authority: FundamentalSnapshot,
    security: Security,
    action_coverage: dict[str, Any],
    now: datetime,
) -> bool:
    """Same UTC day, same session and action authority: renew ``base``'s coverage in place."""
    price_as_of = security.eligibility_price_as_of
    if authority is not base or price_as_of is None:
        return False
    try:
        observed = _clock(action_coverage["observed_at"])
        # The provider ledger never carries the SEC currency proof the stored rows hold.
        action_coverage = action_coverage | {
            "actions": carry_currency_proofs(
                base.metrics.get("share_actions_coverage") or {},
                list(action_coverage.get("actions") or []),
            )
        }
        incoming = base.metrics | {
            "share_actions_coverage": action_coverage,
            "share_basis": reconcile_share_basis(
                selected_capital_metric(base.metrics, "current_shares"),
                action_coverage,
                price_as_of=price_as_of,
                as_of=now,
            ),
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    return (
        utc_datetime(base.as_of).date() == now.date()
        and _same_financial_inputs(base, incoming, price_as_of=price_as_of, as_of=now)
        # An identical action dict still needs current, complete authority on this day.
        and action_coverage.get("complete") is True
        and observed.date() == now.date()
        and observed <= now
        and incoming["share_basis"].get("status") == "ok"
    )


def successor_metrics(
    security: Security,
    base: FundamentalSnapshot,
    authority: FundamentalSnapshot,
    action_coverage: dict[str, Any],
    manifest: dict[str, Any],
    now: datetime,
    *,
    refusal: list[str] | None = None,
) -> dict[str, Any] | None:
    """The appended row's metrics: ``authority``'s facts, the renewed inventory and ledger.

    ``None`` (reason in ``refusal``) unless the facts were fully normalized within the reuse
    age, the issuer is a US-GAAP filer without an external FX translation, and the pass's
    ledger renews the latest row's share basis without changing any decision metric. The
    source-date window is checked by ``unchanged_filing_inventory``, which holds the sources.
    """
    facts_at = sec_normalization_as_of(authority.metrics, authority.as_of)
    framework = authority.metrics.get("financial_reporting_framework")
    eligibility = security.eligibility_price_as_of
    coverage = base.metrics.get("share_actions_coverage")
    ledger = {key: value for key, value in action_coverage.items() if key != "actions"}
    prior = authority.metrics.get(SEC_INVENTORY_RENEWAL)
    origin = prior.get("base_fundamental_snapshot_id") if isinstance(prior, dict) else authority.id
    reason = None
    if facts_at is None or not origin:
        reason = "renewal_marker_unrecognized"
    elif now - facts_at > SEC_INVENTORY_RENEWAL_MAX_AGE:
        reason = "normalization_older_than_reuse_age"
    elif utc_datetime(base.as_of) >= now:
        reason = "base_not_before_cutoff"
    elif (
        not isinstance(framework, dict)
        or framework.get("status") != "selected"
        or framework.get("framework") != "us-gaap"
    ):
        reason = "not_us_gaap_framework"
    elif "equity_currency_translation" in authority.metrics:
        reason = "external_fx_translation"
    elif eligibility is None or utc_datetime(eligibility) > now:
        reason = "eligibility_price_unavailable"
    elif not valid_action_ledger(action_coverage, now):
        reason = "action_ledger_invalid"
    elif not isinstance(coverage, dict) or not ledger_matches_coverage(coverage, ledger):
        reason = "base_coverage_unrecognized"
    if reason is not None:
        _refused(refusal, reason)
        return None
    assert isinstance(coverage, dict) and eligibility is not None
    try:
        if date.fromisoformat(str(ledger["end"])) < date.fromisoformat(str(coverage["end"])):
            _refused(refusal, "action_ledger_older_than_base")
            return None
    except (KeyError, TypeError, ValueError):
        _refused(refusal, "base_coverage_unrecognized")
        return None
    eligibility_at = utc_datetime(eligibility)
    price_dates = {eligibility_at}
    if security.market_data_as_of is not None and utc_datetime(security.market_data_as_of) <= now:
        price_dates.add(utc_datetime(security.market_data_as_of))
    renewal = renewed_share_action_coverage(
        selected_capital_metric(authority.metrics, "current_shares"),
        coverage,
        base.metrics.get("share_basis"),
        ledger,
        list(action_coverage.get("actions") or []),
        eligibility_at=eligibility_at,
        price_dates=price_dates,
        cutoff=now,
    )
    if isinstance(renewal, str):
        _refused(refusal, renewal)
        return None
    renewed, basis = renewal
    assert facts_at is not None
    metrics = {
        key: value for key, value in authority.metrics.items() if key != SEC_INVENTORY_RENEWAL
    }
    metrics |= {
        "sec_filing_evidence_manifest": manifest,
        "share_actions_coverage": renewed,
        "share_basis": basis,
        SEC_INVENTORY_RENEWAL: {
            "contract": SEC_INVENTORY_RENEWAL_CONTRACT,
            # The last full SEC normalization whose facts every row in a chain carries.
            "base_fundamental_snapshot_id": str(origin),
            "base_as_of": facts_at.isoformat(),
            # The SEC-written row whose facts were proven unchanged up to this row's as_of.
            "authority_fundamental_snapshot_id": str(authority.id),
            "previous_fundamental_snapshot_id": str(base.id),
        },
    }
    if fundamental_decision_metrics(metrics) != fundamental_decision_metrics(base.metrics):
        _refused(refusal, "decision_metrics_changed")
        return None
    return metrics


def _elapsed_days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=offset) for offset in range(1, (end - start).days + 1)]


def _companyfacts_date_crossing(companyfacts: dict[str, Any], start: date, end: date) -> str | None:
    """Name the XBRL date a cutoff comparison would move across in ``(start, end]``."""
    low, high = start.isoformat(), end.isoformat()
    # A share count valid at ``start`` ages out once ``end - period end`` exceeds 370 days.
    share_low = (start - _CURRENT_SHARE_MAX_AGE).isoformat()
    share_high = (end - _CURRENT_SHARE_MAX_AGE).isoformat()
    facts = companyfacts.get("facts", {})
    if not isinstance(facts, dict):
        return "companyfacts_unrecognized"
    for taxonomy in facts.values():
        if not isinstance(taxonomy, dict):
            return "companyfacts_unrecognized"
        for concept, definition in taxonomy.items():
            units = definition.get("units") if isinstance(definition, dict) else None
            if not isinstance(units, dict):
                continue
            share_concept = concept in CURRENT_SHARE_CONCEPTS
            for rows in units.values():
                for row in rows if isinstance(rows, list) else ():
                    if not isinstance(row, dict):
                        continue
                    for key in ("start", "end", "filed"):
                        value = row.get(key)
                        if isinstance(value, str) and low < value[:10] <= high:
                            return f"companyfacts_{key}_date_in_window"
                    value = row.get("end")
                    if (
                        share_concept
                        and isinstance(value, str)
                        and share_low <= value[:10] <= share_high
                    ):
                        return "current_share_count_ages_out"
    return None


def _text_date_pattern(days: list[date]) -> re.Pattern[str]:
    """Every textual form the normalizer parses for one of ``days`` (case-insensitive)."""
    forms = set()
    for day in days:
        month = _MONTHS[day.month - 1]
        forms.add(rf"{month}\s+0?{day.day},?\s+{day.year}")
        forms.add(rf"0?{day.day}\s+{month},?\s+{day.year}")
        forms.add(rf"{day.year}-{day.month:02d}-{day.day:02d}")
        if day.day == 1 or (day + timedelta(days=1)).day == 1:
            # "Month YYYY" is read as the month's first or last day.
            forms.add(rf"{month}\s+{day.year}")
    return re.compile(r"(?<![\w-])(?:" + "|".join(sorted(forms)) + r")(?![\d-])", re.I)


def _context_date_pattern(days: list[date]) -> re.Pattern[bytes]:
    """ISO dates, as inline XBRL contexts state them, for one of ``days``."""
    forms = sorted(day.isoformat().encode() for day in days)
    return re.compile(rb"(?<![\d-])(?:" + b"|".join(forms) + rb")(?![\d-])")


def unchanged_filing_inventory(
    session: Session,
    store: Any,
    security: Security,
    base: FundamentalSnapshot | None,
    companyfacts: dict[str, Any],
    submissions: dict[str, Any],
    action_coverage: dict[str, Any],
    cutoff: datetime,
    *,
    deadline: float | None = None,
    refusal: list[str] | None = None,
) -> tuple[dict[str, Any], RawDocument, SecIssuerFiling | None, dict[str, Any]] | None:
    """Return an exact reacquisition receipt or take the ordinary path on any uncertainty.

    ``base`` is the issuer's latest row. A share-action renewal is never the authority; its
    SEC-written base is, and the receipt then appends a successor row (``persist_inventory_
    renewal``). ``refusal`` collects why a cross-session renewal was refused.

    Metadata probes do not authenticate original financial bytes. Current approval and
    entry readers retain their independent raw-byte checks.
    """
    if base is None or not callable(getattr(store, "probe_immutable_objects", None)):
        return None
    started = monotonic()
    deadline = min(deadline or started + 30, started + 30)
    try:
        now = _clock(cutoff)
        authority = sec_authority(session, base)
        if authority is None:
            return None
        # Database SQLite fixtures return naive timestamps; PostgreSQL authority is aware.
        base_at = utc_datetime(authority.as_of)
        manifest = authority.metrics.get("sec_filing_evidence_manifest")
        digest = sha256(
            json.dumps(companyfacts, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if (
            base.security_id != security.id
            or authority.calculation_version != COMPANYFACTS_CALCULATION_VERSION
            or utc_datetime(base.as_of) > now
            or f"companyfacts_sha256:{digest}" not in authority.source_document_ids
            or security.security_type != "common_stock"
            or security.adr_ratio is not None
            or security.adr_ratio_source is not None
            or authority.metrics.get("depositary_receipt") is not None
            or str(security.cik).zfill(10) in ISSUER_DISTRIBUTORS
            or not isinstance(manifest, dict)
            or manifest.get("schema_version") != "sec-issuer-filing-manifest.v2"
            or manifest.get("complete") is not True
            or manifest.get("component_accessions")
            or manifest.get("issuer_security_id") != str(security.id)
            or manifest.get("issuer_cik") != str(security.cik).zfill(10)
            or manifest.get("manifest_hash") != issuer_filing_manifest_hash(manifest)
            or not _clock(manifest["cutoff"]) <= base_at
            or security.eligibility_price_as_of is None
            or session.scalar(
                select(DeadLetter.id)
                .where(
                    DeadLetter.resolved_at.is_(None),
                    DeadLetter.job_name.in_(
                        (
                            "daily_companyfacts",
                            "daily_companyfacts_processing",
                            "daily_companyfacts_filing_manifest",
                        )
                    ),
                    DeadLetter.external_id.in_((str(security.id), security.cik)),
                )
                .limit(1)
            )
            is not None
        ):
            return None
        # Elapsed UTC dates since the authority's facts were last proven at its as_of.
        elapsed: list[date] = []
        if not _thin_renewal(base, authority, security, action_coverage, now):
            if (
                successor_metrics(
                    security, base, authority, action_coverage, manifest, now, refusal=refusal
                )
                is None
            ):
                return None
            elapsed = _elapsed_days(base_at.date(), now.date())
            crossing = _companyfacts_date_crossing(companyfacts, base_at.date(), now.date())
            if crossing is not None:
                _refused(refusal, crossing)
                return None
        entries = manifest["documents"]
        clocks = manifest["clock_sources"]
        supplement_container = authority.metrics.get("supplementary_source_documents", {})
        if not isinstance(supplement_container, dict):
            return None
        supplements = supplement_container.get("documents", [])
        if (
            not isinstance(entries, list)
            or not entries
            or not isinstance(clocks, dict)
            or not clocks
            or not isinstance(supplements, list)
        ):
            return None
        if any(
            not isinstance(row, dict)
            or row.get("source_name") != "sec_edgar"
            or "component_proof_sha256" in row
            for row in supplements
        ):
            return None
        required = primary_financial_reconciliation_accessions(companyfacts, now)
        # The existing rights window can extend earlier than the current periodic filing.
        start = _clock(manifest["window_start"])
        preliminary = issuer_filing_manifest(
            submissions,
            security.cik or "",
            now,
            max_filings=None,
            required_accessions=frozenset(required),
            required_since=start,
        )
        candidates = preliminary.clock_candidates or preliminary.filings
        if not preliminary.metadata_complete or set(clocks) != {f.accession for f in candidates}:
            return None
        if any(
            not isinstance(clocks[f.accession], dict)
            or clocks[f.accession].get("api_accepted_at") != f.api_accepted_at
            or clocks[f.accession].get("form") != f.form
            or clocks[f.accession].get("primary_document") != f.primary_document
            for f in candidates
        ):
            return None
        selected = issuer_filing_manifest(
            submissions,
            security.cik or "",
            now,
            max_filings=None,
            required_accessions=frozenset(required),
            required_since=start,
            acceptance_overrides={a: _clock(row["accepted_at"]) for a, row in clocks.items()},
            public_availability_overrides={
                a: _clock(row["public_available_at"]) for a, row in clocks.items()
            },
        )
        if (
            not selected.metadata_complete
            or selected.latest_periodic_accession != manifest.get("latest_periodic_accession")
            or selected.window_start != start
            or [f.accession for f in selected.filings] != manifest["listed_accessions"]
            or len(entries) != len(selected.filings)
        ):
            return None
        ids = filing_source_document_ids(authority.metrics)
        documents = {
            str(d.id): d
            for d in session.scalars(
                select(Document).options(joinedload(Document.source)).where(Document.id.in_(ids))
            )
        }
        if len(documents) != len(ids):
            return None
        probes: dict[str, str] = {}
        primary: dict[str, Document] = {}
        for entry, filing in zip(entries, selected.filings, strict=True):
            document = documents.get(str(entry.get("document_id")))
            if (
                entry.get("accession") != filing.accession
                or entry.get("status") != "persisted"
                or entry.get("primary_document") != filing.primary_document
                or _clock(entry["accepted_at"]) != filing.accepted_at
                or _clock(entry["public_available_at"]) != filing.available_at
                or manifest_entry_authentication_failure(
                    entry,
                    document,
                    accession=filing.accession,
                    form=filing.form,
                    primary_document=filing.primary_document,
                    issuer_cik=security.cik or "",
                    accepted_at=filing.accepted_at,
                    public_available_at=filing.available_at,
                    manifest_cutoff=base_at,
                )
                is not None
            ):
                return None
            assert document is not None
            if entry.get("document_identity_sha256") != document_identity_sha256(document):
                return None
            primary[filing.accession] = document
        for document in documents.values():
            metadata = document.provider_metadata
            if (
                not has_current_normalization_proof(
                    document, document.sha256, document.content_type
                )
                or metadata.get("raw_retention_expired_at")
                or metadata.get("sec_component")
                or document.source.name != "sec_edgar"
                or document.source.source_type != SourceType.SEC
                or document.source.evidence_tier != EvidenceTier.PRIMARY
                or not document.normalized_text.strip()
                or sha256(document.normalized_text.encode()).hexdigest()
                != document.normalized_text_sha256
                or not _clock(
                    document.published_at.replace(tzinfo=UTC)
                    if document.published_at.tzinfo is None
                    else document.published_at
                )
                <= base_at
                or any(
                    (v.replace(tzinfo=UTC) if v.tzinfo is None else v) > base_at
                    for v in (document.first_seen_at, document.retrieved_at, document.effective_at)
                )
            ):
                return None
            probes[document.object_key] = document.sha256
        for row in clocks.values():
            if _clock(row["accepted_at"]) > base_at or _clock(row["public_available_at"]) > base_at:
                return None
            probes[row["object_key"]] = row["sha256"]
            if row.get("public_release_index"):
                release = row["public_release_index"]
                probes[release["object_key"]] = release["sha256"]
        supplement_ids = set()
        for row in supplements:
            document = documents[str(UUID(row["document_id"]))]
            provider = document.provider_id.removesuffix(":complete-submission")
            if (
                row.get("document_identity_sha256") != document_identity_sha256(document)
                or provider != row["provider_id"].removesuffix(":complete-submission")
                or document.sha256 != row["raw_sha256"]
                or document.canonical_url != row["canonical_url"]
                or document.provider_metadata.get("supplementary_object_key") != document.object_key
                or document.provider_metadata.get("authenticated_origin") != "https://www.sec.gov"
                or str(document.provider_metadata.get("issuer_cik")).zfill(10)
                != str(security.cik).zfill(10)
                or document.provider_metadata.get("form") != row["form"]
                or row.get("source_type") != SourceType.SEC.value
                or any(
                    (
                        getattr(document, field).replace(tzinfo=UTC)
                        if getattr(document, field).tzinfo is None
                        else getattr(document, field)
                    )
                    != _clock(row[field])
                    for field in ("published_at", "effective_at", "first_seen_at", "retrieved_at")
                )
                or provider in supplement_ids
            ):
                return None
            supplement_ids.add(provider)
        if elapsed:
            stated = _text_date_pattern(elapsed)
            if any(stated.search(d.normalized_text) for d in documents.values()):
                # A stated date the normalizer compares with its cutoff may now be past.
                _refused(refusal, "stated_source_date_in_window")
                return None
        current = primary[str(selected.latest_periodic_accession)]
        read = getattr(store, "get_immutable_for_decision", None)
        if not callable(read) or deadline <= monotonic():
            return None
        body = read(
            current.object_key,
            maximum_bytes=100_000_000,
            timeout_seconds=min(10, deadline - monotonic()),
        )
        if sha256(body).hexdigest() != current.sha256:
            return None
        if elapsed:
            # Inline XBRL contexts (hidden from the text) of every periodic original.
            contexts = _context_date_pattern(elapsed)
            for filing in selected.filings:
                if filing.form.upper().removesuffix("/A") not in {"10-K", "10-Q"}:
                    continue
                document = primary[filing.accession]
                original = body
                if document is not current:
                    if deadline <= monotonic():
                        return None
                    original = read(
                        document.object_key,
                        maximum_bytes=100_000_000,
                        timeout_seconds=min(10, deadline - monotonic()),
                    )
                    if sha256(original).hexdigest() != document.sha256:
                        return None
                if contexts.search(original):
                    _refused(refusal, "context_date_in_window")
                    return None
        periodic = RawDocument(
            provider_id=current.provider_id,
            source_name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=current.canonical_url,
            title=current.title,
            raw_bytes=body,
            content_type=current.content_type,
            **{
                field: getattr(current, field).replace(tzinfo=UTC)
                if getattr(current, field).tzinfo is None
                else getattr(current, field)
                for field in ("published_at", "effective_at", "first_seen_at", "retrieved_at")
            },
            provider_metadata=current.provider_metadata,
        )
        if primary_liability_subtotal_review_required(
            companyfacts, authority.metrics, periodic, now
        ):
            return None
        if periodic is not None:
            from quant_research.processing.sec_native_parent import sec_native_currency

            if sec_native_currency(security.cik or "", now, (periodic,)) in {"GBP", "CAD"}:
                return None  # The native-currency path requires a fresh external FX original.
        financial = financial_supplement_filings(submissions, security.cik or "", now, periodic)
        if any(f.form == "10-K" and f.accession not in required for f in financial):
            # Rights acquisition can add a dependency/window; let the existing writer resolve it.
            return None
        cash = primary_cash_reconciliation_accession(companyfacts, now)
        supplementary = {
            f.accession
            for f in selected.filings
            if (f.accession == cash and f.form.upper() == "10-K")
            or f.form.removesuffix("/A") in {"8-K", "6-K"}
        }
        supplementary.update(f.accession for f in financial)
        supplementary.update(
            f.accession
            for f in referenced_event_filings(
                submissions, security.cik or "", now, (d.normalized_text for d in primary.values())
            )
        )
        earnings, discovery = associated_earnings_filing(
            submissions, security.cik or "", now, periodic
        )
        optional = None
        if earnings is not None and earnings.accession not in supplementary:
            if earnings.accession in supplement_ids:
                supplementary.add(earnings.accession)
            else:
                # The caller must reproduce the ordinary optional-source rejection.
                optional = earnings
        if supplementary != supplement_ids or deadline <= monotonic():
            return None
        if not store.probe_immutable_objects(
            probes, timeout_seconds=min(20, deadline - monotonic())
        ):
            return None
        renewed = manifest | {"cutoff": now.isoformat()}
        renewed["manifest_hash"] = issuer_filing_manifest_hash(renewed)
        return renewed, periodic, optional, discovery
    except (AttributeError, KeyError, TypeError, ValueError, OSError):
        return None


def persist_inventory_renewal(
    session: Session,
    security: Security,
    base: FundamentalSnapshot,
    manifest: dict[str, Any],
    action_coverage: dict[str, Any],
    observed_at: datetime,
) -> FundamentalSnapshot:
    """Write the receipt ``unchanged_filing_inventory`` proved for ``base`` at ``observed_at``.

    The same-day thin path renews ``base``'s coverage observation and returns ``base``. Any
    other proven renewal appends one successor row at ``observed_at`` carrying the authority's
    facts, so the refresh queue sees today's SEC refresh. It never changes a decision metric,
    so it records no decision-input change; a full refresh later appends an unmarked row.
    """
    from quant_research.services.filing_coverage import persist_filing_coverage

    now = _clock(observed_at.isoformat())
    authority = sec_authority(session, base)
    if authority is None:
        raise ValueError("unchanged filing inventory authority did not reproduce")
    if _thin_renewal(base, authority, security, action_coverage, now):
        if not persist_filing_coverage(session, base, manifest, now):
            raise ValueError("unchanged filing inventory did not reproduce")
        return base
    original = authority.metrics.get("sec_filing_evidence_manifest")
    renewal_only = {"cutoff", "manifest_hash"}
    if (
        not isinstance(original, dict)
        or {k: v for k, v in original.items() if k not in renewal_only}
        != {k: v for k, v in manifest.items() if k not in renewal_only}
        or manifest.get("manifest_hash") != issuer_filing_manifest_hash(manifest)
        or _clock(manifest["cutoff"]) != now
    ):
        raise ValueError("unchanged filing inventory receipt differs from its authority")
    metrics = successor_metrics(security, base, authority, action_coverage, manifest, now)
    if metrics is None:
        raise ValueError("unchanged filing inventory successor did not reproduce")
    successor = FundamentalSnapshot(
        security_id=authority.security_id,
        as_of=now,
        period_end=authority.period_end,
        fiscal_period=authority.fiscal_period,
        metrics=metrics,
        source_document_ids=list(authority.source_document_ids),
        calculation_version=authority.calculation_version,
    )
    session.add(successor)
    session.flush()
    return successor
