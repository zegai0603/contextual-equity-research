"""Classified cash statements and nonrecurring operating receipts."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any

from bs4 import BeautifulSoup

from quant_research.adapters.sec import sec_submission_header
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.facts import (
    _candidate_facts,
    _fact_payload,
    _latest_point_in_time,
)
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    inline_primary_values,
    parse_primary,
    primary_contexts_and_units,
    primary_proof,
)


def _classified_current_cash_statement(
    soup: BeautifulSoup, period: dict[str, Any], issuer: str, companyfacts: dict[str, Any]
) -> dict[str, Any] | None:
    """Prove the displayed indirect statement, including every nonoperating cash row."""

    contexts, units = primary_contexts_and_units(soup)
    duration_contexts = {
        str(context.get("id") or "")
        for context in soup.find_all("xbrli:context")
        if (start := context.find("xbrli:startdate")) is not None
        and (end := context.find("xbrli:enddate")) is not None
        and start.get_text() == period["start"]
        and end.get_text() == period["end"]
        and contexts.get(str(context.get("id") or "")) == ("", issuer, True)
    }
    for context_id in duration_contexts:
        contexts[context_id] = (period["end"], issuer, True)
    tables = [
        table
        for table in soup.find_all("table")
        if table.find("table") is None
        and table.find(
            "ix:nonfraction",
            attrs={"name": f"us-gaap:{period['concept']}", "contextref": duration_contexts},
        )
        and "Cash flows from financing activities" in table.get_text(" ", strip=True)
    ]
    if len(tables) != 1:
        return None
    table = tables[0]
    ocf_items = table.find_all(
        "ix:nonfraction",
        attrs={"name": f"us-gaap:{period['concept']}", "contextref": duration_contexts},
    )
    if len(ocf_items) != 1:
        return None
    ocf_item = ocf_items[0]
    ocf_cell = ocf_item.find_parent("td")
    if ocf_cell is None or (ocf_row := ocf_cell.find_parent("tr")) is None:
        return None
    cells = ocf_row.find_all("td", recursive=False)
    column = next(index for index, cell in enumerate(cells) if cell is ocf_cell)
    try:
        source_scale = int(str(ocf_item.get("scale") or "0"))
        scale = Decimal(10) ** source_scale
    except (ValueError, InvalidOperation):
        return None
    # Caption and concept together classify the current displayed row. Unknown
    # rows, even a zero residual, cannot certify exhaustive cash incidence.
    rows = {
        "net income": ("operating", "NetIncomeLoss"),
        "depreciation and amortization": ("operating", "DepreciationAndAmortization"),
        "loss on disposal of fixed assets": ("operating", "GainLossOnSaleOfPropertyPlantEquipment"),
        "non-cash operating lease costs": ("operating", "IncreaseDecreaseInOperatingLeaseAsset"),
        "equity loss in unconsolidated affiliates": ("operating", "VentureCapitalGainsLossesNet"),
        "share-based compensation": ("operating", "ShareBasedCompensation"),
        "deferred financing charges and debt discount amortization": (
            "operating",
            "AmortizationOfFinancingCostsAndDiscounts",
        ),
        "deferred income taxes": ("operating", "DeferredIncomeTaxExpenseBenefit"),
        "accounts receivable, net": ("operating", "IncreaseDecreaseInAccountsReceivable"),
        "inventories": ("operating", "IncreaseDecreaseInInventories"),
        "income taxes, net": ("operating", "IncreaseDecreaseInIncomeTaxes"),
        "prepaid expenses and other current assets": (
            "operating",
            "IncreaseDecreaseInPrepaidDeferredExpenseAndOtherAssets",
        ),
        "other assets, net": ("operating", "IncreaseDecreaseInOtherNoncurrentAssets"),
        "customer refund liabilities": ("operating", "IncreaseDecreaseInRefundLiability"),
        "operating lease liabilities": ("operating", "IncreaseDecreaseInOperatingLeaseLiability"),
        "accounts payable, accrued expenses and other liabilities": (
            "operating",
            "IncreaseDecreaseInAccountsPayableAndAccruedLiabilities",
        ),
        "operating lease assets initial direct costs": (
            "investing",
            "PaymentsForProceedsFromOtherInvestingActivities",
        ),
        "investment in equity interest of private company": (
            "investing",
            "PaymentsToAcquireOtherInvestments",
        ),
        "capital expenditures": ("investing", "PaymentsToAcquireProductiveAssets"),
        "repayment of borrowings - foreign facilities": (
            "financing",
            "RepaymentsOfCommercialPaper",
        ),
        "proceeds from borrowings - foreign facilities": (
            "financing",
            "ProceedsFromIssuanceOfCommercialPaper",
        ),
        "dividends paid on common stock": ("financing", "PaymentsOfDividendsCommonStock"),
        "purchase of treasury shares": ("financing", "PaymentsForRepurchaseOfCommonStock"),
        "taxes paid for net share settlements": (
            "financing",
            "PaymentsRelatedToTaxWithholdingForShareBasedCompensation",
        ),
        "net cash provided by operating activities": ("operating_total", period["concept"]),
        "net cash used in investing activities": (
            "investing_total",
            "NetCashProvidedByUsedInInvestingActivities",
        ),
        "net cash used in financing activities": (
            "financing_total",
            "NetCashProvidedByUsedInFinancingActivities",
        ),
        "foreign currency translation adjustments": (
            "fx",
            "EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations",
        ),
        "net increase in cash and cash equivalents": (
            "increase",
            "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsPeriodIncreaseDecreaseIncludingExchangeRateEffect",
        ),
        "cash and cash equivalents at beginning of period": (
            "beginning",
            "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        ),
        "cash and cash equivalents at end of period": (
            "ending",
            "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        ),
    }
    headings = {
        "cash flows from operating activities": "operating",
        "cash flows from investing activities": "investing",
        "cash flows from financing activities": "financing",
    }
    subtitles = {
        "adjustments to reconcile net income to net cash provided by operating activities:",
        "changes in operating assets and liabilities:",
    }
    classified: dict[str, dict[str, Any]] = {}
    section = ""
    for row in table.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if not cells:
            continue
        label = " ".join(cells[0].get_text(" ", strip=True).replace("\u200b", "").split()).lower()
        if not label:
            continue
        if label in headings:
            if section.endswith("_total") or not section:
                section = headings[label]
                continue
            return None
        if not section:
            continue
        if label == "supplemental disclosures of cash flow information":
            break
        if label in subtitles and section == "operating":
            continue
        if label not in rows or label in classified or len(cells) <= column:
            return None
        classification, concept = rows[label]
        if classification in {"operating", "investing", "financing"} and section != classification:
            return None
        cell = cells[column]
        inline = cell.find_all("ix:nonfraction")
        displayed = re.sub(r"[\s,$\u200b]", "", cell.get_text(" ", strip=True))
        if (
            not inline
            and displayed in {"—", "–", "-", "0"}
            and classification in {"investing", "financing"}
        ):
            value = Decimal(0)
            context_id = str(ocf_item.get("contextref"))
        elif len(inline) == 1:
            item = inline[0]
            context_id = str(item.get("contextref") or "")
            expected_end = (
                (date.fromisoformat(period["start"]) - timedelta(days=1)).isoformat()
                if classification == "beginning"
                else period["end"]
            )
            context = contexts.get(context_id)
            tagged = inline_primary_values(
                cell,
                period_end=expected_end,
                issuer_cik=issuer,
                contexts=contexts,
                units=units,
                require_aggregate_context=True,
            )
            if (
                str(item.get("name") or "").split(":")[-1] != concept
                or context is None
                or (
                    (context_id in duration_contexts or context[0] != expected_end)
                    if classification in {"beginning", "ending"}
                    else context_id not in duration_contexts
                )
                or str(item.get("scale") or "0") != str(source_scale)
                or len(tagged) != 1
            ):
                return None
            try:
                # Inline signs on working-capital changes encode taxonomy direction,
                # not cash direction; the signed statement cell controls the cash sum.
                value = Decimal(displayed.strip("()")) * scale
                if displayed.startswith("(") and displayed.endswith(")"):
                    value = -value
            except InvalidOperation:
                return None
            if {abs(entry) for entry in next(iter(tagged.values()))} != {abs(value)}:
                return None
            if (
                classification not in {"operating", "investing", "financing"}
                or concept == "NetIncomeLoss"
            ) and next(iter(tagged.values())) != {value}:
                return None
        else:
            return None
        if not value.is_finite():
            return None
        if classification in {"investing", "financing"} and (
            value < 0 if concept.startswith("ProceedsFrom") else value > 0
        ):
            return None
        classified[label] = {
            "label": label,
            "classification": classification,
            "concept": concept,
            "value": str(value),
            "context_id": context_id,
        }
        if classification.endswith("_total"):
            if section != classification.removesuffix("_total"):
                return None
            section = classification
    required = {
        label for label, (category, _) in rows.items() if category not in headings.values()
    } | {"net income", "prepaid expenses and other current assets"}
    if not required <= classified.keys():
        return None
    # An omitted zero line need not exist. A same-filing nonzero fact cannot
    # disappear behind newly crossfooted totals or a changed table presentation.
    for label, (_, concept) in rows.items():
        values = {
            abs(Decimal(str(fact["val"])))
            for fact in _candidate_facts(companyfacts, (concept,))
            if (fact.get("accn"), fact.get("start"), fact.get("end"), fact.get("unit"))
            == (period["accession"], period["start"], period["end"], "USD")
        }
        if values and values != {abs(Decimal(classified.get(label, {}).get("value", "0")))}:
            return None
    totals = {
        entry["classification"]: Decimal(entry["value"])
        for entry in classified.values()
        if entry["classification"] not in headings.values()
    }
    for category in headings.values():
        if (
            sum(
                (
                    Decimal(entry["value"])
                    for entry in classified.values()
                    if entry["classification"] == category
                ),
                Decimal(0),
            )
            != totals[f"{category}_total"]
        ):
            return None
    if (
        totals["operating_total"] != Decimal(str(period["value"]))
        or sum((totals[f"{category}_total"] for category in headings.values()), totals["fx"])
        != totals["increase"]
        or totals["beginning"] + totals["increase"] != totals["ending"]
    ):
        return None
    return {
        "period_start": period["start"],
        "period_end": period["end"],
        "currency": "USD",
        "rows": list(classified.values()),
        "cash_flow_identity": {key: str(value) for key, value in totals.items()},
    }


def _fiscal_tariff_receipt(
    raw: RawDocument,
    soup: BeautifulSoup,
    paragraphs: list[str],
    period: dict[str, Any],
    issuer: str,
    as_of: datetime,
    companyfacts: dict[str, Any],
) -> dict[str, Any] | None:
    """Reconcile separately received principal/interest using explicit fiscal scope."""

    money = r"\$\s*([\d,]+(?:\.\d+)?)\s+(million|billion)"

    def amount(match: re.Match[str], group: int = 1) -> Decimal:
        return Decimal(match[group].replace(",", "")) * (
            1_000_000 if match[group + 1].lower() == "million" else 1_000_000_000
        )

    lead = (
        r"During the (first|second|third|fourth) quarter of fiscal (\d{4}), "
        r"(?:the Company|we) received (?:approximately )?"
    )
    patterns = (
        lead
        + money
        + r" in tariff refunds and (?:approximately )?"
        + money
        + r" in statutory interest from the U\.S\. Department of Treasury "
        r"related to (?:its|our) [^.]{0,60}IEEPA tariff claim\.",
        lead
        + money
        + r" from the U\.S\. Department of Treasury related to our IEEPA tariff refund claim "
        r"and (?:approximately )?" + money + r" of statutory interest\.",
    )
    received = [
        (text, match)
        for text in paragraphs
        for pattern in patterns
        if (match := re.search(pattern, text, re.I))
        and len(re.findall(r"\breceived\b", text, re.I)) == 1
        and not re.search(
            r"cash receipts.{0,120}(?:totaled|were|amounted to)\s+" + money, text, re.I
        )
    ]
    if not received:
        return None
    source_proof = primary_proof(raw)
    metadata = raw.provider_metadata
    header = sec_submission_header(raw.raw_bytes)
    normalization_proof = metadata.get("_contextual_normalization_proof", {})
    if not isinstance(normalization_proof, dict):
        return None
    retained_hash = normalization_proof.get("raw_sha256")
    if (
        (retained_hash is not None and retained_hash != source_proof["raw_sha256"])
        or metadata.get("header_accepted_at") != source_proof["accepted_at"]
        or metadata.get("public_available_at") != source_proof["accepted_at"]
        or raw.effective_at > as_of
        or (
            header is not None
            and (
                header.accepted_at != raw.published_at
                or header.cik != issuer
                or header.accession != raw.provider_id
            )
        )
    ):
        return None
    amounts = {
        (
            int(match[2]),
            {"first": 1, "second": 2, "third": 3, "fourth": 4}[match[1].lower()],
            amount(match, 3),
            amount(match, 5),
        )
        for _, match in received
    }
    if len(amounts) != 1:
        return None
    year, quarter, principal, interest = amounts.pop()
    fiscal_definitions = {
        match[1]: text
        for text in paragraphs
        for match in re.finditer(
            r"References to fiscal years refer to the year ended or ending on "
            r"([A-Z][a-z]+ \d{1,2}) of that year\.",
            text,
        )
    }
    if len(fiscal_definitions) != 1 or principal <= 0 or interest <= 0:
        return None
    try:
        fiscal_label, fiscal_text = next(iter(fiscal_definitions.items()))
        fiscal_end = datetime.strptime(f"{fiscal_label}, {year}", "%B %d, %Y").date()
        fiscal_start = fiscal_end.replace(year=year - 1) + timedelta(days=1)
        quarter_month = fiscal_start.year * 12 + fiscal_start.month - 1 + (quarter - 1) * 3
        quarter_start = date(quarter_month // 12, quarter_month % 12 + 1, fiscal_start.day)
        next_quarter_month = quarter_month + 3
        quarter_end = date(
            next_quarter_month // 12, next_quarter_month % 12 + 1, fiscal_start.day
        ) - timedelta(days=1)
    except ValueError:
        return None
    examples = {
        match[1]
        for text in paragraphs
        for match in re.finditer(
            rf"fiscal year ending ([A-Z][a-z]+ \d{{1,2}}, {year}) "
            rf"is referred to as .fiscal {year}",
            text,
        )
    }
    if examples != {f"{fiscal_label}, {year}"}:
        return None
    if (
        not date.fromisoformat(period["start"])
        <= quarter_start
        <= quarter_end
        <= date.fromisoformat(period["end"])
    ):
        return None
    end_label = (
        datetime.strptime(period["end"], "%Y-%m-%d").strftime("%B %d, %Y").replace(" 0", " ")
    )
    receipt_notes = [
        text
        for text, _ in received
        if (
            "The receipt of the principal reduced the previously recognized "
            "tariff refund receivable."
        )
        in text
        and "The interest was recognized within interest and financing charges, net" in text
    ]
    receivable_notes = [
        text
        for text in paragraphs
        if re.search(
            r"We received (?:approximately )?"
            + money
            + r" in tariff refunds from the U\.S\. Department of Treasury during the "
            + ("first", "second", "third", "fourth")[quarter - 1]
            + rf" quarter of fiscal {year}\.",
            text,
            re.I,
        )
        and end_label in text
        and "included within prepaid expenses and other current assets" in text
        and len(re.findall(r"\breceived\b", text, re.I)) == 1
    ]
    start, end = date.fromisoformat(period["start"]), date.fromisoformat(period["end"])
    months = (end.year - start.year) * 12 + end.month - start.month + 1
    duration = {3: "three", 6: "six", 9: "nine", 12: "twelve"}.get(months)
    if start.day != 1 or (end + timedelta(days=1)).day != 1 or duration is None:
        return None
    cash_notes = [
        text
        for text in paragraphs
        if re.search(
            r"cash from operating activities during the "
            + duration
            + " months ended "
            + re.escape(end_label),
            text,
        )
        and "net income" in text
        and "change in operating assets and liabilities" in text
        and (
            match := re.search(
                money + r" of interest income related to the IEEPA tariff refund", text
            )
        )
        and amount(match) == interest
    ]
    statement = _classified_current_cash_statement(soup, period, issuer, companyfacts)
    if (
        len(receipt_notes) != 1
        or len(receivable_notes) != 1
        or len(cash_notes) != 1
        or statement is None
    ):
        return None
    # Reconcile repeated descriptions of this event, never a second cash receipt
    # or an inclusive amount that leaves statutory-interest overlap ambiguous.
    sources = {text for text, _ in received}
    principal_match = re.search(money, receivable_notes[0])
    assert principal_match is not None
    if amount(principal_match) != principal:
        return None
    sources.add(receivable_notes[0])
    for text in paragraphs:
        match = re.search(money + r" of interest income received from refunded IEEPA tariffs", text)
        if (
            match
            and end_label in text
            and len(re.findall(r"\breceived\b", text)) == 1
            and amount(match) == interest
        ):
            sources.add(text)
    return {
        "value": principal + interest,
        "event": f"IEEPA tariff refunds received fiscal {year} quarter {quarter}",
        "sources": sources,
        "proof": source_proof
        | {
            "source_text": receipt_notes[0],
            "operating_cash_source_text": cash_notes[0],
            "operating_receivable_source_text": receivable_notes[0],
            "period_start": period["start"],
            "period_end": period["end"],
            "currency": "USD",
            "cash_flow_classification": "operating",
            "interest_cash_incidence": "separately_received_and_added_once",
            "received_principal": str(principal),
            "received_interest": str(interest),
            "amount_precision": "disclosed_approximate",
            "fiscal_year_end": fiscal_end.isoformat(),
            "fiscal_year_source_text": fiscal_text,
            "receipt_quarter_start": quarter_start.isoformat(),
            "receipt_quarter_end": quarter_end.isoformat(),
            "cash_statement_reconciliation": statement,
            "tax_limitation": (
                "reported_cash_taxes_retained;"
                "future_receipt_related_taxes_not_assumed_paid_or_reversed"
            ),
        },
    }


def _primary_nonrecurring_operating_receipts(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    documents: Iterable[RawDocument],
) -> None:
    """Exclude a collected settlement once, with accrued income and cash kept distinct."""

    ocf = metrics.get("operating_cash_flow_ltm") or metrics.get("operating_cash_flow") or {}
    period = ocf.get("components", {}).get("current_ytd") or ocf
    if (
        not documents
        or not companyfacts.get("cik")
        or not period.get("start")
        or not period.get("end")
        or period.get("unit") != "USD"
    ):
        return
    gain = _latest_point_in_time(
        companyfacts, ("GainLossRelatedToLitigationSettlement",), as_of, annual=True
    )
    issuer = str(companyfacts["cik"]).zfill(10)
    money = r"\$\s*([\d,]+(?:\.\d+)?)\s+(million|billion)"
    not_actual = (
        r"\b(?:not|never|no|expect\w*|anticipat\w*|may|might|could|will|would|if)\b"
        r"|\byet to\b"
    )
    event_pattern = r"settlement agreements to resolve ([^.]{5,200}? litigation matters)"
    observations: dict[str, dict[str, Any]] = {}
    receipts: dict[tuple[str, Decimal], dict[str, Any]] = {}
    unresolved_receipts: dict[str, dict[str, Any]] = {}
    associated_interest: dict[str, dict[str, Any]] = {}

    def period_values(
        soup: BeautifulSoup, source_period: dict[str, Any], *, aggregate: bool = True
    ) -> dict[str, set[Decimal]]:
        contexts, units = primary_contexts_and_units(soup)
        for context in soup.find_all("xbrli:context"):
            start, end = context.find("xbrli:startdate"), context.find("xbrli:enddate")
            key = str(context.get("id") or "")
            if (
                start
                and end
                and key in contexts
                and start.get_text() == source_period["start"]
                and end.get_text() == source_period["end"]
            ):
                contexts[key] = (source_period["end"], contexts[key][1], contexts[key][2])
        return inline_primary_values(
            soup,
            period_end=source_period["end"],
            issuer_cik=issuer,
            contexts=contexts,
            units=units,
            require_aggregate_context=aggregate,
        )

    for raw in documents:
        if raw.published_at > as_of or not authenticated_primary_document(
            raw,
            companyfacts,
            accession=str(period.get("accession") or ""),
            form=str(period.get("form") or ""),
        ):
            continue
        soup = parse_primary(raw.raw_bytes)
        current_period_proven = period_values(soup, period).get(period["concept"]) == {
            Decimal(str(period["value"]))
        }
        paragraphs = []
        for node in soup.find_all(["p", "div"]):
            text = " ".join(node.get_text(" ", strip=True).split())
            if len(text) <= 2300:
                paragraphs.append(text)
            else:
                # A self-contained cash receipt sentence can sit inside a long risk
                # discussion. Bound the sentence; keep U.S. abbreviation punctuation.
                paragraphs.extend(
                    re.findall(
                        r"\bDuring the (?:first|second|third|fourth) quarter of (?:fiscal )?\d{4},"
                        r".{0,200}?received.{0,650}?(?<!U\.S)\.(?=\s+[A-Z]|$)",
                        text,
                    )
                )
        paragraphs = list(dict.fromkeys(paragraphs))
        refund_sources: set[str] = set()
        refund_recovery_amounts: set[Decimal] = set()
        fiscal_receipt = (
            _fiscal_tariff_receipt(raw, soup, paragraphs, period, issuer, as_of, companyfacts)
            if current_period_proven
            else None
        )
        if fiscal_receipt is not None:
            event = fiscal_receipt["event"]
            value = fiscal_receipt["value"]
            proof = fiscal_receipt["proof"]
            event_id = sha256(f"{issuer}:{event}".encode()).hexdigest()
            if (
                event_id in observations
                and observations[event_id]["primary_reconciliation"]["raw_sha256"]
                != proof["raw_sha256"]
            ):
                unresolved_receipts[proof["source_text"]] = proof | {
                    "cash_flow_classification": "conflicting_receipt_source"
                }
                continue
            observations[event_id] = period | {
                "value": str(value),
                "concept": "PrimaryNonrecurringOperatingCashReceipt",
                "event": event,
                "primary_reconciliation": proof,
            }
            receipts[(event.casefold(), value)] = proof | {"value": str(value)}
            refund_sources.update(fiscal_receipt["sources"])
        for text in paragraphs:
            refund = re.search(
                r"During the (first|second|third|fourth) quarter of fiscal (\d{4}), "
                r".{0,160}?received refund payments.{0,160}?totaling "
                r"(?:approximately )?" + money + r", including interest",
                text,
                re.I,
            )
            includes_interest = refund is not None
            if refund is None:
                refund = re.search(
                    r"During the (first|second|third|fourth) quarter of (\d{4}), "
                    r".{0,160}?received (?:approximately )?"
                    + money
                    + r" of refunds for its prior payment of U\.S\. tariffs.{0,180}?IEEPA",
                    text,
                    re.I,
                )
            if (
                not refund
                or not re.search(r"\bIEEPA\b", text)
                or not current_period_proven
                or re.search(
                    not_actual, re.split(r"\breceived\b", refund.group(0), flags=re.I)[0], re.I
                )
            ):
                continue
            quarter = {"first": 1, "second": 2, "third": 3, "fourth": 4}[refund.group(1).lower()]
            current_quarter = {"Q1": 1, "Q2": 2, "Q3": 3, "FY": 4}.get(
                str(period.get("fiscal_period"))
            )
            if (
                int(refund.group(2)) != date.fromisoformat(period["end"]).year
                or current_quarter is None
                or quarter > current_quarter
            ):
                continue
            value = Decimal(refund.group(3).replace(",", "")) * (
                1_000_000 if refund.group(4).lower() == "million" else 1_000_000_000
            )
            corroboration = []
            for discussion in paragraphs:
                timing = re.search(
                    r"for the first (two|three) quarters of fiscal (\d{4})", discussion, re.I
                )
                cash_refund = re.search(
                    money + r" in IEEPA tariff refund recoveries, including interest",
                    discussion,
                    re.I,
                )
                if (
                    timing
                    and cash_refund
                    and {"two": 2, "three": 3}[timing.group(1).lower()] == current_quarter
                    and timing.group(2) == refund.group(2)
                    and re.search(
                        r"increase in operating cash flow was primarily driven by", discussion, re.I
                    )
                    and Decimal(cash_refund.group(1).replace(",", ""))
                    * (1_000_000 if cash_refund.group(2).lower() == "million" else 1_000_000_000)
                    == value
                ):
                    corroboration.append(discussion)
                elif not includes_interest:
                    cash_refund = re.search(
                        money + r" related to tariff refunds received from the U\.S\. government",
                        discussion,
                        re.I,
                    )
                    timing = re.search(
                        r"Cash provided by operating activities was favorably impacted by the "
                        r"receipt of tariff refunds during the (three|six|nine|twelve) "
                        r"months ended "
                        r"([A-Z][a-z]+ \d{1,2}, \d{4})",
                        discussion,
                    )
                    if not timing or not cash_refund:
                        continue
                    try:
                        end = datetime.strptime(timing.group(2), "%B %d, %Y").date()
                    except ValueError:
                        continue
                    start = date.fromisoformat(period["start"])
                    months = {"three": 3, "six": 6, "nine": 9, "twelve": 12}[timing.group(1)]
                    if (
                        end.isoformat() == period["end"]
                        and (end + timedelta(days=1)).day == 1
                        and start.day == 1
                        and (end.year - start.year) * 12 + end.month - start.month + 1 == months
                        and Decimal(cash_refund.group(1).replace(",", ""))
                        * (
                            1_000_000
                            if cash_refund.group(2).lower() == "million"
                            else 1_000_000_000
                        )
                        == value
                    ):
                        corroboration.append(discussion)
            if value <= 0 or len(corroboration) != 1:
                continue
            refund_event = (
                f"IEEPA tariff refunds received fiscal {refund.group(2)} quarter {quarter}"
            )
            event_id = sha256(f"{issuer}:{refund_event}".encode()).hexdigest()
            proof = primary_proof(raw) | {
                "source_text": text,
                "operating_cash_source_text": corroboration[0],
                "period_start": period["start"],
                "period_end": period["end"],
                "currency": "USD",
                "cash_flow_classification": "operating",
                "interest_cash_incidence": "included_in_reported_cash"
                if includes_interest
                else "not_disclosed",
                "amount_precision": "disclosed_approximate"
                if "approximately" in refund.group(0).lower()
                else "disclosed",
                "tax_limitation": (
                    "reported_cash_taxes_retained;"
                    "future_receipt_related_taxes_not_assumed_paid_or_reversed"
                ),
            }
            if event_id in observations and Decimal(observations[event_id]["value"]) != value:
                unresolved_receipts[text] = proof | {
                    "cash_flow_classification": "conflicting_receipt_amount"
                }
                continue
            observations[event_id] = period | {
                "value": str(value),
                "concept": "PrimaryNonrecurringOperatingCashReceipt",
                "event": refund_event,
                "primary_reconciliation": proof,
            }
            refund_sources.add(text)
            if not includes_interest:
                # Known refund cash is evidence; associated recognized interest is
                # neither an additional cash receipt nor proof of overlap with it.
                for interest_note in paragraphs:
                    income = re.search(
                        r"includes (?:approximately )?"
                        + money
                        + r" worth of interest associated with tariff refunds",
                        interest_note,
                        re.I,
                    )
                    if (
                        not income
                        or datetime.strptime(period["end"], "%Y-%m-%d")
                        .strftime("%B %d, %Y")
                        .replace(" 0", " ")
                        not in interest_note
                    ):
                        continue
                    amount = Decimal(income.group(1).replace(",", "")) * (
                        1_000_000 if income.group(2).lower() == "million" else 1_000_000_000
                    )
                    values = period_values(soup, period, aggregate=False)
                    associated_interest[interest_note] = primary_proof(raw) | {
                        "source_text": interest_note,
                        "recognized_income_value": str(amount)
                        if values.get("InterestIncomeExpenseNonoperatingNet") == {amount}
                        else None,
                        "source_concept": "InterestIncomeExpenseNonoperatingNet",
                        "currency": "USD",
                        "cash_incidence": "unresolved",
                        "overlap_with_refund_cash": "unresolved",
                    }
                    proof["interest_cash_incidence"] = "unresolved"
                # An exact repeated amount in the cash discussion describes this
                # event. Another monetary receipt in it must remain unreconciled.
                quoted_cash_amounts = [
                    Decimal(match.group(1).replace(",", ""))
                    * (1_000_000 if match.group(2).lower() == "million" else 1_000_000_000)
                    for match in re.finditer(money, corroboration[0], re.I)
                ]
                if (
                    quoted_cash_amounts == [value]
                    and len(re.findall(r"\breceived\b", corroboration[0], re.I)) == 1
                ):
                    refund_sources.add(corroboration[0])
            receipts[(refund_event.casefold(), value)] = proof | {"value": str(value)}
            allocation = re.search(
                r"recorded (?:approximately )?"
                + money
                + r" of the recovery as a reduction of Cost of goods sold and "
                + money
                + r" in Interest income",
                text,
                re.I,
            )
            if allocation:
                amounts = [
                    Decimal(allocation.group(index).replace(",", ""))
                    * (
                        1_000_000
                        if allocation.group(index + 1).lower() == "million"
                        else 1_000_000_000
                    )
                    for index in (1, 3)
                ]
                if sum(amounts, Decimal(0)) == value:
                    refund_recovery_amounts.update([value, *amounts])
        for paragraph in soup.find_all(["p", "div"]):
            text = " ".join(paragraph.get_text(" ", strip=True).split())
            if len(text) > 2200:
                continue
            positive_receipt = any(
                re.search(money, clause, re.I)
                and re.search(r"\b(?:tariff|litigation|IEEPA)\b", clause, re.I)
                and (
                    any(
                        not re.search(not_actual, clause[: match.start()], re.I)
                        for match in re.finditer(r"\breceived\b", clause, re.I)
                    )
                    or (
                        re.search(
                            r"\bcash receipts\b.{0,120}\b(?:totaled|were|amounted to)\s+" + money,
                            clause,
                            re.I,
                        )
                        and not re.search(not_actual, clause, re.I)
                    )
                )
                for clause in re.split(
                    r"[;:!?]|\.(?=\s|$)|\b(?:but|however|and)\b", text, flags=re.I
                )
            )
            actual_refund = re.search(r"received refund payments.{0,160}?" + money, text, re.I)
            if (
                actual_refund
                and re.search(r"\b(?:IEEPA|tariff)\b", text, re.I)
                and not re.search(not_actual, text[: actual_refund.start()], re.I)
            ):
                positive_receipt = True
            if text in refund_sources:
                continue
            if (
                refund_recovery_amounts
                and re.search(r"IEEPA tariff recoveries", text, re.I)
                and re.search(r"(?:including|excluding).*interest received", text, re.I)
                and not re.search(r"\b(?:refund payments|cash received|litigation)\b", text, re.I)
            ):
                quoted = {
                    Decimal(match.group(1).replace(",", ""))
                    * (1_000_000 if match.group(2).lower() == "million" else 1_000_000_000)
                    for match in re.finditer(money, text, re.I)
                }
                if quoted and quoted <= refund_recovery_amounts:
                    continue  # Corroborated gain/interest presentation of the same cash event.
            receipt = re.search(
                money
                + r"\s+cash received(?: in the (first|second|third|fourth) quarter"
                + r" of (?:fiscal )?(\d{4}))? from (?:the )?settlement agreements",
                text,
                re.I,
            )
            event = re.search(event_pattern, text, re.I)
            cash_discussion = re.search(
                r"net cash (?:provided|used).{0,160}operating activities.{0,160}"
                r"current (?:year|period).{0,200}was (?:primarily )?driven by",
                text,
                re.I,
            )
            receipt_year = int(receipt.group(4)) if receipt and receipt.group(4) else None
            receipt_quarter = (
                {"first": 1, "second": 2, "third": 3, "fourth": 4}[receipt.group(3).lower()]
                if receipt and receipt.group(3)
                else None
            )
            current_quarter = {"Q1": 1, "Q2": 2, "Q3": 3, "FY": 4}.get(
                str(period.get("fiscal_period") or "")
            )
            receipt_timing_current = receipt_year is None or (
                receipt_year == date.fromisoformat(period["end"]).year
                and current_quarter is not None
                and receipt_quarter is not None
                and receipt_quarter <= current_quarter
            )
            if (
                not cash_discussion
                or receipt is None
                or event is None
                or not receipt_timing_current
            ):
                if positive_receipt:
                    # A missed extraction is not evidence of recurring cash. Preserve the
                    # observation without guessing cash from gains, claims or receivables.
                    unresolved_receipts[text] = primary_proof(raw) | {
                        "source_text": text,
                        "period_start": period["start"],
                        "period_end": period["end"],
                        "cash_flow_classification": "unreconciled",
                    }
                continue
            value = Decimal(receipt.group(1).replace(",", "")) * (
                1_000_000 if receipt.group(2).lower() == "million" else 1_000_000_000
            )
            if value <= 0:
                continue
            receipts[(event.group(1).casefold(), value)] = primary_proof(raw) | {
                "source_text": text,
                "value": str(value),
                "period_start": period["start"],
                "period_end": period["end"],
                "currency": "USD",
                "cash_flow_classification": "operating",
            }
            if (
                not current_period_proven
                or not gain
                or gain.get("unit") != "USD"
                or Decimal(str(gain["val"])) != value
            ):
                continue
            gain_end = date.fromisoformat(gain["end"])
            if not 0 < (date.fromisoformat(period["start"]) - gain_end).days <= 7:
                continue
            for annual in documents:
                if annual.published_at > as_of or not authenticated_primary_document(
                    annual,
                    companyfacts,
                    accession=str(gain["accn"]),
                    form=str(gain["form"]),
                ):
                    continue
                annual_soup = parse_primary(annual.raw_bytes)
                if period_values(annual_soup, gain).get(gain["concept"]) != {value}:
                    continue
                for note in annual_soup.find_all(["p", "div"]):
                    note_text = " ".join(note.get_text(" ", strip=True).split())
                    if len(note_text) > 1500:
                        continue
                    annual_event = re.search(event_pattern, note_text, re.I)
                    agreement = re.search(
                        r"In ([A-Z][a-z]+ \d{4}), .*entered into settlement agreements", note_text
                    )
                    unpaid = re.search(
                        r"As of ([A-Z][a-z]+ \d{1,2}, \d{4}), "
                        + money
                        + r" is included in receivables",
                        note_text,
                    )
                    if (
                        not annual_event
                        or annual_event.group(1).casefold() != event.group(1).casefold()
                        or not agreement
                        or not unpaid
                    ):
                        continue
                    try:
                        agreement_date = datetime.strptime(agreement.group(1), "%B %Y").date()
                        unpaid_date = datetime.strptime(unpaid.group(1), "%B %d, %Y").date()
                    except ValueError:
                        continue
                    unpaid_value = Decimal(unpaid.group(2).replace(",", "")) * (
                        1_000_000 if unpaid.group(3).lower() == "million" else 1_000_000_000
                    )
                    if (
                        unpaid_date != gain_end
                        or unpaid_value != value
                        or not date.fromisoformat(gain["start"]) <= agreement_date <= gain_end
                    ):
                        continue
                    event_id = sha256(
                        f"{issuer}:{agreement_date}:{event.group(1).casefold()}".encode()
                    ).hexdigest()
                    observations[event_id] = period | {
                        "value": str(value),
                        "concept": "PrimaryNonrecurringOperatingCashReceipt",
                        "event": event.group(1),
                        "agreement_month": agreement_date.isoformat()[:7],
                        "primary_reconciliation": primary_proof(raw)
                        | {
                            "source_text": text,
                            "period_start": period["start"],
                            "period_end": period["end"],
                            "currency": "USD",
                            "cash_flow_classification": "operating",
                        },
                        "annual_unpaid_receivable_proof": primary_proof(annual)
                        | {
                            "source_text": note_text,
                            "unpaid_at": unpaid_date.isoformat(),
                            "unpaid_value": str(value),
                            "recognized_gain": _fact_payload(gain),
                            "earlier_cash_incidence": "full_recognized_settlement_remained_unpaid",
                        },
                    }
    if not receipts and not unresolved_receipts:
        return
    supported = not unresolved_receipts and set(receipts) == {
        (item["event"].casefold(), Decimal(item["value"])) for item in observations.values()
    }
    interest_unresolved = any(
        item["primary_reconciliation"].get("interest_cash_incidence") == "unresolved"
        for item in observations.values()
    )
    supported = supported and not interest_unresolved
    metrics["nonrecurring_operating_cash_receipts_coverage"] = {
        "status": "supported" if supported else "partial",
        "observations": [*receipts.values(), *unresolved_receipts.values()],
        "reason": "cash_receipt_exclusion_retains_reported_cash_taxes"
        if supported
        else "associated_refund_interest_cash_incidence_unresolved"
        if interest_unresolved
        else "observed_nonrecurring_receipt_requires_period_and_cash_reconciliation",
        "associated_interest_disclosures": list(associated_interest.values()),
    }
    if supported or interest_unresolved:
        first = next(iter(observations.values()))
        metrics["nonrecurring_operating_cash_receipts_ltm"] = ocf | {
            "value": str(
                sum((Decimal(item["value"]) for item in observations.values()), Decimal(0))
            ),
            "concept": "PrimaryNonrecurringOperatingCashReceipts",
            "form": "calculated",
            "fiscal_period": "LTM",
            "calculation": "sum_unique_source_proven_nonrecurring_operating_receipts",
            "components": observations,
            "primary_reconciliation": first["primary_reconciliation"],
            "tax_treatment": "reported_cash_taxes_retained_no_assumed_reversal",
        }
