from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from hashlib import sha256
from time import monotonic
from typing import Any

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.capital import (
    current_capital_proforma_metrics,
    current_capital_share_proof,
    primary_capital_transactions,
    reconcile_current_capital,
)
from quant_research.processing.companyfacts.investing import (
    PRIMARY_INVESTING_HEADER_PATTERN,
    PRIMARY_INVESTING_SUBTOTAL_PATTERN,
    _primary_investing_section,
    primary_financial_investment_scope,
    primary_investing_row_classification,
    primary_operating_deposit_review,
    primary_operating_settlement_review,
)
from quant_research.processing.companyfacts.liabilities import (
    _primary_liability_rows,
    primary_liability_statement_interpretation,
)
from quant_research.processing.companyfacts.parent_earnings import (
    parent_nonoperating_forecast,
    primary_earnings_gain_incidence,
    primary_earnings_gain_key,
    primary_earnings_source_rows,
)
from quant_research.processing.companyfacts.shares import (
    primary_class_share_inventory,
    primary_common_class_shares,
)
from quant_research.processing.companyfacts.treasury import (
    depleted_treasury_residual_forecast,
    gross_treasury_income_forecast,
    primary_treasury_assessment,
    primary_treasury_income_forecast,
    primary_treasury_income_scope,
    primary_treasury_period,
)
from quant_research.processing.inline_xbrl import (
    inline_primary_number,
    inline_primary_values,
    primary_contexts_and_units,
    primary_duration_rows,
    primary_earnings_namespace,
    primary_earnings_other_income_ambiguous,
    primary_namespace,
    primary_signed_row,
)

SENIOR_CLAIM_TERMS = (
    "convertible",
    "contingent consideration",
    "deferred consideration",
    "deferred cash consideration",
    "earnout",
    "earn-out",
    "performance-based consideration",
    "mandatorily redeemable",
    "preferred stock",
    "preferred shares",
    "purchase agreement",
    "merger agreement",
    "acquisition financing",
    "debt commitment",
    "tax receivable agreement",
)
MAX_CLAIM_OCCURRENCES = 250
ISSUER_REPORTED_TOTAL_CAPEX_CONTRACT = "sec-issuer-reported-total-capex.v2"
INVESTING_CASH_SUBTOTAL_PATTERN = (
    r"(?:net )?cash\s+(?:\(?used(?:\s+in|\s+for)?\)?|"
    r"provided(?:\s+by|\s+in)?)\s+investing activities"
)

_CLAIM_PATTERN = re.compile(
    "|".join(re.escape(term) for term in sorted(SENIOR_CLAIM_TERMS, key=len, reverse=True)),
    re.IGNORECASE,
)
_FORM_3_4_HEADER = re.compile(
    r"derivative securities(?: acquired, disposed of, or beneficially owned| beneficially owned)?"
    r"\s*\(e\.g\.,\s*puts,\s*calls,\s*warrants,\s*options,\s*convertible securities\)",
    re.IGNORECASE,
)
_PREFERRED_RIGHTS_TITLE = re.compile(
    r"series\s+a\s+preferred\s+stock\s+purchase\s+rights", re.IGNORECASE
)
_EXPIRED_PREFERRED_RIGHTS = re.compile(
    r"^As a result, the Rights Agreement is no longer in effect, and the associated "
    r"preferred stock purchase rights have expired and are no longer exercisable\.$",
    re.IGNORECASE,
)
_FUTURE_ISSUANCE_COVENANT = re.compile(
    r"\bcovenants?\b.{0,500}\b(?:limit|restrict|prohibit)\w*\b.{0,500}"
    r"\b(?:issue|issuance of)\s+(?:certain\s+)?preferred stock\b",
    re.IGNORECASE | re.DOTALL,
)
_LEASE_PURCHASE_CUSTOMER_PRODUCT = re.compile(
    r"\b(?:lease[- ]|rental )purchase agreements?\b.{0,400}"
    r"(?:rental merchandise|leased to customers|lease-to-own)",
    re.IGNORECASE | re.DOTALL,
)
_SOURCE_DATE = (
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2},?\s+\d{4}\b"
)
_PERIODIC_COVER = re.compile(
    rf"\bFor the (?:quarterly period|fiscal year|year) ended\s+({_SOURCE_DATE})", re.I
)
_DATED_ZERO_PREFERRED = re.compile(
    rf"\b(?:0 shares issued and outstanding|no shares outstanding),?\s+as of\s+({_SOURCE_DATE})",
    re.I,
)
_RSU_DEFINITION = re.compile(r'restricted stock units\s*\(["“]?RSUs["”]?\)', re.I)
_RSU_CONVERSION = re.compile(
    rf"\b\d[\d,]*\s+(?:restricted stock units\s*\([\"“]?RSUs[\"”]?\)|RSUs)"
    rf"\s+originally granted on\s+(?P<grant>{_SOURCE_DATE}),\s+(?P<conversion>convertible)"
    r"\s+into common stock of the issuer on a one-for-one basis,\s+which vests\b",
    re.I,
)
_RSU_SETTLEMENT_CONFLICT = re.compile(
    r"\b(?:cash|monetary|money|currenc(?:y|ies)|dollars?|euros?|sterling|yen|yuan|"
    r"USD|EUR|GBP|JPY|CAD|AUD|CHF|CNY|settle\w*|payable|paid|payments?|"
    r"instead|rather\s+than)\b|\bredeem\w*\b|\bredemption\b"
    r"|\b(?:option|choice|chooses?|election|discretion)\b"
    r"|\b(?:RSUs?|restricted stock units|underlying securit(?:y|ies)|these awards|these units)"
    r"\b[^.\n]*"
    r"\b(?:preferred|notes?|bonds?|debt|another issuer|other issuer|"
    r"another company|other company)\b",
    re.I,
)
_BROAD_CAPEX_LABEL = re.compile(r"\b(?:total\s+)?capital expenditures?\b", re.IGNORECASE)
_COMBINED_CAPEX_LABEL = re.compile(
    r"\bpurchases? of property,? (?:plant,? )?equipment and software\b", re.I
)
_SOFTWARE_SPENDING_LABEL = re.compile(
    r"(?:capitaliz(?:ed|ation)|purchases?|development)[^\n|]*software"
    r"|capitalization of internally developed technology|software purchased and developed",
    re.I,
)
_SPECIFIC_CAPEX_LABEL = re.compile(r"property|plant|equipment|software|intangible", re.IGNORECASE)
_NUMBER = re.compile(r"\(?\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*\)?")
_ALLOWED_SCALES = (Decimal("1"), Decimal("1000"), Decimal("1000000"))
_PERIODIC_FORMS = {"10-K", "10-Q", "20-F", "40-F"}
_ANNUAL_FORMS = {"10-K", "20-F", "40-F"}
_MIN_ANNUAL_DURATION_DAYS = 350
_MAX_ANNUAL_DURATION_DAYS = 371
_MAX_YTD_DURATION_DAYS = 370
_YTD_DURATION_ALIGNMENT_TOLERANCE_DAYS = 7


@dataclass(frozen=True)
class ClaimOccurrenceScan:
    retained: tuple[dict[str, object], ...]
    dismissed: tuple[dict[str, object], ...]
    overflow: bool
    observed_count: int


def _containing_line(text: str, start: int, end: int) -> tuple[int, int, str]:
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end < 0:
        line_end = len(text)
    return line_start, line_end, text[line_start:line_end]


def _bounded_context(text: str, start: int, end: int, radius: int = 500) -> tuple[int, int, str]:
    context_start = max(0, start - radius)
    context_end = min(len(text), end + radius)
    return context_start, context_end, text[context_start:context_end]


def _pattern_contains(
    pattern: re.Pattern[str], context: str, context_start: int, start: int, end: int
) -> bool:
    local_start = start - context_start
    local_end = end - context_start
    return any(
        match.start() <= local_start and match.end() >= local_end
        for match in pattern.finditer(context)
    )


def _source_date(value: str) -> date | None:
    try:
        return datetime.strptime(re.sub(r"[\s,]+", " ", value), "%B %d %Y").date()
    except ValueError:
        return None


def _dated_zero_preferred(text: str, form: str, clause: str, line: str) -> bool:
    if form not in _PERIODIC_FORMS:
        return False
    cover_dates = {_source_date(match[1]) for match in _PERIODIC_COVER.finditer(text[:5000])}
    zero = _DATED_ZERO_PREFERRED.search(clause)
    if zero is None or None in cover_dates or cover_dates != {_source_date(zero[1])}:
        return False
    if len(re.findall(r"\b(?:class|series)\s+\w+", line, re.I)) > 1:
        return False
    cells = [cell.strip() for cell in line.split("|")[1:] if cell.strip()]
    return bool(cells) and all(re.fullmatch(r"\$?\s*(?:[-—–]|0(?:\.0+)?)", cell) for cell in cells)


def _zero_preferred_equity_column(text: str, form: str, line: str, line_end: int) -> bool:
    """Recognize a structural zero-balance column, without certifying shares or claims."""
    if form not in _PERIODIC_FORMS:
        return False
    covers = {_source_date(match[1]) for match in _PERIODIC_COVER.finditer(text[:5000])}
    if len(covers) != 1 or None in covers:
        return False
    cover = covers.pop()
    if cover is None:
        return False
    headers = [cell.strip() for cell in line.split("|") if cell.strip()]
    if (
        len(headers) < 4
        or not re.fullmatch(
            r"\(In (?:Thousands|Millions)(?:\s*, Except Per Share Data)?\)", headers[0], re.I
        )
        or [cell.casefold() for cell in headers[1:3]] != ["preferred stock", "common stock"]
        or not re.fullmatch(r"Total (?:Stockholders[’']? )?Equity", headers[-1], re.I)
        or sum(bool(re.search(r"\bpreferred\b", cell, re.I)) for cell in headers) != 1
    ):
        return False
    first_balance: date | None = None
    last_balance: date | None = None
    zero = r"(?:[-—–]|0(?:\.0+)?)"
    number = rf"(?:{zero}|-?\d[\d,]*(?:\.\d+)?|\(\s*\d[\d,]*(?:\.\d+)?\s*\))"
    for row in text[line_end + 1 :].splitlines()[:100]:
        if "|" not in row:
            return bool(first_balance and last_balance and first_balance < last_balance <= cover)
        cells = [cell.strip() for cell in row.split("|") if cell.strip() and cell.strip() != "$"]
        if not cells:
            return False
        label, *values = cells
        # The normalized section title can span columns; it must contain no amounts.
        if label.casefold() == "other comprehensive income:":
            if first_balance is None or any(not re.fullmatch(zero, value) for value in values):
                return False
            continue
        if (
            len(values) != len(headers) - 1
            or not re.fullmatch(zero, values[0])
            or any(not re.fullmatch(number, value) for value in values)
        ):
            return False
        balance = re.fullmatch(rf"Balance at ({_SOURCE_DATE})", label, re.I)
        last_balance = _source_date(balance[1]) if balance else None
        if balance and (
            last_balance is None
            or last_balance > cover
            or (first_balance is not None and last_balance <= first_balance)
        ):
            return False
        if first_balance is None:
            if last_balance is None:
                return False
            first_balance = last_balance
    return False


_INSTRUMENT_MENTION = re.compile(r"\b(?:preferred|common) (?:stock|shares)\b", re.I)
_NONE_OUTSTANDING_AFTER = re.compile(
    r"\b(?:(?:zero|no|0)\s+shares\s+(?:(?:are|were|have\s+been|has\s+been)\s+)?"
    r"(?:issued|outstanding)(?:\s+(?:and|or|nor)\s+(?:issued|outstanding))?"
    r"|none\s+(?:issued|outstanding)(?:\s+(?:and|or|nor)\s+(?:issued|outstanding))?)"
    r"(?!\s+(?:accrued|dividends?|arrear|amounts?|balances?|obligations?|payments?))\b",
    re.I,
)
_NONE_OUTSTANDING_BEFORE = re.compile(
    r"\b(?:no|zero|0)\s+shares\s+of\s+(?:(?:the\s+company[’']s|our|its|series\s+\w+|"
    r"convertible|cumulative|perpetual|redeemable)\s+)*$",
    re.I,
)
_OUTSTANDING_VERB = re.compile(
    r"^\s*(?:(?:are|were|was|is|have\s+been|has\s+been)\s+)?"
    r"(?:issued\s+(?:and|or)\s+)?outstanding\b",
    re.I,
)
_NONE_CONTRADICTION = re.compile(
    r"\b(?:if|not|unless|but|except|other than|apart from|aside from|excluding|would|will|"
    r"subject to|prior to|before|until|upon|following|after|subsequent(?:ly)?|at the time|"
    r"pending|proposed|may (?:be|have|issue|become))"
    r"\b",
    re.I,
)
_NONZERO_SHARES = re.compile(
    r"\b(\d[\d,]*(?:\.\d+)?)\s+shares?\b(?:\s+of\s+[^.|;]{0,60}?)?"
    r"(?:\s+(?:are|were|remains?|have\s+been|has\s+been))?\s+(?:issued|outstanding)\b",
    re.I,
)
_ZERO_CELL = re.compile(r"\$?\s*(?:[-—–]|0(?:\.0+)?)?")


def _sentence_bounds(line: str, local_start: int, local_end: int) -> tuple[int, int]:
    """The sentence (or table label cell) holding a span, within one normalized line."""
    left = 0
    for boundary in re.finditer(r"\.\s+(?=[A-Z(])|\|", line[:local_start]):
        left = boundary.end()
    right_match = re.search(r"\.(?:\s|$)|\|", line[local_end:])
    right = local_end + right_match.start() if right_match else len(line)
    return left, right


_ROW_INSTRUMENT_PREFIX = re.compile(
    r"[\s|]*(?:(?:series\s+\w+|convertible|cumulative|perpetual|redeemable|participating|"
    r"mandatorily)\s+)*",
    re.I,
)


def _instrument_not_outstanding(
    text: str, form: str, start: int, end: int, cover: date | None
) -> bool:
    """The match's own sentence or row states that none of the instrument is outstanding.

    The statement must be unconditional and current: the filing has one periodic cover
    date; the match is a complete sentence or a row whose label opens with the instrument
    and whose cells are all zero; it names one class at most and quotes nothing. A
    nonzero issued count, a conditional or temporal qualifier, or a date other than the
    current period (or an earlier comparative) holds the match.
    """
    if form not in _PERIODIC_FORMS or cover is None:
        return False
    line_start, _, line = _containing_line(text, start, end)
    local_start, local_end = start - line_start, end - line_start
    left, right = _sentence_bounds(line, local_start, local_end)
    sentence = line[left:right]
    before = line[left:local_start]
    following = _INSTRUMENT_MENTION.split(line[local_end:right], maxsplit=1)[0]
    preceding = _INSTRUMENT_MENTION.split(before)[-1]
    stated = bool(_NONE_OUTSTANDING_AFTER.search(following)) or bool(
        _NONE_OUTSTANDING_BEFORE.search(preceding) and _OUTSTANDING_VERB.match(following)
    )
    if (
        not stated
        or _NONE_CONTRADICTION.search(preceding + following)
        or re.search(r"[\"“”]", sentence)
        or len(re.findall(r"\b(?:class|series)\s+\w+", sentence, re.I)) > 1
    ):
        return False
    if any(Decimal(match[1].replace(",", "")) != 0 for match in _NONZERO_SHARES.finditer(sentence)):
        return False
    dates = [_source_date(match[0]) for match in re.finditer(_SOURCE_DATE, sentence)]
    if dates and (cover not in dates or any(d is None or d > cover for d in dates)):
        return False
    if "|" not in line:
        # A narrative statement must be a complete sentence, never a fragment.
        return bool(re.match(r"\.(?:\s|$)", line[right:]))
    if not _ROW_INSTRUMENT_PREFIX.fullmatch(line[:local_start]):
        return False  # The row's own label opens with the instrument, never a later cell.
    cells = [cell.strip() for cell in line.split("|")[1:]]
    return all(_ZERO_CELL.fullmatch(cell) for cell in cells)


_ACCOUNTING_STANDARD_ID = re.compile(
    r"\b(?:the\s+)?FASB\s+(?:issued|released)\b|\bASU\s+(?:No\.\s*)?\d{4}-\d{2}\b"
    r"|\bASC\s+\d{3}(?:-\d{2})*\b|\b(?:Sub)?topic\s+\d{3}(?:-\d{2})*\b"
    r"|\brecently\s+(?:issued|adopted)\s+accounting\s+(?:pronouncements|standards|guidance)\b",
    re.I,
)
_ACCOUNTING_STANDARD_DESCRIPTION = re.compile(
    r"\b(?:(?:the\s+)?FASB\s+(?:issued|released)|(?:is|are|becomes?|will\s+be)\s+effective"
    r"|effective\s+for\s+(?:annual|interim|fiscal|public)"
    r"|evaluating\s+the\s+(?:potential\s+)?(?:impact|effect)"
    r"|(?:will|plans?\s+to|expects?\s+to)\s+adopt|early\s+adoption"
    r"|(?:standard|guidance|update|ASU|amendments?)\s+(?:clarif|requir|amend|simplif|improv|"
    r"eliminat|provid|expand)\w*)",
    re.I,
)
_ISSUER_AMOUNT = re.compile(
    r"\$\s*\d|[€£¥]\s*\d|\b\d[\d,]*(?:\.\d+)?\s*(?:million|billion|thousand)\b"
    r"|\b\d[\d,]*\s+shares\b|\|",
    re.I,
)


_ISSUER_INSTRUMENT = re.compile(
    r"\b(?:our|its|the\s+company[’']s)\b(?:\s+[\w.%-]+){0,6}?\s+(?:convertible|preferred|"
    r"notes?|debentures?|earn-?outs?|contingent\s+consideration|acquisitions?)\b"
    r"|\b(?:convertible|senior|subordinated)\s+(?:senior\s+)?(?:notes|debentures)\s+due\b"
    r"|\b(?:19|20)\d{2}\s+(?:convertible\s+)?(?:senior\s+)?(?:notes|debentures)\b",
    re.I,
)


def _accounting_standard_text(line: str) -> bool:
    """A paragraph describing an accounting standard, with no issuer amount or instrument."""
    return bool(
        _ACCOUNTING_STANDARD_ID.search(line)
        and _ACCOUNTING_STANDARD_DESCRIPTION.search(line)
        and not _ISSUER_AMOUNT.search(line)
        and not _ISSUER_INSTRUMENT.search(line)
    )


_NOTE_HEADING = re.compile(r"(?m)^(?:Note\s+\d+[.:]|\d{1,2}\.\s+[A-Z])")
_FLOORPLAN_REPURCHASE_ANCHOR = re.compile(
    r"(?m)^[^\n]*\brepurchase agreements?\b[^\n]*\b(?:lending institutions|lenders|"
    r"financial institutions)\b[^\n]*\bfloor ?plan financing\b[^\n]*\bdealers?\b[^\n]*$",
    re.I,
)
_FLOORPLAN_REPURCHASE_OF_PRODUCT = re.compile(
    r"\bin the event of (?:a )?default by (?:the |a )?dealer\b[^\n]{0,200}"
    r"\b(?:we|the company) (?:will|would|agrees? to) repurchase the (?:financed )?"
    r"(?:merchandise|inventory|units|products)\b",
    re.I,
)
_FLOORPLAN_LOSS_RESERVE = re.compile(
    r"\bloss reserve\b[^\n]{0,200}\b(?:included|recorded) in (?:other )?(?:current )?"
    r"(?:accrued )?liabilities\b",
    re.I,
)


