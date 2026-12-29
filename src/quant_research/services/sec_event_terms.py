from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.sec import SecIssuerFiling, authenticated_complete_event_identity
from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    Candidate,
    Document,
    EvidenceItem,
    FundamentalSnapshot,
    MarketEvent,
    ModelRun,
    Security,
    Source,
)
from quant_research.domain.enums import DetectorType, EvidenceRole, EvidenceTier, SourceType
from quant_research.domain.source_schemas import (
    EventUnderwritingTerms,
    EvidenceFinding,
    ExtractedEvent,
    RawDocument,
)
from quant_research.processing.entities import sec_archive_cik
from quant_research.processing.extract import (
    DATE_PATTERN,
    DETERMINISTIC_MODEL_VERSION,
    DeterministicModelProvider,
)
from quant_research.services.pipeline_documents import has_current_normalization_proof
from quant_research.services.reverse_expectations_inputs import _manifest_document_ids


def _registrant_name(name: str) -> tuple[str, ...]:
    name = re.sub(r"\s+/(?:DE|DEL|MD|NV|NY)/?\s*$", "", name, flags=re.I)
    equivalents = {"incorporated": "inc", "corporation": "corp"}
    words = [equivalents.get(word, word) for word in re.findall(r"\w+", name.casefold())]
    if words and words[-1] == "company":
        words[-1] = "co"
    return tuple(words)


def _earnings_announcement_period(
    text: str, issuer: str, *, as_of: date
) -> tuple[date, list[str]] | None:
    """Read a completed primary Item 2.02 announcement, not incidental exhibit dates."""
    primary = re.split(r"(?im)^(?:SIGNATURES|\s*(?:\|\s*)?Exhibit\s+99\b)", text)[0]
    section = re.search(r"(?ims)^Item\s+2\.02\b[^\n]*\n(?P<body>.*?)(?=^Item\s+\d|\Z)", primary)
    if section is None:
        return None
    covers = re.findall(
        r"(?im)^([^\n]+)\n\(Exact name of registrant as specified in (?:its )?charter\)",
        primary[: section.start()],
    )
    if len(covers) != 1 or _registrant_name(covers[0]) != _registrant_name(issuer):
        return None
    body = section["body"]
    dated_prefix = rf"(?:On\s+(?P<announced>{DATE_PATTERN.pattern})\s*,?\s*)?"
    definition = r"\s*\((?:[\"“][^\"”\n()]+[\"”] or )?the [\"“]Company[\"”]\)"
    for match in re.finditer(rf"(?im)^{dated_prefix}(?P<name>[^\n()]+?){definition}", body):
        name = match["name"]
        if _registrant_name(name) != _registrant_name(issuer):
            return None
    active = (
        rf"(?im)^{dated_prefix}(?P<actor>[^\n]+?)\s+"
        r"(?:announced|reported|issued a (?:press|news) release (?:announcing|reporting)) "
        r"(?:its )?financial(?: and (?:operating|operational))? results for (?:the|its) "
        r"(?:(?:first|second|third|fourth) )?(?:(?:fiscal )?quarter|fiscal year|year) "
        rf"ended (?P<end>{DATE_PATTERN.pattern})"
    )
    passive = (
        r"(?im)^Attached as Exhibit \d+(?:\.\d+)? and incorporated by reference into "
        r"this Item 2\.02 is a copy of the press release issued by "
        r"(?P<actor>[^\n()]+?) \([\"“](?P<alias>[^\"”\n]+)[\"”]\), "
        rf"dated (?P<release>{DATE_PATTERN.pattern}), reporting "
        r"(?P<reporter>[^\n]+?)[’']s financial results for the "
        r"(?P<weeks>\d+(?: and \d+)?) weeks "
        rf"ended (?P<end>{DATE_PATTERN.pattern})"
    )
    dates, spans = set(), []
    for match in (*re.finditer(active, body), *re.finditer(passive, body)):
        actor = re.sub(definition + r"$", "", match["actor"], flags=re.I)
        if actor.casefold() != "the company" and _registrant_name(actor) != _registrant_name(
            issuer
        ):
            return None
        try:
            end = datetime.strptime(match["end"], "%B %d, %Y").date()
            if end > as_of:
                return None
            announced = match.groupdict().get("announced")
            if announced and datetime.strptime(announced, "%B %d, %Y").date() > as_of:
                return None
            if "alias" in match.groupdict():
                weeks = [int(value) for value in match["weeks"].split(" and ")]
                if (
                    _registrant_name(actor) != _registrant_name(issuer)
                    or match["reporter"].casefold() != match["alias"].casefold()
                    or not all(1 <= value <= 53 for value in weeks)
                    or weeks != sorted(set(weeks))
                    or datetime.strptime(match["release"], "%B %d, %Y").date() > as_of
                ):
                    return None
            dates.add(end)
        except ValueError:
            return None
        spans.append(match[0][match.start("actor") - match.start() :])
    return (next(iter(dates)), sorted(set(spans))) if len(dates) == 1 else None


