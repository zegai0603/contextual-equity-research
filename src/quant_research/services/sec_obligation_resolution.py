"""Narrow, source-located acquisition cash bounds; unknown legal shapes remain unknown."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.db.models import (
    Candidate,
    CapitalStructureSnapshot,
    Document,
    EvidenceItem,
    FundamentalSnapshot,
)
from quant_research.services.pipeline_documents import normalization_receipt_matches
from quant_research.services.tagged_claim_resolution import (
    UNTAGGED_CLAIM_HAIRCUT,
    tagged_claim_obligations,
)

CLAIMS_GAP = "Pro-forma acquisitions, commitments and other mandatory common-equity claims review"
CONTRACT = "sec-cash-obligation-bounds.v3"
ASSOCIATED_CLAIM_FORMS = frozenset(
    {
        "3",
        "4",
        "5",
        "144",
        "SC 13D",
        "SC 13G",
        "SCHEDULE 13D",
        "SCHEDULE 13G",
        "FWP",
        "425",
        "25-NSE",
        "PX14A6G",
        "F-N",
        "SC TO-I",
        "SC TO-C",
        "SC TO-T",
        "SC 13E3",
        "DFAN14A",
        "PREC14A",
        "PRRN14A",
        "DEFC14A",
        "F-X",
        "F-6 POS",
        "CB",
    }
)
_TRANSACTION_TERMS = frozenset({"merger agreement", "acquisition financing", "debt commitment"})
_PERIODIC_CLAIM_FORMS = frozenset({"10-K", "10-Q", "10-KT", "10-QT", "20-F", "40-F"})
_MONEY = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(million|billion)\b", re.I)
_CASH_MERGER = re.compile(
    r"each share of (?:the )?(?:company )?common stock.{0,900}"
    r"(?:converted|right to receive).{0,300}(?:cash|\$)",
    re.I,
)


def _line(text: str, start: int, end: int) -> tuple[int, int, str]:
    left = text.rfind("\n", 0, start) + 1
    right = text.find("\n", end)
    return left, len(text) if right < 0 else right, text[left : None if right < 0 else right]


def _acquisition_components(line: str, period_end: date) -> dict[str, Any] | None:
    """Preserve disclosed terms in a refusal; never infer settled cash or issuer liability."""
    match = re.search(
        r"\bIn ([A-Z][a-z]+) ([0-9]{4}), ([^.;]{1,120}?) entered into a definitive "
        r"agreement to acquire a 100\s*% equity interest in ([^()]{1,160}) "
        r"\([“\"]([^”\"]{1,80})[”\"]\)[^.]{0,240}?for\s*"
        r"(\$\s*[0-9][0-9,]*(?:\.[0-9]+)?\s*(?:million|billion)), excluding customary "
        r"closing adjustments\.",
        line,
    )
    if match is None or len(list(_MONEY.finditer(line))) != 2:
        return None
    try:
        agreement_month = datetime.strptime(f"{match[1]} {match[2]}", "%B %Y").date()
    except ValueError:
        return None
    if agreement_month > period_end:
        return None
    contingent = re.search(
        r"The sellers of "
        + re.escape(match[5])
        + r" have the potential to earn additional contingent consideration of up to\s*"
        r"(\$\s*[0-9][0-9,]*(?:\.[0-9]+)?\s*(?:million|billion)) "
        r"if certain performance targets are met\.",
        line,
    )
    if contingent is None or re.search(r"EUR|CAD|AUD|C\$|A\$|€|£|yen|euros", line, re.I):
        return None

    def amount(text: str) -> str:
        money = _MONEY.fullmatch(text)
        assert money is not None
        return str(
            Decimal(money[1].replace(",", ""))
            * (Decimal("1000000") if money[2].lower() == "million" else Decimal("1000000000"))
        )

    return {
        "status": "disclosed_components_unreconciled",
        "basis": "visible_source_disclosure_without_liability_inference",
        "named_acquirer": match[3],
        "named_target": match[4],
        "target_alias": match[5],
        "agreement_month": agreement_month.strftime("%Y-%m"),
        "disclosed_fixed_consideration": amount(match[6]),
        "disclosed_contingent_maximum": amount(contingent[1]),
        "unit": "USD",
        "issuer_attribution": "unresolved",
        "closing_adjustments": "unquantified",
        "settled_cash": None,
        "remaining_claim_bound": None,
        "cash_incidence": "unresolved",
    }


def _installment_bounds(line: str, period_end: date) -> dict[str, str] | None:
    """Read named face payments, never purchase-date fair values, from a current note."""
    money = r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(million|billion)"
    total = re.search(
        r"we will (?:also )?pay (?:the )?(.{1,100}?)\s+"
        + money
        + r".{0,100}?installments.{0,80}?Deferred Consideration",
        line,
        re.I,
    )
    paid = re.search(
        r"first installment of\s+"
        + money
        + r"\s+was paid during the (?:three|six|nine|twelve) months ended\s+"
        + re.escape(period_end.strftime("%B"))
        + rf"\s+0?{period_end.day},?\s+{period_end.year}\b",
        line,
        re.I,
    )
    if (
        total is None
        or paid is None
        or not re.search(r"remaining installments payable", line, re.I)
    ):
        return None
    recipient = total.group(1).strip()
    contingent = re.search(
        re.escape(recipient)
        + r"\s+may also receive up to\s+"
        + money
        + r"\s+in earn-?out payments",
        line,
        re.I,
    )
    if contingent is None or not re.search(
        r"securityholders|shareholders|stockholders", recipient, re.I
    ):
        return None
    if re.search(r"(?:EUR|CAD|AUD|C\$|A\$|€|£|yen|euros|net of|offset)", line, re.I):
        return None

    def amount(value: str, scale: str) -> Decimal:
        return Decimal(value.replace(",", "")) * (
            Decimal("1000000") if scale.lower() == "million" else Decimal("1000000000")
        )

    original = amount(total.group(2), total.group(3))
    paid_amount = amount(paid.group(1), paid.group(2))
    earnout = amount(contingent.group(1), contingent.group(2))
    if not Decimal("0") <= paid_amount <= original <= Decimal("1000000000000") or earnout <= 0:
        return None
    return {
        "original_deferred_cash": str(original),
        "paid_installment": str(paid_amount),
        "remaining_deferred_cash": str(original - paid_amount),
        "earnout_maximum": str(earnout),
        "combined_remaining_cash_maximum": str(original - paid_amount + earnout),
        "unit": "USD",
        "recipient": recipient,
        "period_end": period_end.isoformat(),
        "calculation": "face_deferred_cash_minus_paid_installment_plus_earnout_maximum",
        "status": "quantified_incidence_unresolved",
    }


def claims_adjustment(resolution: dict[str, Any]) -> Decimal:
    """A valuation reserve is an assumption, never a reported cash maximum."""
    key = "reserve_amount" if resolution.get("status") == "assumed_reserve" else "upper_bound"
    return Decimal(str(resolution[key]))


def _reviewed_pdf_replay(document: Document, original: Any, dependency: Any) -> bool:
    """Reuse only a checked-in exact parse result after all raw dependency reads."""
    from importlib.metadata import version

    from quant_research.adapters.issuer_financials import issuer_font_profile

    profile = issuer_font_profile(original)
    if profile is None or not isinstance(profile.get("reviewed_replay"), dict):
        return False
    outputs = {
        "normalized_text_sha256": sha256(document.normalized_text.encode()).hexdigest(),
        # Document retains the section digest, not the offsets themselves. Bind
        # that receipt to the independently reviewed output, never a DB-only hash.
        "section_offsets_sha256": profile["reviewed_replay"].get("section_offsets_sha256"),
    }
    receipt = dependency.receipt(original) | outputs
    binding = {
        key: receipt[key]
        for key in (
            "original_sha256",
            "decoder_sha256",
            "normalization_contract_sha256",
            "normalized_text_sha256",
            "section_offsets_sha256",
        )
    } | {
        "font_sha256": sha256(dependency.font.raw_bytes).hexdigest(),
        "fonttools_version": version("fonttools"),
        "profile_sha256": sha256(
            json.dumps(
                {key: value for key, value in profile.items() if key != "reviewed_replay"},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest(),
    }
    return (
        binding == profile["reviewed_replay"]
        and document.normalized_text_sha256 == outputs["normalized_text_sha256"]
        and normalization_receipt_matches(
            document.provider_metadata.get("_contextual_pdf_decoding"), receipt
        )
    )


def authenticate_reserve_originals(
    resolution: dict[str, Any],
    documents: dict[str, Document],
    *,
    object_store: Any = None,
    cutoff: datetime | None = None,
) -> None:
    """Reproduce the legal inventory from original bytes, not rebound text hashes."""
    if resolution.get("status") != "assumed_reserve":
        return
    from time import monotonic

    from quant_research.domain.enums import EvidenceTier, SourceType
    from quant_research.domain.source_schemas import RawDocument
    from quant_research.processing.normalize import normalize_document
    from quant_research.services.research_errors import ResearchReadinessError

    if object_store is None:
        from quant_research.config import get_settings
        from quant_research.storage import ObjectStore

        object_store = ObjectStore(get_settings())
    read = getattr(object_store, "get_immutable_for_decision", None)
    if read is None:
        raise ResearchReadinessError("claim_reserve_original_unavailable:capability")
    deadline = monotonic() + 15
    ids = {item["document_id"] for item in resolution["obligations"] + resolution["inventory"]}
    for document_id in sorted(ids):
        document = documents[document_id]
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ResearchReadinessError("claim_reserve_original_unavailable:deadline")
        try:
            raw = read(
                document.object_key, maximum_bytes=100_000_000, timeout_seconds=min(10, remaining)
            )
        except OSError as error:
            raise ResearchReadinessError("claim_reserve_original_unavailable") from error
        if not isinstance(raw, bytes) or sha256(raw).hexdigest() != document.sha256:
            raise ValueError("claim reserve original hash differs")
        original = RawDocument(
            provider_id=document.provider_id,
            source_name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=document.canonical_url,
            title=document.title,
            raw_bytes=raw,
            content_type=document.content_type,
            published_at=document.published_at,
            first_seen_at=document.first_seen_at,
            retrieved_at=document.retrieved_at,
            effective_at=document.effective_at,
            provider_metadata=document.provider_metadata,
        )
        dependency = None
        image_dependency = None
        if "_contextual_pdf_decoding" in document.provider_metadata:
            from quant_research.services.issuer_financial_sources import (
                read_font_dependency,
                retained_source_raw,
            )

            if cutoff is None:
                raise ValueError("decoded claims original requires an exact decision cutoff")
            original = retained_source_raw(document, raw)
            dependency = read_font_dependency(
                original, document, documents, cutoff, object_store, deadline=deadline
            )
            if _reviewed_pdf_replay(document, original, dependency):
                if monotonic() > deadline:
                    raise ResearchReadinessError("claim_reserve_original_unavailable:deadline")
                continue
        if "_contextual_image_interpretation" in document.provider_metadata:
            from quant_research.services.issuer_financial_sources import retained_source_raw
            from quant_research.services.reviewed_image_sources import read_image_dependency

            if cutoff is None:
                raise ValueError("image claims original requires an exact decision cutoff")
            original = retained_source_raw(document, raw)
            image_dependency = read_image_dependency(
                original, document, documents, cutoff, object_store, deadline=deadline
            )
        normalized = normalize_document(
            original,
            pdf_font_dependency=dependency,
            image_dependency=image_dependency,
            timeout_seconds=max(0, deadline - monotonic()),
        )
        if monotonic() > deadline:
            raise ResearchReadinessError("claim_reserve_original_unavailable:deadline")
        if (
            normalized.text != document.normalized_text
            or sha256(normalized.text.encode()).hexdigest() != document.normalized_text_sha256
            or (
                dependency is not None
                and not normalization_receipt_matches(
                    document.provider_metadata.get("_contextual_pdf_decoding"),
                    normalized.raw.provider_metadata.get("_contextual_pdf_decoding"),
                )
            )
            or (
                image_dependency is not None
                and not normalization_receipt_matches(
                    document.provider_metadata.get("_contextual_image_interpretation"),
                    normalized.raw.provider_metadata.get("_contextual_image_interpretation"),
                )
            )
        ):
            raise ValueError("claim reserve normalized text differs from its original")


def _liability_reserve(
    screen: dict[str, Any],
    documents: dict[str, Document],
    period_end: date,
    metrics: dict[str, Any],
) -> dict[str, Any] | None:
    """Recognize a narrow current holdback inventory with an explicit stressed reserve.

    Book liabilities are not legal payout caps. The policy retains all AP/other-LT
    balances, adds gross published service payments, and stresses uncertain-tax
    incidence as fully incremental. Unknown instruments still use the ordinary hold.
    """
    document = documents.get(str(screen.get("periodic_document_id")))
    if document is None or not re.search(r"\bholdbacks?\b", document.normalized_text, re.I):
        return None
    text = document.normalized_text
    result: dict[str, Any] = {
        "status": "blocked",
        "method": "current_liabilities_and_full_incremental_exposures.v1",
        "valuation_basis": "fixed_stress_operating_cash",
        "obligations": [],
        "blockers": [],
    }

    def fail(reason: str) -> dict[str, Any]:
        result["blockers"] = [
            {
                "code": "unreconciled_liability_reserve",
                "category": "source_evidence",
                "reason": reason,
                "gap": CLAIMS_GAP,
            }
        ]
        return result

    def source(
        match: re.Match[str], *, source_document: Document = document, **fields: Any
    ) -> dict[str, Any]:
        return fields | {
            "document_id": str(source_document.id),
            "accession": source_document.provider_id,
            "document_sha256": source_document.sha256,
            "normalized_text_sha256": source_document.normalized_text_sha256,
            "source_url": source_document.canonical_url,
            "evidence_start": match.start(),
            "evidence_end": match.end(),
            "evidence_text": match.group(),
        }

    def money(value: str) -> Decimal:
        return Decimal(value.replace(",", "")) * Decimal("1000000")

    debt = metrics.get("debt_total", {})
    proof = debt.get("primary_reconciliation", {})
    rows = proof.get("liability_rows", [])
    if (
        screen.get("coverage_status") != "complete"
        or screen.get("manifest_hash_valid") is not True
        or screen.get("claim_match_overflow")
        or screen.get("matching_claim_documents")
        or debt.get("currency") != "USD"
        or debt.get("end") != period_end.isoformat()
        or debt.get("accession") != document.provider_id
        or proof.get("accession") != document.provider_id
        or proof.get("raw_sha256") != document.sha256
        or proof.get("source_url") != document.canonical_url
        or document.normalized_text_sha256 != sha256(text.encode()).hexdigest()
        or debt.get("debt_basis") not in {"principal", "carrying"}
        or not rows
        or metrics.get("debt_upper_bound")
    ):
        return fail(
            "Reserve requires complete claims coverage and current source-authenticated "
            "principal/liability rows."
        )
    # Reproduce the current column, unit, and cross-foot from the primary statement.
    sheet = re.search(
        r"(?:CONDENSED )?CONSOLIDATED BALANCE SHEETS\n\(In thousands[^\n]*\)"
        r"[\s\S]+?Total liabilities \|[^\n]*",
        text,
    )
    current_date = period_end.strftime("%B %d, %Y").replace(" 0", " ")
    if sheet is None or not re.search(r"\|\s*" + re.escape(current_date) + r"\s*\|", sheet.group()):
        return fail("The current liability column and source unit do not reproduce.")
    amounts: dict[str, Decimal] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("concept") in amounts:
            return fail("Liability source operands are duplicated or malformed.")
        match = re.search(
            r"^" + re.escape(str(row.get("label"))) + r"\s*\|\s*(?:\$\s*\|\s*)?([\d,]+)\s*\|",
            sheet.group(),
            re.M,
        )
        if match is None or Decimal(match[1].replace(",", "")) * 1000 != Decimal(str(row["value"])):
            return fail("A liability operand does not match the current primary statement.")
        amounts[str(row["concept"])] = Decimal(str(row["value"]))
    reserve_keys = {"AccountsPayableAndAccruedLiabilitiesCurrent", "OtherLiabilitiesNoncurrent"}
    operating_keys = {
        "OperatingLeaseLiabilityCurrent",
        "OperatingLeaseLiabilityNoncurrent",
        "ContractWithCustomerLiabilityCurrent",
    }
    borrowing_keys = set(debt.get("components", {}))
    if (
        not reserve_keys.issubset(amounts)
        or set(amounts) != reserve_keys | operating_keys | borrowing_keys
        or reserve_keys & borrowing_keys
        or sum(amounts.values()) != Decimal(str(proof.get("total_liabilities")))
        or sum(amounts[key] for key in borrowing_keys) != Decimal(str(debt["value"]))
    ):
        return fail(
            "The reserve, operating liabilities and reported borrowing do not partition "
            "total liabilities."
        )
    total_row = re.search(r"^Total liabilities \|\s*([\d,]+)\s*\|", sheet.group(), re.M)
    if total_row is None or Decimal(total_row[1].replace(",", "")) * 1000 != sum(amounts.values()):
        return fail("Total liabilities do not reproduce from the primary statement.")
    reserve = sum(amounts[key] for key in reserve_keys)
    principal = re.search(
        r"^As of "
        + re.escape(current_date)
        + r", the Company had outstanding borrowings of \$\s*([\d,]+(?:\.\d+)?)\s*million[^\n]+",
        text,
        re.M,
    )
    if principal is None or money(principal[1]) != Decimal(str(debt["value"])):
        return fail(
            "Reported borrowing does not reconcile to the current outstanding principal note."
        )
    result["capital_source"] = {
        "reported_debt": debt["value"],
        "debt_metric_id": debt.get("metric_id"),
        "principal_note": source(principal),
        "primary_reconciliation": proof,
        "reserve_components": [row for row in rows if row["concept"] in reserve_keys],
    }
    acquisition = re.search(r"^\d+\. ACQUISITIONS?\n([\s\S]+?)(?=^\d+\. [A-Z])", text, re.M)
    if acquisition is None:
        return fail("Current acquisition inventory is unavailable.")
    if re.search(
        (
            r"earn.?out|contingent consideration|undiscounted|maximum "
            r"(?:cash|payment)|\badditional\b|variable settlement"
        ),
        acquisition.group(),
        re.I,
    ):
        return fail(
            "Known contingent or undiscounted acquisition exposure requires "
            "separate reconciliation."
        )
    number = r"\$\s*([\d,]+(?:\.\d+)?)\s*million"
    dated = re.escape(current_date)
    holdbacks: list[dict[str, Any]] = []
    services: list[dict[str, Any]] = []
    subjects: set[str] = set()
    for match in re.finditer(r"^In connection with the acquisition,[^\n]+", text, re.M):
        if not acquisition.start() <= match.start() < acquisition.end():
            return fail("Acquisition terms appear outside the reconciled current note.")
        line = match.group()
        if any(scale.lower() != "million" for _, scale in _MONEY.findall(line)):
            return fail("Acquisition terms mix unsupported monetary scales.")
        subject = re.search(
            r"capital stock of (.+?) were converted into the right to receive", line
        )
        if (
            subject is None
            or subject[1] in subjects
            or not re.search(
                r"the Company acquired (?:auto services platform )?"
                + re.escape(subject[1])
                + r"\b",
                acquisition.group(),
            )
        ):
            return fail("Acquired-party identity or completed ownership does not reconcile.")
        subjects.add(subject[1])
        if re.search(
            (
                r"earn.?out|contingent consideration|convertible|payable in "
                r"(?:stock|shares)|variable settlement|additional consideration"
            ),
            line,
            re.I,
        ):
            return fail("An acquisition has unsupported contingent or equity settlement terms.")
        current = re.search(
            r"The Company recorded "
            + number
            + r" and "
            + number
            + (
                r" of holdbacks in accounts payable and other accrued expenses and other "
                r"long-term liabilities, respectively,[^.]+as of "
            )
            + dated
            + r"\.",
            line,
        )
        remaining = re.search(
            r"as of "
            + dated
            + r"(?: and [A-Za-z]+ \d+, \d+)?[,]? "
            + number
            + r" of the general holdback and "
            + number
            + (
                r" of the tax holdback remained, both of which were classified as accounts "
                r"payable and accrued liabilities"
            ),
            line,
        )
        selected = current or remaining
        if selected is None:
            return fail(
                "Each acquisition requires dated current holdbacks and balance-sheet incidence."
            )
        amount = money(selected[1]) + money(selected[2])
        holdbacks.append(
            source(
                match,
                kind="acquisition_holdbacks",
                subject=subject[1],
                current_nominal_amount=str(amount),
                disposition="included_in_liability_reserve_once",
                purchase_date_fair_value_is_not_cash_maximum=True,
            )
        )
        service = re.search(
            r"continuing "
            + re.escape(subject[1])
            + (
                r" employees with acquisition- and integration-related payments valued at an "
                r"aggregate of "
            )
            + number
            + (
                r", which will be paid out over two to three years\s*\. Because these "
                r"payments are contingent on future service,[^.]+accounted for as "
                r"post-combination expenses rather than as part of the purchase "
                r"consideration\."
            ),
            line,
        )
        if re.search(r"continuing .* employees|future service", line) and service is None:
            return fail(
                "Service payments lack a supported published aggregate and expense incidence."
            )
        if service:
            services.append(
                source(
                    match,
                    kind="service_payment_assumption",
                    subject=subject[1],
                    reserve_amount=str(money(service[1])),
                    disposition="full_published_value_immediate_no_paid_forfeiture_or_tax_credit",
                    overlap=(
                        "Possible overlap with accrued liabilities and retained operating expense "
                        "is intentionally conservative; this is not an exact remaining "
                        "cash balance."
                    ),
                )
            )
        expected_amount_count = 7 if current and service else 10 if remaining and not service else 0
        if len(_MONEY.findall(line)) != expected_amount_count:
            return fail(
                "Acquisition monetary terms exceed the reconciled holdback/service grammar."
            )
        if current:
            initial = re.search(
                r"following amounts were held back: (.+?)The Company recorded", line
            )
            if (
                initial is None
                or sum((money(value) for value, _ in _MONEY.findall(initial[1])), Decimal("0"))
                != amount
            ):
                return fail(
                    "Undiscounted held-back installments differ from the current reserve incidence."
                )
    if (
        not holdbacks
        or sum(Decimal(item["current_nominal_amount"]) for item in holdbacks) > reserve
    ):
        return fail("Current holdbacks exceed the reserve or the acquisition inventory is empty.")
    inventory: list[dict[str, Any]] = []
    # Account for every holdback-bearing line, including the required annual
    # inventory. A newly worded obligation cannot inherit a whole-note waiver.
    annuals = [
        item
        for item in documents.values()
        if str((item.provider_metadata or {}).get("form", "")).removesuffix("/A")
        in {"10-K", "20-F", "40-F"}
    ]
    if not annuals:
        return fail("The required annual acquisition inventory is unavailable.")
    for filing in [document, *annuals]:
        body = filing.normalized_text
        if sha256(body.encode()).hexdigest() != filing.normalized_text_sha256:
            return fail("An acquisition inventory source digest differs.")
        note = re.search(r"^\d+\. ACQUISITIONS?\n([\s\S]+?)(?=^\d+\. [A-Z])", body, re.M)
        for match in re.finditer(r"^[^\n]*\bholdbacks?\b[^\n]*", body, re.M | re.I):
            line = match.group()
            kind = None
            if any(scale.lower() != "million" for _, scale in _MONEY.findall(line)):
                return fail("A holdback disclosure uses an unreconciled monetary scale.")
            if filing is document and any(
                item["evidence_start"] == match.start() for item in holdbacks
            ):
                continue
            if re.search(
                r"\badditional\b|undiscounted|maximum (?:cash|payment)",
                line,
                re.I,
            ):
                return fail(
                    "An additional or undiscounted holdback is outside the modeled reserve."
                )
            if filing is not document and line.startswith("In connection with the acquisition,"):
                party = re.search(r"capital stock of (.+?) were converted", line)
                prior = re.search(
                    r"as of [A-Za-z]+ \d+, \d+, "
                    + number
                    + r" of the general holdback and "
                    + number
                    + r" of the tax holdback remained, both of which were classified as "
                    r"accounts payable and accrued liabilities",
                    line,
                )
                selected_holdback = next(
                    (item for item in holdbacks if party and item["subject"] == party[1]), None
                )
                if (
                    note
                    and note.start() <= match.start() < note.end()
                    and selected_holdback
                    and prior
                    and len(_MONEY.findall(line)) == 9
                    and money(prior[1]) + money(prior[2])
                    == Decimal(selected_holdback["current_nominal_amount"])
                ):
                    kind = "annual_same_party_holdbacks_superseded_by_current_remaining_inventory"
            elif (
                re.fullmatch(r"Holdbacks \| [\d,]+ \|", line)
                and note
                and note.start() <= match.start() < note.end()
            ):
                kind = "historical_purchase_date_fair_value_not_cash_maximum"
            elif re.fullmatch(
                r"(?:Release of acquisition|Acquisition) holdback consideration "
                r"not yet paid \|[\s\d,$|—]+",
                line,
            ):
                kind = "noncash_period_activity_not_current_liability_or_remaining_cash"
            elif (
                re.match(
                    r"As of [A-Za-z]+ \d+, \d+, other accrued liabilities primarily consisted", line
                )
                and not _MONEY.search(line)
                and "See Note" in line
                and any(item["subject"] in line for item in holdbacks)
            ):
                kind = "accrued_liability_reference_to_reconciled_acquisition_note"
            elif (
                not re.search(r"\b(?:owe|payable|will pay|additional)\b", line, re.I)
                and any(item["subject"] in line for item in holdbacks)
                and re.search(
                    r"expenses.*(?:were offset with|net of|were subsequently indemnified through) "
                    r"the release of a portion of",
                    line,
                )
            ):
                kind = "historical_indemnified_expense_no_recovery_credit_in_model"
            if kind is None:
                return fail(
                    "An unrecognized holdback disclosure remains outside the current inventory."
                )
            inventory.append(
                source(
                    match,
                    source_document=filing,
                    kind=kind,
                    disposition=(
                        "No separate valuation credit or cash maximum; "
                        "current remaining claims govern."
                    ),
                )
            )
    requirements = {
        "ordinary_purchase_commitments": (
            (
                r"^The Company has certain off-balance sheet non-cancelable purchase "
                r"obligations, consisting primarily of website hosting costs and other "
                r"commitments required in the ordinary course of business\. As of "
            ),
            (
                "Retain ordinary operating/capex costs in forecasts; no second "
                "capitalization of these costs."
            ),
        ),
        "ordinary_legal_risk": (
            (
                r"^The Company is subject to legal proceedings arising in the ordinary "
                r"course of business\. Although the results of litigation and claims cannot "
                r"be predicted with certainty, the Company currently does not believe that "
                r"the final outcome of any claims arising in the ordinary course of business "
                r"will have a material effect on the Company’s business, financial position, "
                r"results of operations or cash flows\.$"
            ),
            (
                "Retain management's qualitative assessment; neither proved zero nor a "
                "liability maximum; no recovery credit."
            ),
        ),
        "ordinary_indemnities": (
            (
                r"^While the outcome of claims cannot be predicted with certainty, the Company "
                r"does not believe that the outcome of any claims under the indemnification "
                r"arrangements will have a material effect on the Company’s business, financial "
                r"position, results of operations or cash flows\.$"
            ),
            (
                "Retain qualitative contingent risk with no reimbursement credit; "
                "identified acquisition holdbacks separately reserved."
            ),
        ),
        "repatriation_contingency": (
            r"^As of "
            + dated
            + (
                r", the Company estimated[^\n]+undistributed earnings[^\n]+not recognized a "
                r"deferred tax liability[^\n]+indefinitely reinvest[^\n]+future U.S. cash "
                r"generation to be sufficient[^\n]+"
            ),
            (
                "Earnings are not cash or tax. No beneficial cross-border remittance is "
                "assumed; domestic needs rely on the disclosed US cash-generation "
                "expectation."
            ),
        ),
        "tax_benefit_scope": (
            r"^As of "
            + dated
            + r", the Company had "
            + number
            + r" of unrecognized tax benefits that, if recognized, would affect[^\n]+",
            "ETR-affecting subset is not a second cash claim; no tax-benefit credit.",
        ),
        "uncertain_tax_cash": (
            (
                r"^In addition,[^\n]+not able to reasonably estimate the timing of future "
                r"cash flows related to "
            )
            + number
            + r"\s+o\s*f uncertain tax positions\.[^\n]*",
            (
                "Fully incremental immediate reserve stresses unresolved book-liability "
                "overlap; timing is unknown, not zero."
            ),
        ),
        "operating_leases": (
            r"^Operating lease liabilities — current \|[^\n]+",
            (
                "Operating lease costs remain in operating cash; no lease principal addback "
                "or sublease credit."
            ),
        ),
        "repurchase_activity": (
            (
                r"^Repurchases of common stock recorded in accounts payable and accrued "
                r"liabilities \|[^\n]+"
            ),
            (
                "Period noncash activity is not an instant payable; retain in the AP "
                "reserve, without a second share or cash adjustment."
            ),
        ),
        "repurchase_excise": (
            r"^Excise tax accrued on net stock repurchases \|[^\n]+",
            (
                "Accrued excise is included in the liability reserve once; no second cash "
                "or share deduction."
            ),
        ),
    }
    requirements["ordinary_purchase_commitments"] = (
        requirements["ordinary_purchase_commitments"][0]
        + dated
        + r", total commitments were approximately "
        + number
        + r", of which approximately "
        + number
        + r" is expected to be paid within the next 12 months\.$",
        requirements["ordinary_purchase_commitments"][1],
    )
    tax = Decimal("0")
    for kind, (pattern, disposition) in requirements.items():
        matches = list(re.finditer(pattern, text, re.M))
        if kind == "operating_leases":
            matches = [match for match in matches if sheet.start() <= match.start() < sheet.end()]
        if len(matches) != 1:
            return fail("Current source inventory does not reconcile " + kind + ".")
        match = matches[0]
        inventory.append(source(match, kind=kind, disposition=disposition))
        if kind == "uncertain_tax_cash":
            tax = money(match[1])
    # A benign ordinary-course assertion does not cover another paragraph in
    # the same note. Require a disposition for the complete current note and
    # the annual legal/indemnity section; old borrowing balances are superseded.
    indemnity_scope = (
        r"In the ordinary course of business, the Company may provide indemnifications of "
        r"varying scope and terms to customers, vendors, lessors, business partners and other "
        r"parties with respect to certain matters, including, but not limited to, losses "
        r"arising out of the breach of such agreements, services to be provided by the Company "
        r"or from intellectual property infringement claims made by third parties\. The Company "
        r"may also assume indemnification obligations in strategic transactions, such as its "
        r"assumption of certain indemnification obligations in its acquisition of (?:"
        + "|".join(re.escape(subject) for subject in subjects)
        + r")\."
    )
    director_scope = (
        r"In addition, the Company has entered into indemnification agreements with directors "
        r"and certain officers and employees that will require the Company to, among other "
        r"things, indemnify them against certain liabilities that may arise by reason of their "
        r"status or service as directors, officers or employees\."
    )
    borrowing_paragraphs = (
        (r"The Company has a revolving credit facility established by[^\n]+", 0),
        (r"JPMorgan Bank,[^\n]+\(as amended, the “Credit Agreement”\)\.", 0),
        (
            r"The Credit Agreement provides for[^\n]+commitments under the credit facility "
            r"expire on [A-Za-z]+ \d+, \d+\.",
            4,
        ),
        (
            r"Loans under the credit facility bear interest,[^\n]+depending on the Company’s "
            r"total leverage ratio\.",
            0,
        ),
        (r"The credit facility contains customary conditions[^\n]+foreign subsidiaries\.", 0),
        (re.escape(principal.group()), 3),
        (
            r"Deferred financing costs represent costs incurred[^\n]+included in other assets "
            r"in the condensed consolidated balance sheets\.",
            0,
        ),
    )
    for filing in [document, *annuals]:
        note = re.search(
            r"^\d+\. COMMITMENTS AND CONTINGENCIES\n([\s\S]+?)(?=^\d+\. [A-Z])",
            filing.normalized_text,
            re.M,
        )
        if note is None:
            return fail("The required commitments and contingencies note is unavailable.")
        annual_end = filing.normalized_text.find("\nRevolving Credit Facility\n", note.start())
        if filing is not document and not note.start() < annual_end < note.end():
            return fail("The annual legal/indemnity inventory cannot be separated.")
        legal_pattern = requirements["ordinary_legal_risk"][0]
        if filing is not document:
            legal_pattern = legal_pattern.replace(
                "claims arising in the ordinary course of business", "of these other matters"
            )
        for match in re.finditer(r"[^\n]+", filing.normalized_text[note.start() : note.end()]):
            start, end = note.start() + match.start(), note.start() + match.end()
            if filing is not document and start > annual_end:
                break
            line = match.group()
            if re.fullmatch(
                r"\d+\. COMMITMENTS AND CONTINGENCIES|Legal Proceedings|Indemnification "
                r"Agreements|Revolving Credit Facility|Purchase Obligations|Table of Contents|\d+",
                line,
            ):
                continue
            kind = None
            if any(
                re.fullmatch(pattern, line)
                for pattern in (
                    legal_pattern,
                    requirements["ordinary_indemnities"][0],
                    indemnity_scope,
                    director_scope,
                )
            ):
                kind = "ordinary_legal_indemnity_scope_current_assessment_no_recovery_credit"
            elif filing is document and re.fullmatch(
                requirements["ordinary_purchase_commitments"][0], line
            ):
                kind = "ordinary_purchase_costs_retained_in_operating_forecast"
            elif filing is document and any(
                re.fullmatch(pattern, line) and len(_MONEY.findall(line)) == count
                for pattern, count in borrowing_paragraphs
            ):
                kind = "current_borrowing_terms_principal_tied_and_paid_interest_retained"
            if kind is None:
                return fail("An unrecognized commitments/contingencies paragraph remains.")
            full_match = re.compile(re.escape(line)).match(filing.normalized_text, start, end)
            assert full_match is not None
            inventory.append(
                source(
                    full_match,
                    source_document=filing,
                    kind=kind,
                    disposition=(
                        "Current source scope retained; annual ordinary risk is superseded "
                        "by the current assessment, never a proved-zero cash maximum."
                    ),
                )
            )
    service_total = sum((Decimal(item["reserve_amount"]) for item in services), Decimal("0"))
    result.update(
        status="assumed_reserve",
        reserve_amount=str(reserve + service_total + tax),
        overlap_endpoint_amount=str(reserve + service_total),
        liability_reserve_amount=str(reserve),
        service_reserve_amount=str(service_total),
        uncertain_tax_incremental_reserve_amount=str(tax),
        obligations=holdbacks + services,
        inventory=inventory,
        assumption_label=(
            "Immediate deduction of all AP/other-LT balances plus full published "
            "service payments and fully incremental uncertain-tax exposure; possible "
            "overlap is deliberately conservative, not a contractual cash maximum."
        ),
        required_model_policy="fixed_stress_operating_cash_no_cost_addbacks_or_repatriation_benefit",
    )
    return result


def resolve_cash_obligations(
    screen: dict[str, Any],
    documents: dict[str, Document],
    period_end: date | None,
    *,
    currency: str | None,
    capital_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve only an explicit, dated aggregate remaining cash obligation inventory.

    This deliberately does not extrapolate a purchase price or a fair value into a maximum
    payout. Every retained occurrence must belong to the bounded inventory. Incidence must
    explicitly place the liability outside debt and payments outside operating cash flow.
    """
    result: dict[str, Any] = {
        "schema_version": CONTRACT,
        "status": "blocked",
        "unit": "USD",
        "period_end": period_end.isoformat() if period_end else None,
        "manifest_hash": screen.get("manifest_hash"),
        "issuer_cik": screen.get("issuer_cik"),
        "obligations": [],
        "blockers": [],
    }
    dividend_events = (
        (capital_metrics or {}).get("current_capital_reconciliation", {}).get("events", [])
    )
    reserved_dividends = [
        {
            key: event[key]
            for key in ("event_id", "reserve_amount", "declaration_date", "effective_date")
        }
        for event in dividend_events
        if event.get("type") == "declared_common_dividend"
    ]
    if reserved_dividends:
        result["capital_reserved_dividends"] = reserved_dividends
        result["dividend_incidence"] = (
            "Already reserved once in capital cash; no separate dividend add-on. A broad "
            "liability reserve may overlap: retain the no-credit case absent a sourced allocation."
        )
    blockers: list[dict[str, Any]] = result["blockers"]

    def block(code: str, reason: str, category: str = "unsupported_processing") -> None:
        if not any(item["code"] == code for item in blockers):
            blockers.append(
                {"code": code, "category": category, "reason": reason, "gap": CLAIMS_GAP}
            )

    if currency != "USD":
        block(
            "unsupported_claim_currency",
            "Claim currency is not corroborated by current USD filing metrics.",
            "source_evidence",
        )
    if period_end is None:
        block(
            "missing_claim_period",
            "The source balance-sheet period is unavailable.",
            "source_evidence",
        )
    if screen.get("coverage_status") != "complete":
        block(
            "incomplete_filing_coverage",
            "The issuer filing interval is incomplete or stale.",
            "source_evidence",
        )
    if screen.get("claim_match_overflow"):
        block("claim_scan_overflow", "The complete claim inventory exceeds the bounded parser.")
    matches = screen.get("matching_claim_documents", [])
    if not isinstance(matches, list):
        block(
            "invalid_claim_inventory",
            "The source claim inventory is unavailable.",
            "source_evidence",
        )
        return result
    if not blockers and period_end is not None and capital_metrics is not None:
        reserve = _liability_reserve(screen, documents, period_end, capital_metrics)
        if reserve is not None:
            return result | reserve

    def source_line(item: dict[str, Any]) -> str | None:
        document = documents.get(str(item.get("document_id")))
        start, end = item.get("evidence_start"), item.get("evidence_end")
        if (
            document is None
            or not isinstance(start, int)
            or not isinstance(end, int)
            or not 0 <= start < end <= len(document.normalized_text)
        ):
            return None
        return _line(document.normalized_text, start, end)[2]

    associated = [
        item
        for item in matches
        if isinstance(item, dict)
        and str(item.get("form", "")).upper().removesuffix("/A") in ASSOCIATED_CLAIM_FORMS
    ]
    issuer_lines: dict[str, dict[str, Any]] = {}
    for item in matches:
        if (
            isinstance(item, dict)
            and str(item.get("form", "")).upper().removesuffix("/A")
            in {"10-K", "10-Q", "10-KT", "10-QT", "20-F", "40-F"}
            and (line := source_line(item)) is not None
        ):
            issuer_lines.setdefault(line, item)
    corroborated_lines: set[str] = set()
    for item in associated:
        line = source_line(item)
        if line is None or line not in issuer_lines:
            block(
                "filing_claim_attribution_unresolved",
                "These filings can describe another company's obligations; issuer attribution "
                "requires corroborating issuer evidence before quantifying claims or merger terms.",
                "source_evidence",
            )
            return result
        corroborated_lines.add(line)
        result.setdefault("corroborated_associated_claims", []).append(
            {
                "associated_document_id": item.get("document_id"),
                "issuer_document_id": issuer_lines[line].get("document_id"),
                "issuer_accession": issuer_lines[line].get("accession"),
                "evidence_text": line,
            }
        )
    # The screen already authenticated the complete issuer manifest. An exact matching
    # periodic disclosure supplies ownership; the associated duplicate adds no cash claim.
    matches = [
        item
        for item in matches
        if not isinstance(item, dict)
        or (
            str(item.get("form", "")).upper().removesuffix("/A") not in ASSOCIATED_CLAIM_FORMS
            and (
                (line := source_line(item)) not in corroborated_lines or item is issuer_lines[line]
            )
        )
    ]
    # Cash-merger terms are an ownership constraint even if a capex/claim waiver exists.
    for document_id in {str(item.get("document_id")) for item in matches if isinstance(item, dict)}:
        document = documents.get(document_id)
        if document is None:
            block(
                "missing_claim_document",
                "The primary claim document is unavailable.",
                "source_evidence",
            )
            continue
        for match in _CASH_MERGER.finditer(document.normalized_text):
            left, right, line = _line(document.normalized_text, *match.span())
            result["transaction"] = {
                "kind": "cash_merger",
                "document_id": document_id,
                "evidence_start": left,
                "evidence_end": right,
                "evidence_text": line,
            }
            block(
                "cash_merger_requires_transaction_underwriting",
                "Cash-merger consideration requires closing, timing and failure-risk underwriting; "
                "a standalone cash-flow target cannot be used.",
            )
    if period_end is None or currency != "USD":
        return result
    seen: set[tuple[str, int, int]] = set()
    for occurrence in matches:
        if not isinstance(occurrence, dict):
            block("invalid_claim_inventory", "A claim occurrence is malformed.", "source_evidence")
            continue
        document_id = str(occurrence.get("document_id"))
        document = documents.get(document_id)
        if document is None:
            continue
        start, end = occurrence.get("evidence_start"), occurrence.get("evidence_end")
        if (
            not isinstance(start, int)
            or not isinstance(end, int)
            or not 0 <= start < end <= len(document.normalized_text)
        ):
            block(
                "invalid_claim_span",
                "A claim has no reproducible source location.",
                "source_evidence",
            )
            continue
        left, right, line = _line(document.normalized_text, start, end)
        key = (document_id, left, right)
        if key in seen:
            continue
        seen.add(key)
        disclosed = _acquisition_components(line, period_end)
        if disclosed is not None:
            result.setdefault("quantified_claims", []).append(
                disclosed
                | {
                    "document_id": document_id,
                    "accession": occurrence.get("accession"),
                    "document_sha256": document.sha256,
                    "source_url": document.canonical_url,
                    "evidence_start": left,
                    "evidence_end": right,
                    "evidence_text": line,
                }
            )
            block(
                "acquisition_closing_adjustment_and_incidence_unresolved",
                "Disclosed fixed and contingent consideration exclude unquantified closing "
                "adjustments; issuer attribution, settlement and current cash/liability "
                "incidence remain unresolved. No all-in remaining claim bound is established.",
                "source_evidence",
            )
            continue
        partial = _installment_bounds(line, period_end)
        if partial is not None:
            result.setdefault("quantified_claims", []).append(
                partial
                | {
                    "document_id": document_id,
                    "accession": occurrence.get("accession"),
                    "document_sha256": document.sha256,
                    "source_url": document.canonical_url,
                    "evidence_start": left,
                    "evidence_end": right,
                    "evidence_text": line,
                }
            )
        if partial is not None:
            # Deduct the remaining face installments plus the full earnout maximum at once.
            result["obligations"].append(
                {
                    "kind": f"stated_installments_and_earnout:{len(result['obligations'])}",
                    "lower_bound": partial["remaining_deferred_cash"],
                    "upper_bound": partial["combined_remaining_cash_maximum"],
                    "unit": "USD",
                    "period_end": period_end.isoformat(),
                    "ownership": "issuer_cash_to_former_owners",
                    "balance_sheet_incidence": "unreconciled_assumed_outside_reported_debt",
                    "document_id": document_id,
                    "accession": occurrence.get("accession"),
                    "document_sha256": document.sha256,
                    "source_url": document.canonical_url,
                    "evidence_start": left,
                    "evidence_end": right,
                    "evidence_text": line,
                    "timing_assumption": "immediate_undiscounted_payment_no_tax_benefit",
                }
            )
            continue
        amounts = list(_MONEY.finditer(line))
        dated = re.search(
            r"\bas of\s+"
            + re.escape(period_end.strftime("%B"))
            + rf"\s+0?{period_end.day},?\s+{period_end.year}\b",
            line,
            re.I,
        )
        deferred = bool(
            re.search(r"remaining (?:aggregate )?deferred (?:cash )?consideration", line, re.I)
        )
        contingent = bool(
            re.search(
                r"maximum (?:aggregate )?(?:remaining )?(?:contingent consideration|earn-?out)",
                line,
                re.I,
            )
        )
        ownership = re.search(
            r"\b(?:we|the company)\b.{0,80}\b(?:pay|payable|owe|owes|obligated)\b", line, re.I
        )
        recipient = re.search(
            r"(?:former|selling) (?:shareholders|stockholders|securityholders|owners)", line, re.I
        )
        incidence = re.search(r"(?:recorded|included) in (?:accrued|other) liabilities", line, re.I)
        cash_incidence = re.search(
            r"(?:payments|payment).{0,60}(?:classified|reported).{0,50}financing activities",
            line,
            re.I,
        )
        # Future undiscounted maximum is conservative only if all payments are cash and unnetted.
        unsupported = re.search(
            r"(?:shares in lieu|payable in (?:stock|shares)|net of|offset|"
            r"reimbursement|tax benefit|EUR|CAD|AUD|C\$|A\$|€|£|yen|euros|\bnot\b|"
            r"\bno longer\b|\bstock\b|\bshares\b)",
            line,
            re.I,
        )
        if not (
            dated
            and (deferred or contingent)
            and ownership
            and recipient
            and incidence
            and cash_incidence
            and len(amounts) == 1
            and not unsupported
        ):
            if (
                str(occurrence.get("term", "")).casefold() in _TRANSACTION_TERMS
                and str(occurrence.get("form", "")).upper().removesuffix("/A")
                not in _PERIODIC_CLAIM_FORMS
            ):
                # A deal filed after the balance sheet can reprice the whole equity claim.
                block(
                    "pending_transaction_requires_underwriting",
                    "A merger, acquisition financing or debt commitment filed after the latest "
                    "periodic report needs transaction underwriting before a standalone target.",
                    "source_evidence",
                )
                continue
            # Text amounts are not claim sizes (deal prices, receivables, debt already counted);
            # an untagged leftover takes the fixed haircut and quarter size instead of a hold.
            result.setdefault("untagged_claim_lines", []).append(
                {
                    "term": occurrence.get("term"),
                    "document_id": document_id,
                    "accession": occurrence.get("accession"),
                    "document_sha256": document.sha256,
                    "evidence_start": left,
                    "evidence_end": right,
                    "evidence_text": line,
                }
            )
            continue
        amount = Decimal(amounts[0].group(1).replace(",", "")) * (
            Decimal("1000000")
            if amounts[0].group(2).lower() == "million"
            else Decimal("1000000000")
        )
        if amount <= 0 or amount > Decimal("1000000000000"):
            block(
                "invalid_claim_bound", "The remaining obligation amount is invalid or unsupported."
            )
            continue
        result["obligations"].append(
            {
                "kind": "deferred_consideration" if deferred else "contingent_consideration",
                "lower_bound": str(amount if deferred else Decimal("0")),
                "upper_bound": str(amount),
                "unit": "USD",
                "period_end": period_end.isoformat(),
                "ownership": "issuer_cash_to_former_owners",
                "balance_sheet_incidence": "other_liabilities",
                "cash_flow_incidence": "financing",
                "document_id": document_id,
                "accession": occurrence.get("accession"),
                "document_sha256": document.sha256,
                "source_url": document.canonical_url,
                "evidence_start": left,
                "evidence_end": right,
                "evidence_text": line,
                "timing_assumption": "immediate_undiscounted_payment_no_tax_benefit",
            }
        )
    tags = screen.get("tagged_senior_claims")
    periodic = documents.get(str(screen.get("periodic_document_id")))
    if isinstance(tags, dict) and periodic is not None:
        result["obligations"].extend(
            tagged_claim_obligations(tags, period_end.isoformat(), periodic)
        )
    if result.get("untagged_claim_lines"):
        result["untagged_claim_haircut"] = str(UNTAGGED_CLAIM_HAIRCUT)
    obligation_kinds = [item["kind"] for item in result["obligations"]]
    if len(set(obligation_kinds)) != len(obligation_kinds):
        block(
            "overlapping_claim_inventory",
            "Repeated obligation categories require deduplication across filings.",
        )
    if not blockers:
        result["status"] = (
            "bounded" if result["obligations"] or result.get("untagged_claim_lines") else "clear"
        )
        result["lower_bound"] = str(
            sum((Decimal(item["lower_bound"]) for item in result["obligations"]), Decimal("0"))
        )
        result["upper_bound"] = str(
            sum((Decimal(item["upper_bound"]) for item in result["obligations"]), Decimal("0"))
        )
    return result