_OTHER_REPURCHASE_COUNTERPARTY = re.compile(
    r"\b(?:suppliers?|vendors?|sale[- ]leasebacks?|leasebacks?|landlords?|customers?|"
    r"securities|shares|stock|buybacks?|real estate|propert(?:y|ies)|facilit(?:y|ies))\b",
    re.I,
)


def _dealer_floorplan_repurchase(text: str, start: int, end: int) -> bool:
    """A "purchase agreement" hit that is the issuer's dealer floorplan repurchase contingency.

    The term matched inside "repurchase agreement(s)". It is dismissed only inside a
    note section that (a) describes agreements with lenders that provide floorplan
    financing to dealers, (b) limits the issuer's liability to repurchasing its own
    financed merchandise on dealer default, and (c) accrues the expected loss in
    reported liabilities. Share, stock and securities repurchase agreements are held.
    """
    if (
        text[start:end].casefold() != "purchase agreement"
        or start < 2
        or text[start - 2 : start].casefold() != "re"
        or (start >= 3 and text[start - 3].isalpha())
        or re.search(
            r"\b(?:share|stock|equity|accelerated|securities|reverse)\s*$",
            text[max(0, start - 40) : start - 2],
            re.I,
        )
    ):
        return False
    anchors = [
        anchor for anchor in _FLOORPLAN_REPURCHASE_ANCHOR.finditer(text) if anchor.start() <= start
    ]
    if not anchors:
        return False
    section_start = anchors[-1].start()
    following = _NOTE_HEADING.search(text, anchors[-1].end())
    section_end = following.start() if following else len(text)
    if not start < section_end or section_end - section_start > 6000:
        return False
    section = text[section_start:section_end]
    paragraph = _containing_line(text, start, end)[2]
    return bool(
        _FLOORPLAN_REPURCHASE_OF_PRODUCT.search(section)
        and _FLOORPLAN_LOSS_RESERVE.search(section)
        and not _OTHER_REPURCHASE_COUNTERPARTY.search(paragraph)
    )


_SUPPLIER_COMMITMENT_REFERENCE = re.compile(
    r"^For (?:our|the Company[’']s) (?:(?:minimum|unconditional|non-?cancell?able) )*"
    r"purchase (?:cash )?(?:commitments|obligations) (?:in connection with|under|related to) "
    r"(?:our|its) (?:(?:long-term|multi-year|non-?cancell?able) )*purchase agreements? with "
    r"(?:certain )?(?P<parties>[^.;:$|()\d]{1,200}?),? (?:please )?(?:see|refer to) "
    r"Note \d{1,2}(?: ?[–—-] ?[“\"]?[A-Z][A-Za-z ,&]{2,80}[”\"]?)?\.[”\"]?$",
    re.I,
)
_SUPPLIER_PARTIES = re.compile(r"\b(?:suppliers|vendors|service providers)$", re.I)
_RECEIVABLES_PURCHASE_EXHIBIT = re.compile(
    r"^\d{1,3}\.\d{1,3}[*^†#+]*\s*\|\s*"
    r"(?:(?:[A-Z][a-z]+(?:-[A-Z]?[a-z]+)?\s+|Omnibus\s+)?Amendment\s+(?:No\.\s*\d+\s+)?"
    r"to\s+(?:the\s+)?)?(?:Amended\s+and\s+Restated\s+)?Receivables\s+"
    r"(?P<term>Purchase\s+Agreement)\b,?\s+dated\s+as\s+of\s+" + _SOURCE_DATE + r"[^$]*$",
    re.I,
)
_ACQUISITION_WORDS = re.compile(
    r"\b(?:acqui\w*|merger|business combination|consideration|earn-?outs?|"
    r"former (?:owners|shareholders|stockholders)|stock|shares|equity|preferred|convertible)\b",
    re.I,
)


def _supplier_commitment_reference(line: str, local_start: int, local_end: int) -> bool:
    """A sentence that only points to the commitments note for supplier purchase agreements.

    Minimum purchases from operating suppliers are costs in operating cash flow, not claims
    on common equity. The sentence must carry no amount and name only supplier counterparties.
    """
    match = _SUPPLIER_COMMITMENT_REFERENCE.match(line.strip())
    offset = len(line) - len(line.lstrip())
    return bool(
        match
        and _SUPPLIER_PARTIES.search(match["parties"].strip())
        and not _ACQUISITION_WORDS.search(line)
        and line.casefold().count("purchase agreement") == 1
        and offset + match.start() <= local_start
        and local_end <= offset + match.end()
    )


def _receivables_purchase_exhibit(line: str, local_start: int, local_end: int) -> bool:
    """An exhibit-index title for a receivables purchase agreement or its amendment.

    The title states no term or amount. The program's financing is screened where the
    filing describes it, and any borrowing under it is in reported debt.
    """
    match = _RECEIVABLES_PURCHASE_EXHIBIT.match(line.strip())
    offset = len(line) - len(line.lstrip())
    return bool(
        match
        and (offset + match.start("term"), offset + match.end("term")) == (local_start, local_end)
        and not _ACQUISITION_WORDS.search(line)
        and line.casefold().count("purchase agreement") == 1
    )


def _dismissal_reason(text: str, form: str, start: int, end: int) -> str | None:
    line_start, line_end, line = _containing_line(text, start, end)
    context_start, _, context = _bounded_context(text, start, end)
    normalized_form = form.removesuffix("/A")
    if normalized_form in {"3", "4", "5"} and _pattern_contains(
        _FORM_3_4_HEADER, context, context_start, start, end
    ):
        return "standard_form_3_4_derivative_table_boilerplate"
    if _pattern_contains(_PREFERRED_RIGHTS_TITLE, context, context_start, start, end):
        return "series_a_preferred_stock_purchase_right_title"
    if normalized_form == "8-K" and _pattern_contains(
        _EXPIRED_PREFERRED_RIGHTS, line, line_start, start, end
    ):
        return "expired_preferred_stock_purchase_rights"
    if text[start:end].casefold() in {"preferred stock", "preferred shares"}:
        if normalized_form in _PERIODIC_FORMS and _pattern_contains(
            re.compile(
                (
                    r"^The Company is authorized to issue \d[\d,]* shares of preferred stock, "
                    r"par value \$ ?\d+(?:\.\d+)? per share\. No preferred shares "
                    r"(?:are issued or outstanding|have been issued or are outstanding)\.$"
                ).replace(" ", r"(?:[ \t]+|\n[ \t]*)"),
                re.I | re.M,
            ),
            context,
            context_start,
            start,
            end,
        ):
            return "authorized_preferred_stock_none_issued"
        clause = re.split(
            r"\b(?:preferred|common) (?:stock|shares)\b|\|",
            line[end - line_start :],
            maxsplit=1,
            flags=re.I,
        )[0]
        contradicted = re.search(
            r"\b(?:if|not|unless|but|except|would|will|subject to)\b"
            r"|\bmay (?:be|have|issue|become)\b",
            clause,
            re.I,
        ) or any(
            Decimal(match[1].replace(",", "")) != 0
            for match in re.finditer(
                r"\b(\d[\d,]*) shares?(?: (?:are|remains?))? (?:issued|outstanding)\b",
                clause,
                re.I,
            )
        )
        if re.search(r"\bauthorized\b", clause, re.I) and not contradicted:
            if re.search(
                r"\b(?:none (?:issued|outstanding)|no shares issued (?:and|or) outstanding)\b",
                clause,
                re.I,
            ):
                return "authorized_preferred_stock_none_issued"
            if not line[: start - line_start].strip(" |") and _dated_zero_preferred(
                text, normalized_form, clause, line
            ):
                return "current_preferred_stock_zero_outstanding"
        if _zero_preferred_equity_column(text, normalized_form, line, line_end):
            return "zero_preferred_stock_equity_rollforward_column"
    if (
        normalized_form == "4"
        and text[start:end].casefold() == "convertible"
        and _RSU_DEFINITION.search(text[:line_end])
        and not _RSU_SETTLEMENT_CONFLICT.search(text)
        and any(
            match.span("conversion") == (start - line_start, end - line_start)
            and _source_date(match["grant"]) is not None
            for match in _RSU_CONVERSION.finditer(line)
        )
    ):
        return "issuer_common_stock_rsu_conversion"
    term = text[start:end].casefold()
    preferred_span: tuple[int, int] | None = (
        (start, end) if term in {"preferred stock", "preferred shares"} else None
    )
    if term in {"convertible", "mandatorily redeemable"}:
        attached = re.match(
            r"\s+(?:(?:cumulative|perpetual|participating|redeemable|series\s+\w+)\s+)*"
            r"(preferred (?:stock|shares))\b",
            text[end : end + 120],
            re.I,
        )
        if attached is not None:
            preferred_span = (end + attached.start(1), end + attached.end(1))
    if preferred_span is not None and normalized_form in _PERIODIC_FORMS:
        covers = {_source_date(match[1]) for match in _PERIODIC_COVER.finditer(text[:5000])}
        if _instrument_not_outstanding(
            text,
            normalized_form,
            *preferred_span,
            covers.pop() if len(covers) == 1 else None,
        ):
            return "instrument_not_outstanding"
    if _accounting_standard_text(line):
        return "accounting_standard_text"
    if _dealer_floorplan_repurchase(text, start, end):
        return "dealer_floorplan_repurchase_contingency"
    if term == "purchase agreement" and normalized_form in _PERIODIC_FORMS:
        local = (start - line_start, end - line_start)
        if _supplier_commitment_reference(line, *local):
            return "supplier_purchase_commitment_cross_reference"
        if _receivables_purchase_exhibit(line, *local):
            return "receivables_purchase_agreement_exhibit_title"
    if _pattern_contains(_FUTURE_ISSUANCE_COVENANT, context, context_start, start, end):
        return "future_preferred_stock_issuance_covenant"
    if _pattern_contains(_LEASE_PURCHASE_CUSTOMER_PRODUCT, context, context_start, start, end):
        return "customer_lease_purchase_terminology"
    if _pattern_contains(
        re.compile(
            r"\bindividuals who entered into (?:a )?(?:rental |lease[- ])purchase agreements?\b",
            re.I,
        ),
        line,
        line_start,
        start,
        end,
    ):
        return "customer_lease_purchase_terminology"
    return None


CONVERTIBLE_DEBT_CONTRACT = "sec-convertible-debt-in-reported-debt.v1"
_QUOTES = "\"“”'‘’"
_PHRASE = r"(?:[^.;()|]|\.(?=\d))"  # sentence text; a decimal point does not end it
_CONVERTIBLE_ISSUANCE = re.compile(
    r"\$\s?(?P<principal>\d[\d,]*(?:\.\d+)?)\s*(?P<scale>million|billion)\s+(?:in\s+)?"
    r"aggregate\s+principal\s+amount\s+of\s+(?:(?:our|its|the)\s+)?"
    rf"(?P<description>{_PHRASE}{{0,160}}?\bconvertible\b{_PHRASE}{{0,80}}?"
    rf"\b(?:notes|debentures)\b{_PHRASE}{{0,60}}?)"
    rf"\s*\(\s*(?:the\s+)?[{_QUOTES}]+(?P<term>[^{_QUOTES}()|]{{1,60}})[{_QUOTES}]+\s*\)",
    re.I,
)
_NAMED_CONVERTIBLE = re.compile(
    r"(?:\b(?P<rate>\d+(?:\.\d+)?)\s?%\s+)?(?:(?:unsecured|senior|subordinated)\s+)*"
    r"\bconvertible\s+(?:(?:senior|subordinated|unsecured)\s+)*(?:notes|debentures|bonds)\s+"
    r"due\s+(?P<year>(?:19|20)\d{2})\b"
    r"|\b(?P<defined_year>(?:19|20)\d{2})\s+convertible\s+(?:(?:senior|subordinated)\s+)?"
    r"(?:notes|debentures|bonds)\b",
    re.I,
)
_GENERIC_CONVERTIBLE_DEBT = re.compile(
    r"\bconvertible\s+(?:(?:senior|subordinated|unsecured)\s+)*(?:notes?|debentures?|debt)\b",
    re.I,
)
_NON_DEBT_CONVERTIBLE = re.compile(
    r"\bpreferred\b|\bexchangeable\b|\bwarrants?\s+to\s+purchase\b"
    r"|\b(?:stock|shares)\s+(?:are|is)\s+convertible\b",
    re.I,
)
_UNLISTED_CONVERTIBLE = re.compile(
    r"\bconvertible\s+(?:promissory|bridge|related[- ]party|loans?|term\s+loans?|"
    r"credit\s+facilit(?:y|ies))\b"
    r"|\bconvertible\s+(?:notes?|debentures?)\s+(?:payable\s+to|issued\s+to|held\s+by)\b",
    re.I,
)
_EXTINGUISHED = re.compile(
    r"\b(?:maturity|matured|repaid|repayment|retired|redeemed|settled|extinguished)\b", re.I
)
_TABLE_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _number(value: object) -> Decimal | None:
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None


def _rate_text(value: str | None) -> str | None:
    number = _number(value) if value is not None else None
    return format(number.normalize(), "f") if number is not None else None


def _table_value(cell: str) -> Decimal | None:
    if re.fullmatch(r"[-—–]", cell):
        return Decimal("0")
    return Decimal(cell.replace(",", "")) if _TABLE_NUMBER.fullmatch(cell) else None


def _debt_note_rows(
    text: str, total_line: str, period_end: date
) -> tuple[Decimal, list[tuple[str, Decimal]]] | None:
    """The complete current-column rows summing to one reconciled debt-note total row."""
    lines = text.split("\n")
    positions = [index for index, line in enumerate(lines) if line.strip() == total_line.strip()]
    if len(positions) != 1:
        return None
    total_values = [cell.strip() for cell in total_line.split("|")[1:]]
    total_values = [cell for cell in total_values if cell and cell != "$"]
    total = _table_value(total_values[0]) if total_values else None
    if total is None:
        return None
    rows: list[tuple[str, Decimal]] = []
    for line in reversed(lines[max(0, positions[0] - 30) : positions[0]]):
        cells = [cell.strip() for cell in line.split("|")]
        values = [cell for cell in cells[1:] if cell and cell != "$"]
        if len(cells) < 2 or not values:
            return None
        if re.fullmatch(_SOURCE_DATE, values[0]) or cells[0].casefold().startswith("(in "):
            # The header's first column must be the balance-sheet date of the total.
            if _source_date(values[0]) != period_end or not rows:
                return None
            return (total, rows) if sum(value for _, value in rows) == total else None
        value = _table_value(values[0])
        if value is None or not cells[0]:
            return None
        rows.append((" ".join(cells[0].split()), value))
    return None


def _conversion_terms(text: str, term: str, period_end: date) -> dict[str, str] | None:
    """The stated conversion price and rate, confirmed unchanged at the balance-sheet date."""
    lines = [line for line in text.split("\n") if term.casefold() in line.casefold()]
    prices = {
        Decimal(match["price"].replace(",", ""))
        for line in lines
        for match in re.finditer(
            r"\bconversion price of (?:approximately )?\$\s?(?P<price>\d[\d,]*(?:\.\d+)?)"
            r"\s+per share\b",
            line,
            re.I,
        )
    }
    rates = {
        Decimal(match["rate"])
        for line in lines
        for match in re.finditer(
            r"\bconversion rate\b[^.]{0,120}?\b(?:was|is|of)\s+(?P<rate>\d+(?:\.\d+)?)\s+shares"
            r"\s+of\s+(?:our\s+)?common stock per \$\s?1,000 principal amount\b",
            line,
            re.I,
        )
    }
    stated_end = rf"{period_end:%B}\s+0?{period_end.day},?\s+{period_end.year}"
    unchanged = any(
        re.search(
            rf"\bAs of {stated_end}, there have been no (?:changes|adjustments) to the "
            r"(?:initial )?conversion (?:rate|price)\b",
            line,
            re.I,
        )
        for line in lines
    )
    if len(prices) != 1 or len(rates) != 1 or not unchanged:
        return None
    price, rate = prices.pop(), rates.pop()
    if rate <= 0 or abs(Decimal("1000") / rate - price) > Decimal("0.01"):
        return None
    return {"conversion_price": str(price), "conversion_rate_per_1000": str(rate)}


def _defined_convertible_debt(text: str) -> dict[str, dict[str, Any]] | None:
    """Defined convertible-debt terms, each with its stated principal, rate and due year."""
    issued: dict[str, dict[str, Any]] = {}
    for match in _CONVERTIBLE_ISSUANCE.finditer(text):
        term = " ".join(match["term"].split())
        # The defined term must be distinctive: it names the year or the conversion feature.
        if _NON_DEBT_CONVERTIBLE.search(match["description"]) or not re.search(
            r"\b(?:(?:19|20)\d{2}|convertible)\b.*\b(?:notes|debentures)\b", term, re.I
        ):
            continue
        scale = (
            Decimal("1000000") if match["scale"].casefold() == "million" else Decimal("1000000000")
        )
        rate = re.search(r"(\d+(?:\.\d+)?)\s?%", match["description"])
        due = re.search(r"\bdue\s+((?:19|20)\d{2})\b", match["description"], re.I)
        identity = {
            "term": term,
            "principal": str(Decimal(match["principal"].replace(",", "")) * scale),
            "interest_rate_percent": _rate_text(rate[1]) if rate else None,
            "due_year": due[1] if due else None,
        }
        if issued.setdefault(term.casefold(), identity) != identity:
            return None  # One defined term naming two instruments is ambiguous.
    return issued


def _reported_debt_instruments(
    text: str, accession: str, metrics: dict[str, Any]
) -> tuple[date, list[dict[str, Any]], list[tuple[str, Decimal]], dict[str, dict[str, Any]]] | None:
    """Convertible debt whose principal is a component of the reconciled reported debt."""
    debt = metrics.get("debt_total")
    if not isinstance(debt, dict):
        return None
    proof = debt.get("primary_reconciliation")
    components = debt.get("components")
    if (
        not isinstance(proof, dict)
        or not isinstance(components, dict)
        or proof.get("contract") != "sec-primary-financial-presentation.v1"
        or proof.get("accession") != accession
        or debt.get("accession") != accession
        or debt.get("debt_basis") != "principal"
    ):
        return None
    try:
        period_end = date.fromisoformat(str(debt["end"]))
    except (KeyError, ValueError):
        return None
    issued = _defined_convertible_debt(text)
    if not issued:
        return None
    instruments: list[dict[str, Any]] = []
    table_rows: list[tuple[str, Decimal]] = []
    for key, component in components.items():
        component_value = _number(component.get("value")) if isinstance(component, dict) else None
        if component_value is None:
            continue
        gross_to_net = component.get("gross_to_net")
        for total_row in gross_to_net.values() if isinstance(gross_to_net, dict) else ():
            scale = _number(total_row.get("scale")) if isinstance(total_row, dict) else None
            if (
                scale not in {Decimal("1"), Decimal("1000"), Decimal("1000000")}
                or _number(total_row.get("value")) != component_value
                or not isinstance(total_row.get("source_line"), str)
            ):
                continue
            parsed = _debt_note_rows(text, total_row["source_line"], period_end)
            if parsed is None or parsed[0] * scale != component_value:
                continue
            table_rows.extend(parsed[1])
            for label, value in parsed[1]:
                identity = issued.get(label.casefold())
                if identity is not None and value * scale == Decimal(identity["principal"]):
                    instruments.append(
                        identity
                        | {
                            "debt_component": key,
                            "debt_note_row": label,
                            "debt_note_principal": str(value * scale),
                            "debt_note_total_line": total_row["source_line"],
                        }
                    )
        # A reconciled balance-sheet debt row naming the defined instrument is a component.
        for row in proof.get("liability_rows", []):
            if not isinstance(row, dict) or row.get("concept") != key:
                continue
            caption = row.get("label")
            if not isinstance(caption, str):
                continue
            named = [identity for term, identity in issued.items() if term in caption.casefold()]
            if not named and len(issued) == 1 and "convertible" in caption.casefold():
                named = list(issued.values())
            # The row carries this principal, at most 10% below it for issuance costs.
            instruments.extend(
                identity | {"debt_component": key, "balance_sheet_row": caption}
                for identity in named
                if Decimal("0.9") * Decimal(identity["principal"])
                <= component_value
                <= Decimal(identity["principal"])
            )
    unique = {item["term"].casefold(): item for item in instruments}
    return period_end, list(unique.values()), table_rows, issued


