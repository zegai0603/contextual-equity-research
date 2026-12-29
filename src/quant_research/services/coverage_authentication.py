"""Authenticate claims, capex and compensation coverage against SEC sources."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any
from uuid import UUID

from quant_research.clock import aware_datetime
from quant_research.db.models import (
    Document,
    FundamentalSnapshot,
    Security,
)
from quant_research.domain.financials import (
    ParentEarningsCapitalization,
)
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.cash_flow import (
    PRIMARY_CASH_COMPONENTS_CONTRACT,
    PRIMARY_ECONOMIC_SBC_CONTRACT,
)
from quant_research.processing.financial_metric_payload import (
    INCLUSIVE_EQUITY_SBC_ASSUMPTION,
    INCLUSIVE_EQUITY_SBC_CONCEPT,
    INCLUSIVE_EQUITY_SBC_LABEL,
    INCLUSIVE_EQUITY_SBC_TREATMENT,
)
from quant_research.processing.reverse_cash_flows import (
    CashFlowSelection,
    metric_unit,
    metric_value,
    select_cash_flows,
)
from quant_research.services.filing_coverage import CoverageFreshness
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.sec_evidence_resolution import (
    INVESTING_CASH_SUBTOTAL_PATTERN,
    ISSUER_REPORTED_TOTAL_CAPEX_CONTRACT,
    MAX_CLAIM_OCCURRENCES,
    _aggregate_capex_components,
    authenticate_primary_investing_capex,
    authenticated_current_capital_documents,
    convertible_debt_claim_dismissals,
    receivables_earnings_incidence,
    reproduce_primary_component_rows,
    resolve_issuer_reported_total_capex,
    resolve_primary_investing_capex,
    scan_claim_occurrences,
)
from quant_research.services.sec_filing_evidence import (
    issuer_filing_manifest_hash,
    manifest_entry_authentication_failure,
)
from quant_research.services.sec_obligation_resolution import resolve_cash_obligations
from quant_research.services.tagged_claim_resolution import (
    current_tagged_claims,
    tagged_dismissal_reason,
)

_SEC_ACCESSION = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_PERIODIC_FORMS = {"10-K", "10-Q", "20-F", "40-F"}


def _excluded_public_clock(
    proof: dict[str, object], window_start: datetime | None, cutoff: datetime | None
) -> bool:
    try:
        available = aware_datetime(
            datetime.fromisoformat(str(proof.get("public_available_at", proof.get("accepted_at"))))
        )
        return (
            window_start is not None
            and cutoff is not None
            and not window_start <= available <= cutoff
        )
    except (TypeError, ValueError):
        return False


def complete_economic_capex(coverage: object) -> bool:
    if not isinstance(coverage, dict):
        return False
    if coverage.get("status") == "issuer_reported_total":
        resolution = coverage.get("issuer_reported_total_resolution")
        return bool(
            isinstance(resolution, dict)
            and resolution.get("contract") == ISSUER_REPORTED_TOTAL_CAPEX_CONTRACT
            and resolution.get("reproduced_ltm") is True
        )
    if coverage.get("status") == "source_reconciled_components":
        resolution = coverage.get("primary_components_resolution")
        return bool(
            isinstance(resolution, dict)
            and resolution.get("contract") == PRIMARY_CASH_COMPONENTS_CONTRACT
            and resolution.get("reproduced_ltm") is True
        )
    if coverage.get("status") != "broader_economic_capex":
        return False
    included = {str(value) for value in coverage.get("included", []) if isinstance(value, str)}
    return {
        "capital_expenditure_ppe",
        "capital_expenditure_software",
        "capital_expenditure_intangibles",
    }.issubset(included)


def claims_coverage_screen(
    security: Security,
    fundamentals: FundamentalSnapshot,
    as_of: datetime,
    documents_by_id: dict[str, Document],
    *,
    parent_earnings: ParentEarningsCapitalization | None = None,
    coverage_observation: dict[str, Any] | None = None,
    use_current_coverage: bool = True,
    coverage_rule: CoverageFreshness = CoverageFreshness.APPROVAL,
) -> tuple[dict[str, object], bool]:
    """Use one issuer's persisted submissions manifest; never infer from a global cursor.

    ``coverage_rule`` selects the freshness bound: discovery screens accept the session-scoped
    bound with a proven SEC feed; every other reader keeps the two-hour approval bound.
    """

    observed_at = aware_datetime(as_of)
    manifest = fundamentals.metrics.get("sec_filing_evidence_manifest")
    manifest = manifest if isinstance(manifest, dict) else {}
    raw_entries = manifest.get("documents")
    entries = raw_entries if isinstance(raw_entries, list) else []
    listed = manifest.get("listed_accessions")
    listed_accessions = [str(value) for value in listed] if isinstance(listed, list) else []
    try:
        manifest_cutoff = aware_datetime(datetime.fromisoformat(str(manifest["cutoff"])))
        window_start = aware_datetime(datetime.fromisoformat(str(manifest["window_start"])))
    except (KeyError, TypeError, ValueError):
        manifest_cutoff = None
        window_start = None
    from quant_research.services.filing_coverage import (
        coverage_freshness,
        filing_coverage_observation,
    )

    observation_error = None
    try:
        observation = filing_coverage_observation(
            fundamentals, observed_at, receipt=coverage_observation, current=use_current_coverage
        )
    except ValueError as error:
        observation = None
        observation_error = str(error)
    freshness_cutoff = (
        datetime.fromisoformat(observation["cutoff"]) if observation else manifest_cutoff
    )
    freshness = coverage_freshness(fundamentals, freshness_cutoff, observed_at, rule=coverage_rule)
    document_ids: list[UUID] = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("document_id"):
            continue
        try:
            document_ids.append(UUID(str(entry["document_id"])))
        except ValueError:
            continue
    documents = [
        documents_by_id[str(document_id)]
        for document_id in document_ids
        if str(document_id) in documents_by_id
    ]
    by_id = {str(document.id): document for document in documents}
    unresolved_accessions: list[str] = []
    matches: list[dict[str, object]] = []
    dismissed_matches: list[dict[str, object]] = []
    claim_occurrence_count = 0
    claim_match_overflow = False
    entry_accessions: list[str] = []
    periodic_accession = str(manifest.get("latest_periodic_accession") or "")
    clock_sources = manifest.get("clock_sources")
    clock_proofs_valid = isinstance(clock_sources, dict) and set(listed_accessions).issubset(
        clock_sources
    )
    periodic_document_id: str | None = None
    periodic_contract: dict[str, object] | None = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        accession = str(entry.get("accession") or "")
        entry_accessions.append(accession)
        document_id = str(entry.get("document_id") or "")
        document = by_id.get(document_id)
        try:
            accepted_at = aware_datetime(datetime.fromisoformat(str(entry["accepted_at"])))
            public_available_at = aware_datetime(
                datetime.fromisoformat(str(entry.get("public_available_at", entry["accepted_at"])))
            )
        except (KeyError, TypeError, ValueError):
            accepted_at = None
            public_available_at = None
        form = str(entry.get("form") or "")
        primary_document = str(entry.get("primary_document") or "")
        authentication_failure = (
            manifest_entry_authentication_failure(
                entry,
                document,
                accession=accession,
                form=form,
                primary_document=primary_document,
                issuer_cik=security.cik or "",
                accepted_at=accepted_at,
                public_available_at=public_available_at,
                manifest_cutoff=manifest_cutoff,
                source_documents=documents_by_id,
                decision_cutoff=min(observed_at, aware_datetime(fundamentals.as_of)),
            )
            if accepted_at is not None
            else "filing_authentication_failed:accepted_at_missing"
        )
        valid = bool(
            _SEC_ACCESSION.fullmatch(accession)
            and entry.get("status") == "persisted"
            and accepted_at is not None
            and window_start is not None
            and manifest_cutoff is not None
            and public_available_at is not None
            and public_available_at <= manifest_cutoff
            and document is not None
            and document.sha256 == entry.get("sha256")
            and authentication_failure is None
        )
        if not valid:
            unresolved_accessions.append(accession)
            continue
        assert document is not None
        assert accepted_at is not None
        assert public_available_at is not None and window_start is not None
        if public_available_at < window_start:
            # Required financial history is authenticated supplemental evidence, not
            # a new obligation within the latest-periodic-to-current filing interval.
            if accession == periodic_accession:
                unresolved_accessions.append(accession)
            continue
        if accession == periodic_accession and form.removesuffix("/A") in _PERIODIC_FORMS:
            periodic_document_id = str(document.id)
            provenance = entry.get("fetch_provenance")
            fetch_provenance = provenance if isinstance(provenance, dict) else None
            periodic_contract = {
                "contract": "authenticated-periodic-filing.v1",
                "accession": accession,
                "form": form,
                "issuer_cik": (security.cik or "").zfill(10),
                "accepted_at": accepted_at.isoformat(),
                "canonical_url": (
                    fetch_provenance.get("canonical_url")
                    if fetch_provenance is not None
                    else document.canonical_url
                ),
                "linked_content": {
                    "document_id": str(document.id),
                    "sha256": entry.get("sha256"),
                    "object_key": (
                        entry.get("object_key")
                        if fetch_provenance is not None
                        else document.object_key
                    ),
                    "normalized_text_sha256": (
                        fetch_provenance.get("normalized_text_sha256")
                        if fetch_provenance is not None
                        else None
                    ),
                },
            }
        remaining_capacity = MAX_CLAIM_OCCURRENCES - claim_occurrence_count
        if remaining_capacity <= 0:
            if not claim_match_overflow:
                overflow_probe = scan_claim_occurrences(
                    document.normalized_text,
                    form,
                    max_occurrences=1,
                )
                if overflow_probe.observed_count:
                    claim_occurrence_count += 1
                    claim_match_overflow = True
            continue
        scan = scan_claim_occurrences(
            document.normalized_text,
            form,
            max_occurrences=remaining_capacity,
        )
        base = {"accession": accession, "document_id": str(document.id), "form": form}
        matches.extend(base | occurrence for occurrence in scan.retained)
        dismissed_matches.extend(base | occurrence for occurrence in scan.dismissed)
        claim_occurrence_count += scan.observed_count
        claim_match_overflow = claim_match_overflow or scan.overflow
    from quant_research.services.sec_filing_components import component_source_documents

    try:
        component_documents = component_source_documents(
            fundamentals.metrics, documents_by_id, observed_at
        )
    except (KeyError, TypeError, ValueError) as error:
        component_documents = []
        unresolved_accessions.append(f"component_sources:{error}")
    for document in component_documents:
        proof = document.provider_metadata["sec_component"]
        if window_start is None or aware_datetime(document.published_at) < window_start:
            continue
        remaining_capacity = MAX_CLAIM_OCCURRENCES - claim_occurrence_count
        scan = scan_claim_occurrences(
            document.normalized_text,
            proof["parent_form"],
            max_occurrences=max(1, remaining_capacity),
        )
        claim_occurrence_count += scan.observed_count
        claim_match_overflow = (
            claim_match_overflow
            or scan.overflow
            or (remaining_capacity <= 0 and bool(scan.observed_count))
        )
        if remaining_capacity > 0:
            base = {
                "accession": proof["accession"],
                "document_id": str(document.id),
                "form": proof["parent_form"],
                "component_type": document.provider_metadata["form"],
            }
            matches.extend(base | occurrence for occurrence in scan.retained)
            dismissed_matches.extend(base | occurrence for occurrence in scan.dismissed)
        by_id[str(document.id)] = document
    manifest_hash = manifest.get("manifest_hash")
    manifest_hash_valid = bool(
        isinstance(manifest_hash, str) and issuer_filing_manifest_hash(manifest) == manifest_hash
    )
    if isinstance(clock_sources, dict) and clock_proofs_valid:
        entries_by_accession = {
            str(entry.get("accession")): entry for entry in entries if isinstance(entry, dict)
        }
        clock_proofs_valid = all(
            isinstance(proof, dict)
            and isinstance(proof.get("api_accepted_at"), str)
            and isinstance(proof.get("object_key"), str)
            and isinstance(proof.get("sha256"), str)
            and (
                (
                    accession in entries_by_accession
                    and proof.get("form") == entries_by_accession[accession].get("form")
                    and proof.get("accepted_at")
                    == entries_by_accession[accession].get("accepted_at")
                    and proof.get("public_available_at", proof.get("accepted_at"))
                    == entries_by_accession[accession].get(
                        "public_available_at", entries_by_accession[accession].get("accepted_at")
                    )
                )
                or (
                    accession not in entries_by_accession
                    and _excluded_public_clock(proof, window_start, manifest_cutoff)
                )
            )
            for accession, proof in clock_sources.items()
        )

    coverage_complete = bool(
        manifest.get("schema_version") == "sec-issuer-filing-manifest.v2"
        and manifest.get("issuer_security_id") == str(security.id)
        and manifest.get("issuer_cik") == (security.cik or "").zfill(10)
        and manifest.get("complete") is True
        and observation_error is None
        and manifest_cutoff is not None
        and manifest_cutoff <= observed_at
        and freshness["fresh"] is True
        and window_start is not None
        and periodic_accession in listed_accessions
        and periodic_document_id is not None
        and entry_accessions == listed_accessions
        and len(set(listed_accessions)) == len(listed_accessions) == len(entries)
        and not unresolved_accessions
        and manifest_hash_valid
        and clock_proofs_valid
    )
    convertible_debt: dict[str, Any] | None = None
    tagged_claims: dict[str, Any] | None = None
    if coverage_complete:
        expired_rights = [
            item
            for item in dismissed_matches
            if item.get("resolution_reason") == "expired_preferred_stock_purchase_rights"
        ]
        for item in matches[:]:
            if item["form"] != "25-NSE":
                continue
            document = by_id[str(item["document_id"])]
            title = re.search(
                r"principal executive offices\)\s+(Preferred Stock Purchase Rights)\s+"
                r"\(Description of class of securities\)",
                document.normalized_text,
                re.I,
            )
            if title is None or title.start(1) != item["evidence_start"]:
                continue
            for proof in expired_rights:
                source = by_id[str(proof["document_id"])]
                source_public = aware_datetime(source.published_at).astimezone(UTC)
                title_public = aware_datetime(document.published_at).astimezone(UTC)
                if (
                    source_public < title_public
                    and (title_public.date() - source_public.date()).days <= 1
                ):
                    matches.remove(item)
                    dismissed_matches.append(
                        item
                        | {
                            "resolution": "dismissed",
                            "resolution_reason": "registered_rights_class_expired",
                            "corroborating_extinction": proof | {"sha256": source.sha256},
                        }
                    )
                    break
        if periodic_document_id is not None:
            # Convertible debt is dismissed only against the periodic filing's own reconciled
            # debt note; the conversion prices bind the underwriting dilution check.
            periodic = by_id[periodic_document_id]
            own = [
                item
                for item in matches
                if item["document_id"] == periodic_document_id
                and item["accession"] == periodic_accession
            ]
            retained, debt_dismissed, convertible_debt = convertible_debt_claim_dismissals(
                periodic.normalized_text,
                own,
                accession=periodic_accession,
                metrics=fundamentals.metrics,
            )
            if convertible_debt is not None:
                removed = {id(item) for item in own} - {id(item) for item in retained}
                matches = [item for item in matches if id(item) not in removed]
                dismissed_matches.extend(debt_dismissed)
            tagged_claims = current_tagged_claims(
                fundamentals.metrics, periodic_accession, security.cik
            )
            if tagged_claims is not None:
                # The filing's own balance-sheet tags settle its own hits; later filings stay.
                kept = []
                for item in matches:
                    reason = (
                        tagged_dismissal_reason(str(item["term"]), tagged_claims)
                        if item["document_id"] == periodic_document_id
                        and item["accession"] == periodic_accession
                        else None
                    )
                    if reason is None:
                        kept.append(item)
                        continue
                    dismissed_matches.append(
                        item | {"resolution": "dismissed", "resolution_reason": reason}
                    )
                matches = kept
    # The statement's historical cash rows remain authenticated when the inventory
    # of subsequent obligations needs a refresh. Freshness still gates that inventory.
    if (
        periodic_contract is not None
        and manifest_cutoff is not None
        and manifest_cutoff <= observed_at
        and manifest_hash_valid
        and clock_proofs_valid
        and manifest.get("issuer_security_id") == str(security.id)
        and manifest.get("issuer_cik") == (security.cik or "").zfill(10)
    ):
        periodic_contract |= {
            "manifest_cutoff": manifest_cutoff.isoformat(),
            "manifest_hash": manifest_hash,
        }
    else:
        periodic_contract = None
    recognized_expenses: list[dict[str, object]] = []
    if parent_earnings is not None and coverage_complete and periodic_document_id is not None:
        proof = json.loads(parent_earnings.source_proof.location or "")
        current = proof["periods"][0 if len(proof["periods"]) == 1 else 1]
        if current["primary_proof"]["accession"] == periodic_accession:
            document = by_id[periodic_document_id]
            incidence = receivables_earnings_incidence(
                document.normalized_text, date.fromisoformat(current["end"])
            )
            if incidence is not None:
                recognized_expenses = [
                    item | {"source_incidence": incidence, "sha256": document.sha256}
                    for item in matches
                    if item["document_id"] == periodic_document_id
                    and item["term"] == "purchase agreement"
                    and any(
                        (span["start"], span["end"])
                        == (item["evidence_start"], item["evidence_end"])
                        for span in incidence["claim_spans"]
                    )
                ]
    recognized_spans = {
        (item["document_id"], item["evidence_start"], item["evidence_end"])
        for item in recognized_expenses
    }
    remaining_claims = [
        item
        for item in matches
        if (item["document_id"], item["evidence_start"], item["evidence_end"])
        not in recognized_spans
    ]
    status = (
        "review_required"
        if remaining_claims or claim_match_overflow
        else "clear"
        if coverage_complete
        else "unknown"
    )
    screen: dict[str, object] = {
        "status": status,
        "coverage_status": "complete" if coverage_complete else "incomplete",
        "coverage_contract": "sec-issuer-filing-manifest.v2",
        "issuer_cik": manifest.get("issuer_cik"),
        "window_start": window_start.isoformat() if window_start is not None else None,
        "manifest_cutoff": manifest_cutoff.isoformat() if manifest_cutoff is not None else None,
        "scan_as_of": observed_at.isoformat(),
        "latest_periodic_accession": periodic_accession or None,
        "periodic_document_id": periodic_document_id,
        "authenticated_periodic_filing": periodic_contract,
        "listed_accessions": listed_accessions,
        "covered_document_count": len(documents),
        **(
            {
                "component_document_ids": [str(doc.id) for doc in component_documents],
                "component_scope": "Index-declared text/PDF components; GRAPHIC originals unparsed",
            }
            if component_documents
            else {}
        ),
        "unresolved_accessions": unresolved_accessions,
        "matching_claim_documents": matches,
        "dismissed_claim_documents": dismissed_matches,
        **({"convertible_debt_reconciliation": convertible_debt} if convertible_debt else {}),
        **({"tagged_senior_claims": tagged_claims} if tagged_claims else {}),
        "claim_occurrence_count": claim_occurrence_count,
        "claim_match_limit": MAX_CLAIM_OCCURRENCES,
        "claim_match_overflow": claim_match_overflow,
        "manifest_hash": manifest_hash,
        "manifest_hash_valid": manifest_hash_valid,
        "coverage_freshness": freshness,
        **({"coverage_observation": observation} if observation else {}),
        **({"coverage_observation_error": observation_error} if observation_error else {}),
    }
    currency_key = (
        "operating_cash_flow_ltm"
        if metric_value(fundamentals.metrics, "operating_cash_flow_ltm") is not None
        else "operating_cash_flow"
    )
    currency_metric = fundamentals.metrics.get(currency_key, {})
    currency = metric_unit(fundamentals.metrics, currency_key)
    try:
        period_end = (
            date.fromisoformat(str(currency_metric["end"]))
            if isinstance(currency_metric, dict) and currency_metric.get("end")
            else fundamentals.period_end
        )
    except ValueError:
        period_end = None
    if parent_earnings is not None:
        periods = json.loads(parent_earnings.source_proof.location or "")["periods"]
        period_end = max(date.fromisoformat(period["end"]) for period in periods)
        currency = parent_earnings.earnings_bridge.output_metric.currency
    resolution = resolve_cash_obligations(
        screen | {"matching_claim_documents": remaining_claims},
        documents_by_id,
        period_end,
        currency=currency,
        capital_metrics=fundamentals.metrics if parent_earnings is None else None,
    )
    if parent_earnings is not None:
        resolution |= {
            "valuation_basis": "parent_common_earnings",
            "earnings_model_source_hash": sha256(
                (parent_earnings.source_proof.location or "").encode()
            ).hexdigest(),
            "recognized_expense_claim_documents": recognized_expenses,
            "cash_bound_scope": "remaining_unclassified_claims_only",
        }
        funding = fundamentals.metrics.get("ifrs_funding_review")
        if isinstance(funding, dict) and funding.get("status") == "required":
            resolution |= {
                "status": "blocked",
                "method": "reported_ifrs_parent_funding_review",
                "reason": funding["reason"],
                "funding_review": funding,
                "unit": currency,
                "blockers": [
                    item
                    for item in resolution.get("blockers", [])
                    if item.get("code") != "unsupported_claim_currency"
                ]
                + [
                    {
                        "code": funding["reason"],
                        "category": "source_evidence",
                        "gap": "Current mandatory funding and payment incidence",
                        "reason": funding["explanation"],
                    }
                ],
            }
    if convertible_debt is not None:
        # The dismissal never covers dilution: underwriting must stay below every price.
        resolution["convertible_conversion_bounds"] = [
            {
                key: item[key]
                for key in (
                    "term",
                    "principal",
                    "conversion_price",
                    "conversion_rate_per_1000",
                    "if_converted_shares",
                )
            }
            for item in convertible_debt["instruments"]
        ]
    screen["obligation_resolution"] = resolution
    if resolution.get("status") in {"assumed_reserve", "blocked"} and resolution.get("method"):
        screen["status"] = status = "review_required"
    return screen, status != "clear"


def _productive_asset_source_periods(
    capex_payload: dict[str, object],
    fundamentals: FundamentalSnapshot,
    documents_by_id: dict[str, Document],
    issuer_cik: str,
    cutoff: datetime,
) -> list[dict[str, object]]:
    """Bind the normalizer's complete ProductiveAssets measure to retained source content."""
    if (
        not issuer_cik.isdigit()
        or fundamentals.calculation_version != COMPANYFACTS_CALCULATION_VERSION
    ):
        return []
    components = capex_payload.get("components")
    if not isinstance(components, dict) or set(components) != {
        "capital_expenditure_reported_total"
    }:
        return []
    total = components["capital_expenditure_reported_total"]
    if not isinstance(total, dict):
        return []
    periods = total.get("components") if total.get("form") == "calculated" else {"annual": total}
    if not isinstance(periods, dict) or set(periods) not in (
        {"annual"},
        {"annual", "current_ytd", "prior_ytd"},
    ):
        return []
    manifest = fundamentals.metrics.get("sec_filing_evidence_manifest")
    entries = manifest.get("documents") if isinstance(manifest, dict) else None
    if not isinstance(entries, list):
        return []
    sources: list[dict[str, object]] = []
    for name, period in periods.items():
        proof = period.get("primary_reconciliation") if isinstance(period, dict) else None
        if not isinstance(proof, dict) or (
            period.get("concept") != "PrimaryReportedTotalCapitalExpenditures"
            or period.get("currency", period.get("unit")) != "USD"
            or proof.get("contract") != "sec-primary-financial-presentation.v1"
            or proof.get("source_concept") != "PaymentsToAcquireProductiveAssets"
            or proof.get("source_text") != "capital expenditures"
            or proof.get("cash_flow_classification") != "investing"
            or not proof.get("context_id")
            or proof.get("accession") != period.get("accession")
        ):
            return []
        matches = [
            entry
            for entry in entries
            if isinstance(entry, dict) and entry.get("accession") == period.get("accession")
        ]
        if len(matches) != 1:
            return []
        entry = matches[0]
        document = documents_by_id.get(str(entry.get("document_id")))
        try:
            accepted = datetime.fromisoformat(str(entry["accepted_at"]))
            available = datetime.fromisoformat(
                str(entry.get("public_available_at", entry["accepted_at"]))
            )
            proven_at = datetime.fromisoformat(str(proof["accepted_at"]))
        except (KeyError, TypeError, ValueError):
            return []
        if (
            document is None
            or accepted.tzinfo is None
            or available.tzinfo is None
            or proven_at.tzinfo is None
            or not accepted <= available <= cutoff
            or proven_at != available
            or entry.get("status") != "persisted"
            or entry.get("form") != period.get("form")
            or document.sha256 != entry.get("sha256")
            or sha256(document.normalized_text.encode()).hexdigest()
            != document.normalized_text_sha256
            or proof.get("raw_sha256") != document.sha256
            or proof.get("source_url") != document.canonical_url
            or not document.canonical_url.startswith(
                f"https://www.sec.gov/Archives/edgar/data/{int(issuer_cik)}/"
                f"{str(period.get('accession')).replace('-', '')}/"
            )
            or manifest_entry_authentication_failure(
                entry,
                document,
                accession=str(period.get("accession")),
                form=str(period.get("form")),
                primary_document=str(entry.get("primary_document")),
                issuer_cik=issuer_cik,
                accepted_at=accepted,
                public_available_at=available,
                manifest_cutoff=cutoff,
                source_documents=documents_by_id,
                decision_cutoff=min(cutoff, aware_datetime(fundamentals.as_of)),
            )
            is not None
        ):
            return []
        row = proof.get("source_row")
        try:
            if (
                not isinstance(row, dict)
                or row.get("concept") != proof["source_concept"]
                or row.get("context_id") != proof["context_id"]
                or row.get("source_text") != proof["source_text"]
                or Decimal(str(row["value"])) != Decimal(str(period["value"]))
                or Decimal(str(row["cash_value"])) != -Decimal(str(period["value"]))
                or not reproduce_primary_component_rows(document.normalized_text, {name: row})
            ):
                return []
        except (KeyError, InvalidOperation, TypeError, ValueError):
            return []
        sources.append(
            {
                "period": name,
                "document_id": str(document.id),
                "unclassified_investing_rows": [
                    line
                    for section in re.findall(
                        r"(?:cash flows from )?investing activities[^\n]*\n[\s\S]{0,12000}?"
                        + INVESTING_CASH_SUBTOTAL_PATTERN,
                        document.normalized_text,
                        re.I,
                    )
                    for line in section.splitlines()
                    if re.match(r"other\b[^|]*\|", line, re.I)
                ],
            }
            | proof
        )
    return sources