def _corroborated_period_terms(
    session: Session,
    security: Security,
    event_document: Document,
    fundamentals: FundamentalSnapshot,
    as_of: datetime,
) -> tuple[Document, dict[str, Any], dict[str, Any]] | None:
    """Join authentic current-knowledge period totals without creating a new event."""
    # Reuse the current complete inventory's authentication and clock contract.
    from quant_research.services.coverage_authentication import claims_coverage_screen

    if (
        event_document.source.source_type != SourceType.SEC
        or event_document.source.evidence_tier != EvidenceTier.PRIMARY
        or authenticated_complete_event_identity(
            event_document.provider_id,
            event_document.canonical_url,
            event_document.published_at,
            event_document.provider_metadata,
        )
        != ((security.cik or "").zfill(10), event_document.provider_metadata.get("accession"))
        or not has_current_normalization_proof(
            event_document, event_document.sha256, event_document.content_type
        )
        or max(
            aware_datetime(event_document.published_at),
            aware_datetime(event_document.first_seen_at),
            aware_datetime(event_document.retrieved_at),
            aware_datetime(fundamentals.as_of),
        )
        > aware_datetime(as_of)
    ):
        return None
    documents = {
        str(item.id): item
        for item in session.scalars(
            select(Document).where(Document.id.in_(_manifest_document_ids(fundamentals)))
        )
    }
    coverage, _ = claims_coverage_screen(security, fundamentals, as_of, documents)
    periodic = documents.get(str(coverage.get("periodic_document_id")))
    if (
        coverage.get("coverage_status") != "complete"
        or periodic is None
        or max(
            aware_datetime(periodic.published_at),
            aware_datetime(periodic.first_seen_at),
            aware_datetime(periodic.retrieved_at),
        )
        > aware_datetime(as_of)
    ):
        return None
    parsed = DeterministicModelProvider()._underwriting_terms(
        periodic.normalized_text, issuer=security.name
    )
    end = parsed.repurchase_period_end
    if (
        end is None
        or parsed.repurchase_period_basis != "completed_reported_period"
        or parsed.effective_date is not None
        or parsed.repurchase_cash is None
        or parsed.repurchased_shares is None
        or not DeterministicModelProvider._notes_define_issuer(
            periodic.normalized_text, security.name
        )
    ):
        return None
    announcement = _earnings_announcement_period(
        event_document.normalized_text, security.name, as_of=aware_datetime(as_of).date()
    )
    cash = DeterministicModelProvider._completed_h1_repurchase_cash(
        event_document.normalized_text, issuer=security.name, period_end=end
    )
    if (
        announcement is None
        or announcement[0] != end
        or not all("second quarter ended" in span.casefold() for span in announcement[1])
        or not cash
    ):
        return None
    event_cash = EventUnderwritingTerms.model_validate(cash).repurchase_cash
    if (
        event_cash is None
        or event_cash.value != parsed.repurchase_cash.value
        or event_cash.unit != parsed.repurchase_cash.unit
    ):
        return None
    # The period is an aggregate, not an execution date or a new cash/share delta.
    try:
        cash_end = date.fromisoformat(str(fundamentals.metrics["cash"]["end"]))
        share_end = date.fromisoformat(str(fundamentals.metrics["share_basis"]["share_period_end"]))
    except (KeyError, TypeError, ValueError):
        return None
    if min(cash_end, share_end) < end or end > aware_datetime(as_of).date():
        return None
    fields = (
        "repurchase_cash",
        "repurchased_shares",
        "repurchase_period_end",
        "repurchase_period_end_evidence",
        "repurchase_period_basis",
    )
    terms = {key: value for key, value in parsed.model_dump(mode="json").items() if key in fields}
    proof = {
        "version": "same-period-repurchase.v1",
        "fundamental_snapshot_id": str(fundamentals.id),
        "manifest_hash": coverage["manifest_hash"],
        "event_document_id": str(event_document.id),
        "periodic_document_id": str(periodic.id),
        "period_end": end.isoformat(),
        "original_cash": event_cash.model_dump(mode="json"),
        "cash_balance_end": cash_end.isoformat(),
        "share_balance_end": share_end.isoformat(),
        "source_hashes": {
            str(item.id): {"raw": item.sha256, "normalized": item.normalized_text_sha256}
            for item in (event_document, periodic)
        },
        "source_clocks": {
            str(item.id): {
                key: aware_datetime(getattr(item, key)).isoformat()
                for key in ("published_at", "first_seen_at", "retrieved_at")
            }
            for item in (event_document, periodic)
        },
    }
    return periodic, terms, proof


def _period_term_conflicts(terms: dict[str, Any], period_terms: dict[str, Any]) -> set[str]:
    conflicts = {"effective_date"} if terms.get("effective_date") is not None else set()
    for name, value in period_terms.items():
        prior = terms.get(name)
        if name.endswith("_evidence") or prior is None:
            continue
        agrees = (
            all(value[key] == prior.get(key) for key in value.keys() - {"evidence", "conditions"})
            if isinstance(value, dict) and isinstance(prior, dict)
            else value == prior
        )
        if not agrees:
            conflicts.add(name)
    return conflicts


def period_corroboration_is_current(
    session: Session,
    run: ModelRun,
    security: Security,
    fundamentals: FundamentalSnapshot,
    *,
    candidate: Candidate,
    as_of: datetime,
) -> bool:
    """Reproduce the financial join at publication/approval, not just its term hash."""
    if (
        run.model_name == "linked-event-terms.v1"
        and sha256(
            json.dumps([run.request_payload, run.response_payload], sort_keys=True).encode()
        ).hexdigest()
        != run.input_hash
    ):
        return False
    proof = (run.request_payload or {}).get("period_corroboration")
    if proof is None:
        if run.model_name != "linked-event-terms.v1":
            return True
        try:
            terms = ExtractedEvent.model_validate(run.response_payload).underwriting_terms
            if terms.repurchase_period_end is None:
                return True
            origin = session.get(ModelRun, UUID(run.request_payload["source_event_model_run_id"]))
            original = session.get(Document, UUID(run.request_payload["document_id"]))
            if origin is None or original is None:
                return False
            original_terms = ExtractedEvent.model_validate(
                origin.response_payload
            ).underwriting_terms
            bindings = run.request_payload.get("term_document_ids", {})
            for name in ("repurchase_cash", "repurchased_shares", "repurchase_period_end"):
                source_id = bindings.get(name)
                if source_id is None:
                    if getattr(original_terms, name) is None:
                        return False
                    continue
                source = session.get(Document, UUID(source_id))
                if (
                    source is None
                    or aware_datetime(source.published_at) != aware_datetime(original.published_at)
                    or not source.provider_metadata.get("accession")
                    or source.provider_metadata.get("accession")
                    != original.provider_metadata.get("accession")
                ):
                    return False
            return True
        except (KeyError, TypeError, ValueError):
            return False
    if not isinstance(proof, dict):
        return False
    try:
        event = session.get(Document, UUID(proof["event_document_id"]))
        origin = session.get(ModelRun, UUID(run.request_payload["source_event_model_run_id"]))
        market_event = session.get(MarketEvent, candidate.market_event_id)
        original_document = (
            session.get(Document, UUID(origin.request_payload["document_id"])) if origin else None
        )
        if (
            event is None
            or origin is None
            or original_document is None
            or market_event is None
            or market_event.model_run_id != origin.id
            or candidate.detector_type != DetectorType.CAPITAL_ALLOCATION
            or candidate.security_id != security.id
            or noncurrent_event_classification(origin)
            or aware_datetime(original_document.published_at) != aware_datetime(event.published_at)
            or not (
                original_document.id == event.id
                or original_document.canonical_url.startswith(
                    f"https://www.sec.gov/Archives/edgar/data/{int(security.cik or '0')}/"
                    f"{event.provider_metadata['accession'].replace('-', '')}/"
                )
            )
        ):
            return False
        recovered = _corroborated_period_terms(session, security, event, fundamentals, as_of)
        if recovered is None or recovered[2] != proof:
            return False
        periodic, corroborated_terms, _ = recovered
        original_terms = ExtractedEvent.model_validate(origin.response_payload).underwriting_terms
        if _period_term_conflicts(original_terms.model_dump(mode="json"), corroborated_terms):
            return False
        saved = ExtractedEvent.model_validate(run.response_payload).underwriting_terms.model_dump(
            mode="json"
        )
        bindings = run.request_payload.get("term_document_ids", {})
        return all(saved.get(name) == value for name, value in corroborated_terms.items()) and all(
            bindings.get(name) == str(periodic.id)
            for name in ("repurchase_cash", "repurchased_shares", "repurchase_period_end")
        )
    except (KeyError, TypeError, ValueError):
        return False