def convertible_debt_claim_dismissals(
    text: str,
    occurrences: list[dict[str, Any]],
    *,
    accession: str,
    metrics: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    """Dismiss "convertible" hits tied to convertible debt already in reported debt.

    A hit's paragraph must name only convertible notes that are either (a) defined by an
    issuance sentence whose principal equals a row of the reconciled debt note (or a
    reconciled balance-sheet debt row names it), with one stated conversion price and
    rate confirmed unchanged at the balance-sheet date, or (b) notes due before the
    balance-sheet year whose sentence states their maturity or repayment and which no
    reconciled debt row lists. A generic "convertible notes" reference ties only when
    every named convertible note in the filing is (a) or (b). Conversion dilution is
    not dismissed: the conversion prices travel with the claim resolution, and the
    underwriter holds unless the current price and the base value per share are both
    below every one. Preferred, exchangeable and warrant-bearing convertibles stay held.
    """
    if not any(item.get("term") == "convertible" for item in occurrences):
        return occurrences, [], None
    reported = _reported_debt_instruments(text, accession, metrics)
    if reported is None:
        return occurrences, [], None
    period_end, in_debt, table_rows, issued = reported
    instruments: list[dict[str, Any]] = []
    for item in in_debt:
        terms = _conversion_terms(text, item["term"], period_end)
        if terms is not None:
            shares = (
                Decimal(item["principal"])
                / Decimal("1000")
                * Decimal(terms["conversion_rate_per_1000"])
            )
            instruments.append(item | terms | {"if_converted_shares": str(shares)})
    if not instruments:
        return occurrences, [], None
    # Every defined convertible term, so one not proven in debt holds its paragraph.
    defined_terms = re.compile(
        r"\b(?:" + "|".join(re.escape(item["term"]) for item in issued.values()) + r")\b", re.I
    )
    listed_years = {
        year
        for label, _ in table_rows
        if "convertible" in label.casefold()
        for year in re.findall(r"\b(?:19|20)\d{2}\b", label)
    }

    def identity(match: re.Match[str]) -> tuple[str, str | None]:
        return match["year"] or match["defined_year"], _rate_text(match["rate"])

    def same(item: dict[str, Any], year: str, rate: str | None) -> bool:
        # A named note ties by due year and stated rate; a year alone can be another tranche.
        return rate is not None and (item["due_year"], item["interest_rate_percent"]) == (
            year,
            rate,
        )

    lines = text.split("\n")
    matured: dict[tuple[str, str | None], str] = {}
    for line in lines:
        for match in _NAMED_CONVERTIBLE.finditer(line):
            year, rate = identity(match)
            if (
                not match["year"]
                or rate is None
                or int(year) >= period_end.year
                or year in listed_years
                or any(same(item, year, rate) for item in in_debt)
            ):
                continue
            left, right = _sentence_bounds(line, match.start(), match.end())
            sentence = line[left:right]
            if _EXTINGUISHED.search(sentence) and not _NONE_CONTRADICTION.search(sentence):
                matured[(year, rate)] = sentence.strip()

    def resolve(match: re.Match[str]) -> str | None:
        year, rate = identity(match)
        if any(same(item, year, rate) for item in instruments):
            return "already_in_reported_debt"
        if rate is not None and (year, rate) in matured:
            return "instrument_not_outstanding"
        return None

    def named(line: str) -> list[str | None]:
        return [
            resolve(match) for match in _NAMED_CONVERTIBLE.finditer(defined_terms.sub(" ", line))
        ]

    priced = {item["term"].casefold() for item in instruments}
    # A generic "convertible notes" reference ties only to a complete inventory: the
    # reconciled debt note lists every outstanding borrowing, each defined or named
    # convertible is priced or matured, and no other convertible borrowing is described.
    inventory_complete = (
        any("debt_note_row" in item for item in instruments)
        and set(issued) <= priced
        and all(
            any(term in label.casefold() for term in priced)
            for label, _ in table_rows
            if "convertible" in label.casefold()
        )
        and not _UNLISTED_CONVERTIBLE.search(text)
        and all(None not in named(line) for line in lines)
    )

    def line_reason(line: str) -> str | None:
        if _NON_DEBT_CONVERTIBLE.search(line):
            return None
        terms = {match[0].casefold() for match in defined_terms.finditer(line)}
        if not terms <= priced:
            return None  # Reported debt without stated conversion terms stays held.
        residual = defined_terms.sub(" ", line)
        reasons = [resolve(match) for match in _NAMED_CONVERTIBLE.finditer(residual)]
        reasons.extend("already_in_reported_debt" for _ in terms)
        if _GENERIC_CONVERTIBLE_DEBT.search(_NAMED_CONVERTIBLE.sub(" ", residual)):
            # A generic reference ties only to a fully identified convertible inventory.
            reasons.append("already_in_reported_debt" if inventory_complete else None)
        if not reasons or None in reasons:
            return None
        return (
            "already_in_reported_debt"
            if "already_in_reported_debt" in reasons
            else "instrument_not_outstanding"
        )

    retained: list[dict[str, Any]] = []
    dismissed: list[dict[str, Any]] = []
    for item in occurrences:
        start, end = item.get("evidence_start"), item.get("evidence_end")
        reason = (
            line_reason(_containing_line(text, start, end)[2])
            if item.get("term") == "convertible"
            and isinstance(start, int)
            and isinstance(end, int)
            and 0 <= start < end <= len(text)
            else None
        )
        if reason is None:
            retained.append(item)
        else:
            dismissed.append(item | {"resolution": "dismissed", "resolution_reason": reason})
    if not dismissed:
        return occurrences, [], None
    return (
        retained,
        dismissed,
        {
            "contract": CONVERTIBLE_DEBT_CONTRACT,
            "accession": accession,
            "period_end": period_end.isoformat(),
            "instruments": instruments,
            "matured_instruments": [
                {"due_year": year, "interest_rate_percent": rate, "evidence_text": evidence}
                for (year, rate), evidence in sorted(matured.items(), key=str)
            ],
            "inventory_complete": inventory_complete,
            "dilution_policy": (
                "Principal is already deducted in reported debt. If-converted dilution is "
                "not dismissed: the underwriter holds unless the current price and the base "
                "value per share are both below every stated conversion price."
            ),
        },
    )


def scan_claim_occurrences(
    text: str,
    form: str,
    *,
    max_occurrences: int = MAX_CLAIM_OCCURRENCES,
) -> ClaimOccurrenceScan:
    """Classify every bounded senior-claim term occurrence without inferring materiality."""

    if max_occurrences < 1:
        raise ValueError("max_occurrences must be positive")
    retained: list[dict[str, object]] = []
    dismissed: list[dict[str, object]] = []
    observed_count = 0
    overflow = False
    for match in _CLAIM_PATTERN.finditer(text):
        observed_count += 1
        if observed_count > max_occurrences:
            overflow = True
            break
        start, end = match.span()
        context_start, context_end, context = _bounded_context(text, start, end, radius=240)
        reason = _dismissal_reason(text, form, start, end)
        occurrence: dict[str, object] = {
            "term": match.group(0).casefold(),
            "evidence_start": start,
            "evidence_end": end,
            "evidence_text": text[start:end],
            "context_start": context_start,
            "context_end": context_end,
            "context_text": context,
            "resolution": "dismissed" if reason is not None else "review_required",
            "resolution_reason": reason or "ambiguous_or_material_claim_term",
        }
        (dismissed if reason is not None else retained).append(occurrence)
    return ClaimOccurrenceScan(
        retained=tuple(retained),
        dismissed=tuple(dismissed),
        overflow=overflow,
        observed_count=observed_count,
    )


def receivables_earnings_incidence(text: str, period_end: date) -> dict[str, Any] | None:
    """Locate a current receivables-sale expense, without certifying a cash claim bound."""
    cover = _PERIODIC_COVER.search(text)
    headings = list(re.finditer(r"(?m)^\d+\. Accounts Receivable\s*$", text))
    if cover is None or _source_date(cover[1]) != period_end or len(headings) != 1:
        return None
    start = headings[0].start()
    following = re.search(r"(?m)^\d+\. [A-Z]", text[headings[0].end() :])
    if following is None:
        return None
    end = headings[0].end() + following.start()
    if end - start > 12000:
        return None
    note = "\n".join(" ".join(line.split()) for line in text[start:end].splitlines())
    entity = re.search(r"The program is conducted through ([A-Za-z][A-Za-z &-]{1,80}) LLC\b", note)
    if entity is None:
        return None
    spe = re.escape(entity[1])
    # Each assertion is an affirmative source sentence. Modal/negated alternatives hold.
    assertions = (
        r"On " + _SOURCE_DATE + r", the Company entered into an amendment to its existing "
        r'Receivables Purchase Agreement \("Amended RPA"\)\.',
        r"Under the Amended RPA, the Company continuously sells its interest in designated "
        r"pools of trade accounts receivables, at a discount, to a special purpose entity, "
        r"which in turn sells certain of the receivables to unaffiliated financial institutions "
        r'\("unaffiliated financial institutions"\) on a monthly basis\.',
        r"Accordingly, " + spe + r" is included in the Company[’']s Consolidated "
        r"Condensed Financial Statements\.",
        r"The purchase price is received in cash when the receivables are sold, and fees "
        r"charged relating to this balance are recorded to other \(income\) expense\.",
        r"Certain unsold receivables held by "
        + spe
        + r" serve as collateral to unaffiliated financial institutions\.",
        r"The Amended RPA matures on " + _SOURCE_DATE + r"\.",
        r"In return for these sales, the Company receives a cash payment equal to the face "
        r"value of the receivables and is charged a fee of Secured Overnight Financing Rate "
        r"\([“\"]SOFR[”\"]\) plus \d+(?:\.\d+)? basis points against the sold receivable balance\.",
        r"Any accounts receivables held by " + spe + r" would likely not be available to "
        r"other creditors of the Company in the event of bankruptcy or insolvency proceedings "
        r"relating to the Company until the outstanding balances under the RPA are satisfied\.",
        r"Additionally, the financial obligations of " + spe + r" to the unaffiliated "
        r"financial institutions under the program are limited to the assets it owns and "
        r"there is no recourse to the Company for receivables that are uncollectible as a "
        r"result of the insolvency of " + spe + r" or its inability to pay the account debtors\.",
    )
    supported = [re.search(r"(?:^|\. |\n)(" + pattern + r")", note) for pattern in assertions]
    if not all(supported):
        return None
    # Parse the whole note: a blacklist cannot prove that an extra parent obligation is absent.
    residual = note
    for match in supported:
        assert match is not None
        residual = residual.replace(match[1], "", 1)
    residual = re.sub(
        r"The Company continues servicing the receivables which were sold and in exchange "
        r"receives a servicing fee from " + spe + r" under the program\.",
        "",
        residual,
    )
    residual = re.sub(
        r"(?m)^(?:\d+\. Accounts Receivable|\d+|Table of Contents|[| ]+|"
        r"[| ]+" + _SOURCE_DATE + r"[| ]+" + _SOURCE_DATE + r"[| ]*|"
        r"(?:Accounts receivable(?:, net)?|Allowance for doubtful accounts)[ |$\d,().—–-]+)$",
        "",
        residual,
    )
    residual = " ".join(residual.split())
    amount = r"\$ [\d,]+(?:\.\d+)?"
    observations = (
        r"The Company may sell certain US-originated accounts receivable balances to a "
        r"maximum amount of " + amount + r" plus an additional " + amount + r" accordion "
        r"feature that is uncommitted and subject to certain additional conditions\.",
        r"The program is conducted through " + spe + r' LLC \("' + spe + r'"\), an entity '
        r"structured to be bankruptcy remote\.",
        r"The Company is deemed the primary beneficiary of " + spe + r" as the Company has "
        r"both the power to direct the activities that most significantly impact the entity[’']s "
        r"economic performance and the obligation to absorb losses or the right to receive the "
        r"benefits that could potentially be significant to the entity from the transfer of the "
        r"trade accounts receivables into the special purpose entity\.",
        r"Receivables sold to unaffiliated financial institutions under the program are excluded "
        r"from [“\"]Accounts receivable, net[”\"] on the Company[’']s Consolidated Condensed "
        r"Balance Sheets, and cash receipts are reflected as cash provided by operating activities "
        r"on the Consolidated Condensed Statements of Cash Flows\.",
        r"These unsold receivables are included in [“\"]Accounts receivable, net[”\"] in the "
        r"Company[’']s Consolidated Condensed Balance Sheets\.",
        r"During the (?:first|second|third|fourth) quarter of fiscal \d{4}, the Company sold "
        + amount
        + r" of accounts receivables for "
        + amount
        + r" in (?:net )?proceeds to an "
        r"unaffiliated financial institution, of which "
        + amount
        + r" were collected as of "
        + _SOURCE_DATE
        + r"\.",
        r"Total collateralized accounts receivables of approximately " + amount + r" were held "
        r"by " + spe + r" at " + _SOURCE_DATE + r"\.",
    )
    for pattern in observations:
        residual = re.sub(pattern, "", residual)
    if residual.strip():
        return None
    reference = re.compile(
        r"The decrease in primary operating capital percentage at "
        + _SOURCE_DATE
        + r" compared to "
        + _SOURCE_DATE
        + r" was primarily due to higher amounts of "
        r"receivables securitized from the Amended Receivables Purchase Agreement \(Amended RPA\)\."
    )
    references = list(reference.finditer(text))
    if len(references) != 1:
        return None
    spans = [(start, end), references[0].span()]
    for mention in re.finditer(r"\bRPA\b|receivables purchase agreement|" + spe, text, re.I):
        if not any(left <= mention.start() < mention.end() <= right for left, right in spans):
            return None
    claims = list(
        re.finditer(
            r'Receivables (?P<claim>Purchase Agreement) \((?:"Amended RPA"|Amended RPA)\)', text
        )
    )
    if len(claims) != 2:
        return None
    return {
        "contract": "receivables-sale-recognized-expense.v1",
        "period_end": period_end.isoformat(),
        "entity": entity[1],
        "source_spans": [
            {"start": left, "end": right, "text": text[left:right]} for left, right in spans
        ],
        "claim_spans": [
            {"start": claim.start("claim"), "end": claim.end("claim")} for claim in claims
        ],
        "risks": [match[1] for match in supported[4:] if match is not None],
        "incidence": (
            "Recognized program fees remain in common earnings. No sale proceeds, collateral "
            "or cash are added; conditional nonrecourse is not a universal parent guarantee "
            "absence or a bound on future fees."
        ),
    }


def reproduce_primary_component_rows(text: str, rows: dict[str, Any]) -> bool:
    """Reproduce the normalizer's exact displayed monetary cells in authenticated text."""
    lines = set(text.splitlines())
    try:
        for row in rows.values():
            line = row["source_line"]
            if line not in lines:
                return False
            cells = line.split("|")
            column = row["column_index"]
            if not isinstance(column, int) or not 0 < column < len(cells):
                return False
            displayed = re.sub(r"[\s,$]", "", cells[column])
            if displayed.startswith("(") and not displayed.endswith(")"):
                if column + 1 >= len(cells) or cells[column + 1].strip() != ")":
                    return False
                displayed += ")"
            negative = displayed.startswith("(") and displayed.endswith(")")
            value = Decimal("0" if displayed in {"—", "-", "–"} else displayed.strip("()"))
            scale = Decimal(row["scale"])
            tagged = Decimal(row["value"])
            if (
                not value.is_finite()
                or not tagged.is_finite()
                or scale not in _ALLOWED_SCALES
                or abs(value * scale) != abs(tagged)
                or (-value if negative else value) * scale != Decimal(row["cash_value"])
                or cells[0].strip().casefold() != row["source_text"]
            ):
                return False
    except (KeyError, InvalidOperation, TypeError, IndexError):
        return False
    return True


def resolve_primary_investing_capex(
    text: str, period: dict[str, Any], component_values: dict[str, Decimal]
) -> dict[str, object] | None:
    """Reproduce all selected cash rows in the authenticated investing interval."""
    try:
        rows = period["investing_rows"]
        blanks = period["comparative_blank_rows"]
        subtotal = period["cash_subtotal"]
        lines = period["source_lines"]
        if (
            not isinstance(rows, list)
            or not rows
            or not isinstance(blanks, list)
            or not isinstance(lines, list)
            or len(lines) < 3
            or any(not isinstance(row, dict) for row in rows + blanks)
            or any(not isinstance(line, str) for line in lines)
            or text.count("\n".join(lines)) != 1
            or not re.fullmatch(
                PRIMARY_INVESTING_HEADER_PATTERN, lines[0].split("|")[0].strip(), re.I
            )
            or subtotal["source_line"] != lines[-1]
            or subtotal["concept"] != "NetCashProvidedByUsedInInvestingActivities"
            or not re.fullmatch(
                PRIMARY_INVESTING_SUBTOTAL_PATTERN,
                re.sub(r"[()]", "", subtotal["source_text"]),
            )
            or len({row["source_line"] for row in rows + blanks}) != len(rows + blanks)
            or not reproduce_primary_component_rows(
                text, {str(i): row for i, row in enumerate(rows + [subtotal])}
            )
        ):
            return None
        known_lines = {row["source_line"] for row in rows + blanks}
        for line in lines[1:-1]:
            if line in known_lines:
                continue
            # Empty separators and text-only section labels have no cash cell.
            if any(cell.strip() for cell in line.split("|")[1:]):
                return None
        for blank in blanks:
            if blank["source_line"] not in lines[1:-1] or blank["source_line"].split("|")[
                blank["column_index"]
            ].strip() not in {"", "—", "–", "-"}:
                return None
        components = {}
        for row in rows:
            classification = primary_investing_row_classification(row)
            if (
                row["source_line"] not in lines[1:-1]
                or classification is None
                or classification == "unclassified"
                or classification != row["classification"]
                or row["column_index"] != subtotal["column_index"]
                or row["context_id"] != subtotal["context_id"]
            ):
                return None
            if classification.startswith("capital_expenditure_"):
                if classification in components:
                    return None
                components[classification] = -Decimal(row["cash_value"])
        if (
            components != component_values
            or "capital_expenditure_reported_total" in components
            or sum((Decimal(row["cash_value"]) for row in rows), Decimal(0))
            != Decimal(subtotal["cash_value"])
        ):
            return None
        financial_scope = period["financial_investment_evidence"]
        if (
            not isinstance(financial_scope, list)
            or any(p not in text.splitlines() for p in financial_scope)
            or primary_financial_investment_scope(period, rows, financial_scope) != financial_scope
        ):
            return None
    except (KeyError, InvalidOperation, ValueError, TypeError, IndexError):
        return None
    return {
        "status": "source_reconciled_components",
        "source_lines": lines,
        "component_values": {key: str(value) for key, value in components.items()},
    }


def authenticated_treasury_income_forecast(
    fundamentals: Any,
    documents_by_id: dict[str, Any],
    issuer_cik: str,
    cutoff: datetime,
    *,
    object_store: Any = None,
) -> dict[str, Any]:
    """Assess every selected cash period from authenticated primary statements."""
    from bs4 import BeautifulSoup

    from quant_research.clock import aware_datetime
    from quant_research.processing.reverse_cash_flows import select_cash_flows
    from quant_research.services.coverage_authentication import authenticated_component_periods
    from quant_research.services.research_errors import ResearchReadinessError

    selected = select_cash_flows(fundamentals.metrics)
    operating = fundamentals.metrics.get(selected.selected_keys[0], {}) if selected else {}
    periods = (
        operating.get("components")
        if operating.get("form") == "calculated"
        else {"annual": operating}
    )
    manifest = fundamentals.metrics.get("sec_filing_evidence_manifest", {})
    if (
        not isinstance(periods, dict)
        or "annual" not in periods
        or not all(isinstance(period, dict) for period in periods.values())
        or not isinstance(manifest, dict)
        or cutoff.tzinfo is None
        or aware_datetime(fundamentals.as_of) > cutoff
    ):
        raise ValueError("treasury forecast requires authenticated annual source scope")
    entries = manifest.get("documents", [])
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError("treasury forecast source inventory differs")
    declared = {}
    for name, period in periods.items():
        matches = [entry for entry in entries if entry.get("accession") == period.get("accession")]
        if len(matches) != 1:
            raise ValueError("treasury forecast source membership differs")
        entry = matches[0]
        document = documents_by_id.get(str(entry.get("document_id")))
        if document is None:
            raise ValueError("treasury forecast original unavailable")
        declared[name] = period | {
            "primary_reconciliation": {
                "contract": "sec-primary-financial-presentation.v1",
                "accession": period["accession"],
                "raw_sha256": entry.get("sha256"),
                "accepted_at": entry.get("public_available_at", entry.get("accepted_at")),
                "source_url": document.canonical_url,
            }
        }
    contract = "sec-treasury-income-assessment.v1"
    sources = authenticated_component_periods(
        {"contract": contract, "periods": declared},
        contract,
        fundamentals,
        documents_by_id,
        issuer_cik,
        cutoff,
    )
    if not sources:
        raise ValueError("treasury forecast filing authentication failed")
    if any(
        value is None or aware_datetime(value) > cutoff
        for source in sources.values()
        for value in (source.published_at, source.first_seen_at, source.retrieved_at)
    ):
        raise ValueError("treasury forecast source not observed by cutoff")
    if (
        set(sources) not in ({"annual"}, {"annual", "current_ytd", "prior_ytd"})
        or str(sources["annual"].provider_metadata.get("form")) != "10-K"
        or any(
            str(sources[name].provider_metadata.get("form")) != "10-Q"
            for name in ("current_ytd", "prior_ytd")
            if name in sources
        )
        or len({str(document.id) for document in sources.values()}) > 2
    ):
        raise ValueError("treasury forecast requires annual and current originals")
    if object_store is None:
        from quant_research.config import get_settings
        from quant_research.storage import ObjectStore

        object_store = ObjectStore(get_settings())
    read = getattr(object_store, "get_immutable_for_decision", None)
    if read is None:
        raise ResearchReadinessError("treasury_forecast_original_unavailable:capability")
    receipt: dict[str, Any] = {
        "contract": contract,
        "source": declared["annual"]["primary_reconciliation"],
        "document_id": str(sources["annual"].id),
        "document_ids": sorted({str(document.id) for document in sources.values()}),
        "annual_operating_period": periods["annual"],
        "period_inventory": {},
    }
    soups = {}
    try:
        for name, document in sources.items():
            key = str(document.id)
            if key not in soups:
                try:
                    raw = read(document.object_key, maximum_bytes=100_000_000, timeout_seconds=10)
                except OSError as error:
                    raise ResearchReadinessError(
                        "treasury_forecast_original_unavailable"
                    ) from error
                except ValueError as error:
                    raise ValueError("treasury forecast original integrity check failed") from error
                if not isinstance(raw, bytes) or sha256(raw).hexdigest() != document.sha256:
                    raise ValueError("treasury forecast original hash differs")
                soups[key] = BeautifulSoup(raw, "lxml")
            try:
                inventory = primary_treasury_period(soups[key], periods[name], issuer_cik.zfill(10))
            except ValueError as error:
                return receipt | {"status": "unresolved", "reason": str(error)}
            receipt["period_inventory"][name] = inventory | {
                "source": declared[name]["primary_reconciliation"],
                "document_id": key,
                "source_clocks": {
                    field: aware_datetime(getattr(document, field)).isoformat()
                    for field in ("published_at", "first_seen_at", "retrieved_at")
                },
            }
        # Gross and net disclosures have separate source-incidence contracts.
        if "current_ytd" in sources:
            try:
                forecast = primary_treasury_income_forecast(
                    soups[str(sources["annual"].id)], periods["annual"], issuer_cik.zfill(10)
                )
            except ValueError:
                pass
            else:
                try:
                    gross_forecast = gross_treasury_income_forecast(
                        forecast, receipt["period_inventory"]
                    )
                except ValueError:
                    pass
                else:
                    return gross_forecast | receipt
                try:
                    scope = primary_treasury_income_scope(
                        soups[str(sources["current_ytd"].id)],
                        periods,
                        issuer_cik.zfill(10),
                        Decimal(forecast["value"]),
                    )
                except ValueError:
                    pass
                else:
                    try:
                        forecast = depleted_treasury_residual_forecast(
                            forecast, scope, receipt["period_inventory"]
                        )
                    except ValueError as error:
                        return receipt | {"status": "unresolved", "reason": str(error)}
                    return (
                        forecast
                        | receipt
                        | {
                            "current_scope": scope
                            | {
                                "source": declared["current_ytd"]["primary_reconciliation"],
                                "document_id": str(sources["current_ytd"].id),
                            },
                        }
                    )
        try:
            return receipt | primary_treasury_assessment(receipt["period_inventory"])
        except ValueError as error:
            return receipt | {"status": "unresolved", "reason": str(error)}
    finally:
        for soup in soups.values():
            soup.decompose()


TREASURY_INCOME_ASSESSMENT_CONTRACT = "sec-treasury-income-assessment.v1"
TREASURY_CASH_YIELD_FALLBACK_METHOD = "cash_balance_yield_bound"
TREASURY_CASH_YIELD_FALLBACK_RATE = Decimal("0.05")
ASSUMED_TREASURY_FORECAST_METHODS = frozenset(
    {
        "depleted_investments_interest_and_residual_forecast",
        "matched_period_nonoperating_net_accrual",
        "gross_interest_and_residual_forecast",
        TREASURY_CASH_YIELD_FALLBACK_METHOD,
    }
)
TREASURY_CASH_YIELD_FALLBACK_LABEL = (
    "Assumed recurring treasury income deduction: 5% annual yield on the reported cash "
    "balance, above prevailing short-term yields, used because primary-statement treasury "
    "income could not be reconciled. Not measured income or a bound."
)


def treasury_cash_yield_fallback(
    fundamentals: Any,
    documents_by_id: dict[str, Any],
    cutoff: datetime,
    failure: dict[str, Any],
) -> dict[str, Any] | None:
    """Replace an unreconciled treasury assessment with a stated haircut on reported cash.

    The haircut is derived only from the selected reported cash balance and its persisted
    filing original. Missing, assumed or non-positive cash keeps the treasury hold.
    """
    from quant_research.clock import aware_datetime
    from quant_research.processing.companyfacts.capital import selected_capital_metric

    cash = selected_capital_metric(fundamentals.metrics, "cash")
    accession = cash.get("accession")
    manifest = fundamentals.metrics.get("sec_filing_evidence_manifest")
    entries = manifest.get("documents") if isinstance(manifest, dict) else None
    try:
        balance = Decimal(str(cash.get("value")))
    except (InvalidOperation, ValueError):
        return None
    if (
        cash.get("status") not in {"reported", "derived"}
        or cash.get("currency") != "USD"
        or not isinstance(accession, str)
        or not accession
        or not balance.is_finite()
        or balance <= 0
        or not isinstance(entries, list)
        or cutoff.tzinfo is None
        or aware_datetime(fundamentals.as_of) > cutoff
    ):
        return None
    matches = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("accession") == accession
        and entry.get("status") == "persisted"
    ]
    document = (
        documents_by_id.get(str(matches[0].get("document_id"))) if len(matches) == 1 else None
    )
    if document is None or any(
        getattr(document, field, None) is None or aware_datetime(getattr(document, field)) > cutoff
        for field in ("published_at", "first_seen_at", "retrieved_at")
    ):
        return None
    document_id = str(document.id)
    return {
        "contract": TREASURY_INCOME_ASSESSMENT_CONTRACT,
        "status": "assumed",
        "method": TREASURY_CASH_YIELD_FALLBACK_METHOD,
        "interest_treatment": "retain_paid_interest",
        "currency": "USD",
        "value": str(balance * TREASURY_CASH_YIELD_FALLBACK_RATE),
        "annual_yield": str(TREASURY_CASH_YIELD_FALLBACK_RATE),
        "cash_balance": str(balance),
        "assumption_label": TREASURY_CASH_YIELD_FALLBACK_LABEL,
        "source": {
            "metric": "cash",
            "accession": accession,
            "metric_id": cash.get("metric_id"),
            "concept": cash.get("concept"),
            "end": cash.get("end"),
            "value": cash.get("value"),
            "status": cash.get("status"),
            "source_url": document.canonical_url,
        },
        "document_id": document_id,
        "document_ids": [document_id],
        "fallback_from": {
            "status": str(failure.get("status")),
            "reason": str(failure.get("reason")),
        },
    }