def authenticated_component_periods(
    coverage: object,
    contract: str,
    fundamentals: FundamentalSnapshot,
    documents_by_id: dict[str, Document],
    issuer_cik: str,
    cutoff: datetime,
) -> dict[str, Document]:
    """Bind normalizer period classification to accessible authenticated source bytes."""
    if (
        fundamentals.calculation_version != COMPANYFACTS_CALCULATION_VERSION
        or not isinstance(coverage, dict)
        or coverage.get("contract") != contract
    ):
        return {}
    selected = select_cash_flows(fundamentals.metrics)
    operating = fundamentals.metrics.get(selected.selected_keys[0], {}) if selected else {}
    expected = (
        operating.get("components")
        if operating.get("form") == "calculated"
        else {"annual": operating}
    )
    periods = coverage.get("periods")
    manifest = fundamentals.metrics.get("sec_filing_evidence_manifest", {})
    if not isinstance(manifest, dict):
        return {}
    entries = manifest.get("documents", [])
    if "manifest_hash" in manifest:
        try:
            manifest_cutoff = datetime.fromisoformat(manifest["cutoff"])
            if (
                manifest.get("manifest_hash") != issuer_filing_manifest_hash(manifest)
                or manifest.get("issuer_cik") != issuer_cik.zfill(10)
                or manifest.get("issuer_security_id") != str(fundamentals.security_id)
                or manifest_cutoff.tzinfo is None
                or manifest_cutoff > cutoff
            ):
                return {}
        except (KeyError, TypeError, ValueError):
            return {}
    if (
        not isinstance(periods, dict)
        or not isinstance(expected, dict)
        or set(periods) != set(expected)
        or not all(isinstance(value, dict) for value in expected.values())
        or not isinstance(entries, list)
        or not all(isinstance(value, dict) for value in entries)
    ):
        return {}
    sources = {}
    for name, period in periods.items():
        proof = period.get("primary_reconciliation", {}) if isinstance(period, dict) else {}
        if (
            not isinstance(period, dict)
            or not isinstance(proof, dict)
            or any(
                period.get(key) != expected[name].get(key)
                for key in ("start", "end", "accession", "concept", "value")
            )
        ):
            return {}
        matches = [entry for entry in entries if entry.get("accession") == period.get("accession")]
        if len(matches) != 1:
            return {}
        entry = matches[0]
        if not isinstance(entry.get("fetch_provenance", {}), dict):
            return {}
        document = documents_by_id.get(str(entry.get("document_id")))
        try:
            accepted = datetime.fromisoformat(str(entry["accepted_at"]))
            available = datetime.fromisoformat(
                str(entry.get("public_available_at", entry["accepted_at"]))
            )
            proven_at = datetime.fromisoformat(str(proof["accepted_at"]))
        except (KeyError, ValueError, TypeError):
            return {}
        if (
            document is None
            or accepted.tzinfo is None
            or available.tzinfo is None
            or proven_at.tzinfo is None
            or not accepted <= available <= cutoff
            or proven_at != available
            or entry.get("status") != "persisted"
            or proof.get("contract") != "sec-primary-financial-presentation.v1"
            or proof.get("accession") != period.get("accession")
            or proof.get("raw_sha256") != document.sha256
            or proof.get("source_url")
            != entry.get("fetch_provenance", {}).get("canonical_url", document.canonical_url)
            or document.sha256 != entry.get("sha256")
            or sha256(document.normalized_text.encode()).hexdigest()
            != document.normalized_text_sha256
            or manifest_entry_authentication_failure(
                entry,
                document,
                accession=str(period["accession"]),
                form=str(entry.get("form")),
                primary_document=str(entry.get("primary_document")),
                issuer_cik=issuer_cik,
                accepted_at=accepted,
                public_available_at=available,
                manifest_cutoff=cutoff,
                source_documents=documents_by_id,
                decision_cutoff=min(cutoff, aware_datetime(fundamentals.as_of)),
            )
            is not None
        ):
            return {}
        sources[name] = document
    return sources