def convertible_conversion_blockers(
    resolution: dict[str, Any] | None,
    *,
    base_value_per_share: Decimal | None,
    current_price: Decimal | None,
) -> list[dict[str, Any]]:
    """Hold a target whose price path could convert debt dismissed as already in debt.

    The claims screen dismisses convertible-note mentions only because the principal is
    already deducted. If-converted shares are not in the share basis, so the current price
    and the base value per share must both stay below the lowest stated conversion price.
    """
    bounds = (resolution or {}).get("convertible_conversion_bounds")
    if not bounds:
        return []
    try:
        lowest = min(Decimal(str(item["conversion_price"])) for item in bounds)
    except (ArithmeticError, KeyError, TypeError, ValueError):
        lowest = None
    if (
        lowest is not None
        and lowest > 0
        and current_price is not None
        and base_value_per_share is not None
        and current_price < lowest
        and base_value_per_share < lowest
    ):
        return []
    return [
        {
            "code": "convertible_conversion_not_out_of_the_money",
            "gap": CLAIMS_GAP,
            "category": "financial_eligibility",
            "reason": (
                "Convertible debt is deducted at principal, but its if-converted shares are "
                "not in the share basis; the current price and the base value per share "
                f"must both be below the lowest stated conversion price ({lowest})."
            ),
        }
    ]