def resolved_treasury_income_assessment(
    fundamentals: Any,
    documents_by_id: dict[str, Any],
    issuer_cik: str,
    cutoff: datetime,
    *,
    object_store: Any = None,
) -> dict[str, Any]:
    """Treasury assessment shared by the screen, underwriting and valuation publication.

    An unreconciled primary-statement assessment falls back to the cash-yield haircut so
    every consumer derives the identical receipt from the same inputs.
    """
    from quant_research.services.research_errors import ResearchReadinessError

    try:
        assessment = authenticated_treasury_income_forecast(
            fundamentals, documents_by_id, issuer_cik, cutoff, object_store=object_store
        )
    except (ValueError, ResearchReadinessError) as error:
        assessment = {"status": "unresolved", "reason": str(error)}
    if assessment.get("status") != "unresolved":
        return assessment
    fallback = treasury_cash_yield_fallback(fundamentals, documents_by_id, cutoff, assessment)
    return fallback if fallback is not None else assessment


def treasury_assessment_supports_valuation(assessment: object) -> bool:
    """No identified treasury income, or an explicit forecast deducted with paid interest."""
    if (
        not isinstance(assessment, dict)
        or assessment.get("contract") != TREASURY_INCOME_ASSESSMENT_CONTRACT
    ):
        return False
    if assessment.get("status") == "not_identified":
        return True
    try:
        value = Decimal(str(assessment.get("value")))
    except (InvalidOperation, ValueError):
        return False
    return (
        assessment.get("status") == "assumed"
        and assessment.get("method") in ASSUMED_TREASURY_FORECAST_METHODS
        and assessment.get("interest_treatment") == "retain_paid_interest"
        and value.is_finite()
        and value > 0
        and isinstance(assessment.get("source"), dict)
        and isinstance(assessment["source"].get("accession"), str)
        and isinstance(assessment.get("document_ids"), list)
        and bool(assessment["document_ids"])
        and bool(assessment.get("assumption_label"))
    )


def authenticated_current_capital_documents(
    fundamentals: Any,
    documents_by_id: dict[str, Any],
    issuer_cik: str,
    cutoff: datetime,
    *,
    require_cash: bool = True,
    object_store: Any = None,
) -> dict[str, Any]:
    """Bind selected balance originals independently of the selected cash-flow periods."""
    from quant_research.clock import aware_datetime
    from quant_research.services.sec_filing_evidence import (
        issuer_filing_manifest_hash,
        manifest_entry_authentication_failure,
    )

    metrics = fundamentals.metrics
    if (
        metrics.get("current_capital_reconciliation", {}).get("contract")
        == "sec-native-parent-capital.v1"
    ):
        from quant_research.services.issuer_financial_evidence import (
            authenticated_sec_native_parent_metrics,
        )
        from quant_research.services.research_errors import ResearchReadinessError

        reproduced = authenticated_sec_native_parent_metrics(
            fundamentals, documents_by_id, issuer_cik, cutoff, object_store=object_store
        )
        if require_cash or reproduced["share_count_quality"]["status"] != "ok":
            raise ResearchReadinessError(reproduced["current_capital_reconciliation"]["reason"])
        return {}
    if (
        metrics.get("current_capital_reconciliation", {}).get("contract")
        == "ifrs-parent-capital.v1"
    ):
        from quant_research.services.issuer_financial_evidence import (
            authenticated_ifrs_parent_metrics,
        )

        authenticated_ifrs_parent_metrics(
            fundamentals,
            documents_by_id,
            issuer_cik,
            cutoff,
            object_store=object_store,
        )
        if require_cash:
            from quant_research.services.research_errors import ResearchReadinessError

            raise ResearchReadinessError("IFRS_current_funding_and_mandatory_claims_review")
        return {}
    manifest = metrics.get("sec_filing_evidence_manifest")
    if not isinstance(manifest, dict) or not isinstance(manifest.get("documents"), list):
        raise ValueError("current capital source manifest structure differs")
    entries = manifest["documents"]
    if not all(isinstance(entry, dict) for entry in entries):
        raise ValueError("current capital source inventory structure differs")
    if "manifest_hash" in manifest and (
        not isinstance(manifest.get("cutoff"), str)
        or datetime.fromisoformat(manifest["cutoff"]).tzinfo is None
    ):
        raise ValueError("current capital source manifest cutoff differs")
    if "manifest_hash" in manifest and (
        manifest.get("manifest_hash") != issuer_filing_manifest_hash(manifest)
        or manifest.get("issuer_cik") != issuer_cik.zfill(10)
        or manifest.get("issuer_security_id") != str(fundamentals.security_id)
        or aware_datetime(datetime.fromisoformat(manifest["cutoff"])) > cutoff
    ):
        raise ValueError("current capital source manifest identity differs")
    current_shares = metrics.get("current_shares")
    if not isinstance(current_shares, dict):
        raise ValueError("current capital share source structure differs")
    class_proof = current_shares.get("class_share_reconciliation")
    if class_proof is not None:
        if (
            not isinstance(class_proof, dict)
            or class_proof.get("contract") != "primary-equal-economic-class-shares.v1"
            or class_proof.get("issuer_cik") != issuer_cik.zfill(10)
            or manifest.get("complete") is not True
            or manifest.get("latest_periodic_accession") != metrics["current_shares"]["accession"]
        ):
            raise ValueError("class rights source coverage differs")
        rights = class_proof.get("rights")
        if (
            not isinstance(rights, dict)
            or not isinstance(rights.get("accession"), str)
            or not isinstance(rights.get("accepted_at"), str)
            or not isinstance(class_proof.get("source_documents"), list)
        ):
            raise ValueError("class rights original proof structure differs")
        annuals = [entry for entry in entries if entry.get("form") == "10-K"]
        if not annuals or max(
            annuals, key=lambda entry: entry.get("public_available_at", entry["accepted_at"])
        ).get("accession") != rights.get("accession"):
            raise ValueError("class rights are not the selected latest annual source")
        start = datetime.fromisoformat(str(manifest.get("window_start")))
        rights_at = datetime.fromisoformat(rights["accepted_at"])
        if start.tzinfo is None or rights_at.tzinfo is None or start > rights_at:
            raise ValueError("class rights amendment coverage is incomplete")
        for entry in entries:
            public = datetime.fromisoformat(
                str(entry.get("public_available_at", entry["accepted_at"]))
            )
            if public <= rights_at:
                continue
            document = documents_by_id.get(str(entry.get("document_id")))
            accepted = datetime.fromisoformat(entry["accepted_at"])
            if (
                document is None
                or manifest_entry_authentication_failure(
                    entry,
                    document,
                    accession=entry["accession"],
                    form=entry["form"],
                    primary_document=entry["primary_document"],
                    issuer_cik=issuer_cik,
                    accepted_at=accepted,
                    public_available_at=public,
                    manifest_cutoff=cutoff,
                    source_documents=documents_by_id,
                    decision_cutoff=min(cutoff, aware_datetime(fundamentals.as_of)),
                )
                is not None
            ):
                raise ValueError("class rights amendment inventory is unauthenticated")
            if re.search(
                r"\bItem\s+(?:3\.03|5\.03)\b|"
                r"\b(?:amend|alter|modif|chang)\w*.{0,120}\b"
                r"(?:dividend|liquidation|conversion) rights\b|"
                r"\b(?:dividend|liquidation|conversion) rights\b.{0,120}\b"
                r"(?:amend|alter|modif|chang)\w*",
                document.normalized_text,
                re.I,
            ):
                raise ValueError("class rights amendment requires reconciliation")
        originals = authenticated_financial_source_documents(
            fundamentals,
            documents_by_id,
            class_proof["source_documents"],
            issuer_cik,
            cutoff,
            object_store,
        )
        reproduced_class = primary_common_class_shares(
            {"cik": issuer_cik},
            aware_datetime(fundamentals.as_of),
            [raw for raw in originals if raw.provider_id == metrics["current_shares"]["accession"]],
            [raw for raw in originals if raw.provider_id == rights["accession"]],
        )
        if reproduced_class is None or any(
            metrics["current_shares"].get(key) != value for key, value in reproduced_class.items()
        ):
            raise ValueError("class share count or economic rights do not reproduce")
    result = {}
    for key in ("cash", "current_shares"):
        anchor = metrics.get(key)
        if not isinstance(anchor, dict) or not isinstance(anchor.get("accession"), str):
            raise ValueError("current capital reported source is missing")
        accession = anchor["accession"]
        matches = [entry for entry in entries if entry.get("accession") == accession]
        if len(matches) != 1:
            raise ValueError("current capital source membership differs")
        entry = matches[0]
        if not isinstance(entry.get("accepted_at"), str):
            raise ValueError("current capital source acceptance is missing")
        document = documents_by_id.get(str(entry.get("document_id")))
        accepted = datetime.fromisoformat(str(entry.get("accepted_at")))
        public = datetime.fromisoformat(str(entry.get("public_available_at", entry["accepted_at"])))
        if (
            accepted.tzinfo is None
            or public.tzinfo is None
            or document is None
            or not accepted <= public <= cutoff
            or entry.get("status") != "persisted"
            or manifest_entry_authentication_failure(
                entry,
                document,
                accession=accession,
                form=str(entry.get("form")),
                primary_document=str(entry.get("primary_document")),
                issuer_cik=issuer_cik,
                accepted_at=accepted,
                public_available_at=public,
                manifest_cutoff=cutoff,
                source_documents=documents_by_id,
                decision_cutoff=min(cutoff, aware_datetime(fundamentals.as_of)),
            )
            is not None
        ):
            raise ValueError("current capital filing authentication failed")
        if (
            not require_cash
            and key == "cash"
            and public.date() <= date.fromisoformat(metrics["current_shares"]["end"])
        ):
            continue  # Authenticated older publication cannot disclose a later completed issuance.
        result[accession] = document
    return result