def noncurrent_event_classification(run: ModelRun) -> bool:
    """Only a current primary extraction can certify deterministic event meaning."""
    return run.provider == "deterministic" and (
        run.model_name != DETERMINISTIC_MODEL_VERSION
        or run.prompt_version != "atomic-claims.v1"
        or not run.success
    )


def underwriting_term_evidence(
    event: ExtractedEvent, source_url: str
) -> tuple[EvidenceFinding, ...]:
    """Core evidence for each typed underwriting term an event extraction carries."""
    terms = event.underwriting_terms
    output: list[EvidenceFinding] = []
    for name in (
        "guidance_prior_revenue",
        "guidance_new_revenue",
        "annual_cash_savings",
        "cash_restructuring_charge",
        "repurchase_cash",
        "repurchased_shares",
        "new_debt_principal",
        "retired_debt_principal",
        "cash_proceeds",
        "cash_repayment",
        "financing_fees",
        "prior_annual_cash_interest",
        "new_annual_cash_interest",
        "cash_consideration_per_share",
        "termination_fee",
    ):
        term = getattr(terms, name)
        if term is None:
            continue
        output.append(
            EvidenceFinding(
                role=EvidenceRole.CORE,
                evidence_type=f"event_underwriting_{name}",
                statement=term.evidence.text,
                source_url=source_url,
                evidence_text=term.evidence.text,
                confidence=0.82,
                provenance={
                    "underwriting_term": name,
                    "value": str(term.value),
                    "unit": term.unit,
                    "payer": term.payer,
                    "recipient": term.recipient,
                    "conditions": term.conditions,
                    "start": term.evidence.start,
                    "end": term.evidence.end,
                },
            )
        )
    for name in (
        "effective_date",
        "repurchase_period_end",
        "forecast_period_end",
        "cash_charge_date",
        "close_date",
        "close_window_end",
        "financing_debt_terms",
    ):
        value = getattr(terms, name)
        evidence = (
            getattr(terms, f"{name}_evidence", None) if name != "financing_debt_terms" else value
        )
        if value is None or evidence is None:
            continue
        output.append(
            EvidenceFinding(
                role=EvidenceRole.CORE,
                evidence_type=f"event_underwriting_{name}",
                statement=evidence.text,
                source_url=source_url,
                evidence_text=evidence.text,
                confidence=0.82,
                provenance={
                    "underwriting_term": name,
                    "value": str(value) if name != "financing_debt_terms" else None,
                    "unit": "date" if name != "financing_debt_terms" else "source_terms",
                    "start": evidence.start,
                    "end": evidence.end,
                },
            )
        )
    for condition in terms.conditions:
        output.append(
            EvidenceFinding(
                role=EvidenceRole.CORE,
                evidence_type="event_underwriting_condition",
                statement=condition.text,
                source_url=source_url,
                evidence_text=condition.text,
                confidence=0.82,
                provenance={
                    "underwriting_term": "condition",
                    "value": None,
                    "unit": "source_terms",
                    "start": condition.start,
                    "end": condition.end,
                },
            )
        )
    return tuple(output)


def merger_agreement_dates(text: str) -> set[date]:
    """Identify the signed agreement, not dates elsewhere in merger disclosure."""
    patterns = (
        r"Agreement and Plan of Merger\s*(?:\([^)]{0,100}\))?,?\s*dated as of\s+"
        rf"({DATE_PATTERN.pattern})",
        rf"On\s+({DATE_PATTERN.pattern}),.{{0,250}}?entered into an Agreement and Plan of Merger",
    )
    return {
        datetime.strptime(match.group(1), "%B %d, %Y").date()
        for pattern in patterns
        for match in re.finditer(pattern.replace(" ", r"\s+"), text, re.I | re.S)
    }


def _current_report_period(raw: RawDocument, cik: str) -> date | None:
    from quant_research.processing.inline_xbrl import authenticated_primary_document
    from quant_research.processing.normalization_memo import normalize_once

    form = raw.provider_metadata.get("form")
    if form not in {"10-Q", "10-K"} or not authenticated_primary_document(
        raw, {"cik": cik}, accession=raw.provider_id, form=str(form)
    ):
        return None
    text = " ".join(normalize_once(raw).text.split())
    cover = re.search(
        rf"For the {'quarterly period' if form == '10-Q' else '(?:fiscal year|year)'} "
        rf"ended\s+({DATE_PATTERN.pattern})",
        text,
        re.I,
    )
    if cover is None:
        return None
    try:
        return datetime.strptime(cover.group(1), "%B %d, %Y").date()
    except ValueError:
        return None