def claims_evidence_matches_inputs(
    item: EvidenceItem,
    fundamentals: FundamentalSnapshot | None,
    capital: CapitalStructureSnapshot | None,
) -> bool:
    provenance = item.provenance or {}
    return (
        fundamentals is not None
        and capital is not None
        and provenance.get("fundamental_snapshot_id") == str(fundamentals.id)
        and provenance.get("capital_structure_snapshot_id") == str(capital.id)
    )


def _declared_capital_reconciliation_hold(
    session: Session,
    fundamentals: FundamentalSnapshot,
    capital: CapitalStructureSnapshot,
) -> bool:
    """Classify a source-bound refusal without granting financial authority."""
    from datetime import datetime

    from sqlalchemy import select

    from quant_research.clock import aware_datetime
    from quant_research.db.models import Security
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.processing.companyfacts.capital import CURRENT_CAPITAL_CONTRACT
    from quant_research.services.fundamentals import capital_inputs_are_compatible
    from quant_research.services.sec_evidence_resolution import (
        authenticated_current_capital_documents,
    )

    metrics = fundamentals.metrics
    ledger = metrics.get("current_capital_reconciliation")
    keys = {"cash", "current_shares", "debt_total"}
    if (
        fundamentals.calculation_version != COMPANYFACTS_CALCULATION_VERSION
        or not isinstance(ledger, dict)
        or ledger.get("contract") != CURRENT_CAPITAL_CONTRACT
        or ledger.get("status") != "reconciliation_required"
        or ledger.get("reason") != "completed_capital_transaction_terms_unreconciled"
        or not isinstance(ledger.get("unresolved"), list)
        or not ledger["unresolved"]
        or not all(isinstance(item, str) and item.strip() for item in ledger["unresolved"])
        or not isinstance(ledger.get("component_status"), dict)
        or set(ledger["component_status"]) != keys
        or not all(
            isinstance(status, str) and status in {"supported", "reconciliation_required"}
            for status in ledger["component_status"].values()
        )
        or "reconciliation_required" not in ledger["component_status"].values()
        or not isinstance(ledger.get("anchors"), dict)
        or not isinstance(ledger.get("source_inventory"), list)
        or not ledger["source_inventory"]
    ):
        return False
    security = session.get(Security, fundamentals.security_id)
    if security is None or not security.cik or ledger.get("issuer_cik") != security.cik.zfill(10):
        return False
    cutoff = aware_datetime(fundamentals.as_of)
    if cutoff > utc_now():
        return False
    fields = {
        "value",
        "end",
        "unit",
        "currency",
        "accession",
        "concept",
        "metric_id",
        "class_share_reconciliation",
    }
    try:
        for key in keys:
            anchor = metrics[key]
            value = Decimal(str(anchor["value"]))
            if (
                not value.is_finite()
                or value < 0
                or (key == "current_shares" and value == 0)
                or anchor.get("unit") != ("shares" if key == "current_shares" else "currency")
                or (key != "current_shares" and anchor.get("currency") != "USD")
                or not all(
                    isinstance(anchor.get(field), str) and anchor[field].strip()
                    for field in ("concept", "metric_id")
                )
                or date.fromisoformat(anchor["end"]) > cutoff.date()
                or re.fullmatch(r"\d{10}-\d{2}-\d{6}", anchor["accession"]) is None
                or ledger["anchors"].get(key) != {k: v for k, v in anchor.items() if k in fields}
            ):
                return False
        manifest = metrics["sec_filing_evidence_manifest"]
        if not isinstance(manifest.get("manifest_hash"), str):
            return False
        from quant_research.services.sec_filing_evidence import filing_source_document_ids

        ids = filing_source_document_ids(metrics)
        documents = {
            str(document.id): document
            for document in session.scalars(select(Document).where(Document.id.in_(ids)))
        }
        sources = authenticated_current_capital_documents(
            fundamentals, documents, security.cik, cutoff
        )
        for accession, document in sources.items():
            entry = next(item for item in manifest["documents"] if item["accession"] == accession)
            public = datetime.fromisoformat(entry.get("public_available_at", entry["accepted_at"]))
            if not (
                public
                == aware_datetime(document.published_at)
                <= aware_datetime(document.first_seen_at)
                <= aware_datetime(document.retrieved_at)
                <= cutoff
            ):
                return False
        expected = [
            {
                "contract": "sec-primary-financial-presentation.v1",
                "accession": accession,
                "source_url": document.canonical_url,
                "accepted_at": aware_datetime(document.published_at).isoformat(),
                "raw_sha256": document.sha256,
            }
            for accession, document in sorted(sources.items())
        ]
        return ledger["source_inventory"] == expected and not capital_inputs_are_compatible(
            capital, fundamentals
        )
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return False