def _current_capital_inventory(
    soup: Any,
    document: Any,
    metrics: dict[str, Any],
    issuer: str,
    cutoff: datetime | None,
    *,
    require_cash: bool = True,
) -> dict[str, Any] | None:
    """Reuse the authenticated decision-local original tree for transaction readback."""
    if any(not isinstance(metrics.get(key), dict) for key in ("cash", "current_shares")):
        raise ValueError("current capital reported anchors are missing")
    accessions = {metrics.get(key, {}).get("accession") for key in ("cash", "current_shares")}
    if document.provider_id not in accessions:
        return None
    if cutoff is None or cutoff.tzinfo is None:
        raise ValueError("current capital requires a decision cutoff")
    from quant_research.clock import aware_datetime

    ends = [
        date.fromisoformat(metrics[key]["end"])
        for key in ("cash", "current_shares", "debt_total")
        if metrics.get(key, {}).get("end")
    ]
    if not ends:
        raise ValueError("current capital reported anchors are missing")
    inventory = primary_capital_transactions(
        soup,
        issuer,
        {
            "contract": "sec-primary-financial-presentation.v1",
            "accession": document.provider_id,
            "source_url": document.canonical_url,
            "accepted_at": aware_datetime(document.published_at).isoformat(),
            "raw_sha256": document.sha256,
        },
        cutoff,
        min(ends),
    )
    contexts, units = primary_contexts_and_units(soup)
    from quant_research.processing.companyfacts.cash_presentation import (
        PRIMARY_SEGMENTED_CASH_CONCEPT,
        primary_segmented_cash_proof,
    )

    cash = metrics["cash"]
    cash_proof = cash.get("primary_reconciliation")
    if (
        require_cash
        and cash.get("accession") == document.provider_id
        and (
            cash.get("concept") == PRIMARY_SEGMENTED_CASH_CONCEPT
            or isinstance(cash_proof, dict)
            and cash_proof.get("contract") == "sec-segmented-unrestricted-cash.v1"
        )
    ):
        reproduced_cash = primary_segmented_cash_proof(
            soup,
            issuer,
            str(cash.get("end") or ""),
            Decimal(str(cash.get("value"))),
            inventory["source"],
        )
        if reproduced_cash is None or reproduced_cash != cash.get("primary_reconciliation"):
            raise ValueError("current capital segmented cash interpretation does not reproduce")
    declared_interpretation = metrics.get("primary_liability_statement_interpretation")
    if (
        require_cash
        and (
            declared_interpretation is not None
            or cash.get("concept") == PRIMARY_SEGMENTED_CASH_CONCEPT
            or soup.find("ix:nonfraction", attrs={"name": re.compile(r":CurrentLiabilitiesBefore")})
            is not None
        )
        and metrics["cash"].get("accession") == document.provider_id
    ):
        end = str(metrics["cash"].get("end") or "")
        interpretations: list[dict[str, Any]] = []
        statement = _primary_liability_rows(
            soup,
            partial(
                inline_primary_values,
                period_end=end,
                issuer_cik=issuer,
                contexts=contexts,
                units=units,
                require_aggregate_context=True,
            ),
            interpretations=interpretations,
        )
        if (declared_interpretation is not None or interpretations) and (
            statement is None
            or not interpretations
            or declared_interpretation
            != primary_liability_statement_interpretation(
                statement, interpretations, inventory["source"], end
            )
        ):
            raise ValueError("current capital liability subtotal interpretation does not reproduce")
    for key in ("cash", "current_shares") if require_cash else ("current_shares",):
        anchor = metrics.get(key, {})
        if anchor.get("accession") != document.provider_id:
            continue
        if key == "current_shares" and "class_share_reconciliation" in anchor:
            cover = primary_class_share_inventory(soup, issuer, cutoff)
            if cover != anchor["class_share_reconciliation"].get("cover") or (
                cover is None or cover["value"] != anchor.get("value")
            ):
                raise ValueError("current capital class cover does not reproduce")
            continue
        names = {"us-gaap:" + str(anchor.get("concept")), "dei:" + str(anchor.get("concept"))}
        values = []
        for item in soup.find_all("ix:nonfraction", attrs={"name": names}):
            if contexts.get(str(item.get("contextref"))) != (anchor.get("end"), issuer, True):
                continue
            if key == "cash" and units.get(str(item.get("unitref"))) != "iso4217:USD":
                continue
            if key == "current_shares":
                if (
                    str(item.get("name")).startswith("dei:")
                    and re.fullmatch(
                        r"https?://xbrl.sec.gov/dei/\d{4}", primary_namespace(item, "dei") or ""
                    )
                    is None
                ):
                    continue
                unit = soup.find("xbrli:unit", attrs={"id": str(item.get("unitref"))})
                children = unit.find_all(recursive=False) if unit else []
                if (
                    len(children) != 1
                    or children[0].name != "xbrli:measure"
                    or children[0].get_text(strip=True) != "xbrli:shares"
                    or any(
                        primary_namespace(node, "xbrli") != "http://www.xbrl.org/2003/instance"
                        for node in (unit, children[0])
                    )
                ):
                    continue
            number = inline_primary_number(item)
            if number is not None:
                values.append((number, str(item.get("decimals") or "INF")))
        reported = Decimal(str(anchor.get("value")))
        # A rounded narrative duplicate ("$2.0 billion", decimals -8) of the exact statement
        # fact is consistent under XBRL's duplicate rule; the exact value must still appear.
        if reported not in {number for number, _ in values} or not all(
            _consistent_duplicate(reported, number, decimals) for number, decimals in values
        ):
            raise ValueError("current capital reported anchor does not reproduce")
    return inventory


def _consistent_duplicate(reported: Decimal, number: Decimal, decimals: str) -> bool:
    if number == reported:
        return True
    try:
        places = int(decimals)
    except ValueError:
        return False  # INF or malformed precision: any difference is an inconsistency.
    return abs(number - reported) <= Decimal(5).scaleb(-places - 1)


def _authenticate_current_capital(
    metrics: dict[str, Any],
    inventories: list[dict[str, Any]],
    issuer: str,
    cutoff: datetime,
    *,
    require_cash: bool = True,
) -> None:
    from quant_research.services.research_errors import ResearchReadinessError

    declared = metrics.get("current_capital_reconciliation")
    if (
        not isinstance(declared, dict)
        or not isinstance(declared.get("source_inventory"), list)
        or any(not isinstance(source, dict) for source in declared["source_inventory"])
        or not isinstance(declared.get("component_status"), dict)
    ):
        raise ValueError("current capital transaction source structure differs")
    reproduced = reconcile_current_capital(metrics, inventories, issuer)
    if (
        isinstance(declared, dict)
        and declared.get("status") == "reconciliation_required"
        and any(
            source.get("accession")
            not in {metrics.get(key, {}).get("accession") for key in ("cash", "current_shares")}
            for source in declared.get("source_inventory", [])
        )
    ):
        raise ResearchReadinessError("unhandled_post_balance_capital_transaction")
    if (
        declared != reproduced
        if require_cash
        else (current_capital_share_proof(declared) != current_capital_share_proof(reproduced))
    ):
        raise ValueError("current capital transaction source does not reproduce")
    expected = current_capital_proforma_metrics(metrics, reproduced, cutoff)
    keys = ("cash", "current_shares", "debt_total") if require_cash else ("current_shares",)
    for key in keys:
        if metrics.get("proforma_" + key) != expected.get("proforma_" + key):
            raise ValueError("current capital pro forma arithmetic or source differs")
    if any(reproduced["component_status"][key] != "supported" for key in keys):
        raise ResearchReadinessError(str(reproduced["reason"]))


COMBINED_CAPEX_FORECAST_CONTRACT = "combined-productive-capex-forecast.v1"
PPE_ONLY_CAPEX_RESERVE_CONTRACT = "ppe-only-capex-reserve.v1"
PPE_ONLY_CAPEX_RESERVE_METHOD = "ppe_only_capex_reserve"
# Floor for undisclosed productive spending (software, intangibles) beside a PP&E-only line.
PPE_ONLY_CAPEX_RESERVE_RATE = Decimal("0.10")
# Acquisition outflow above this share of a period's PP&E capex marks a serial acquirer whose
# growth spending the reserve does not cover; it keeps the hold under its own reason.
PPE_ONLY_CAPEX_ACQUISITION_LIMIT = Decimal("0.10")
PPE_ONLY_CAPEX_ACQUISITION_HOLD = "economic_capex_acquisition_outflow_above_reserve_limit"
ASSUMED_CAPEX_FORECAST_CONTRACTS = frozenset(
    {COMBINED_CAPEX_FORECAST_CONTRACT, PPE_ONLY_CAPEX_RESERVE_CONTRACT}
)
# Investing rows a PP&E-only reserve may sit beside: none is productive spending.
_PPE_ONLY_NONPRODUCTIVE_ROWS = frozenset(
    {
        "financial_investment",
        "financial_investment_receipt",
        "business_acquisition",
        "asset_disposal",
        "unspecified_net_investing_receipt",
        "reported_zero_other_investing",
        "reported_zero_investment",
        "reported_zero_acquisition_adjustment",
    }
)


# A note that places productive spending inside other investing cash holds both forecasts.
# Software, intangible or capitalized spending anywhere in a paragraph about other investing
# activities holds; property or equipment only when a sentence places it inside them, since
# investing discussions routinely compare the separate PP&E line.
_OTHER_INVESTING_PRODUCTIVE_PARAGRAPH = re.compile(
    r"software|intangible|capitali[sz]ed|development cost", re.I
)
_OTHER_INVESTING_PRODUCTIVE_SENTENCE = re.compile(
    r"\bother investing activities\b[^.;]*?"
    r"\b(?:include[sd]?|including|consist(?:s|ed|ing)? of|comprise[sd]?|comprising"
    r"|relate[sd]? to|relating to|related to|attributable to|(?:was|were|used) for"
    r"|primarily|mainly|principally|reflects?|represents?)\b[^.;]*?"
    r"(?:property|equipment|capital expenditure|fixed asset|tooling)",
    re.I,
)


def _other_investing_productive_note(paragraphs: list[str]) -> bool:
    """A note that places productive spending inside other investing cash."""
    return any(
        "other investing activities" in text.casefold()
        and (
            _OTHER_INVESTING_PRODUCTIVE_PARAGRAPH.search(text) is not None
            or any(
                _OTHER_INVESTING_PRODUCTIVE_SENTENCE.search(sentence)
                for sentence in re.split(r"(?<=[.;])\s+", text)
            )
        )
        for text in paragraphs
    )


def refused_capex_reserve_reason(coverage: object) -> str | None:
    """The distinct hold reason when a PP&E-only reserve was refused, or None."""
    if not isinstance(coverage, dict) or coverage.get("status") != "ppe_only":
        return None
    normalization = coverage.get("cash_normalization")
    if not isinstance(normalization, dict) or normalization.get("status") != "assumption_refused":
        return None
    refusal = normalization.get("ppe_only_capex_reserve_refusal")
    return (
        PPE_ONLY_CAPEX_ACQUISITION_HOLD
        if isinstance(refusal, dict) and refusal.get("reason") == PPE_ONLY_CAPEX_ACQUISITION_HOLD
        else None
    )


def accepted_assumed_capex_forecast(coverage: object) -> dict[str, Any] | None:
    """The assumed capex reserve a resolved coverage carries, or None."""
    if not isinstance(coverage, dict):
        return None
    normalization = coverage.get("cash_normalization")
    forecast = (
        normalization.get("combined_capex_forecast") if isinstance(normalization, dict) else None
    )
    if (
        not isinstance(normalization, dict)
        or normalization.get("status") != "forecast_assumption_available"
        or not isinstance(forecast, dict)
        or forecast.get("contract") not in ASSUMED_CAPEX_FORECAST_CONTRACTS
        or forecast.get("status") != "assumed"
    ):
        return None
    if forecast["contract"] == PPE_ONLY_CAPEX_RESERVE_CONTRACT and (
        coverage.get("status") != "ppe_only"
        or forecast.get("method") != PPE_ONLY_CAPEX_RESERVE_METHOD
        or forecast.get("reserve_rate") != str(PPE_ONLY_CAPEX_RESERVE_RATE)
    ):
        return None
    try:
        reserve = Decimal(str(forecast["reserve_amount"]))
    except (InvalidOperation, KeyError):
        return None
    return forecast if reserve.is_finite() and reserve > 0 else None


def accepted_ppe_only_capex_reserve(coverage: object, capex_value: object) -> dict[str, Any] | None:
    """The accepted PP&E-only reserve when it reproduces the selected capex value, or None."""
    forecast = accepted_assumed_capex_forecast(coverage)
    return (
        forecast
        if forecast is not None
        and forecast["contract"] == PPE_ONLY_CAPEX_RESERVE_CONTRACT
        and forecast.get("productive_capex") == capex_value
        else None
    )


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _capex_forecast_period_proof(
    period: dict[str, Any], source: Any, section: dict[str, Any], amounts: dict[str, Any]
) -> dict[str, Any]:
    from quant_research.clock import aware_datetime

    return {
        "period": {
            key: period.get(key)
            for key in ("start", "end", "accession", "concept", "value", "unit", "currency")
        },
        "document_id": str(source.id),
        "raw_sha256": source.sha256,
        "object_key": source.object_key,
        "published_at": aware_datetime(source.published_at).isoformat(),
        "first_seen_at": aware_datetime(source.first_seen_at).isoformat(),
        "retrieved_at": aware_datetime(source.retrieved_at).isoformat(),
        "statement": section,
        "amounts": {key: str(value) for key, value in amounts.items()},
    }


def _ppe_only_capex_reserve(
    periods: dict[str, Any],
    sources: dict[str, Any],
    sections: dict[str, Any],
    capex: dict[str, Any],
    metrics: dict[str, Any],
) -> dict[str, Any] | None:
    """Reserve beside one PP&E line when every other investing row is non-productive."""
    framework = metrics.get("financial_reporting_framework")
    components = capex.get("components")
    if (
        set(periods) != {"annual", "current_ytd", "prior_ytd"}
        or set(sections) != set(periods)
        or capex.get("coverage") != {"included": ["capital_expenditure_ppe"], "status": "ppe_only"}
        or not isinstance(components, dict)
        or set(components) != {"capital_expenditure_ppe"}
        or not _usd(capex)
        or capex.get("gaap_status") != "gaap"
        or metrics.get("financial_reporting_coverage")
        or not (
            framework is None
            or (isinstance(framework, dict) and framework.get("framework") == "us-gaap")
        )
    ):
        return None
    proof = {}
    acquisitions_above_limit = {}
    totals = {"productive_capex": Decimal(0), "unspecified_net_investing_receipts": Decimal(0)}
    for name, period in periods.items():
        section = sections[name]
        if not section:
            return None
        rows = section["investing_rows"]
        productive = [row for row in rows if row["classification"] == "capital_expenditure_ppe"]
        if (
            len(productive) != 1
            or productive[0]["concept"] != "PaymentsToAcquirePropertyPlantAndEquipment"
            or productive[0].get("qname") != "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment"
            or any(
                row is not productive[0]
                and row["classification"] not in _PPE_ONLY_NONPRODUCTIVE_ROWS
                for row in rows
            )
        ):
            return None
        amounts = {
            "productive_capex": -Decimal(productive[0]["cash_value"]),
            "unspecified_net_investing_receipts": sum(
                (
                    Decimal(row["cash_value"])
                    for row in rows
                    if row["classification"] == "unspecified_net_investing_receipt"
                ),
                Decimal(0),
            ),
        }
        if amounts["productive_capex"] <= 0 or any(value < 0 for value in amounts.values()):
            return None
        acquisitions = -sum(
            (
                Decimal(row["cash_value"])
                for row in rows
                if row["classification"] == "business_acquisition"
                and Decimal(row["cash_value"]) < 0
            ),
            Decimal(0),
        )
        if acquisitions > PPE_ONLY_CAPEX_ACQUISITION_LIMIT * amounts["productive_capex"]:
            acquisitions_above_limit[name] = {
                "business_acquisition_outflow": _plain(acquisitions),
                "productive_capex": _plain(amounts["productive_capex"]),
            }
        for key, value in amounts.items():
            totals[key] += (-1 if name == "prior_ytd" else 1) * value
        proof[name] = _capex_forecast_period_proof(
            period, sources[name], section, {key: _plain(value) for key, value in amounts.items()}
        )
    if totals["productive_capex"] != _decimal(capex):
        return None
    if acquisitions_above_limit:
        # Acquisitions at or below the limit are allowed and never added to the reserve.
        return {
            "contract": PPE_ONLY_CAPEX_RESERVE_CONTRACT,
            "status": "refused",
            "reason": PPE_ONLY_CAPEX_ACQUISITION_HOLD,
            "acquisition_limit": str(PPE_ONLY_CAPEX_ACQUISITION_LIMIT),
            "periods_above_limit": acquisitions_above_limit,
            "document_ids": sorted({str(source.id) for source in sources.values()}),
        }
    floor = totals["productive_capex"] * PPE_ONLY_CAPEX_RESERVE_RATE
    residual = totals["unspecified_net_investing_receipts"]
    return {
        "contract": PPE_ONLY_CAPEX_RESERVE_CONTRACT,
        "status": "assumed",
        "method": PPE_ONLY_CAPEX_RESERVE_METHOD,
        "productive_capex": str(capex["value"]),
        "unspecified_net_investing_receipts": _plain(residual),
        "reserve_rate": str(PPE_ONLY_CAPEX_RESERVE_RATE),
        "rate_reserve": _plain(floor),
        "reserve_amount": _plain(max(residual, floor)),
        "reserve_basis": "unspecified_net_investing_receipts" if residual > floor else "rate",
        "assumption_label": (
            "Capex coverage is PP&E only: the primary investing statements show one PP&E "
            "purchase line beside non-productive rows. Deduct an assumed reserve for "
            "undisclosed software, intangible or netted productive spending equal to the "
            f"larger of LTM unspecified net investing receipts and "
            f"{PPE_ONLY_CAPEX_RESERVE_RATE:.0%} of LTM PP&E capex. Give no disposal, "
            "acquisition or investment credit; this reserve is an assumption, not a bound."
        ),
        "document_ids": sorted({str(source.id) for source in sources.values()}),
        "periods": proof,
    }


def _combined_capex_forecast(
    periods: dict[str, Any],
    sources: dict[str, Any],
    sections: dict[str, Any],
    capex: dict[str, Any],
) -> dict[str, Any] | None:
    """Forecast from complete combined-cost statements; unknown netting stays unknown."""
    if set(periods) != {"annual", "current_ytd", "prior_ytd"} or set(sections) != set(periods):
        return None
    proof = {}
    totals = {
        "productive_capex": Decimal(0),
        "other_investment_purchases": Decimal(0),
        "residual_reserve": Decimal(0),
    }
    for name, period in periods.items():
        section = sections[name]
        if not section or not section.get("productive_scope_evidence"):
            return None
        rows = section["investing_rows"]
        productive = [
            row for row in rows if row["classification"].startswith("capital_expenditure")
        ]
        if (
            len(productive) != 1
            or productive[0]["source_text"] != "purchases of property, equipment and software"
            or productive[0]["concept"] != "PaymentsToAcquirePropertyPlantAndEquipment"
            or any(row.get("ppe_only_reserve_role") for row in rows)
            or any(
                row["classification"]
                not in {
                    "capital_expenditure_ppe",
                    "financial_investment",
                    "financial_investment_receipt",
                    "financial_investment_scope_required",
                    "business_acquisition",
                    "unspecified_net_investing_receipt",
                    "reported_zero_other_investing",
                }
                for row in rows
            )
        ):
            return None
        amounts = {
            "productive_capex": -Decimal(productive[0]["cash_value"]),
            "other_investment_purchases": -sum(
                (
                    Decimal(row["cash_value"])
                    for row in rows
                    if row["classification"] == "financial_investment_scope_required"
                ),
                Decimal(0),
            ),
            "residual_reserve": sum(
                (
                    Decimal(row["cash_value"])
                    for row in rows
                    if row["classification"] == "unspecified_net_investing_receipt"
                ),
                Decimal(0),
            ),
        }
        if amounts["productive_capex"] <= 0 or any(value < 0 for value in amounts.values()):
            return None
        for key, value in amounts.items():
            totals[key] += (-1 if name == "prior_ytd" else 1) * value
        proof[name] = _capex_forecast_period_proof(period, sources[name], section, amounts)
    if (
        any(value < 0 for value in totals.values())
        or totals["productive_capex"] != _decimal(capex)
        or totals["residual_reserve"] <= 0
    ):
        return None
    return {
        "contract": COMBINED_CAPEX_FORECAST_CONTRACT,
        "status": "assumed",
        "productive_capex": str(totals["productive_capex"]),
        "other_investment_purchases": str(totals["other_investment_purchases"]),
        "residual_reserve": str(totals["residual_reserve"]),
        "reserve_amount": str(totals["other_investment_purchases"] + totals["residual_reserve"]),
        "assumption_label": (
            "Forecast disclosed combined property, equipment and software cash spending; "
            "deduct all other-investment purchase cash as an assumed recurring economic cost, "
            "plus an additional reserve equal to unspecified net investing receipts. "
            "Give no investment-maturity or disposal credit. The receipt was never included in "
            "CFO-minus-capex; this extra reserve is not a bound on undisclosed gross netted uses."
        ),
        "document_ids": sorted({str(source.id) for source in sources.values()}),
        "periods": proof,
    }