def associated_earnings_filing(
    submissions: dict[str, Any],
    cik: str,
    cutoff: datetime,
    periodic: RawDocument | None,
) -> tuple[SecIssuerFiling | None, dict[str, Any]]:
    """Bound discovery to an unambiguous unamended current-report earnings source."""
    receipt: dict[str, Any] = {
        "contract": "current-report-earnings-discovery.v1",
        "status": "uncertain",
    }
    if (
        periodic is None
        or not isinstance(submissions, dict)
        or str(submissions.get("cik", "")).zfill(10) != cik.zfill(10)
    ):
        return None, receipt | {"reason": "issuer_or_current_report_unavailable"}
    period = _current_report_period(periodic, cik)
    receipt |= {
        "periodic_accession": periodic.provider_id,
        "periodic_sha256": sha256(periodic.raw_bytes).hexdigest(),
        "period_end": period.isoformat() if period else None,
    }
    try:
        recent = submissions["filings"]["recent"]
        keys = (
            "accessionNumber",
            "form",
            "filingDate",
            "reportDate",
            "acceptanceDateTime",
            "primaryDocument",
            "items",
        )
        if not all(
            isinstance(recent.get(key), list) and len(recent[key]) == len(recent["accessionNumber"])
            for key in keys
        ):
            raise ValueError("malformed arrays")
        rows = [
            dict(zip(keys, values, strict=True))
            for values in zip(*(recent[key] for key in keys), strict=True)
        ]
        current = [row for row in rows if row["accessionNumber"] == periodic.provider_id]
        if (
            len(current) != 1
            or current[0]["form"] != periodic.provider_metadata["form"]
            or period is None
            or date.fromisoformat(current[0]["reportDate"]) != period
        ):
            raise ValueError("current report period differs")
        filed = date.fromisoformat(current[0]["filingDate"])
        eligible = []
        amendments = []
        for row in rows:
            if row["form"] not in {"8-K", "8-K/A"} or "2.02" not in {
                item.strip() for item in str(row["items"]).split(",")
            }:
                continue
            day = date.fromisoformat(row["filingDate"])
            accepted = datetime.fromisoformat(row["acceptanceDateTime"].replace("Z", "+00:00"))
            if accepted.tzinfo is None:
                raise ValueError("unknown metadata clock")
            if accepted > aware_datetime(cutoff) or day <= period:
                continue
            if row["form"] == "8-K/A":
                amendments.append(row["accessionNumber"])
            elif day <= filed:
                eligible.append((day, row, accepted))
        if amendments:
            return None, receipt | {
                "reason": "earnings_amendment_relationship_unresolved",
                "amendment_accessions": sorted(amendments),
            }
        if not eligible:
            return None, receipt | {
                "status": "not_found",
                "reason": "current_report_earnings_not_listed",
            }
        latest = max(day for day, _, _ in eligible)
        closest = [(row, accepted) for day, row, accepted in eligible if day == latest]
        if len(closest) != 1:
            return None, receipt | {"reason": "ambiguous_current_report_earnings"}
        row, accepted = closest[0]
        accession = row["accessionNumber"]
        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession) or not row["primaryDocument"]:
            raise ValueError("invalid filing identity")
        return SecIssuerFiling(accession, "8-K", accepted, row["primaryDocument"]), receipt | {
            "status": "selected",
            "event_accession": accession,
        }
    except (ValueError, TypeError, KeyError, AttributeError):
        return None, receipt | {"reason": "current_report_metadata_unresolved"}