def candidate_claims_resolution(
    session: Session,
    candidate: Candidate,
    *,
    fundamental_snapshot: FundamentalSnapshot | None = None,
    capital_structure: CapitalStructureSnapshot | None = None,
    object_store: Any = None,
) -> dict[str, Any] | None:
    """Re-authenticate the scan's persisted sources; never trust discovery metadata alone."""
    from datetime import datetime

    from sqlalchemy import select

    from quant_research.db.models import (
        FeatureSnapshot,
        Security,
    )
    from quant_research.domain.enums import DetectorType
    from quant_research.services.coverage_authentication import claims_coverage_screen
    from quant_research.services.research_errors import ResearchReadinessError
    from quant_research.services.reverse_expectations_scan import (
        REVERSE_EXPECTATIONS_CALCULATION_VERSION,
    )

    evidence = list(
        session.scalars(
            select(EvidenceItem).where(
                EvidenceItem.candidate_id == candidate.id,
                EvidenceItem.status == "active",
                EvidenceItem.evidence_type == "common_equity_bridge",
            )
        )
    )
    if not evidence:
        return None  # Old candidates retain the original gate; no invented bridge.
    if (fundamental_snapshot is None) != (capital_structure is None):
        raise ValueError("claim resolution requires both financial and capital snapshot inputs")
    if fundamental_snapshot is None:
        as_of = utc_now()
        fundamental_snapshot = session.scalar(
            select(FundamentalSnapshot)
            .where(
                FundamentalSnapshot.security_id == candidate.security_id,
                FundamentalSnapshot.as_of <= as_of,
            )
            .order_by(FundamentalSnapshot.as_of.desc())
            .limit(1)
        )
        capital_structure = session.scalar(
            select(CapitalStructureSnapshot)
            .where(
                CapitalStructureSnapshot.security_id == candidate.security_id,
                CapitalStructureSnapshot.as_of <= as_of,
            )
            .order_by(CapitalStructureSnapshot.as_of.desc())
            .limit(1)
        )
    if (
        fundamental_snapshot is None
        or capital_structure is None
        or fundamental_snapshot.security_id != candidate.security_id
        or capital_structure.security_id != candidate.security_id
    ):
        raise ValueError("claim resolution has no matching issuer financial and capital inputs")
    evidence = [
        item
        for item in evidence
        if claims_evidence_matches_inputs(item, fundamental_snapshot, capital_structure)
    ]
    if not evidence:
        if _declared_capital_reconciliation_hold(session, fundamental_snapshot, capital_structure):
            raise ResearchReadinessError(
                "current_capital_reconciliation_required: "
                "completed_capital_transaction_terms_unreconciled"
            )
        raise ValueError("claim resolution is stale for the selected financial and capital inputs")
    # Ambiguous parallel authoritative bridges require refresh, not arbitrary selection.
    if len(evidence) != 1:
        raise ValueError("candidate has ambiguous common-equity evidence")
    provenance = evidence[0].provenance or {}
    screen = provenance.get("common_equity_claims_screen")
    if not isinstance(screen, dict) or not isinstance(screen.get("obligation_resolution"), dict):
        return None
    fundamentals = fundamental_snapshot
    security = session.get(Security, candidate.security_id)
    if fundamentals is None or security is None or fundamentals.security_id != security.id:
        raise ValueError("claim resolution has no matching issuer fundamentals")
    from quant_research.services.sec_filing_evidence import filing_source_document_ids

    ids = filing_source_document_ids(fundamentals.metrics)
    documents = {
        str(document.id): document
        for document in session.scalars(select(Document).where(Document.id.in_(ids)))
    }
    stored_resolution = screen["obligation_resolution"]
    if "coverage_observation" in screen:
        from quant_research.services.filing_coverage import filing_coverage_observation

        if not isinstance(screen["coverage_observation"], dict):
            raise ValueError("malformed common-equity coverage observation")
        filing_coverage_observation(
            fundamentals,
            datetime.fromisoformat(screen["scan_as_of"]),
            receipt=screen["coverage_observation"],
            current=False,
        )
    model = None
    if stored_resolution.get("valuation_basis") == "parent_common_earnings":
        from quant_research.services.sec_evidence_resolution import (
            authenticated_parent_earnings_model,
        )

        model = authenticated_parent_earnings_model(
            fundamentals,
            documents,
            security.cik or "",
            datetime.fromisoformat(screen["scan_as_of"]),
            object_store=object_store,
        )
    from quant_research.services.filing_coverage import CoverageFreshness

    # Reproduce under the rule the screen recorded; rows written before the record used the
    # approval bound. An unknown rule raises ValueError and fails closed.
    freshness = screen.get("coverage_freshness")
    reproduced, _ = claims_coverage_screen(
        security,
        fundamentals,
        datetime.fromisoformat(screen["scan_as_of"]),
        documents,
        parent_earnings=model,
        coverage_observation=screen.get("coverage_observation"),
        use_current_coverage=False,
        coverage_rule=CoverageFreshness(
            str(freshness.get("rule")) if isinstance(freshness, dict) else "approval"
        ),
    )
    resolution = reproduced["obligation_resolution"]
    assert isinstance(resolution, dict)
    if (
        stored_resolution.get("schema_version")
        in {"sec-cash-obligation-bounds.v1", "sec-cash-obligation-bounds.v2"}
        and resolution.get("schema_version") == "sec-cash-obligation-bounds.v3"
    ):
        stored_resolution = stored_resolution | {"schema_version": resolution["schema_version"]}
    if resolution != stored_resolution:
        feature = session.get(FeatureSnapshot, candidate.feature_snapshot_id)
        generation = (
            re.fullmatch(r"reverse-expectations\.v([1-9][0-9]*)", feature.calculation_version)
            if feature is not None
            else None
        )
        if (
            reproduced["coverage_status"] == "complete"
            and feature is not None
            and feature.security_id == candidate.security_id
            and candidate.detector_type == DetectorType.REVERSE_EXPECTATIONS
            and generation is not None
            and int(generation[1]) < int(REVERSE_EXPECTATIONS_CALCULATION_VERSION.rsplit("v", 1)[1])
        ):
            raise ResearchReadinessError(
                "requires_detector_refresh: authenticated claim resolution must be regenerated "
                "by the current detector"
            )
        raise ValueError("claim resolution does not reproduce from authenticated filing evidence")
    authenticate_reserve_originals(
        resolution,
        documents,
        object_store=object_store,
        cutoff=datetime.fromisoformat(screen["scan_as_of"]),
    )
    return resolution