def authenticate_primary_investing_capex(
    periods: dict[str, Any],
    sources: dict[str, Any],
    issuer_cik: str,
    *,
    object_store: Any = None,
    operating_only: bool = False,
    capital_metrics: dict[str, Any] | None = None,
    capital_sources: dict[str, Any] | None = None,
    decision_as_of: datetime | None = None,
) -> dict[str, Any] | None:
    """Reproduce complete original investing inventories before trusting their cash roles."""
    from bs4 import BeautifulSoup

    from quant_research.services.research_errors import ResearchReadinessError

    if capital_metrics is not None and (decision_as_of is None or decision_as_of.tzinfo is None):
        raise ValueError("current capital requires a decision cutoff")
    if set(periods) != set(sources) or any(
        not isinstance(period, dict)
        or any(
            not isinstance(period.get(key), str)
            for key in (
                "start",
                "end",
                "accession",
                "concept",
                "value",
            )
        )
        or (
            not operating_only
            and (
                any(
                    not isinstance(period.get(key), list)
                    for key in (
                        "investing_rows",
                        "comparative_blank_rows",
                        "source_lines",
                        "financial_investment_evidence",
                    )
                )
                or not isinstance(period.get("cash_subtotal"), dict)
                or any(
                    not isinstance(row, dict)
                    for row in (
                        *period.get("investing_rows", []),
                        *period.get("comparative_blank_rows", []),
                    )
                )
            )
        )
        for period in periods.values()
    ):
        raise ValueError("original capex proof structure differs")
    originals: dict[str, dict[str, Any]] = {}
    read_seconds = 0.0
    deposit_review = None
    forecast_sections: dict[str, Any] = {}
    capital_inventories: list[dict[str, Any]] = []
    current_end = max(period["end"] for period in periods.values())
    read_sources = sources | {
        "capital:" + accession: document for accession, document in (capital_sources or {}).items()
    }
    for name, document in read_sources.items():
        if document.sha256 not in originals:
            if len(originals) >= 2:
                raise ValueError("capex requires at most two original filings")
            if object_store is None:
                from quant_research.config import get_settings
                from quant_research.storage import ObjectStore

                object_store = ObjectStore(get_settings())
            read = getattr(object_store, "get_immutable_for_decision", None)
            if read is None:
                raise ResearchReadinessError(
                    "economic_capex_original_source_unavailable:capability"
                )
            try:
                if read_seconds >= 20:
                    raise TimeoutError("deadline")
                started = monotonic()
                try:
                    raw = read(
                        document.object_key,
                        maximum_bytes=100_000_000,
                        timeout_seconds=min(10, 20 - read_seconds),
                    )
                finally:
                    read_seconds += monotonic() - started
            except (TimeoutError, FileNotFoundError, PermissionError) as error:
                code = (
                    "deadline"
                    if isinstance(error, TimeoutError)
                    else ("missing" if isinstance(error, FileNotFoundError) else "access_denied")
                )
                raise ResearchReadinessError(
                    f"economic_capex_original_source_unavailable:{code}"
                ) from error
            except OSError as error:
                if str(error) not in {
                    "transport",
                    "stored_byte_limit",
                    "logical_byte_limit",
                    "child_failed",
                    "cleanup_timeout",
                }:
                    raise
                raise ResearchReadinessError(
                    f"economic_capex_original_source_unavailable:{error}"
                ) from error
            if (
                not isinstance(raw, bytes)
                or len(raw) > 100_000_000
                or sha256(raw).hexdigest() != document.sha256
            ):
                raise ValueError("original capex object differs")
            soup = BeautifulSoup(raw, "lxml")
            extracted: dict[str, dict[str, Any]] = {}
            try:
                if capital_metrics is not None:
                    inventory = _current_capital_inventory(
                        soup, document, capital_metrics, issuer_cik.zfill(10), decision_as_of
                    )
                    if inventory is not None:
                        capital_inventories.append(inventory)
                for role, period in periods.items():
                    if sources[role].sha256 != document.sha256:
                        continue
                    contexts, units = primary_duration_rows(soup, period, issuer_cik.zfill(10))
                    tables = [
                        table
                        for table in soup.find_all("table")
                        if table.find("table") is None
                        and table.find(
                            "ix:nonfraction",
                            attrs={
                                "name": "us-gaap:" + period["concept"],
                                "contextref": set(contexts),
                            },
                        )
                    ]
                    if len(tables) != 1:
                        raise ValueError("original capex statement scope differs")
                    anchor = tables[0].find(
                        "ix:nonfraction",
                        attrs={
                            "name": "us-gaap:" + period["concept"],
                            "contextref": set(contexts),
                        },
                    )
                    assert anchor is not None  # Selected above by the same exact context/concept.
                    row = primary_signed_row(
                        anchor.find_parent("tr"),
                        period["concept"],
                        issuer_cik.zfill(10),
                        contexts,
                        units,
                    )
                    if (
                        row is None
                        or Decimal(row["value"]) != Decimal(period["value"])
                        or re.fullmatch(
                            r"https?://fasb\.org/us-gaap/\d{4}",
                            primary_earnings_namespace(anchor) or "",
                        )
                        is None
                    ):
                        raise ValueError("original operating cash source does not reproduce")
                    if period["end"] == current_end:
                        deposit_review = primary_operating_deposit_review(
                            soup, period
                        ) or primary_operating_settlement_review(soup, period)
                    if operating_only:
                        section = _primary_investing_section(
                            tables[0],
                            soup,
                            period,
                            issuer_cik.zfill(10),
                            contexts,
                            units,
                            forecast=True,
                        )
                        paragraphs = [
                            " ".join(node.stripped_strings)
                            for node in soup.find_all(["p", "div"])
                            if node.find(["p", "div", "table"]) is None
                        ]
                        scope = [
                            text
                            for text in paragraphs
                            if re.fullmatch(
                                r"Free Cash Flow\s*\. Free cash flow is a non-GAAP "
                                r"financial measure "
                                r"that we calculate as net cash provided by \(used in\) "
                                r"operating activities, "
                                r"less cash used for purchases of property, equipment "
                                r"and software\.",
                                text,
                            )
                        ]
                        contrary = _other_investing_productive_note(paragraphs)
                        # The combined forecast needs the scope sentence; the PP&E-only
                        # reserve needs none, and a contrary note holds both.
                        forecast_sections[role] = (
                            section | {"productive_scope_evidence": scope}
                            if section is not None and not contrary
                            else None
                        )
                        extracted[role] = {}
                        continue
                    section = _primary_investing_section(
                        tables[0], soup, period, issuer_cik.zfill(10), contexts, units
                    )
                    if section is None or Decimal(
                        section["operating_cash_row"]["value"]
                    ) != Decimal(period["value"]):
                        raise ValueError("original capex section does not reproduce")
                    extracted[role] = section
            finally:
                soup.decompose()
            del soup, raw
            originals[document.sha256] = extracted
        if name not in periods:
            continue
        actual = originals[document.sha256][name]
        wanted = periods[name]
        if operating_only:
            continue
        for key in (
            "investing_rows",
            "comparative_blank_rows",
            "cash_subtotal",
            "financial_investment_evidence",
            "source_lines",
            "operating_cash_row",
        ):
            if key == "operating_cash_row" and key not in wanted:
                continue  # Existing v2 receipts bind the OCF anchor through period value/context.
            observed = actual[key]
            declared = wanted[key]
            if key == "investing_rows" and isinstance(declared, list):
                # The current raw classifier is authoritative; old v2 rows lack optional DOM fields.
                observed = [
                    {
                        field: value
                        for field, value in row.items()
                        if field not in {"qname", "namespace_uri", "issuer_namespace"}
                        or field in declared[index]
                    }
                    for index, row in enumerate(observed)
                    if index < len(declared)
                ]
                if len(actual[key]) != len(declared):
                    raise ValueError("original capex row inventory differs")
            if observed != declared:
                raise ValueError("original capex fact identity or inventory differs")
    if capital_metrics is not None:
        assert decision_as_of is not None
        _authenticate_current_capital(
            capital_metrics, capital_inventories, issuer_cik.zfill(10), decision_as_of
        )
    if operating_only and capital_metrics is not None and not deposit_review:
        capex = capital_metrics.get("capital_expenditure_ltm", {})
        forecast = _combined_capex_forecast(
            periods, sources, forecast_sections, capex
        ) or _ppe_only_capex_reserve(periods, sources, forecast_sections, capex, capital_metrics)
        if forecast is not None and forecast["status"] == "refused":
            return {
                "status": "assumption_refused",
                "reason": forecast["reason"],
                "ppe_only_capex_reserve_refusal": forecast,
            }
        if forecast is not None:
            return {"status": "forecast_assumption_available", "combined_capex_forecast": forecast}
    return deposit_review


def _decimal(payload: dict[str, Any], key: str = "value") -> Decimal | None:
    try:
        return Decimal(str(payload[key]))
    except (InvalidOperation, KeyError, TypeError):
        return None


def _usd(payload: dict[str, Any]) -> bool:
    unit = payload.get("unit")
    return unit == "USD" or (unit == "currency" and payload.get("currency") == "USD")


def _period_bounds(payload: dict[str, Any]) -> tuple[date, date, int] | None:
    try:
        start = date.fromisoformat(str(payload["start"]))
        end = date.fromisoformat(str(payload["end"]))
    except (KeyError, TypeError, ValueError):
        return None
    duration_days = (end - start).days
    if duration_days <= 0:
        return None
    return start, end, duration_days


def _aggregate_capex_components(
    capex_payload: dict[str, Any], accession: str, form: str, cutoff: date
) -> dict[str, object] | None:
    components = capex_payload.get("components")
    if not isinstance(components, dict) or not components:
        return None
    if form in _ANNUAL_FORMS:
        bounds = _period_bounds(capex_payload)
        if (
            bounds is None
            or not _MIN_ANNUAL_DURATION_DAYS <= bounds[2] <= _MAX_ANNUAL_DURATION_DAYS
            or bounds[1] > cutoff
            or capex_payload.get("accession") != accession
            or not _usd(capex_payload)
        ):
            return None
        rows = []
        for key, component in components.items():
            if (
                not key.startswith("capital_expenditure_")
                or not isinstance(component, dict)
                or component.get("accession") != accession
                or str(component.get("form", "")).removesuffix("/A") != form
                or _period_bounds(component) != bounds
                or not _usd(component)
                or (value := _decimal(component)) is None
                or value < 0
            ):
                return None
            rows.append(
                {
                    "component": key,
                    "value": str(value),
                    "start": bounds[0].isoformat(),
                    "end": bounds[1].isoformat(),
                    "accession": accession,
                    "form": form,
                    "unit": "USD",
                    "duration_days": bounds[2],
                }
            )
        total = sum((Decimal(row["value"]) for row in rows), Decimal(0))
        if _decimal(capex_payload) != total:
            return None
        return {
            "component_keys": sorted(components),
            "annual_value": total,
            "current_ytd_value": total,
            "prior_ytd_value": None,
            "selected_ltm_value": total,
            "periods": {"annual": rows, "current_ytd": rows, "prior_ytd": []},
        }
    annual_total = Decimal("0")
    current_total = Decimal("0")
    prior_total = Decimal("0")
    periods: dict[str, list[dict[str, object]]] = {
        "annual": [],
        "current_ytd": [],
        "prior_ytd": [],
    }
    component_keys: list[str] = []
    shared_period_tuple: tuple[date, date, date, date, date, date] | None = None
    for key, raw_component in components.items():
        if not isinstance(key, str) or not key.startswith("capital_expenditure_"):
            return None
        if not isinstance(raw_component, dict):
            return None
        raw_periods = raw_component.get("components")
        if not isinstance(raw_periods, dict):
            return None
        parsed: dict[str, Decimal] = {}
        parsed_bounds: dict[str, tuple[date, date, int]] = {}
        for period_name in ("annual", "current_ytd", "prior_ytd"):
            period = raw_periods.get(period_name)
            if not isinstance(period, dict) or not _usd(period):
                return None
            value = _decimal(period)
            bounds = _period_bounds(period)
            if value is None or value < 0 or bounds is None:
                return None
            period_form = str(period.get("form") or "").removesuffix("/A")
            period_accession = str(period.get("accession") or "")
            if period_name == "annual":
                if period_form not in _ANNUAL_FORMS:
                    return None
            elif period_accession != accession or period_form != form.removesuffix("/A"):
                return None
            parsed[period_name] = value
            parsed_bounds[period_name] = bounds
            periods[period_name].append(
                {
                    "component": key,
                    "accession": period_accession,
                    "form": period_form,
                    "start": bounds[0].isoformat(),
                    "end": bounds[1].isoformat(),
                    "duration_days": bounds[2],
                    "value": str(value),
                    "unit": "USD",
                }
            )
        if (
            _decimal(raw_component)
            != parsed["annual"] + parsed["current_ytd"] - parsed["prior_ytd"]
        ):
            return None
        annual_bounds = parsed_bounds["annual"]
        current_bounds = parsed_bounds["current_ytd"]
        prior_bounds = parsed_bounds["prior_ytd"]
        if (
            not _MIN_ANNUAL_DURATION_DAYS <= annual_bounds[2] <= _MAX_ANNUAL_DURATION_DAYS
            or current_bounds[2] > _MAX_YTD_DURATION_DAYS
            or prior_bounds[2] > _MAX_YTD_DURATION_DAYS
            or abs(current_bounds[2] - prior_bounds[2]) > _YTD_DURATION_ALIGNMENT_TOLERANCE_DAYS
            or not (prior_bounds[1] < annual_bounds[1] < current_bounds[1])
            or any(bounds[1] > cutoff for bounds in (annual_bounds, current_bounds, prior_bounds))
        ):
            return None
        component_period_tuple = (
            annual_bounds[0],
            annual_bounds[1],
            current_bounds[0],
            current_bounds[1],
            prior_bounds[0],
            prior_bounds[1],
        )
        if shared_period_tuple is None:
            shared_period_tuple = component_period_tuple
        elif shared_period_tuple != component_period_tuple:
            return None
        annual_total += parsed["annual"]
        current_total += parsed["current_ytd"]
        prior_total += parsed["prior_ytd"]
        component_keys.append(key)
    selected_ltm = _decimal(capex_payload)
    reproduced_ltm = annual_total + current_total - prior_total
    if selected_ltm is None or not _usd(capex_payload) or selected_ltm != reproduced_ltm:
        return None
    return {
        "component_keys": sorted(component_keys),
        "annual_value": annual_total,
        "current_ytd_value": current_total,
        "prior_ytd_value": prior_total,
        "selected_ltm_value": selected_ltm,
        "periods": periods,
    }


def _line_numbers(line: str) -> list[Decimal]:
    values: list[Decimal] = []
    for match in _NUMBER.finditer(line):
        try:
            values.append(abs(Decimal(match.group(1).replace(",", ""))))
        except InvalidOperation:
            return []
    return values


def _supplemented_capex_rows(
    text: str,
    aggregate: dict[str, object],
    *,
    authenticated_software_intangible_caption: bool = False,
) -> dict[str, object] | None:
    """Reconcile a broad issuer capex row plus separate cash intangible/software rows.

    Missing taxonomy categories are not assumed to exist. Every selected component must
    reproduce a distinct row in the same investing section; balance-sheet assets cannot
    substitute for cash spending, and duplicate/overlapping rows cannot clear the bridge.
    """
    keys = aggregate["component_keys"]
    if (
        not isinstance(keys, list)
        or set(keys)
        - {
            "capital_expenditure_ppe",
            "capital_expenditure_intangibles",
            "capital_expenditure_software",
            "capital_expenditure_software_development",
        }
        or "capital_expenditure_ppe" not in keys
    ):
        return None
    periods = aggregate["periods"]
    assert isinstance(periods, dict)
    values = {
        period: {row["component"]: Decimal(str(row["value"])) for row in periods[period]}
        for period in ("current_ytd", "prior_ytd")
    }
    sections = list(
        re.finditer(
            r"(?:cash flows from )?investing activities[^\n]*\n(?P<rows>[\s\S]{0,12000}?)"
            + INVESTING_CASH_SUBTOTAL_PATTERN,
            text,
            re.I,
        )
    )
    resolutions: list[dict[str, object]] = []
    for section in sections:
        matched: dict[str, tuple[int, int, str, Decimal]] = {}
        invalid = False
        offset = section.start("rows")
        for raw_line in section.group("rows").splitlines(keepends=True):
            line = raw_line.rstrip("\r\n")
            label = line.split("|")[0]
            key = (
                "capital_expenditure_ppe"
                if (_BROAD_CAPEX_LABEL.search(label) and not _SPECIFIC_CAPEX_LABEL.search(label))
                or _COMBINED_CAPEX_LABEL.search(label)
                or re.fullmatch(
                    r"purchases? of property(?:,? plant,?)? and equipment\s*", label.strip(), re.I
                )
                else "capital_expenditure_intangibles"
                if re.search(r"(?:acquisition|purchases?|additions).*intangible", label, re.I)
                else "capital_expenditure_software_development"
                if re.search(
                    r"(?:capitaliz\w*.*internal[- ]use|development).*software"
                    r"|capitalization of internally developed technology",
                    label,
                    re.I,
                )
                else "capital_expenditure_software"
                if _SOFTWARE_SPENDING_LABEL.search(label)
                or (
                    authenticated_software_intangible_caption
                    and label.strip().casefold()
                    == "capitalized costs included in intangible assets"
                )
                else None
            )
            if key is not None:
                # An additional spending row absent from the structured bridge is not zero.
                if key not in keys or key in matched:
                    invalid = True
                    break
                cells = re.sub(r"(?<=\|)\s*[—–-]\s*(?=\|)", " 0 ", line[len(label) :])
                numbers = _line_numbers(cells)
                scales = [
                    scale
                    for scale in _ALLOWED_SCALES
                    if (
                        len(numbers) >= 1
                        if aggregate["prior_ytd_value"] is None
                        else len(numbers) == 2
                    )
                    and numbers[0] * scale == values["current_ytd"][key]
                    and (
                        aggregate["prior_ytd_value"] is None
                        or numbers[1] * scale == values["prior_ytd"][key]
                    )
                ]
                if len(scales) != 1:
                    invalid = True
                    break
                matched[key] = (offset, offset + len(line), line, scales[0])
            elif "|" in line and any(_line_numbers(line[len(label) :])):
                # A complete investing statement can prove a PPE-only bridge, but
                # unexplained cash uses (including "Other") cannot be assumed non-capex.
                if not re.fullmatch(
                    r"(?:proceeds from (?:the )?sale of property,? (?:plant and )?equipment"
                    r"|proceeds from sale of equity investments?"
                    r"|equity investments?"
                    r"|investment in golf-related ventures"
                    r"|distributions from equity method investments"
                    r"|proceeds from sale of business line, net of cash retained"
                    r"|(?:(?:payments for|cash paid for) )?acquisitions?, net of cash acquired)",
                    label.strip(),
                    re.I,
                ):
                    invalid = True
                    break
            offset += len(raw_line)
        if invalid or set(matched) != set(keys):
            continue
        # The proof depends on classification of the complete investing section.
        left = section.start()
        right = section.end()
        if len({row[3] for row in matched.values()}) != 1:
            continue
        resolutions.append(
            {
                "line_start": left,
                "line_end": right,
                "line_text": text[left:right],
                "scale": str(next(iter(matched.values()))[3]),
                "component_rows": [
                    {
                        "component": key,
                        "evidence_start": row[0],
                        "evidence_end": row[1],
                        "evidence_text": row[2],
                    }
                    for key, row in matched.items()
                ],
            }
        )
    return resolutions[0] if len(resolutions) == 1 else None