def _referenced_earnings_period(
    raw: RawDocument, issuer: str, *, as_of: date
) -> tuple[date, list[str], dict[str, Any]] | None:
    """Bind a primary quarterly announcement to its exact attached earnings exhibit."""
    from bs4 import BeautifulSoup

    from quant_research.processing.normalize import _html_to_text, sec_submission_documents

    selected = {}
    filenames: set[str] = set()
    for part in sec_submission_documents(raw.raw_bytes):
        if (
            not part.filename
            or part.filename in filenames
            or len(re.findall(rb"<TEXT>", raw.raw_bytes[slice(*part.document_span)], re.I)) != 1
            or len(re.findall(rb"</TEXT>", raw.raw_bytes[slice(*part.document_span)], re.I)) != 1
        ):
            return None
        filenames.add(part.filename)
        if part.document_type in {"8-K", "EX-99.1"}:
            if part.document_type in selected:
                return None
            selected[part.document_type] = part
    if (
        len(filenames) != len(re.findall(rb"<DOCUMENT>", raw.raw_bytes, re.I))
        or len(filenames) != len(re.findall(rb"</DOCUMENT>", raw.raw_bytes, re.I))
        or set(selected) != {"8-K", "EX-99.1"}
    ):
        return None
    primary_part, exhibit = selected["8-K"], selected["EX-99.1"]
    primary_text = _html_to_text(primary_part.content)[0]
    section = re.search(
        r"(?ims)^Item\s+2\.02\b[^\n]*\n(?P<body>.*?)(?=^Item\s+\d|^SIGNATURES|\Z)",
        primary_text,
    )
    if section is None:
        return None
    covers = re.findall(
        r"(?im)^([^\n]+)\n\(Exact name of registrant as specified in (?:its )?charter\)",
        primary_text[: section.start()],
    )
    if len(covers) != 1 or _registrant_name(covers[0]) != _registrant_name(issuer):
        return None
    quarter = r"(?P<quarter>first|second|third|fourth) quarter (?:fiscal )?(?P<year>20\d{2})"
    following_quarter = quarter.replace("P<quarter>", "P<other_quarter>").replace(
        "P<year>", "P<other_year>"
    )
    pattern = (
        rf"On (?P<released>{DATE_PATTERN.pattern}), (?P<actor>[^\n]+?) issued "
        r"a(?:n)? (?P<kind>press|earnings|news) release announcing "
        rf"(?:its {quarter} financial results|financial results for its {following_quarter})"
        r"(?: and disclosing other information)?\.\n"
        r"A copy of the (?P=kind) release is attached (?:hereto )?as Exhibit 99\.1\."
    )
    matches = list(re.finditer(pattern, section["body"], re.I))
    if len(matches) != 1:
        return None
    match = matches[0]
    remainder = section["body"].replace(match[0], "").strip()
    if remainder not in {
        "",
        "All information in the earnings release is furnished but not filed.",
    }:
        return None
    if _registrant_name(match["actor"]) != _registrant_name(issuer):
        return None
    try:
        released = datetime.strptime(match["released"], "%B %d, %Y").date()
    except ValueError:
        return None
    if released != raw.published_at.date() or released > as_of:
        return None
    label = match["quarter"] or match["other_quarter"]
    year = int(match["year"] or match["other_year"])
    primary_soup = BeautifulSoup(primary_part.content, "lxml")
    try:
        references = [
            row
            for row in primary_soup.find_all("tr")
            if re.match(r"99\.1\b", row.get_text(" ", strip=True))
        ]
        if len(references) != 1 or {
            str(a["href"]) for a in references[0].find_all("a", href=True)
        } != {exhibit.filename}:
            return None
    finally:
        primary_soup.decompose()
    text = _html_to_text(exhibit.content)[0]
    # The release's own same-issuer announcement must agree with the primary label.
    announcement = re.search(
        rf"(?im)^(?:[^\n]+? [–-] )?(?P<actor>{re.escape(match['actor'])}) "
        r"(?:\([^\n()]+\) )?(?:today )?announced "
        rf"financial results for the {label} quarter (?:(?:fiscal )?{year}|ended "
        rf"(?P<end>{DATE_PATTERN.pattern}))\.",
        text,
    )
    if announcement is None or _registrant_name(announcement["actor"]) != _registrant_name(issuer):
        return None
    prefix = announcement[0][: announcement.start("actor") - announcement.start()]
    release_dates = list(DATE_PATTERN.finditer(prefix))
    if len(release_dates) != 1 or release_dates[0][0].casefold() != match["released"].casefold():
        return None
    if len(re.findall(r"announced financial results for", text, re.I)) != 1:
        return None
    ends: set[date] = set()
    spans = [match[0], announcement[0]]
    try:
        if announcement["end"]:
            ends.add(datetime.strptime(announcement["end"], "%B %d, %Y").date())
        # GAAP statement headers give a period even when narrative has only a fiscal label.
        tables = []
        exhibit_soup = BeautifulSoup(exhibit.content, "lxml")
        try:
            for table in exhibit_soup.find_all("table"):
                table_text = _html_to_text(str(table).encode())[0]
                if (
                    re.search(r"Consolidated Statements of (?:Operations|Income)", table_text, re.I)
                    and "non-gaap" not in table_text.split("Net Revenue", 1)[0].casefold()
                ):
                    tables.append(table_text)
        finally:
            exhibit_soup.decompose()
        if not ends and len(tables) != 1:
            return None
        for table_text in tables:
            header = table_text.split("Net Revenue", 1)[0]
            columns = re.search(
                r"Three Months Ended (?P<end>[A-Z][a-z]+ \d{1,2}),.*\n(?P<years>[^\n]+)",
                header,
            )
            if (
                columns is None
                or re.findall(r"\b20\d{2}\b", columns["years"])
                != [str(year), str(year - 1), str(year), str(year - 1)]
                or not all(
                    re.search(rf"(?im)^{row}\b", table_text)
                    for row in ("Operating income", "Income tax expense", "Net Income")
                )
                or "non-gaap" in header.casefold()
            ):
                return None
            months = re.findall(r"Months Ended ([A-Z][a-z]+ \d{1,2}),", header)
            if len(months) != 2 or len(set(months)) != 1:
                return None
            ends.add(datetime.strptime(f"{columns['end']}, {year}", "%B %d, %Y").date())
            spans.append(header)
        dates = {
            datetime.strptime(value["end"], "%B %d, %Y").date()
            for value in re.finditer(
                rf"(?i){label} quarter ended (?P<end>{DATE_PATTERN.pattern})", text
            )
        }
        ends.update(dates)
    except ValueError:
        return None
    if len(ends) != 1 or next(iter(ends)) > released:
        return None
    end = next(iter(ends))
    if end.year not in {year, year - 1}:
        return None
    return (
        end,
        spans,
        {
            "contract": "referenced-earnings-exhibit.v1",
            "primary_filename": primary_part.filename,
            "primary_sha256": sha256(primary_part.content).hexdigest(),
            "exhibit_filename": exhibit.filename,
            "exhibit_sha256": sha256(exhibit.content).hexdigest(),
            "quarter_label": label,
            "fiscal_year": year,
            "period_end": end.isoformat(),
            "release_date": released.isoformat(),
            "purpose": "source_association_only_not_financial_period_or_cash_authority",
        },
    )