def verified_claims_adjustment(
    session: Any,
    candidate: Any,
    assumptions: dict[str, Any],
    capital_structure: CapitalStructureSnapshot | None,
    *,
    fundamental_snapshot: FundamentalSnapshot | None = None,
    object_store: Any = None,
) -> Decimal:
    """Publication boundary for additional senior claims, defaulting to no override."""
    from sqlalchemy import select

    if fundamental_snapshot is None and capital_structure is not None:
        fundamental_snapshot = session.scalar(
            select(FundamentalSnapshot)
            .where(
                FundamentalSnapshot.security_id == candidate.security_id,
                FundamentalSnapshot.as_of <= utc_now(),
            )
            .order_by(FundamentalSnapshot.as_of.desc())
            .limit(1)
        )
    resolution = candidate_claims_resolution(
        session,
        candidate,
        fundamental_snapshot=fundamental_snapshot,
        capital_structure=capital_structure,
        object_store=object_store,
    )
    if (
        resolution is not None
        and resolution.get("convertible_conversion_bounds")
        and assumptions.get("valuation_role") == "underwritten_target"
    ):
        # Every target path, not only the automatic underwriter, keeps the dilution bound.
        from quant_research.db.models import Security
        from quant_research.domain.financials import TargetPriceContract
        from quant_research.processing.valuation import per_share_value
        from quant_research.services.research_errors import ResearchReadinessError

        security = session.get(Security, candidate.security_id)
        try:
            target = TargetPriceContract.model_validate(assumptions.get("valuation_contract"))
            base_value_per_share: Decimal | None = per_share_value(
                target.base_equity_value.value, target.scenario.share_schedule.projected_shares
            )
        except (ArithmeticError, TypeError, ValueError):
            base_value_per_share = None
        if convertible_conversion_blockers(
            resolution,
            base_value_per_share=base_value_per_share,
            current_price=security.last_price if security is not None else None,
        ):
            raise ResearchReadinessError("convertible_conversion_not_out_of_the_money")
    if resolution is not None and resolution.get("valuation_basis") == "parent_common_earnings":
        from hashlib import sha256

        from quant_research.domain.financials import TargetPriceContract

        raw_contract = assumptions.get("valuation_contract")
        if raw_contract is not None:
            contract = TargetPriceContract.model_validate(raw_contract)
            model = contract.scenario.parent_earnings_capitalization
            if (
                model is None
                or sha256((model.source_proof.location or "").encode()).hexdigest()
                != (resolution["earnings_model_source_hash"])
            ):
                raise ValueError(
                    "earnings-scoped claim resolution requires its authenticated model"
                )
    supplied = assumptions.get("common_equity_claims_resolution")
    if supplied is None:
        if resolution is not None and resolution.get("status") == "assumed_reserve":
            raise ValueError("the authenticated liability reserve is missing from the target")
        return Decimal("0")
    if (
        resolution != supplied
        or not isinstance(resolution, dict)
        or resolution.get("status") not in {"bounded", "assumed_reserve"}
    ):
        raise ValueError("additional claims require an authenticated source resolution")
    if capital_structure is None or capital_structure.other_senior_claims != 0:
        raise ValueError("additional claims overlap an unreconciled existing senior-claims balance")
    if resolution.get("status") == "assumed_reserve":
        import json

        from quant_research.domain.financials import (
            MetricStatus,
            TargetPriceContract,
            ValuationMethod,
            ValuationTarget,
        )

        contract = TargetPriceContract.model_validate(assumptions.get("valuation_contract"))
        scenario = contract.scenario
        senior_claims = scenario.capital_structure.other_senior_claims
        sensitivities = [
            item
            for item in assumptions.get("decision_sensitivities", [])
            if isinstance(item, dict) and item.get("gap") == CLAIMS_GAP
        ]
        shares = scenario.share_schedule.projected_shares.value
        spread = claims_adjustment(resolution) - Decimal(resolution["overlap_endpoint_amount"])
        expected_points = {
            "base_value_per_share": contract.base_equity_value.value / shares,
            "downside_value_per_share": contract.downside_equity_value.value / shares,
            "overlap_endpoint_base_value_per_share": (contract.base_equity_value.value + spread)
            / shares,
            "overlap_endpoint_downside_value_per_share": (
                contract.downside_equity_value.value + spread
            )
            / shares,
        }
        if (
            len(sensitivities) != 1
            or sensitivities[0].get("source_resolution") != resolution
            or sensitivities[0].get("status") != "assumed_reserve"
            or any(
                Decimal(str(sensitivities[0].get(key))) != value
                for key, value in expected_points.items()
            )
        ):
            raise ValueError(
                "reserve sensitivity does not reproduce the target and overlap endpoints"
            )
        bridges = json.loads(scenario.source_assumption_snapshot.get("cash_flow_bridges", "[]"))
        if not bridges or any(
            Decimal(str(adjustment["amount"])) > 0
            and adjustment["adjustment_id"] != "add-back-after-tax-interest"
            for bridge in bridges
            for adjustment in bridge["adjustments"]
        ):
            raise ValueError("reserve requires operating costs retained in its cash forecast")
        if (
            scenario.method != ValuationMethod.BASE_DOWNSIDE_SCENARIO
            or scenario.target != ValuationTarget.ENTERPRISE_VALUE
            or contract.dcf_calculation_lineage is not None
            or scenario.source_assumption_snapshot.get("claims_reserve_policy")
            != resolution["required_model_policy"]
            or scenario.source_assumption_snapshot.get("common_equity_claims_resolution")
            != json.dumps(resolution, sort_keys=True)
            or senior_claims is None
            or senior_claims.status != MetricStatus.ASSUMED
            or senior_claims.value != claims_adjustment(resolution)
            or capital_structure.debt != Decimal(resolution["capital_source"]["reported_debt"])
        ):
            raise ValueError(
                "assumed claim reserve requires its reproduced fixed-stress model and capital basis"
            )
    return claims_adjustment(resolution)