def resolve_issuer_reported_total_capex(
    *,
    text: str,
    document_id: str,
    accession: str,
    form: str,
    issuer_cik: str,
    expected_issuer_cik: str,
    cutoff: date,
    capex_payload: dict[str, Any],
    authenticated_productive_asset_total: bool = False,
    authenticated_software_intangible_caption: bool = False,
) -> dict[str, object] | None:
    """Prove a broad filing capex row reproduces the selected structured LTM bridge."""

    normalized_form = form.removesuffix("/A")
    if normalized_form not in _PERIODIC_FORMS or issuer_cik.zfill(10) != expected_issuer_cik.zfill(
        10
    ):
        return None
    aggregate = _aggregate_capex_components(
        capex_payload,
        accession,
        normalized_form,
        cutoff,
    )
    if aggregate is None:
        return None
    productive_asset_total = authenticated_productive_asset_total and aggregate[
        "component_keys"
    ] == ["capital_expenditure_reported_total"]
    investing_sections = list(
        re.finditer(
            r"(?:cash flows from )?investing activities[^\n]*\n[\s\S]{0,12000}?"
            + INVESTING_CASH_SUBTOTAL_PATTERN,
            text,
            re.I,
        )
    )
    current_value = aggregate["current_ytd_value"]
    prior_value = aggregate["prior_ytd_value"]
    assert isinstance(current_value, Decimal)
    assert prior_value is None or isinstance(prior_value, Decimal)
    matches: list[dict[str, object]] = []
    conflicting_presentation = False
    presentation_offsets: set[int] = set()
    component_proof: dict[str, object] | None = None
    offset = 0
    for line_with_end in text.splitlines(keepends=True):
        line = line_with_end.rstrip("\r\n")
        combined = _COMBINED_CAPEX_LABEL.search(line)
        label = combined or _BROAD_CAPEX_LABEL.search(line)
        if (
            label is None
            or "|" not in line
            or (combined is None and _SPECIFIC_CAPEX_LABEL.search(line[: label.end()]))
            or (
                productive_asset_total
                and not any(
                    section.start() <= offset < section.end() for section in investing_sections
                )
            )
        ):
            offset += len(line_with_end)
            continue
        numbers = _line_numbers(line[label.end() :])
        prior_match_count = len(matches)
        for index in (
            range(min(1, len(numbers))) if prior_value is None else range(len(numbers) - 1)
        ):
            for scale in _ALLOWED_SCALES:
                if numbers[index] * scale == current_value and (
                    prior_value is None or numbers[index + 1] * scale == prior_value
                ):
                    matches.append(
                        {
                            "line_start": offset,
                            "line_end": offset + len(line),
                            "line_text": line,
                            "current_raw": str(numbers[index]),
                            "prior_raw": str(numbers[index + 1])
                            if prior_value is not None
                            else None,
                            "scale": str(scale),
                        }
                    )
        if numbers:
            presentation_offsets.add(offset)
            if len(matches) - prior_match_count != 1:
                conflicting_presentation = True
        offset += len(line_with_end)
    if conflicting_presentation:
        # A broad caption may be PPE plus separately reported software, not the total.
        component_proof = _supplemented_capex_rows(
            text,
            aggregate,
            authenticated_software_intangible_caption=authenticated_software_intangible_caption,
        )
        if component_proof is None:
            return None
        component_rows = component_proof["component_rows"]
        assert isinstance(component_rows, list)
        if not presentation_offsets <= {row["evidence_start"] for row in component_rows}:
            return None
        matches = []
    if matches:
        requires_components = False
        matched_investing_statement = False
        unclassified_rows: list[str] = []
        for section in investing_sections:
            section_matches = [
                match
                for match in matches
                if section.start() <= int(str(match["line_start"])) < section.end()
            ]
            # Repeating the total outside the statement cannot bypass an unknown cash use.
            for line in section.group().splitlines():
                row_label, separator, amounts = line.partition("|")
                if (
                    separator
                    and re.fullmatch(r"other\b.*", row_label.strip(), re.I)
                    and any(_line_numbers(amounts))
                ):
                    if not productive_asset_total:
                        return None
                    unclassified_rows.append(line)
            if not section_matches:
                continue
            matched_investing_statement = True
            other_rows = section.group()
            for presentation in section_matches:
                other_rows = other_rows.replace(str(presentation["line_text"]), "", 1)
            # A combined label does not include separately disclosed development cash.
            if (
                re.search(
                    r"(?:acquisition|purchases?|additions)[^\n|]*intangible", other_rows, re.I
                )
                or _SOFTWARE_SPENDING_LABEL.search(other_rows)
                or (
                    productive_asset_total
                    and re.search(
                        r"(?:payments?|purchases?|additions|acquisitions?)[^\n|]*"
                        r"(?:property|plant|equipment|productive assets)",
                        other_rows,
                        re.I,
                    )
                )
            ):
                requires_components = True
        if len(matches) > 1 and not matched_investing_statement:
            return None
        if requires_components:
            matches = []
    match = (
        matches[0]
        if matches
        else component_proof
        or _supplemented_capex_rows(
            text,
            aggregate,
            authenticated_software_intangible_caption=authenticated_software_intangible_caption,
        )
    )
    if match is None:
        return None
    return {
        "contract": ISSUER_REPORTED_TOTAL_CAPEX_CONTRACT,
        "status": "issuer_reported_total",
        "document_id": document_id,
        "accession": accession,
        "form": normalized_form,
        "issuer_cik": issuer_cik.zfill(10),
        "evidence_start": match["line_start"],
        "evidence_end": match["line_end"],
        "evidence_text": match["line_text"],
        "source_scale": match["scale"],
        "source_current_ytd_value": str(current_value),
        "source_prior_ytd_value": str(prior_value) if prior_value is not None else None,
        "annual_value": str(aggregate["annual_value"]),
        "selected_ltm_value": str(aggregate["selected_ltm_value"]),
        "calculation": "reported_full_fiscal_year"
        if prior_value is None
        else "annual_plus_current_ytd_minus_prior_ytd",
        "component_keys": aggregate["component_keys"],
        "periods": aggregate["periods"],
        "reproduced_ltm": True,
        "component_rows": match.get("component_rows", []),
        "unclassified_investing_rows": unclassified_rows
        if productive_asset_total and matches
        else [],
    }


def authenticated_financial_source_documents(
    fundamentals: Any,
    documents_by_id: dict[str, Any],
    required_proofs: list[dict[str, Any]],
    issuer_cik: str,
    cutoff: datetime,
    object_store: Any = None,
) -> list[RawDocument]:
    """Read bounded originals after authenticating primary or supplementary membership."""
    from quant_research.adapters.sec import sec_submission_header
    from quant_research.clock import aware_datetime
    from quant_research.domain.enums import EvidenceTier, SourceType
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.services.pipeline_documents import has_current_normalization_proof
    from quant_research.services.research_errors import ResearchReadinessError
    from quant_research.services.sec_filing_evidence import (
        issuer_filing_manifest_hash,
        manifest_entry_authentication_failure,
    )

    issuer = issuer_cik.zfill(10)
    manifest = fundamentals.metrics["sec_filing_evidence_manifest"]
    observed = aware_datetime(fundamentals.as_of)
    source_cutoff = datetime.fromisoformat(manifest["cutoff"])
    if (
        cutoff.tzinfo is None
        or source_cutoff.tzinfo is None
        or not source_cutoff <= observed <= cutoff
        or fundamentals.calculation_version != COMPANYFACTS_CALCULATION_VERSION
        or manifest.get("issuer_cik") != issuer
        or manifest.get("issuer_security_id") != str(fundamentals.security_id)
        or manifest.get("manifest_hash") != issuer_filing_manifest_hash(manifest)
        or not 1 <= len(required_proofs) <= 4
    ):
        raise ValueError("financial source manifest identity or cutoff differs")
    supplements = fundamentals.metrics.get("supplementary_source_documents", {})
    if not isinstance(supplements, dict):
        raise ValueError("supplementary financial source inventory differs")
    supplementary_entries = supplements.get("documents", [])
    if not isinstance(supplementary_entries, list) or any(
        not isinstance(entry, dict) for entry in supplementary_entries
    ):
        raise ValueError("supplementary financial source entries differ")
    if (
        supplementary_entries
        and supplements.get("contract") != "supplementary-financial-sources.v1"
    ):
        raise ValueError("supplementary financial source contract differs")
    if object_store is None:
        from quant_research.config import get_settings
        from quant_research.storage import ObjectStore

        object_store = ObjectStore(get_settings())
    read = getattr(object_store, "get_immutable_for_decision", None)
    if read is None:
        raise ResearchReadinessError("financial_original_source_unavailable:capability")
    result: list[RawDocument] = []
    read_seconds = 0.0
    identities = set()
    for proof in required_proofs:
        if not isinstance(proof, dict):
            raise ValueError("financial source proof structure differs")
        accession, digest, url = proof["accession"], proof["raw_sha256"], proof["source_url"]
        identity = (accession, digest, url)
        if (
            identity in identities
            or proof.get("contract") != "sec-primary-financial-presentation.v1"
        ):
            raise ValueError("financial source identity repeated or unrecognized")
        identities.add(identity)
        entries = [
            entry
            for entry in manifest["documents"]
            if entry.get("accession") == accession and entry.get("sha256") == digest
        ]
        supplement = not entries
        if supplement:
            entries = [
                entry
                for entry in supplementary_entries
                if entry.get("provider_id") == accession and entry.get("raw_sha256") == digest
            ]
        if len(entries) != 1:
            raise ValueError("financial source membership differs")
        entry = entries[0]
        document = documents_by_id.get(str(entry["document_id"]))
        if document is None:
            raise ValueError("financial source document is absent")
        metadata = dict(document.provider_metadata)
        public = datetime.fromisoformat(proof["accepted_at"])
        accepted = aware_datetime(document.effective_at)
        canonical_url = str(document.canonical_url)
        if supplement:
            if (
                document.source.name != "sec_edgar"
                or document.source.source_type != SourceType.SEC
                or document.source.evidence_tier != EvidenceTier.PRIMARY
                or document.provider_id not in {accession, accession + ":complete-submission"}
                or entry.get("issuer_cik") != issuer
                or entry.get("form") != metadata.get("form")
                or metadata.get("issuer_cik") != issuer
                or metadata.get("accession") != accession
                or metadata.get("authenticated_origin") != "https://www.sec.gov"
                or canonical_url
                != f"https://www.sec.gov/Archives/edgar/data/{int(issuer)}/{accession}.txt"
                or any(
                    datetime.fromisoformat(entry[key]) != aware_datetime(getattr(document, key))
                    for key in ("published_at", "first_seen_at", "retrieved_at")
                )
                or entry.get("canonical_url") != canonical_url
                or public != aware_datetime(document.published_at)
            ):
                raise ValueError("supplementary filing authentication failed")
        else:
            accepted = datetime.fromisoformat(entry["accepted_at"])
            if (
                entry.get("status") != "persisted"
                or public
                != datetime.fromisoformat(entry.get("public_available_at", entry["accepted_at"]))
                or manifest_entry_authentication_failure(
                    entry,
                    document,
                    accession=accession,
                    form=entry["form"],
                    primary_document=entry["primary_document"],
                    issuer_cik=issuer,
                    accepted_at=accepted,
                    public_available_at=public,
                    manifest_cutoff=source_cutoff,
                    source_documents=documents_by_id,
                    decision_cutoff=min(cutoff, aware_datetime(fundamentals.as_of)),
                )
            ):
                raise ValueError("primary financial filing authentication failed")
            provenance = entry.get("fetch_provenance", {})
            canonical_url = provenance.get("canonical_url", canonical_url)
            metadata.update(
                authenticated_origin="https://www.sec.gov",
                primary_document_resolved=True,
                primary_document=entry["primary_document"],
                accession=accession,
                form=entry["form"],
                issuer_cik=issuer,
                header_accepted_at=accepted.isoformat(),
            )
        if (
            public.tzinfo is None
            or accepted.tzinfo is None
            or not accepted
            <= public
            <= aware_datetime(document.first_seen_at)
            <= aware_datetime(document.retrieved_at)
            <= observed
            or public > source_cutoff
            or canonical_url != url
            or document.sha256 != digest
            or not has_current_normalization_proof(document, digest, document.content_type)
            or sha256(document.normalized_text.encode()).hexdigest()
            != document.normalized_text_sha256
        ):
            raise ValueError("financial source bytes, normalization or clocks differ")
        remaining = 20 - read_seconds
        started = monotonic()
        try:
            if remaining <= 0:
                raise TimeoutError("deadline")
            body = read(
                document.object_key, maximum_bytes=100_000_000, timeout_seconds=min(10, remaining)
            )
        except OSError as error:
            code = (
                "deadline"
                if isinstance(error, TimeoutError)
                else "missing"
                if isinstance(error, FileNotFoundError)
                else "access_denied"
                if isinstance(error, PermissionError)
                else str(error)
            )
            if code not in {
                "deadline",
                "missing",
                "access_denied",
                "transport",
                "stored_byte_limit",
                "logical_byte_limit",
                "child_failed",
                "cleanup_timeout",
            }:
                raise
            raise ResearchReadinessError(f"financial_original_source_unavailable:{code}") from error
        finally:
            read_seconds += monotonic() - started
        if (
            not isinstance(body, bytes)
            or len(body) > 100_000_000
            or sha256(body).hexdigest() != digest
        ):
            raise ValueError("original financial bytes differ")
        if supplement:
            header = sec_submission_header(body)
            if (
                not header
                or (header.cik.zfill(10), header.accession, header.form)
                != (issuer, accession, metadata["form"])
                or issuer not in header.filer_ciks
                or header.private_to_public
                or header.accepted_at != accepted
                or header.accepted_at != public
            ):
                raise ValueError("supplementary financial header differs")
        result.append(
            RawDocument(
                provider_id=accession,
                source_name="sec_edgar",
                source_type=SourceType.SEC,
                evidence_tier=EvidenceTier.PRIMARY,
                canonical_url=canonical_url,
                title=document.title,
                raw_bytes=body,
                content_type=document.content_type,
                published_at=public,
                effective_at=accepted,
                first_seen_at=aware_datetime(document.first_seen_at),
                retrieved_at=aware_datetime(document.retrieved_at),
                provider_metadata=metadata,
            )
        )
    return result