def associated_earnings_source(
    raw: RawDocument,
    periodic: RawDocument,
    issuer: str,
    cik: str,
    cutoff: datetime,
    selection: dict[str, Any],
) -> dict[str, Any]:
    """Authenticate the actual announcement period; metadata selection is not evidence."""
    from quant_research.processing.normalization_memo import normalize_once

    period = _current_report_period(periodic, cik)
    if (
        selection.get("status") != "selected"
        or period is None
        or selection.get("period_end") != period.isoformat()
        or selection.get("periodic_accession") != periodic.provider_id
        or selection.get("periodic_sha256") != sha256(periodic.raw_bytes).hexdigest()
        or raw.provider_metadata.get("form") != "8-K"
        or authenticated_complete_event_identity(
            raw.provider_id, str(raw.canonical_url), raw.published_at, raw.provider_metadata
        )
        != (cik.zfill(10), selection.get("event_accession"))
        or max(
            raw.published_at,
            raw.first_seen_at,
            raw.retrieved_at,
            periodic.published_at,
            periodic.first_seen_at,
            periodic.retrieved_at,
        )
        > aware_datetime(cutoff)
    ):
        return selection | {
            "status": "uncertain",
            "reason": "announcement_source_identity_or_clock_unresolved",
        }
    announcement = _earnings_announcement_period(
        normalize_once(raw).text, issuer, as_of=aware_datetime(cutoff).date()
    )
    exhibit_proof = None
    if announcement is None:
        referenced = _referenced_earnings_period(raw, issuer, as_of=aware_datetime(cutoff).date())
        if referenced is not None:
            announcement = referenced[:2]
            exhibit_proof = referenced[2]
    if announcement is None or announcement[0] != period:
        return selection | {
            "status": "uncertain",
            "reason": "announcement_current_report_period_unresolved",
        }
    return selection | {
        "status": "verified",
        "event_sha256": sha256(raw.raw_bytes).hexdigest(),
        "announcement_spans": announcement[1],
        **({"referenced_exhibit": exhibit_proof} if exhibit_proof else {}),
        "published_at": raw.published_at.isoformat(),
        "first_seen_at": raw.first_seen_at.isoformat(),
        "retrieved_at": raw.retrieved_at.isoformat(),
    }


def financial_supplement_filings(
    submissions: dict[str, Any], cik: str, cutoff: datetime, periodic: RawDocument | None
) -> tuple[SecIssuerFiling, ...]:
    """Discover bounded rights and separation originals; readers still prove their contents."""
    from bs4 import BeautifulSoup

    from quant_research.processing.normalization_memo import normalize_once

    if periodic is not None and periodic.provider_metadata.get("form") == "40-F":
        from quant_research.processing.inline_xbrl import authenticated_primary_document
        from quant_research.processing.sec_native_parent import financial_exhibit_reference

        try:
            header = datetime.fromisoformat(str(periodic.provider_metadata["header_accepted_at"]))
            public = datetime.fromisoformat(str(periodic.provider_metadata["public_available_at"]))
        except (KeyError, TypeError, ValueError):
            return ()
        if (
            cutoff.utcoffset() is None
            or str(submissions.get("cik", "")).zfill(10) != cik.zfill(10)
            or not authenticated_primary_document(
                periodic, {"cik": cik}, accession=periodic.provider_id, form="40-F"
            )
            or any(
                clock.utcoffset() is None or clock > cutoff
                for clock in (
                    header,
                    public,
                    periodic.effective_at,
                    periodic.published_at,
                    periodic.first_seen_at,
                    periodic.retrieved_at,
                )
            )
            or header != periodic.effective_at
            or public != periodic.published_at
            or not header <= public <= periodic.first_seen_at <= periodic.retrieved_at
        ):
            return ()
        try:
            financial_exhibit_reference(periodic)
        except ValueError:
            return ()
        filings = submissions.get("filings")
        recent = filings.get("recent") if isinstance(filings, dict) else None
        if not isinstance(recent, dict) or not isinstance(recent.get("accessionNumber"), list):
            return ()
        selected = []
        for index, accession in enumerate(recent.get("accessionNumber", [])):
            if accession != periodic.provider_id:
                continue
            try:
                api_accepted = str(recent["acceptanceDateTime"][index])
                accepted = datetime.fromisoformat(api_accepted.replace("Z", "+00:00"))
                filename = str(recent["primaryDocument"][index])
                if (
                    recent["form"][index] == "40-F"
                    and filename == periodic.provider_metadata.get("primary_document")
                    and accepted.utcoffset() is not None
                    and accepted <= cutoff
                ):
                    selected.append(
                        SecIssuerFiling(accession, "40-F", header, filename, api_accepted, public)
                    )
                else:
                    return ()
            except (KeyError, IndexError, TypeError, ValueError):
                return ()
        return tuple(selected) if len(selected) == 1 else ()

    if (
        periodic is None
        or _current_report_period(periodic, cik) is None
        or str(submissions.get("cik", "")).zfill(10) != cik.zfill(10)
    ):
        return ()
    soup = BeautifulSoup(periodic.raw_bytes, "lxml")
    try:
        needs_rights = (
            len(
                soup.find_all(
                    "ix:nonfraction", attrs={"name": "dei:EntityCommonStockSharesOutstanding"}
                )
            )
            > 1
        )
    finally:
        soup.decompose()
    text = " ".join(normalize_once(periodic).text.split())
    closed: set[date] = set()
    if "discontinued operations" in text.casefold():
        for match in re.finditer(
            rf"(?:transaction|sale) (?:closed|was completed) on ({DATE_PATTERN.pattern})",
            text,
            re.I,
        ):
            try:
                closed.add(datetime.strptime(match[1], "%B %d, %Y").date())
            except ValueError:
                continue
    recent = submissions.get("filings", {}).get("recent", {})
    annuals, separations = [], []
    for index, accession in enumerate(recent.get("accessionNumber", [])):
        try:
            form = str(recent["form"][index]).upper()
            filed = date.fromisoformat(str(recent["filingDate"][index]))
            reported = date.fromisoformat(str(recent["reportDate"][index]))
            accepted = datetime.fromisoformat(
                str(recent["acceptanceDateTime"][index]).replace("Z", "+00:00")
            )
            primary = str(recent["primaryDocument"][index])
            items = {item.strip() for item in str(recent["items"][index]).split(",")}
        except (ValueError, KeyError, IndexError, TypeError):
            continue
        if (
            accepted.tzinfo is None
            or not reported <= filed <= cutoff.astimezone(UTC).date()
            or accepted > min(cutoff, periodic.published_at)
            or re.fullmatch(r"\d{10}-\d{2}-\d{6}", str(accession)) is None
            or not primary
        ):
            continue
        filing = SecIssuerFiling(str(accession), form, accepted, primary)
        if needs_rights and form == "10-K" and (periodic.published_at - accepted).days <= 370:
            annuals.append(filing)
        if form == "8-K/A" and "9.01" in items and reported in closed:
            separations.append(filing)
    # Ambiguous amendments are never silently truncated or chosen by filename.
    selected = sorted(annuals, key=lambda row: row.accepted_at)[-1:]
    return tuple(selected + (separations if len(separations) <= 3 else []))