def persist_claims_evidence(
    session: Session,
    candidate: Candidate,
    fundamentals: Any,
    capital: CapitalStructureSnapshot,
    screen: dict[str, Any],
) -> None:
    """Append one immutable claims authority for each exact financial/capital revision."""
    from sqlalchemy import select

    from quant_research.domain.enums import EvidenceRole
    from quant_research.services.research_intents import lock_candidate

    if (
        fundamentals.security_id != candidate.security_id
        or capital.security_id != candidate.security_id
    ):
        raise ValueError("claim evidence inputs do not match the candidate issuer")
    provenance = {
        "fundamental_snapshot_id": str(fundamentals.id),
        "capital_structure_snapshot_id": str(capital.id),
        "common_equity_claims_screen": screen,
    }
    lock_candidate(session, candidate.id)
    existing = list(
        session.scalars(
            select(EvidenceItem).where(
                EvidenceItem.candidate_id == candidate.id,
                EvidenceItem.status == "active",
                EvidenceItem.evidence_type == "common_equity_bridge",
            )
        )
    )
    existing = [
        item for item in existing if claims_evidence_matches_inputs(item, fundamentals, capital)
    ]
    if len(existing) > 1:
        raise ValueError("candidate has ambiguous common-equity evidence")
    from quant_research.services.filing_coverage import filing_coverage_observation

    prior_screen = existing[0].provenance.get("common_equity_claims_screen") if existing else None
    for receipt_screen in (prior_screen, screen):
        if isinstance(receipt_screen, dict) and "coverage_observation" in receipt_screen:
            if not isinstance(receipt_screen["coverage_observation"], dict):
                raise ValueError("malformed common-equity coverage observation")
            filing_coverage_observation(
                fundamentals,
                datetime.fromisoformat(receipt_screen["scan_as_of"]),
                receipt=receipt_screen["coverage_observation"],
                current=False,
            )
    if existing:
        # A later retry is not a source revision. Preserve the original proof clock.
        previous = existing[0].provenance
        observation_fields = {"scan_as_of", "coverage_observation", "coverage_freshness"}
        if (
            isinstance(prior_screen, dict)
            and previous == provenance | {"common_equity_claims_screen": prior_screen}
            and {key: value for key, value in prior_screen.items() if key not in observation_fields}
            == {key: value for key, value in screen.items() if key not in observation_fields}
        ):
            return
        raise ValueError("contradictory common-equity evidence for the same financial inputs")
    resolution = screen["obligation_resolution"]
    session.add(
        EvidenceItem(
            candidate_id=candidate.id,
            document_id=UUID(screen["periodic_document_id"]),
            role=EvidenceRole.CORE,
            evidence_type="common_equity_bridge",
            statement=resolution.get(
                "assumption_label", "Source-authenticated additional cash claims"
            ),
            confidence=0.95,
            status="active",
            provenance=provenance,
        )
    )
    session.flush()