def authenticated_parent_earnings_model(
    fundamentals: Any,
    documents_by_id: dict[str, Any],
    issuer_cik: str,
    cutoff: datetime,
    *,
    object_store: Any = None,
) -> Any:
    """Re-read signed original source cells before granting common-income authority."""
    import json

    from bs4 import BeautifulSoup

    from quant_research.clock import aware_datetime
    from quant_research.domain.financials import ParentEarningsCapitalization
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.services.research_errors import ResearchReadinessError
    from quant_research.services.sec_filing_evidence import (
        issuer_filing_manifest_hash,
        manifest_entry_authentication_failure,
    )

    try:
        if fundamentals.calculation_version != COMPANYFACTS_CALCULATION_VERSION:
            raise ValueError("stale earnings producer")
        if not isinstance(fundamentals.metrics.get("current_capital_reconciliation"), dict):
            raise ValueError("earnings requires current capital source reconciliation")
        if any(
            "redeemable" in key and Decimal(str(value.get("value", "0"))) != 0
            for key, value in fundamentals.metrics.get("noncontrolling_ownership", {})
            .get("observations", {})
            .items()
        ):
            raise ValueError("unbounded redeemable ownership")
        coverage = fundamentals.metrics["parent_common_earnings"]
        if coverage["status"] != "supported":
            raise ValueError("unsupported common earnings")
        model = ParentEarningsCapitalization.model_validate(coverage["model"])
        proof = json.loads(model.source_proof.location or "")
        issuer = issuer_cik.zfill(10)
        if proof.get("contract") == "sec-native-parent-forecast.v1":
            from quant_research.services.issuer_financial_evidence import (
                authenticated_sec_native_parent_metrics,
            )

            reproduced = authenticated_sec_native_parent_metrics(
                fundamentals, documents_by_id, issuer, cutoff, object_store=object_store
            )
            if reproduced["share_count_quality"]["status"] != "ok":
                raise ResearchReadinessError("unsupported_denominator_precision")
            if "equity_currency_translation" not in reproduced:
                raise ResearchReadinessError("historical_native_equity_fx_source_unavailable")
            return model
        if proof.get("contract") == "reported-ifrs-parent-forecast.v1":
            from quant_research.services.issuer_financial_evidence import (
                authenticated_ifrs_parent_metrics,
            )

            authenticated_ifrs_parent_metrics(
                fundamentals,
                documents_by_id,
                issuer,
                cutoff,
                object_store=object_store,
            )
            return model
        if proof.get("contract") == "separated-continuing-parent-earnings.v1":
            from types import SimpleNamespace

            from quant_research.processing.continuing_parent_earnings import (
                primary_continuing_parent_earnings,
            )

            required = list(proof["source_documents"])
            capital = authenticated_current_capital_documents(
                fundamentals,
                documents_by_id,
                issuer,
                cutoff,
                require_cash=False,
                object_store=object_store,
            )
            for accession, document in capital.items():
                if not any(source["accession"] == accession for source in required):
                    required.append(
                        {
                            "contract": "sec-primary-financial-presentation.v1",
                            "accession": accession,
                            "raw_sha256": document.sha256,
                            "source_url": document.canonical_url,
                            "accepted_at": aware_datetime(document.published_at).isoformat(),
                        }
                    )
            originals = authenticated_financial_source_documents(
                fundamentals, documents_by_id, required, issuer, cutoff, object_store
            )
            reproduced = primary_continuing_parent_earnings(
                issuer, aware_datetime(fundamentals.as_of), originals
            )
            if reproduced != coverage:
                raise ValueError("continuing earnings forecast does not reproduce")
            if (
                fundamentals.metrics["sec_filing_evidence_manifest"].get(
                    "latest_periodic_accession"
                )
                != proof["periods"][1]["primary_proof"]["accession"]
            ):
                raise ValueError("continuing earnings source is not the latest periodic filing")
            inventories = []
            for raw in originals:
                if raw.provider_id not in capital:
                    continue
                soup = BeautifulSoup(raw.raw_bytes, "lxml")
                try:
                    inventory = _current_capital_inventory(
                        soup,
                        SimpleNamespace(
                            provider_id=raw.provider_id,
                            canonical_url=str(raw.canonical_url),
                            published_at=raw.published_at,
                            sha256=sha256(raw.raw_bytes).hexdigest(),
                        ),
                        fundamentals.metrics,
                        issuer,
                        cutoff,
                        require_cash=False,
                    )
                    if inventory is not None:
                        inventories.append(inventory)
                finally:
                    soup.decompose()
            _authenticate_current_capital(
                fundamentals.metrics, inventories, issuer, cutoff, require_cash=False
            )
            return model
        if model.earnings_bridge.output_metric.currency != "USD":
            raise ValueError("earnings source currency differs")
        if (
            proof["contract"] != "ordinary-common-earnings.v1"
            or proof["issuer_cik"] != issuer
            or proof["calculation_version"] != COMPANYFACTS_CALCULATION_VERSION
        ):
            raise ValueError("earnings source contract differs")
        manifest = fundamentals.metrics["sec_filing_evidence_manifest"]
        manifest_cutoff = datetime.fromisoformat(manifest["cutoff"])
        if (
            manifest_cutoff.tzinfo is None
            or cutoff.tzinfo is None
            or manifest_cutoff > cutoff
            or aware_datetime(fundamentals.as_of) > cutoff
            or manifest.get("issuer_cik") != issuer
            or manifest.get("issuer_security_id") != str(fundamentals.security_id)
            or manifest.get("manifest_hash") != issuer_filing_manifest_hash(manifest)
        ):
            raise ValueError("earnings source cutoff differs")
        periods = proof["periods"]
        if len(periods) not in {1, 3}:
            raise ValueError("earnings requires current annual or coherent LTM periods")
        current_source = periods[0 if len(periods) == 1 else 1]["primary_proof"]["accession"]
        if manifest.get("latest_periodic_accession") != current_source:
            raise ValueError("earnings source is not the latest periodic filing")
        period_values = []
        original_rows: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
        original_read_seconds = 0.0
        capital_inventories: list[dict[str, Any]] = []
        gain_totals: dict[str, Decimal] = {}
        modeled_incidence: set[str] = set()
        period_accessions = {p["primary_proof"]["accession"] for p in periods}
        read_periods = list(periods) + [
            {
                "primary_proof": {
                    "accession": accession,
                    "raw_sha256": document.sha256,
                    "source_url": document.canonical_url,
                    "accepted_at": aware_datetime(document.published_at).isoformat(),
                }
            }
            for accession, document in authenticated_current_capital_documents(
                fundamentals,
                documents_by_id,
                issuer,
                cutoff,
                require_cash=False,
                object_store=object_store,
            ).items()
            if accession not in period_accessions
        ]
        for index, period in enumerate(read_periods):
            primary = period["primary_proof"]
            entries = [
                e for e in manifest["documents"] if e.get("accession") == primary["accession"]
            ]
            if len(entries) != 1:
                raise ValueError("earnings source membership differs")
            entry = entries[0]
            document = documents_by_id.get(str(entry["document_id"]))
            accepted = datetime.fromisoformat(entry["accepted_at"])
            public = datetime.fromisoformat(entry.get("public_available_at", entry["accepted_at"]))
            if (
                document is None
                or entry["status"] != "persisted"
                or primary["raw_sha256"] != entry["sha256"]
                or primary["source_url"]
                != entry.get("fetch_provenance", {}).get("canonical_url", document.canonical_url)
                or datetime.fromisoformat(primary["accepted_at"]) != public
                or public > manifest_cutoff
                or manifest_entry_authentication_failure(
                    entry,
                    document,
                    accession=entry["accession"],
                    form=entry["form"],
                    primary_document=entry["primary_document"],
                    issuer_cik=issuer,
                    accepted_at=accepted,
                    public_available_at=public,
                    manifest_cutoff=manifest_cutoff,
                    source_documents=documents_by_id,
                    decision_cutoff=min(cutoff, aware_datetime(fundamentals.as_of)),
                )
            ):
                raise ValueError("earnings filing authentication failed")
            if primary["accession"] not in original_rows:
                if len(original_rows) >= 2:
                    raise ValueError("earnings requires at most two original filings")
                if object_store is None:
                    from quant_research.config import get_settings
                    from quant_research.storage import ObjectStore

                    object_store = ObjectStore(get_settings())
                read = getattr(object_store, "get_immutable_for_decision", None)
                if read is None:
                    raise ResearchReadinessError(
                        "parent_earnings_original_source_unavailable:capability"
                    )
                remaining = 20 - original_read_seconds
                try:
                    if remaining <= 0:
                        raise TimeoutError("deadline")
                    started_read = monotonic()
                    try:
                        raw = read(
                            document.object_key,
                            maximum_bytes=100_000_000,
                            timeout_seconds=min(10, remaining),
                        )
                    finally:
                        original_read_seconds += monotonic() - started_read
                except (TimeoutError, FileNotFoundError, PermissionError) as error:
                    code = (
                        "deadline"
                        if isinstance(error, TimeoutError)
                        else "missing"
                        if isinstance(error, FileNotFoundError)
                        else "access_denied"
                    )
                    raise ResearchReadinessError(
                        f"parent_earnings_original_source_unavailable:{code}"
                    ) from error
                except OSError as error:
                    if str(error) not in {
                        "transport",
                        "stored_byte_limit",
                        "logical_byte_limit",
                        "child_failed",
                        "cleanup_timeout",
                    }:
                        raise
                    raise ResearchReadinessError(
                        f"parent_earnings_original_source_unavailable:{error}"
                    ) from error
                if (
                    not isinstance(raw, bytes)
                    or len(raw) > 100_000_000
                    or sha256(raw).hexdigest() != document.sha256
                    or document.sha256 != primary["raw_sha256"]
                ):
                    raise ValueError("original earnings object differs")
                soup = BeautifulSoup(raw, "lxml")
                try:
                    if "current_capital_reconciliation" in fundamentals.metrics:
                        inventory = _current_capital_inventory(
                            soup, document, fundamentals.metrics, issuer, cutoff, require_cash=False
                        )
                        if inventory is not None:
                            capital_inventories.append(inventory)
                    original_rows[primary["accession"]] = {
                        (p["start"], p["end"]): primary_earnings_source_rows(soup, p, issuer)
                        for p in periods
                        if p["primary_proof"]["accession"] == primary["accession"]
                    }
                finally:
                    soup.decompose()
                del soup, raw
            if index >= len(periods):
                continue
            source = original_rows[primary["accession"]][(period["start"], period["end"])]
            if source.get("financing_forecast") != period.get("financing_forecast"):
                raise ValueError("original financing earnings forecast differs")
            # Older receipts emitted this unordered inventory in process-specific set order.
            original_nonoperating, declared_nonoperating = (
                {
                    **receipt,
                    "rows": sorted(json.dumps(row, sort_keys=True) for row in receipt["rows"]),
                }
                if isinstance(receipt, dict) and isinstance(receipt.get("rows"), list)
                else receipt
                for receipt in (
                    source.get("nonoperating_income_forecast"),
                    period.get("nonoperating_income_forecast"),
                )
            )
            if original_nonoperating != declared_nonoperating:
                raise ValueError("original nonoperating earnings normalization differs")
            if source.get("common_eps_attribution") != period.get("common_eps_attribution"):
                raise ValueError("original common EPS attribution differs")
            if source.get("equity_income_attribution") != period.get("equity_income_attribution"):
                raise ValueError("original equity income attribution differs")
            if source["tables"] != period["normalization_tables"]:
                raise ValueError("original earnings table inventory differs")
            fields: tuple[str, ...] = (
                "concept",
                "context_id",
                "source_line",
                "source_text",
                "column_index",
                "scale",
                "value",
                "cash_value",
            )
            if period.get("common_eps_attribution"):
                fields += ("namespace_uri",)
            declared = [(r, source["income_rows"]) for r in period["income_rows"]]
            declared += [
                (
                    r,
                    source["cash_rows"]
                    if r["incidence"] == "cash_reconciliation"
                    else source["income_rows"],
                )
                for r in period["gain_rows"]
            ]
            declared += [(r, source["cash_rows"]) for r in period["cash_reconciliation_boundaries"]]
            declared += [
                (r, source["attribution_rows"])
                for r in (
                    period["common_row"],
                    period["parent_row"],
                    *period["attribution_rows"],
                    *period["sbc_expense_rows"],
                )
            ]
            for wanted, available in declared:
                matches = [
                    r
                    for r in available
                    if (r["context_id"], r["source_line"], r["column_index"])
                    == (wanted["context_id"], wanted["source_line"], wanted["column_index"])
                ]
                if {tuple(r[k] for k in fields) for r in matches} != {
                    tuple(wanted[k] for k in fields)
                }:
                    raise ValueError("original earnings fact identity differs")
            if {tuple(r[k] for k in fields) for r in source["income_rows"]} != {
                tuple(r[k] for k in fields) for r in period["income_rows"]
            }:
                raise ValueError("original earnings income inventory differs")
            if (
                primary_earnings_other_income_ambiguous(source["tables"][0], source["income_rows"])
                and source.get("nonoperating_income_forecast") is None
            ):
                raise ResearchReadinessError("parent_earnings_normalization_unresolved")
            cover = _PERIODIC_COVER.search(document.normalized_text)
            if index < 2 and (
                cover is None or _source_date(cover[1]) != date.fromisoformat(period["end"])
            ):
                raise ValueError("earnings source period does not match its periodic cover")
            tables = period["normalization_tables"]
            if not tables or any(table not in document.normalized_text for table in tables):
                raise ValueError("earnings statement inventory differs")
            boundaries = period["cash_reconciliation_boundaries"]
            if (
                len(boundaries) != 2
                or boundaries[0]["concept"] not in {"NetIncomeLoss", "ProfitLoss"}
                or boundaries[1]["concept"] != "NetCashProvidedByUsedInOperatingActivities"
                or not any(
                    0
                    <= table.find(boundaries[0]["source_line"])
                    < table.find(boundaries[1]["source_line"])
                    for table in tables
                )
            ):
                raise ValueError("earnings normalization statement bounds incomplete")
            income_names = {row["concept"] for row in period["income_rows"]}
            income_tables = [
                table
                for table in tables
                if all(row["source_line"] in table for row in period["income_rows"])
            ]
            if (
                not {"OperatingIncomeLoss", "IncomeTaxExpenseBenefit"} <= income_names
                or not income_names.intersection({"NetIncomeLoss", "ProfitLoss"})
                or not income_names.intersection(
                    {
                        "Revenues",
                        "SalesRevenueNet",
                        "RevenueFromContractWithCustomerIncludingAssessedTax",
                        "RevenueFromContractWithCustomerExcludingAssessedTax",
                    }
                )
                or len(income_tables) != 1
                or (
                    primary_earnings_other_income_ambiguous(income_tables[0], period["income_rows"])
                    and source.get("nonoperating_income_forecast") is None
                )
            ):
                raise ValueError("common earnings income statement incomplete")
            gain_lines = {
                line
                for table in tables
                for line in table.splitlines()
                if "|" in line
                and re.search(r"\bgains?\b", line.partition("|")[0], re.I)
                and _line_numbers(line.partition("|")[2])
            }
            if gain_lines != {row["source_line"] for row in period["gain_rows"]}:
                raise ValueError("earnings gain inventory incomplete")
            rows = [
                *period["income_rows"],
                period["common_row"],
                period["parent_row"],
                *period["attribution_rows"],
                *period["gain_rows"],
                *period["sbc_expense_rows"],
                *boundaries,
            ]
            if (
                period["normalization_ambiguous"]
                or (
                    not period["sbc_expense_rows"]
                    and re.search(
                        r"(?:stock|share)[ -]based compensation", document.normalized_text, re.I
                    )
                )
                or not reproduce_primary_component_rows(
                    document.normalized_text, {str(n): row for n, row in enumerate(rows)}
                )
            ):
                raise ValueError("earnings source cells do not reproduce")
            if any(
                line not in document.normalized_text
                for line in period.get("accounting_signals", [])
            ):
                raise ValueError("earnings accounting signal differs")
            common = Decimal(period["common_value"])
            if common != Decimal(period["common_row"]["value"]):
                raise ValueError("common numerator differs")
            metric = model.earnings_bridge.source_metrics[index]
            metric_source = json.loads(metric.source.location or "") if metric.source else {}
            if (
                metric.value != common
                or metric_source.get("concept") != period["common_concept"]
                or metric_source.get("start") != period["start"]
                or metric_source.get("end") != period["end"]
                or metric_source.get("accession") != primary["accession"]
                or metric_source.get("currency") != "USD"
            ):
                raise ValueError("common source metric lineage differs")
            attribution = {r["concept"]: Decimal(r["value"]) for r in period["attribution_rows"]}
            parent = Decimal(period["parent_row"]["value"])
            if parent - common != sum(
                (
                    attribution.get(name, Decimal(0))
                    for name in (
                        "ParticipatingSecuritiesDistributedAndUndistributedEarningsLossBasic",
                        "PreferredStockDividendsAndOtherAdjustments",
                    )
                ),
                Decimal(0),
            ):
                raise ValueError("parent-to-common attribution differs")
            if (
                "ProfitLoss" in attribution
                and "NetIncomeLossAttributableToNoncontrollingInterest" in attribution
                and attribution["ProfitLoss"]
                - attribution["NetIncomeLossAttributableToNoncontrollingInterest"]
                != parent
            ):
                raise ValueError("consolidated-to-parent attribution differs")
            period_values.append(common)
            seen: set[str] = set()
            for row in period["gain_rows"]:
                gain_key = primary_earnings_gain_key(row, period)
                if gain_key in seen:
                    raise ValueError("overlapping normalization gain")
                seen.add(gain_key)
                gain = Decimal(row["earnings_gain"])
                line = row["source_line"]
                if row.get("incidence") == "income_statement":
                    bound = (
                        0
                        <= income_tables[0].find(line)
                        < max(
                            income_tables[0].find(r["source_line"])
                            for r in period["income_rows"]
                            if r["concept"] in {"NetIncomeLoss", "ProfitLoss"}
                        )
                    )
                elif row.get("incidence") == "cash_reconciliation":
                    bound = any(
                        0
                        <= table.find(boundaries[0]["source_line"])
                        < table.find(line)
                        < table.find(boundaries[1]["source_line"])
                        for table in tables
                    )
                else:
                    bound = False
                if not bound:
                    raise ValueError("gain incidence does not match its source statement")
                expected, assumption = primary_earnings_gain_incidence(row)
                if gain != expected or row.get("incidence_assumption") != assumption:
                    raise ValueError("gain sign differs")
                if assumption is not None:
                    modeled_incidence.add(gain_key)
                if (
                    source.get("nonoperating_income_forecast")
                    and row["source_line"] in source["nonoperating_income_forecast"]["gain_lines"]
                ):
                    continue
                gain_totals[gain_key] = (
                    gain_totals.get(gain_key, Decimal(0)) + (-1 if index == 2 else 1) * gain
                )
        if any(p.get("common_eps_attribution") for p in periods) and all(
            any(amount > 0 and key.endswith(":" + incidence) for key, amount in gain_totals.items())
            for incidence in ("income_statement", "cash_reconciliation")
        ):
            raise ValueError("source earnings positive gain overlap unresolved")
        annual = periods[0]
        if (
            not 330
            <= (date.fromisoformat(annual["end"]) - date.fromisoformat(annual["start"])).days
            <= 400
        ):
            raise ValueError("common earnings annual period differs")
        ltm_common = period_values[0]
        if len(periods) == 3:
            _, current, prior = periods
            if (
                current["primary_proof"] != prior["primary_proof"]
                or abs(
                    (date.fromisoformat(current["start"]) - date.fromisoformat(annual["end"])).days
                    - 1
                )
                > 7
                or abs(
                    (date.fromisoformat(prior["start"]) - date.fromisoformat(annual["start"])).days
                )
                > 7
                or not 350
                <= (date.fromisoformat(current["end"]) - date.fromisoformat(prior["end"])).days
                <= 380
            ):
                raise ValueError("common earnings periods differ")
            ltm_common += period_values[1] - period_values[2]
        bridge = model.earnings_bridge
        if bridge.starting_metric.value != ltm_common:
            raise ValueError("common earnings LTM differs")
        forecasts = {
            "nonoperating": parent_nonoperating_forecast(periods),
            "financing": periods[1 if len(periods) == 3 else 0].get("financing_forecast"),
        }
        if (
            proof.get("nonoperating_income_forecast") != forecasts["nonoperating"]
            or proof.get("financing_forecast") != forecasts["financing"]
        ):
            raise ValueError("earnings forecast source differs")
        current_period = periods[1 if len(periods) == 3 else 0]
        if current_period.get("equity_income_attribution") and forecasts["financing"] is None:
            raise ValueError("forward financing earnings forecast unresolved")
        deductions = {label: amount for label, amount in gain_totals.items() if amount > 0}
        forecast_ids = set()
        for kind, forecast in forecasts.items():
            if forecast is None or Decimal(forecast["value"]) <= 0:
                continue
            forecast_id = f"deduct-assumed-{kind}-earnings"
            forecast_ids.add(forecast_id)
            deductions[forecast_id] = Decimal(forecast["value"])
            metrics = [
                m
                for m in bridge.source_metrics
                if m.metric_name == f"assumed_{kind}_earnings_deduction"
            ]
            if (
                len(metrics) != 1
                or metrics[0].value != Decimal(forecast["value"])
                or metrics[0].status.value != "assumed"
                or metrics[0].period_type.value != "forecast"
                or metrics[0].gaap_status.value != "non_gaap"
                or metrics[0].assumption_label != forecast["assumption_label"]
                or metrics[0].source is None
                or json.loads(metrics[0].source.location or "{}") != forecast
                or bridge.output_metric.status.value != "assumed"
            ):
                raise ValueError("earnings forecast must remain explicit")
            changes = [a for a in bridge.adjustments if a.adjustment_id == forecast_id]
            if (
                len(changes) != 1
                or changes[0].source_metric_ids != (metrics[0].metric_id,)
                or changes[0].source_value_factors != {metrics[0].metric_id: Decimal(-1)}
                or changes[0].label != forecast["assumption_label"]
                or not changes[0].recurring
            ):
                raise ValueError("earnings forecast deduction differs")
        if forecast_ids and bridge.output_metric.assumption_label != " ".join(
            f["assumption_label"] for f in forecasts.values() if f
        ):
            raise ValueError("earnings forecast output assumption differs")
        if {a.adjustment_id: -a.amount for a in bridge.adjustments} != deductions or any(
            (a.recurring and a.adjustment_id not in forecast_ids) or a.amount >= 0
            for a in bridge.adjustments
        ):
            raise ValueError("signed earnings normalization differs")
        for adjustment in bridge.adjustments:
            if adjustment.adjustment_id in modeled_incidence:
                metrics = [
                    metric
                    for metric in bridge.source_metrics
                    if metric.metric_id in adjustment.source_metric_ids
                ]
                if (
                    adjustment.label
                    != "Conservative caption-based modeled magnitude deduction; no tax addback"
                    or len(metrics) != 1
                    or metrics[0].metric_name != "modeled_caption_gain_deduction"
                    or metrics[0].status.value != "assumed"
                    or metrics[0].gaap_status.value != "non_gaap"
                    or metrics[0].assumption_label
                    != "Conservative caption-based gain magnitude; earnings incidence is modeled"
                    or metrics[0].source is None
                    or "conservative-caption-gain-magnitude.v1"
                    not in (metrics[0].source.location or "")
                ):
                    raise ValueError("modeled gain incidence must remain explicit")
        if bridge.output_metric.value != bridge.starting_metric.value - sum(
            deductions.values(), Decimal(0)
        ):
            raise ValueError("normalized common earnings differ")
        if "current_capital_reconciliation" in fundamentals.metrics:
            _authenticate_current_capital(
                fundamentals.metrics, capital_inventories, issuer, cutoff, require_cash=False
            )
        return model
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        raise ValueError(
            "parent earnings require authenticated current source reproduction"
        ) from error