def referenced_event_filings(
    submissions: dict[str, Any],
    cik: str,
    cutoff: datetime,
    source_texts: Iterable[str],
) -> tuple[SecIssuerFiling, ...]:
    """Select exact referenced transaction documents from SEC's issuer submissions.

    A signed agreement may be reported on the next business days. Five calendar
    days bounds lookup, and the reader still requires the identical agreement date.
    Missing archive rows remain an acquisition gap rather than invented provenance.
    """
    if str(submissions.get("cik", "")).zfill(10) != cik.zfill(10):
        return ()
    agreement_days: set[date] = set()
    proxy_days: set[date] = set()
    for text in source_texts:
        agreement_days.update(merger_agreement_dates(text))
        proxy_days.update(
            datetime.strptime(match.group(1), "%B %d, %Y").date()
            for match in re.finditer(
                rf"On\s+({DATE_PATTERN.pattern}),.{{0,250}}?filed\s+its\s+definitive\s+proxy\s+statement",
                text,
                re.I | re.S,
            )
            if "merger" in text.casefold()
        )
    recent = submissions.get("filings", {}).get("recent", {})
    rows: list[SecIssuerFiling] = []
    for index, accession in enumerate(recent.get("accessionNumber", [])):
        try:
            form = str(recent["form"][index]).upper()
            filed = date.fromisoformat(str(recent["filingDate"][index]))
            accepted = datetime.fromisoformat(
                str(recent["acceptanceDateTime"][index]).replace("Z", "+00:00")
            )
            primary = str(recent["primaryDocument"][index])
        except (ValueError, KeyError, IndexError, TypeError):
            continue
        if accepted.tzinfo is None or accepted > cutoff.astimezone(UTC):
            continue
        if not (
            (
                form in {"8-K", "8-K/A"}
                and any(0 <= (filed - day).days <= 5 for day in agreement_days)
            )
            or (form in {"DEFM14A", "DEF14A"} and filed in proxy_days)
        ):
            continue
        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", str(accession)):
            continue
        rows.append(SecIssuerFiling(str(accession), form, accepted, primary))
    return tuple(rows[:10])