def has_economic_sbc_signal(metrics: dict[str, object], suffix: str) -> bool:
    return any(
        name + suffix in metrics
        for name in (
            "stock_based_compensation_economic_coverage",
            "stock_based_compensation_economic",
            "stock_based_compensation_capitalized",
        )
    )


def economic_sbc_is_authenticated(
    security: Security,
    fundamentals: FundamentalSnapshot,
    documents_by_id: dict[str, Document],
    cutoff: datetime,
) -> bool:
    flows = select_cash_flows(fundamentals.metrics)
    suffix = "_ltm" if flows and flows.selected_keys[0].endswith("_ltm") else ""
    coverage = fundamentals.metrics.get("stock_based_compensation_economic_coverage" + suffix)
    if coverage is None:
        return not has_economic_sbc_signal(fundamentals.metrics, suffix)
    sources = authenticated_component_periods(
        coverage,
        PRIMARY_ECONOMIC_SBC_CONTRACT,
        fundamentals,
        documents_by_id,
        security.cik or "",
        min(aware_datetime(cutoff), aware_datetime(fundamentals.as_of)),
    )
    if (
        sources
        and isinstance(coverage, dict)
        and coverage.get("treatment") == "reported_expense_with_explicit_zero_capitalized_cost"
    ):
        capitalized = fundamentals.metrics.get("stock_based_compensation_capitalized" + suffix)
        try:
            return (
                isinstance(capitalized, dict)
                and Decimal(str(capitalized["value"])) == 0
                and all(
                    Decimal(
                        str((capitalized["components"][name] if suffix else capitalized)["value"])
                    )
                    == 0
                    and period["rows"]["capitalized"]["value"] in {"0", "0.0"}
                    and reproduce_primary_component_rows(
                        sources[name].normalized_text, period["rows"]
                    )
                    for name, period in coverage["periods"].items()
                )
            )
        except (KeyError, TypeError, InvalidOperation):
            return False
    economic = fundamentals.metrics.get("stock_based_compensation_economic" + suffix)
    if not sources or not isinstance(economic, dict) or not isinstance(coverage, dict):
        return False
    expense = fundamentals.metrics.get("stock_based_compensation" + suffix)
    capitalized = fundamentals.metrics.get("stock_based_compensation_capitalized" + suffix)
    if not isinstance(expense, dict) or not isinstance(capitalized, dict):
        return False
    if economic.get("components") != {"reported_expense": expense, "capitalized": capitalized}:
        # Typed normalization adds IDs and converts top-level monetary units.
        for key, value in (("reported_expense", expense), ("capitalized", capitalized)):
            component = economic.get("components", {}).get(key, {})
            if any(
                component.get(field) != value.get(field)
                for field in ("value", "start", "end", "accession")
            ):
                return False
            if component.get("currency", component.get("unit")) != value.get(
                "currency", value.get("unit")
            ):
                return False
    try:
        if any(
            metric.get("currency", metric.get("unit")) != "USD"
            or (metric.get("start"), metric.get("end"), metric.get("accession"))
            != (expense.get("start"), expense.get("end"), expense.get("accession"))
            for metric in (economic, capitalized, expense)
        ):
            return False
        if suffix and any(
            Decimal(str(metric["value"]))
            != sum(
                (
                    Decimal(str(metric["components"][name]["value"])) * sign
                    for name, sign in (("annual", 1), ("current_ytd", 1), ("prior_ytd", -1))
                ),
                Decimal(0),
            )
            for metric in (expense, capitalized)
        ):
            return False
        if coverage.get("treatment") == INCLUSIVE_EQUITY_SBC_TREATMENT:
            if (
                economic.get("status") != "assumed"
                or economic.get("gaap_status") != "non_gaap"
                or economic.get("assumption_label") != INCLUSIVE_EQUITY_SBC_ASSUMPTION
                or economic.get("calculation") != INCLUSIVE_EQUITY_SBC_TREATMENT
                or economic.get("coverage") != coverage
            ):
                return False
            inclusive = Decimal(0)
            for name, period in coverage["periods"].items():
                rows = period["rows"]
                expected_expense = expense["components"][name] if suffix else expense
                expected_cost = capitalized["components"][name] if suffix else capitalized
                if (
                    set(rows) != {"expense", "inclusive"}
                    or not reproduce_primary_component_rows(sources[name].normalized_text, rows)
                    or rows["expense"]["source_text"]
                    not in {"share-based compensation expense", "stock-based compensation"}
                    or rows["expense"]["concept"] != "ShareBasedCompensation"
                    or rows["inclusive"]["source_text"] != INCLUSIVE_EQUITY_SBC_LABEL
                    or rows["inclusive"]["concept"] != INCLUSIVE_EQUITY_SBC_CONCEPT
                    or Decimal(rows["expense"]["value"]) != Decimal(str(expected_expense["value"]))
                    or Decimal(rows["inclusive"]["value"]) < Decimal(rows["expense"]["value"])
                    or any(
                        Decimal(row["value"]) != Decimal(row["cash_value"])
                        or Decimal(row["value"]) < 0
                        for row in rows.values()
                    )
                    or any(
                        any(
                            value.get(key) != period.get(key)
                            for key in ("start", "end", "accession")
                        )
                        for value in (expected_expense, expected_cost)
                    )
                ):
                    return False
                inclusive += Decimal(rows["inclusive"]["value"]) * (
                    -1 if name == "prior_ytd" else 1
                )
            conventional = Decimal(str(expense["value"])) + Decimal(str(capitalized["value"]))
            return (
                inclusive == Decimal(str(economic["value"]))
                and inclusive >= conventional > 0
                and coverage.get("expense_plus_capitalized") == str(conventional)
                and Decimal(coverage["unexplained_presentation_difference"])
                == inclusive - conventional
            )
        if Decimal(str(economic["value"])) != Decimal(str(expense["value"])) + Decimal(
            str(capitalized["value"])
        ):
            return False
        for name, period in coverage["periods"].items():
            rows = period["rows"]
            if (
                not isinstance(rows, dict)
                or set(rows) != {"expense", "capitalized", "total"}
                or not all(isinstance(row, dict) for row in rows.values())
            ):
                return False
            expected_expense = expense.get("components", {}).get(name) if suffix else expense
            expected_cost = capitalized.get("components", {}).get(name) if suffix else capitalized
            if any(
                not isinstance(value, dict)
                or any(value.get(key) != period.get(key) for key in ("start", "end", "accession"))
                or value.get("currency", value.get("unit")) != "USD"
                for value in (expected_expense, expected_cost)
            ):
                return False
            if not reproduce_primary_component_rows(sources[name].normalized_text, rows):
                return False
            values = {key: Decimal(str(row["value"])) for key, row in rows.items()}
            if (
                values["expense"] != Decimal(str(expected_expense["value"]))
                or values["capitalized"] != Decimal(str(expected_cost["value"]))
                or values["expense"] + values["capitalized"] != values["total"]
                or any(value < 0 or not value.is_finite() for value in values.values())
                or any(Decimal(row["cash_value"]) != values[key] for key, row in rows.items())
                or any(
                    rows[key]["source_text"] != caption
                    for key, caption in (
                        ("expense", "share-based compensation expense"),
                        ("capitalized", "capitalized in intangible assets"),
                        ("total", "total"),
                    )
                )
                or rows["capitalized"].get("concept")
                != (
                    "EmployeeServiceShareBasedCompensation"
                    "AllocationOfRecognizedPeriodCostsCapitalizedAmount"
                )
                or rows["total"].get("concept")
                != "SharebasedCompensationArrangementBySharebasedPaymentAwardCompensationCost1"
            ):
                return False
    except (KeyError, InvalidOperation, TypeError):
        return False
    return True