def resolved_event_model_run(
    session: Session,
    candidate: Candidate,
    origin: ModelRun,
    extracted: ExtractedEvent,
    *,
    as_of: datetime | None = None,
) -> ModelRun:
    """Create an immutable source-bound successor only when original terms are recovered.

    Research metadata cannot supply terms. Linked corporate filings identify the same
    signed agreement; other events require the exact original public submission.
    """
    as_of = utc_now() if as_of is None else aware_datetime(as_of)
    document_id = (origin.request_payload or {}).get("document_id")
    try:
        document = session.get(Document, UUID(str(document_id)))
    except ValueError:
        return origin
    security = session.get(Security, candidate.security_id) if candidate.security_id else None
    if (
        document is None
        or security is None
        or re.fullmatch(r"\d{1,10}", security.cik or "") is None
    ):
        return origin
    assert security.cik is not None
    corporate = candidate.detector_type == DetectorType.CORPORATE_ACTION
    dates: set[date] = set()
    original_accession = ""
    if corporate:
        dates = merger_agreement_dates(document.normalized_text)
        if len(dates) != 1:
            return origin
        if re.search(
            r"(?:merger agreement|transaction|merger)\s+(?:has been|was|is)\s+"
            r"(?:terminated|abandoned|cancelled)",
            " ".join(document.normalized_text.split()),
            re.I,
        ):
            return origin
        # An unparsed economic amendment must not silently inherit outdated terms.
        if re.search(
            r"(?:amended|amendment).{0,120}(?:consideration|purchase price|outside date|end date)",
            document.normalized_text,
            re.I | re.S,
        ):
            return origin
    else:
        if (
            candidate.detector_type
            not in {
                DetectorType.EARNINGS_GUIDANCE,
                DetectorType.RESTRUCTURING,
                DetectorType.CAPITAL_ALLOCATION,
                DetectorType.FINANCING,
            }
            or document.source.source_type != SourceType.SEC
            or document.source.evidence_tier != EvidenceTier.PRIMARY
            or document.provider_metadata.get("authenticated_origin") != "https://www.sec.gov"
            or not has_current_normalization_proof(document, document.sha256, document.content_type)
        ):
            return origin
        original = re.fullmatch(
            rf"https://www\.sec\.gov/Archives/edgar/data/{int(security.cik)}/"
            r"(?P<digits>\d{18})/[^/?#]+",
            document.canonical_url,
        )
        if original:
            digits = original["digits"]
            original_accession = f"{digits[:10]}-{digits[10:12]}-{digits[12:]}"
        else:
            identity = authenticated_complete_event_identity(
                document.provider_id,
                document.canonical_url,
                document.published_at,
                document.provider_metadata,
            )
            if identity:
                original_accession = identity[1]
        if not original_accession:
            return origin
    terms = extracted.underwriting_terms.model_dump(mode="json")
    bindings: dict[str, str] = {}
    sources: dict[str, Document] = {}
    conflicts: set[str] = set()
    event_source = document
    query = (
        select(Document)
        .join(Source, Source.id == Document.source_id)
        .where(
            Source.name == "sec_edgar",
            Source.source_type == SourceType.SEC,
            Source.evidence_tier == EvidenceTier.PRIMARY,
            Document.published_at <= document.published_at,
            Document.canonical_url.endswith(".txt"),
            Document.canonical_url.startswith(
                f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/"
            ),
        )
        .order_by(Document.published_at.desc())
    )
    if not corporate:
        query = query.where(
            Document.canonical_url
            == f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/{original_accession}.txt",
            Document.published_at == document.published_at,
        )
    for source in session.scalars(query.execution_options(yield_per=1)):
        metadata = source.provider_metadata or {}
        accession = str(metadata.get("accession", ""))
        expected_url = (
            f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/{accession}.txt"
        )
        try:
            accepted = datetime.fromisoformat(str(metadata.get("header_accepted_at", "")))
        except ValueError:
            continue
        if (
            sec_archive_cik(source.canonical_url) != security.cik.zfill(10)
            or source.canonical_url != expected_url
            or accepted.tzinfo is None
            or accepted != source.published_at.replace(tzinfo=UTC)
            or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession)
            or metadata.get("authenticated_origin") != "https://www.sec.gov"
            or metadata.get("acceptance_source") != "submission_header"
            or str(metadata.get("issuer_cik", "")).zfill(10) != security.cik.zfill(10)
            or source.provider_id
            not in {metadata.get("accession"), f"{metadata.get('accession')}:complete-submission"}
            or not has_current_normalization_proof(source, source.sha256, source.content_type)
            or (corporate and merger_agreement_dates(source.normalized_text) != dates)
            or (
                not corporate
                and (
                    authenticated_complete_event_identity(
                        source.provider_id, source.canonical_url, source.published_at, metadata
                    )
                    != (security.cik.zfill(10), original_accession)
                    or source.published_at.replace(tzinfo=UTC)
                    != document.published_at.replace(tzinfo=UTC)
                )
            )
        ):
            continue
        if not corporate:
            event_source = source
        parsed = (
            DeterministicModelProvider()
            ._underwriting_terms(source.normalized_text, issuer=security.name)
            .model_dump(mode="json")
        )
        if corporate and not parsed.get("cash_consideration_per_share"):
            continue
        corporate_fields = (
            "cash_consideration_per_share",
            "termination_fee",
            "close_window_end",
            "conditions",
        )
        names = (
            corporate_fields
            if corporate
            else tuple(
                name
                for name in terms
                if not name.endswith("_evidence")
                and name not in (*corporate_fields, "close_date", "close_window_basis")
            )
        )
        for name in names:
            value = parsed.get(name)
            if not value:
                continue
            binding_key = "condition" if name == "conditions" else name
            if binding_key in bindings or terms.get(name):
                prior_value = terms[name]

                # Amounts/incidence need not repeat identical source offsets or prose.
                def comparable(item: object) -> object:
                    return (
                        {
                            k: v
                            for k, v in item.items()
                            if k not in {"evidence", "conditions", "start", "end"}
                        }
                        if isinstance(item, dict)
                        else item
                    )

                if name != "conditions" and comparable(prior_value) != comparable(value):
                    conflicts.add(name)
                continue
            terms[name] = value
            bindings[binding_key] = str(source.id)
            sources[str(source.id)] = source
            evidence_key = f"{name}_evidence"
            if evidence_key in parsed:
                terms[evidence_key] = parsed[evidence_key]
            if name == "close_window_end":
                terms["close_window_basis"] = parsed["close_window_basis"]
    period_proof = None
    if candidate.detector_type == DetectorType.CAPITAL_ALLOCATION:
        current_fundamentals = session.scalar(
            select(FundamentalSnapshot)
            .where(
                FundamentalSnapshot.security_id == security.id,
                FundamentalSnapshot.as_of <= as_of,
            )
            .order_by(FundamentalSnapshot.as_of.desc())
            .limit(1)
        )
        recovered = (
            _corroborated_period_terms(session, security, event_source, current_fundamentals, as_of)
            if current_fundamentals is not None
            else None
        )
        if recovered is not None:
            periodic, period_terms, period_proof = recovered
            conflicts.update(_period_term_conflicts(terms, period_terms))
            terms.update(period_terms)
            for name in ("repurchase_cash", "repurchased_shares", "repurchase_period_end"):
                bindings[name] = str(periodic.id)
            sources[str(periodic.id)] = periodic
            sources[str(event_source.id)] = event_source
    if conflicts or not bindings:
        return origin
    resolved = extracted.model_copy(
        update={"underwriting_terms": EventUnderwritingTerms.model_validate(terms)}
    )
    request = {
        "document_id": str(document.id),
        "term_extractor_version": DETERMINISTIC_MODEL_VERSION,
        "source_event_model_run_id": str(origin.id),
        "term_document_ids": bindings,
        "source_document_hashes": {
            key: source.normalized_text_sha256 for key, source in sources.items()
        },
    }
    if period_proof is not None:
        request["period_corroboration"] = period_proof
    response = resolved.model_dump(mode="json")
    digest = sha256(json.dumps([request, response], sort_keys=True).encode()).hexdigest()
    run = session.scalar(
        select(ModelRun).where(
            ModelRun.input_hash == digest, ModelRun.model_name == "linked-event-terms.v1"
        )
    )
    if run is None:
        run = ModelRun(
            provider="deterministic",
            model_name="linked-event-terms.v1",
            prompt_version="linked-event-terms.v1",
            schema_version="event.v1",
            input_hash=digest,
            request_payload=request,
            response_payload=response,
            latency_ms=0,
            success=True,
        )
        session.add(run)
        session.flush()
    existing = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )
    for finding in underwriting_term_evidence(resolved, document.canonical_url):
        name = str(finding.provenance["underwriting_term"])
        source_id = bindings.get(name)
        if source_id is None:
            continue
        source = sources[source_id]
        gap = {"close_window_end": "close_date", "repurchase_period_end": "effective_date"}.get(
            name, name
        )
        provenance = finding.provenance | {
            "linked_event_model_run_id": str(run.id),
            "resolves_core_evidence": [f"Event underwriting source term: {gap}"],
        }
        if any(
            item.provenance == provenance and str(item.document_id) == source_id
            for item in existing
        ):
            continue
        session.add(
            EvidenceItem(
                candidate_id=candidate.id,
                document_id=source.id,
                role=finding.role,
                evidence_type=finding.evidence_type,
                statement=finding.statement,
                source_url=source.canonical_url,
                evidence_text=finding.evidence_text,
                confidence=finding.confidence,
                provenance=provenance,
                status="active",
            )
        )
    session.flush()
    return run