def resolved_capex_coverage(
    security: Security,
    fundamentals: FundamentalSnapshot,
    flows: CashFlowSelection,
    claims_screen: dict[str, object],
    documents_by_id: dict[str, Document],
    cutoff: datetime,
    *,
    object_store: Any = None,
    review_cash: bool = False,
) -> object:
    capex_key = flows.selected_keys[1]
    capex_payload = fundamentals.metrics.get(capex_key)
    raw_coverage = capex_payload.get("coverage", {}) if isinstance(capex_payload, dict) else {}
    if not isinstance(capex_payload, dict):
        return raw_coverage
    if not isinstance(raw_coverage, dict) or not isinstance(
        capex_payload.get("components", {}), dict
    ):
        raise ValueError("economic capex coverage or components have invalid structure")
    if (
        any(
            not isinstance(component, dict)
            or (
                (component.get("form") == "calculated" or "components" in component)
                and not isinstance(component.get("components", {}), dict)
            )
            for component in capex_payload.get("components", {}).values()
        )
        or (
            "included" in raw_coverage
            and (
                not isinstance(raw_coverage["included"], list)
                or not all(isinstance(key, str) for key in raw_coverage["included"])
            )
        )
        or (
            "cash_normalization" in raw_coverage
            and not isinstance(raw_coverage["cash_normalization"], dict)
        )
    ):
        raise ValueError("economic capex nested components or coverage have invalid structure")
    primary_sections = any(
        isinstance(period, dict)
        and isinstance(period.get("primary_reconciliation"), dict)
        and period["primary_reconciliation"].get("investing_section")
        for component_key, component in capex_payload.get("components", {}).items()
        if component_key != "capital_expenditure_reported_total" and isinstance(component, dict)
        for period in (
            component.get("components", {}).values()
            if component.get("form") == "calculated"
            else [component]
        )
    )
    component_sources = authenticated_component_periods(
        raw_coverage,
        PRIMARY_CASH_COMPONENTS_CONTRACT,
        fundamentals,
        documents_by_id,
        security.cik or "",
        min(aware_datetime(cutoff), aware_datetime(fundamentals.as_of)),
    )
    deposit_review = None
    if component_sources:
        deposit_review = authenticate_primary_investing_capex(
            raw_coverage["periods"],
            component_sources,
            security.cik or "",
            object_store=object_store,
            capital_metrics=fundamentals.metrics,
            capital_sources=authenticated_current_capital_documents(
                fundamentals, documents_by_id, security.cik or "", cutoff, object_store=object_store
            ),
            decision_as_of=cutoff,
        )
    elif review_cash:
        operating = fundamentals.metrics.get(flows.selected_keys[0])
        if not isinstance(operating, dict):
            raise ValueError("operating cash source periods have invalid structure")
        periods = (
            operating.get("components")
            if operating.get("form") == "calculated"
            else {
                "annual": operating,
            }
        )
        manifest = fundamentals.metrics.get("sec_filing_evidence_manifest")
        entries = manifest.get("documents") if isinstance(manifest, dict) else None
        if (
            not isinstance(periods, dict)
            or not periods
            or any(
                not isinstance(period, dict)
                or any(
                    not isinstance(period.get(key), str)
                    for key in ("start", "end", "accession", "concept", "value")
                )
                for period in periods.values()
            )
            or not isinstance(entries, list)
            or not all(isinstance(entry, dict) for entry in entries)
        ):
            raise ValueError("operating cash source manifest or periods have invalid structure")
        declared = {}
        for name, period in periods.items():
            matches = [entry for entry in entries if entry.get("accession") == period["accession"]]
            if len(matches) != 1:
                raise ResearchReadinessError("operating_cash_original_source_unavailable:manifest")
            entry = matches[0]
            if not isinstance(entry.get("fetch_provenance", {}), dict):
                raise ValueError("operating cash source provenance has invalid structure")
            declared[name] = period | {
                "primary_reconciliation": {
                    "contract": "sec-primary-financial-presentation.v1",
                    "accession": period["accession"],
                    "raw_sha256": entry.get("sha256"),
                    "accepted_at": entry.get("public_available_at", entry.get("accepted_at")),
                    "source_url": entry.get("fetch_provenance", {}).get("canonical_url")
                    or getattr(
                        documents_by_id.get(str(entry.get("document_id"))), "canonical_url", None
                    ),
                }
            }
        sources = authenticated_component_periods(
            {"contract": PRIMARY_CASH_COMPONENTS_CONTRACT, "periods": declared},
            PRIMARY_CASH_COMPONENTS_CONTRACT,
            fundamentals,
            documents_by_id,
            security.cik or "",
            min(aware_datetime(cutoff), aware_datetime(fundamentals.as_of)),
        )
        if not sources:
            raise ResearchReadinessError(
                "operating_cash_original_source_unavailable:authentication"
            )
        deposit_review = authenticate_primary_investing_capex(
            declared,
            sources,
            security.cik or "",
            object_store=object_store,
            operating_only=True,
            capital_metrics=fundamentals.metrics,
            capital_sources=authenticated_current_capital_documents(
                fundamentals, documents_by_id, security.cik or "", cutoff, object_store=object_store
            ),
            decision_as_of=cutoff,
        )
    if deposit_review is not None:
        raw_coverage = dict(raw_coverage) | {"cash_normalization": deposit_review}
    if complete_economic_capex(raw_coverage) and raw_coverage.get("contract") != (
        PRIMARY_CASH_COMPONENTS_CONTRACT
    ):
        return (
            dict(raw_coverage) | {"status": "source_unreconciled"}
            if primary_sections
            else raw_coverage
        )
    if component_sources:
        try:
            if set(component_sources) == {"annual"} and not flows.selected_keys[0].endswith("_ltm"):
                aggregate_form = str(
                    component_sources["annual"].provider_metadata.get("form") or ""
                ).removesuffix("/A")
                if aggregate_form not in _PERIODIC_FORMS or aggregate_form == "10-Q":
                    return raw_coverage
            elif set(component_sources) == {
                "annual",
                "current_ytd",
                "prior_ytd",
            } and flows.selected_keys[0].endswith("_ltm"):
                aggregate_form = "10-Q"
            else:
                return raw_coverage
            aggregate = _aggregate_capex_components(
                capex_payload,
                str(capex_payload["accession"]),
                aggregate_form,
                cutoff.date(),
            )
            if aggregate is None:
                return raw_coverage
            aggregate_periods = aggregate["periods"]
            if not isinstance(aggregate_periods, dict):
                return raw_coverage
        except (KeyError, InvalidOperation, TypeError, ValueError):
            return raw_coverage
        resolutions = {}
        for name, component_document in component_sources.items():
            period = raw_coverage["periods"][name]
            parts = aggregate_periods[name]
            if any(
                any(part[key] != period[key] for key in ("start", "end", "accession"))
                for part in parts
            ):
                return raw_coverage
            resolution = resolve_primary_investing_capex(
                component_document.normalized_text,
                period,
                {part["component"]: Decimal(str(part["value"])) for part in parts},
            )
            if resolution is None:
                return raw_coverage
            resolutions[name] = resolution
        return dict(raw_coverage) | {
            "status": "source_reconciled_components",
            "primary_components_resolution": {
                "contract": PRIMARY_CASH_COMPONENTS_CONTRACT,
                "reproduced_ltm": True,
                "period_resolutions": resolutions,
            },
        }
    if primary_sections or (
        isinstance(raw_coverage, dict)
        and raw_coverage.get("contract") == PRIMARY_CASH_COMPONENTS_CONTRACT
    ):
        return dict(raw_coverage) | {"status": "source_unreconciled"}
    total_coverage = fundamentals.metrics.get("capital_expenditure_total_coverage")
    if (isinstance(raw_coverage, dict) and raw_coverage.get("status") == "partial") or (
        isinstance(total_coverage, dict) and total_coverage.get("status") == "partial"
    ):
        return raw_coverage
    periodic_contract = claims_screen.get("authenticated_periodic_filing")
    if not isinstance(periodic_contract, dict):
        return raw_coverage
    linked_content = periodic_contract.get("linked_content")
    if not isinstance(linked_content, dict):
        return raw_coverage
    periodic_document_id = linked_content.get("document_id")
    periodic_accession = periodic_contract.get("accession")
    form = periodic_contract.get("form")
    issuer_cik = periodic_contract.get("issuer_cik")
    canonical_url = periodic_contract.get("canonical_url")
    try:
        manifest_cutoff = aware_datetime(
            datetime.fromisoformat(str(periodic_contract["manifest_cutoff"]))
        )
    except (KeyError, TypeError, ValueError):
        return raw_coverage
    if not all(
        isinstance(value, str)
        for value in (
            periodic_document_id,
            periodic_accession,
            form,
            issuer_cik,
            canonical_url,
        )
    ):
        return raw_coverage
    assert isinstance(periodic_document_id, str)
    assert isinstance(periodic_accession, str)
    assert isinstance(form, str)
    assert isinstance(issuer_cik, str)
    assert isinstance(canonical_url, str)
    document = documents_by_id.get(periodic_document_id)
    if document is None:
        return raw_coverage
    effective_cutoff = min(
        aware_datetime(cutoff), aware_datetime(fundamentals.as_of), manifest_cutoff
    )
    source_periods = _productive_asset_source_periods(
        capex_payload, fundamentals, documents_by_id, security.cik or "", effective_cutoff
    )
    reported_total = capex_payload.get("components", {}).get("capital_expenditure_reported_total")
    if (
        isinstance(reported_total, dict)
        and reported_total.get("concept")
        in {
            "PrimaryReportedTotalCapitalExpenditures",
            "LTM(PrimaryReportedTotalCapitalExpenditures)",
        }
        and not source_periods
    ):
        return raw_coverage
    resolution = resolve_issuer_reported_total_capex(
        text=document.normalized_text,
        document_id=str(document.id),
        accession=periodic_accession,
        form=form,
        issuer_cik=issuer_cik,
        expected_issuer_cik=security.cik or "",
        cutoff=effective_cutoff.date(),
        capex_payload=capex_payload,
        authenticated_productive_asset_total=bool(source_periods),
    )
    if resolution is None:
        return raw_coverage
    if source_periods:
        resolution["productive_asset_source_periods"] = source_periods
    resolution["filing_provenance"] = {
        "canonical_url": canonical_url,
        "accepted_at": periodic_contract.get("accepted_at"),
        "manifest_cutoff": manifest_cutoff.isoformat(),
        "manifest_hash": periodic_contract.get("manifest_hash"),
        "linked_content": linked_content,
    }
    return dict(raw_coverage) | {
        "status": "issuer_reported_total",
        "issuer_reported_total_resolution": resolution,
    }
