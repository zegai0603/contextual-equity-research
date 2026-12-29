from __future__ import annotations

import binascii
import calendar
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from quant_research.adapters.sec import authenticated_complete_event_identity
from quant_research.domain.enums import ClaimKind
from quant_research.domain.source_schemas import (
    EventUnderwritingTerm,
    EventUnderwritingTerms,
    EvidenceSpan,
    ExtractedClaim,
    ExtractedEvent,
    NormalizedDocument,
    SecurityInput,
)
from quant_research.processing.classify import classify_archetype
from quant_research.processing.entities import EntityResolver, sec_archive_cik
from quant_research.processing.normalize import _sec_submission_to_text, sec_submission_documents
from quant_research.processing.validate import claim_numeric_attribution_issue

DETERMINISTIC_MODEL_VERSION = "rules-v7"


def _encoded_pdf_attachment(content: bytes, filename: str) -> bool:
    """Recognize a closed SEC UU PDF envelope without obtaining its binary contents."""
    lines = (m.group() for m in re.finditer(rb"[^\r\n]+", content))
    if next(lines, b"").strip().upper() != b"<PDF>":
        return False
    header = re.fullmatch(rb"begin [0-7]{3} ([^\r\n]+)", next(lines, b""))
    if header is None or not filename.lower().endswith(".pdf") or header[1] != filename.encode():
        return False
    first = True
    for line in lines:
        if line == b"end":
            return (
                not first
                and next(lines, b"").strip().upper() == b"</PDF>"
                and next(lines, None) is None
            )
        size = (line[0] - 32) & 63
        if (
            size > 45
            or len(line) > 1 + 4 * ((size + 2) // 3)
            or re.fullmatch(rb"[ -`]+", line) is None
        ):
            return False
        if not size:
            return (
                not first
                and next(lines, b"") == b"end"
                and next(lines, b"").strip().upper() == b"</PDF>"
                and next(lines, None) is None
            )
        # SEC UU lines may omit trailing zero spaces or contain unused padding bits.
        # Decode two signature groups;
        # the remaining binary is validated structurally, never used as obtained text.
        if first and (size < 6 or not binascii.a2b_uu(b"&" + line[1:9]).startswith(b"%PDF-")):
            return False
        first = False
    return False


def event_classification_text(document: NormalizedDocument) -> str:
    """Scope SEC event meaning to the announcement; keep full evidence spans intact."""
    raw = document.raw
    if (
        raw.source_name != "sec_edgar"
        or authenticated_complete_event_identity(
            raw.provider_id, str(raw.canonical_url), raw.published_at, raw.provider_metadata
        )
        is None
    ):
        return document.text
    form = str(raw.provider_metadata["form"]).upper()
    event_forms = {"8-K", "8-K/A", "6-K", "6-K/A"}
    primary_headers = sum(
        match[1].decode("ascii", errors="ignore").strip().upper() in event_forms
        for match in re.finditer(rb"<DOCUMENT>\s*<TYPE>\s*([^\r\n<]+)", raw.raw_bytes, re.I)
    )
    selected: list[tuple[int, int]] = []
    primary_count = binary_primary_count = 0
    for part in sec_submission_documents(raw.raw_bytes):
        is_primary = part.document_type in event_forms
        if not is_primary and re.fullmatch(r"EX-99(?:\.\d+)?", part.document_type) is None:
            continue
        start, end = part.document_span
        if (
            (is_primary and part.document_type != form)
            or sum(1 for _ in re.compile(rb"<DOCUMENT>", re.I).finditer(raw.raw_bytes, start, end))
            != 1
            or sum(1 for _ in re.compile(rb"</TEXT>", re.I).finditer(raw.raw_bytes, start, end))
            != 1
            or re.search(rb"\S", part.content) is None
        ):
            raise ValueError("event_classification_primary_source_invalid")
        if re.match(rb"\s*<PDF>", part.content, re.I):
            if not _encoded_pdf_attachment(part.content, part.filename):
                raise ValueError("event_classification_primary_source_invalid")
            binary_primary_count += is_primary
            del part
            continue
        primary_count += is_primary
        selected.append(part.document_span)
        del part
    if primary_count != 1 or primary_headers != primary_count + binary_primary_count:
        raise ValueError("event_classification_primary_source_invalid")
    text, _ = _sec_submission_to_text(
        b"\n".join(raw.raw_bytes[start:end] for start, end in selected)
    )
    if not text.strip():
        raise ValueError("event_classification_primary_source_invalid")
    return text


NUMBER_PATTERN = re.compile(
    r"(?P<paren_open>\()?\s*"
    r"(?P<prefix>\$)?\s*"
    r"(?P<value>-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?P<unit>%|percent|million|billion|m|bn)?\s*"
    r"(?P<paren_close>\))?",
    re.IGNORECASE,
)
METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "revenue": ("revenue",),
    "margin": ("margin",),
    "cash flow": ("cash flow",),
    "debt": ("debt", "notes", "term loan", "credit facility"),
    "savings": ("savings",),
    "restructuring_charge": (
        "cash restructuring charge",
        "cash restructuring cost",
        "restructuring charge",
        "restructuring cost",
    ),
    "headcount": ("headcount",),
    "share_count": (
        "number of shares purchased",
        "shares repurchased",
        "share repurchase",
        "own shares",
    ),
    "purchase_price": (
        "price paid per share",
        "purchase price",
        "transaction value",
        "consideration",
    ),
}
MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
DATE_PATTERN = re.compile(r"\b(" + "|".join(MONTHS) + r")\s+(\d{1,2}),\s+(\d{4})\b", re.IGNORECASE)


def _span_distance(match: re.Match[str], metric_start: int, metric_end: int) -> int:
    """Measure the gap between complete spans, not only their start offsets."""
    if match.end() <= metric_start:
        return metric_start - match.end()
    if match.start() >= metric_end:
        return match.start() - metric_end
    return 0


def _metric_span(lowered_sentence: str, metric: str | None) -> tuple[int, int]:
    if metric is None:
        return 0, 0
    aliases = METRIC_ALIASES.get(metric, (metric,))
    located = [
        (lowered_sentence.find(alias), alias) for alias in aliases if alias in lowered_sentence
    ]
    if not located:
        return 0, 0
    start, alias = min(located)
    return start, start + len(alias)


def _assign_number_matches(
    metrics: list[str | None], lowered_sentence: str, matches: list[re.Match[str]]
) -> dict[int, re.Match[str]]:
    """Associate numbers globally so one nearby value is not reused for every metric."""
    if not matches:
        return {}
    assignments: dict[int, re.Match[str]] = {}
    used_numbers: set[int] = set()
    pairs: list[tuple[int, int, int]] = []
    for metric_index, metric in enumerate(metrics):
        metric_start, metric_end = _metric_span(lowered_sentence, metric)
        for number_index, match in enumerate(matches):
            pairs.append(
                (_span_distance(match, metric_start, metric_end), metric_index, number_index)
            )
    for _, metric_index, number_index in sorted(pairs):
        if metric_index in assignments or number_index in used_numbers:
            continue
        assignments[metric_index] = matches[number_index]
        used_numbers.add(number_index)
    # When there are fewer numbers than metrics, sharing is preferable to
    # dropping an otherwise source-linked claim.
    for metric_index, metric in enumerate(metrics):
        if metric_index in assignments:
            continue
        metric_start, metric_end = _metric_span(lowered_sentence, metric)
        assignments[metric_index] = min(
            matches,
            key=lambda match: _span_distance(match, metric_start, metric_end),
        )
    return assignments


def _usable_number_matches(sentence: str) -> list[re.Match[str]]:
    matches: list[re.Match[str]] = []
    lowered = sentence.casefold()
    for match in NUMBER_PATTERN.finditer(sentence):
        bare_value = match.group("value").replace(",", "")
        is_bare_year = (
            match.group("prefix") is None
            and match.group("unit") is None
            and bare_value.isdigit()
            and 1900 <= int(bare_value) <= 2100
        )
        nearby = lowered[max(0, match.start() - 24) : match.end() + 12]
        is_date_component = (
            match.group("prefix") is None
            and match.group("unit") is None
            and any(month in nearby for month in MONTHS)
            and re.search(r"\b(?:19|20)\d{2}\b", nearby) is not None
        )
        if (is_bare_year or is_date_component) and any(month in nearby for month in MONTHS):
            continue
        matches.append(match)
    return matches


def _metrics_in_sentence(lowered: str) -> list[str]:
    return [
        metric
        for metric, aliases in METRIC_ALIASES.items()
        if any(alias in lowered for alias in aliases)
    ]


class DeterministicModelProvider:
    name = "deterministic"

    async def extract(
        self, document: NormalizedDocument, securities: list[SecurityInput]
    ) -> ExtractedEvent:
        entities = EntityResolver(securities).resolve(
            f"{document.raw.title}\n{document.text}",
            document.raw.effective_at.date(),
            authoritative_cik=sec_archive_cik(document.raw.canonical_url),
        )
        actor = entities[0].matched_text if entities else "Issuer"
        issuer = next(
            (
                security.name
                for security in securities
                if entities and security.ticker == entities[0].ticker
            ),
            actor,
        )
        terms = self._underwriting_terms(document.text, issuer=issuer)
        archetype, subtype, event_confidence = classify_archetype(
            event_classification_text(document), document.raw.title, underwriting_terms=terms
        )
        claims = tuple(self._claims(document.text, issuer))
        drivers = self._drivers(document.text, issuer)
        summary = document.text[:480].rsplit(" ", 1)[0]
        return ExtractedEvent(
            archetype=archetype,
            subtype=subtype,
            headline=document.raw.title,
            summary=summary,
            entities=tuple(entities),
            claims=claims,
            underwriting_terms=terms,
            financial_drivers=tuple(drivers),
            confidence=event_confidence,
            model_provider=self.name,
            model_name=DETERMINISTIC_MODEL_VERSION,
            schema_version="event.v1",
        )

    def _underwriting_terms(self, text: str, *, issuer: str) -> EventUnderwritingTerms:
        """Extract only explicit, affirmative issuer underwriting statements.

        Each supported family has a deliberately small grammar.  We never recover a
        term, date, or condition from a negated, conditional, or adjacent clause:
        source text outside a supported affirmative statement is not an event fact.
        """

        sentences = re.split(r"(?<=[.!?])\s+|\n+", text)
        effective_date = forecast_period_end = cash_charge_date = close_date = None
        close_window_end = close_window_evidence = close_window_basis = None
        effective_evidence = forecast_evidence = cash_charge_evidence = close_evidence = None
        financing_debt_terms = None
        values: dict[str, EventUnderwritingTerm] = {}
        conditions: list[EvidenceSpan] = []
        cursor = 0
        issuer_subject = rf"^\s*{re.escape(issuer)}(?:\s*\([^)]*\))?\s+"

        for sentence in sentences:
            if not sentence:
                continue
            start = text.find(sentence, cursor)
            cursor = start + len(sentence)
            if start < 0:
                continue
            evidence = EvidenceSpan(start=start, end=start + len(sentence), text=sentence)
            numbers = _usable_number_matches(sentence)

            def parsed(match: re.Match[str]) -> date:
                return datetime.strptime(match.group(1), "%B %d, %Y").date()

            def parsed_value(value: str) -> date:
                return datetime.strptime(value, "%B %d, %Y").date()

            def matching_amount(
                value: str, source_numbers: list[re.Match[str]] = numbers
            ) -> re.Match[str] | None:
                return next(
                    (
                        item
                        for item in source_numbers
                        if item.group("prefix") and item.group(0).strip() == value
                    ),
                    None,
                )

            currency_amount = r"\$\s*\d+(?:,\d{3})*(?:\.\d+)?\s*(?:million|billion|m|bn)?"

            # Guidance: an issuer must directly raise or lower revenue guidance,
            # with its forecast and effective dates in the same source clause.
            guidance = re.search(
                issuer_subject
                + r"(?:raised|lowered)\s+revenue\s+guidance\s+from\s+"
                + rf"(?P<prior>{currency_amount})\s+to\s+(?P<new>{currency_amount})"
                + r"\s+for\s+(?:the\s+)?(?:fiscal\s+)?(?:year|quarter)\s+ending\s+"
                + r"(?P<forecast>"
                + DATE_PATTERN.pattern
                + r")\s+effective\s+(?P<effective>"
                + DATE_PATTERN.pattern
                + r")\.\s*$",
                sentence,
                re.IGNORECASE,
            )
            if guidance is not None:
                prior = matching_amount(guidance.group("prior"))
                revised = matching_amount(guidance.group("new"))
                if prior is not None and revised is not None:
                    values["guidance_prior_revenue"] = self._term(sentence, prior, start=start)
                    values["guidance_new_revenue"] = self._term(sentence, revised, start=start)
                    effective_date = parsed_value(guidance.group("effective"))
                    effective_evidence = evidence
                    forecast_period_end = parsed_value(guidance.group("forecast"))
                    forecast_evidence = evidence

            # Restructuring: cash charge and savings each require their own
            # affirmative issuer clause and source-bound timing.
            charge = re.search(
                issuer_subject
                + r"announced\s+(?:a\s+)?cash\s+restructuring\s+(?:charge|cost)\s+of\s+"
                + rf"(?P<charge>{currency_amount})\s+payable\s+(?P<charge_date>"
                + DATE_PATTERN.pattern
                + r")\.\s*$",
                sentence,
                re.IGNORECASE,
            )
            if charge is not None:
                amount = matching_amount(charge.group("charge"))
                if amount is not None:
                    values["cash_restructuring_charge"] = self._term(sentence, amount, start=start)
                    cash_charge_date = parsed_value(charge.group("charge_date"))
                    cash_charge_evidence = evidence
            savings = re.search(
                issuer_subject
                + r"expects\s+annual\s+cash\s+savings\s+of\s+"
                + rf"(?P<savings>{currency_amount})\s+effective\s+(?P<effective>"
                + DATE_PATTERN.pattern
                + r")\s+through\s+(?P<forecast>"
                + DATE_PATTERN.pattern
                + r")\.\s*$",
                sentence,
                re.IGNORECASE,
            )
            if savings is not None:
                amount = matching_amount(savings.group("savings"))
                if amount is not None:
                    values["annual_cash_savings"] = self._term(sentence, amount, start=start)
                    effective_date = parsed_value(savings.group("effective"))
                    effective_evidence = evidence
                    forecast_period_end = parsed_value(savings.group("forecast"))
                    forecast_evidence = evidence

            # Capital allocation: completed is an affirmative completed-event
            # verb; cash, shares, and effective date are one clause.
            repurchase = re.search(
                issuer_subject
                + r"completed\s+(?:a\s+)?(?:common\s+)?share\s+repurchase\s+of\s+"
                + rf"(?P<cash>{currency_amount})\s+for\s+(?P<shares>\d+(?:,\d{{3}})*(?:\.\d+)?)\s*"
                + r"(?P<share_unit>million|billion|m|bn)?\s+shares\s+effective\s+(?P<effective>"
                + DATE_PATTERN.pattern
                + r")\.\s*$",
                sentence,
                re.IGNORECASE,
            )
            if repurchase is not None:
                cash = matching_amount(repurchase.group("cash"))
                if cash is not None:
                    share_unit = (
                        f"shares_{repurchase.group('share_unit')}"
                        if repurchase.group("share_unit")
                        else "shares"
                    )
                    values["repurchase_cash"] = self._term(sentence, cash, start=start)
                    values["repurchased_shares"] = EventUnderwritingTerm(
                        value=Decimal(repurchase.group("shares").replace(",", "")),
                        unit=share_unit,
                        evidence=evidence,
                    )
                    effective_date = parsed_value(repurchase.group("effective"))
                    effective_evidence = evidence

            # Financing: each balance term is tied to a direct issuer action.
            financing_actions = (
                ("new_debt_principal", r"issued\s+new\s+debt\s+principal\s+of"),
                ("cash_proceeds", r"received\s+cash\s+proceeds\s+of"),
                ("retired_debt_principal", r"retired\s+debt\s+principal\s+of"),
                ("cash_repayment", r"made\s+cash\s+repayment\s+of"),
                ("financing_fees", r"paid\s+financing\s+fees\s+of"),
            )
            for name, action in financing_actions:
                clause = re.search(
                    issuer_subject + action + rf"\s+(?P<amount>{currency_amount})\.\s*$",
                    sentence,
                    re.IGNORECASE,
                )
                if clause is not None:
                    amount = matching_amount(clause.group("amount"))
                    if amount is not None:
                        values[name] = self._term(sentence, amount, start=start)
            interest = re.search(
                issuer_subject + r"confirmed\s+(?:the\s+)?stated\s+interest\s+rate\s+changes\s+"
                r"annual\s+cash\s+interest\s+from\s+"
                + rf"(?P<prior>{currency_amount})\s+to\s+(?P<new>{currency_amount})\.\s*$",
                sentence,
                re.IGNORECASE,
            )
            if interest is not None:
                prior = matching_amount(interest.group("prior"))
                revised = matching_amount(interest.group("new"))
                if prior is not None and revised is not None:
                    values["prior_annual_cash_interest"] = self._term(sentence, prior, start=start)
                    values["new_annual_cash_interest"] = self._term(sentence, revised, start=start)
            debt_terms = re.search(
                issuer_subject + r"confirmed\s+the\s+refinancing\s+has\s+a\s+stated\s+maturity,\s+"
                r"no\s+new\s+financial\s+covenant,\s+is\s+non-convertible,\s+"
                r"has\s+no\s+warrants,\s+and\s+has\s+no\s+equity\s+issuance\.\s*$",
                sentence,
                re.IGNORECASE,
            )
            if debt_terms is not None:
                financing_debt_terms = evidence
            financing_effective = re.search(
                issuer_subject
                + r"completed\s+the\s+refinancing\s+effective\s+("
                + DATE_PATTERN.pattern[2:]
                + r")\.\s*$",
                sentence,
                re.IGNORECASE,
            )
            if financing_effective is not None:
                effective_date = parsed(financing_effective)
                effective_evidence = evidence

            # Corporate action requires one issuer-target, merger, recipient, and cash clause.
            consideration = re.search(
                issuer_subject
                + r"announced\s+(?:a\s+)?merger\s+agreement\s+under\s+which\s+"
                + re.escape(issuer)
                + r"\s+(?:stockholders|shareholders)\s+will\s+receive\s+"
                r"(?P<amount>\$\s*\d+(?:,\d{3})*(?:\.\d+)?)\s+per\s+share\s+in\s+cash\.\s*$",
                sentence,
                re.IGNORECASE,
            )
            if consideration is not None:
                amount = matching_amount(consideration.group("amount"))
                if amount is not None:
                    values["cash_consideration_per_share"] = self._term(
                        sentence,
                        amount,
                        start=start,
                        unit="USD_per_share",
                        recipient="issuer_shareholders",
                    )
            close = re.search(
                issuer_subject
                + r"announced\s+the\s+transaction\s+is\s+expected\s+to\s+close\s+("
                + DATE_PATTERN.pattern[2:]
                + r"),\s+subject\s+to\s+(?![^.]*\bif\b)[^.]+\.\s*$",
                sentence,
                re.IGNORECASE,
            )
            if close is not None:
                close_date = parsed(close)
                close_evidence = evidence
                conditions.append(evidence)
            quarter = re.search(
                issuer_subject
                + r"announced\s+the\s+transaction\s+is\s+expected\s+to\s+close\s+in\s+the\s+"
                r"(?P<quarter>first|second|third|fourth)\s+quarter\s+of\s+(?P<year>20\d{2}),\s+"
                r"subject\s+to\s+(?![^.]*\bif\b)[^.]+\.\s*$",
                sentence,
                re.I,
            )
            if quarter:
                month = 3 * (
                    1 + ("first", "second", "third", "fourth").index(quarter["quarter"].lower())
                )
                year = int(quarter["year"])
                close_window_end = date(year, month, calendar.monthrange(year, month)[1])
                close_window_evidence = evidence
                close_window_basis = "disclosed_expected_quarter_end"
                conditions.append(evidence)
            fee = re.search(
                issuer_subject
                + r"announced\s+(?:a\s+)?termination\s+fee\s+of\s+"
                + rf"(?P<amount>{currency_amount})\s+(?P<incidence>is\s+payable\s+by\s+"
                + re.escape(issuer)
                + r"|applies)\.\s*$",
                sentence,
                re.IGNORECASE,
            )
            if fee is not None:
                amount = matching_amount(fee.group("amount"))
                payer = (
                    "issuer_target"
                    if fee.group("incidence").casefold().startswith("is payable")
                    else None
                )
                if amount is not None:
                    values["termination_fee"] = self._term(
                        sentence, amount, start=start, payer=payer
                    )

        result = EventUnderwritingTerms(
            effective_date=effective_date,
            effective_date_evidence=effective_evidence,
            forecast_period_end=forecast_period_end,
            forecast_period_end_evidence=forecast_evidence,
            guidance_prior_revenue=values.get("guidance_prior_revenue"),
            guidance_new_revenue=values.get("guidance_new_revenue"),
            annual_cash_savings=values.get("annual_cash_savings"),
            cash_restructuring_charge=values.get("cash_restructuring_charge"),
            cash_charge_date=cash_charge_date,
            cash_charge_date_evidence=cash_charge_evidence,
            repurchase_cash=values.get("repurchase_cash"),
            repurchased_shares=values.get("repurchased_shares"),
            new_debt_principal=values.get("new_debt_principal"),
            retired_debt_principal=values.get("retired_debt_principal"),
            cash_proceeds=values.get("cash_proceeds"),
            cash_repayment=values.get("cash_repayment"),
            financing_fees=values.get("financing_fees"),
            prior_annual_cash_interest=values.get("prior_annual_cash_interest"),
            new_annual_cash_interest=values.get("new_annual_cash_interest"),
            financing_debt_terms=financing_debt_terms,
            cash_consideration_per_share=values.get("cash_consideration_per_share"),
            termination_fee=values.get("termination_fee"),
            close_date=close_date,
            close_date_evidence=close_evidence,
            close_window_end=close_window_end,
            close_window_end_evidence=close_window_evidence,
            close_window_basis=close_window_basis,
            conditions=tuple(conditions),
        )
        return result.model_copy(
            update=self._completed_period_repurchases(text, issuer=issuer)
            | self._corporate_agreement_terms(text, issuer=issuer)
        )

    @staticmethod
    def _completed_period_repurchases(text: str, *, issuer: str) -> dict[str, object]:
        """Read completed totals without inventing execution dates or balance deltas."""
        definitions = list(re.finditer(r'\(the\s+[“"]\s*Company\s*[”"]\)', text, re.I))
        issuer_definition = re.compile(
            re.escape(issuer) + r"(?:,\s+(?:a|an)\s+[^()]{1,100})?\s*$", re.I
        )
        # Every explicit Company definition must refer to this issuer. In
        # particular, a buyer's filing cannot supply a target's repurchase terms.
        if (
            not definitions and not DeterministicModelProvider._notes_define_issuer(text, issuer)
        ) or any(
            not issuer_definition.search(text[max(0, match.start() - 220) : match.start()])
            for match in definitions
        ):
            return {}
        number = r"\d+(?:,\d{3})*(?:\.\d+)?"
        unit = r"(?:million|billion|m|bn)"
        cash = rf"\$\s*{number}\s*(?:{unit})?"
        pair = (
            rf"(?P<shares>{number})\s*(?P<share_unit>{unit})?\s+shares"
            r"(?:\s+of\s+(?:its|the Company[’']s)\s+common stock)?"
            rf"\s+for\s+(?:a total of\s+)?(?P<approx>approximately\s+)?(?P<cash>{cash})"
        )
        completed = re.compile(
            r"(?:^|(?<=[.!?])\s+)(?P<clause>The Company repurchased\s+"
            + pair
            + r"\s+in the (?P<quarter>first|second|third|fourth)\s+(?:fiscal\s+)?"
            r"quarter of (?P<year>20\d{2})\.)",
            re.I | re.M,
        )
        annual = re.compile(
            r"(?:^|(?<=[.!?])\s+)(?P<clause>During fiscal "
            r"(?P<years>20\d{2},\s*20\d{2}\s+and\s+20\d{2}), the Company repurchased\s+"
            r"(?:\(on the open market or through privately negotiated transactions\)\s+)?"
            r"(?P<pairs>[^\n]+?), respectively\.)",
            re.I | re.M,
        )
        observations: list[dict[str, object]] = []
        for match in (*completed.finditer(text), *annual.finditer(text)):
            clause = match["clause"]
            if "common stock" not in clause.lower():
                continue
            annual_years = match.groupdict().get("years")
            if annual_years:
                years = [int(value) for value in re.findall(r"20\d{2}", annual_years)]
                if years != list(range(years[0], years[0] - 3, -1)):
                    continue
                pairs = list(re.finditer(pair, match["pairs"], re.I))
                residue = re.sub(pair, "", match["pairs"], flags=re.I)
                if len(pairs) != len(years) or re.sub(r"[,\s]|\band\b", "", residue):
                    continue
                amount_pair = pairs[0]
                year = years[0]
                anchor_pattern = (
                    re.escape(issuer)
                    + r"\s+Index to Annual Report on Form 10-K for the Fiscal Year Ended\s+"
                    + rf"(?P<period_end>{DATE_PATTERN.pattern})"
                )
            else:
                amount_pair = match
                year = int(match["year"])
                anchor_pattern = (
                    re.escape(issuer)
                    + r'\s+\(the\s+[“"]Company[”"]\)\s+issued a press release regarding '
                    r"the Company[’']s financial results for its\s+"
                    + match["quarter"]
                    + r"\s+(?:fiscal\s+)?quarter ended\s+"
                    + rf"(?P<period_end>{DATE_PATTERN.pattern})"
                )
            anchors = list(re.finditer(anchor_pattern, text, re.I))
            try:
                dated = [
                    (
                        anchor,
                        datetime.strptime(anchor["period_end"], "%B %d, %Y").date(),
                    )
                    for anchor in anchors
                ]
            except ValueError:
                return {}
            dated = [(anchor, end) for anchor, end in dated if end.year == year]
            if not dated or len({end for _, end in dated}) != 1:
                continue
            anchor, period_end = dated[0]
            span = EvidenceSpan(start=match.start("clause"), end=match.end("clause"), text=clause)
            cash_number = NUMBER_PATTERN.fullmatch(amount_pair["cash"])
            if cash_number is None:
                continue
            conditions = (
                "Reported approximate completed-period total; no transaction-date allocation"
                if amount_pair["approx"]
                else "Reported completed-period total; no transaction-date allocation"
            )
            observations.append(
                {
                    "repurchase_cash": EventUnderwritingTerm(
                        value=Decimal(cash_number["value"].replace(",", "")),
                        unit=f"USD_{cash_number['unit'] or 'absolute'}",
                        evidence=span,
                        conditions=conditions,
                    ),
                    "repurchased_shares": EventUnderwritingTerm(
                        value=Decimal(amount_pair["shares"].replace(",", "")),
                        unit=f"shares_{amount_pair['share_unit']}"
                        if amount_pair["share_unit"]
                        else "shares",
                        evidence=span,
                        conditions=conditions,
                    ),
                    "repurchase_period_end": period_end,
                    "repurchase_period_end_evidence": EvidenceSpan(
                        start=anchor.start(), end=anchor.end(), text=anchor.group()
                    ),
                    "repurchase_period_basis": "completed_reported_period",
                }
            )
        h1 = DeterministicModelProvider._completed_h1_repurchases(text, issuer=issuer)
        if h1:
            observations.append(h1)
        # Multiple completed totals can overlap; allocation across them needs
        # more evidence, even when each individual statement is affirmative.
        return observations[0] if len(observations) == 1 else {}

    @staticmethod
    def _notes_define_issuer(text: str, issuer: str) -> bool:
        """An explicit consolidated-note definition, not an incidental issuer mention."""
        if (
            re.search(
                re.escape(issuer.rstrip("."))
                + rf"\.? was incorporated in Delaware on {DATE_PATTERN.pattern}\.",
                text,
                re.I,
            )
            is None
        ):
            return False
        definitions = list(
            re.finditer(
                r"the use of terms such as the [“\"]Company[”\"] and [“\"][^”\"\n]+[”\"] "
                r"in these Notes to Condensed Consolidated Financial Statements refers to "
                r"(?P<issuer>[^\n]+?) and its subsidiaries\.",
                text,
                re.I,
            )
        )
        return bool(definitions) and all(
            m["issuer"].rstrip(".").casefold() == issuer.rstrip(".").casefold() for m in definitions
        )

    @staticmethod
    def _reported_h1_common_shares(text: str) -> tuple[re.Match[str], date, Decimal] | None:
        """Bind period shares to the common-stock program; cash comes from its statement."""
        programs = list(
            re.finditer(
                r"^Stock Repurchase Program\n(?P<body>.*?)\nEquity Incentive Plans$",
                text,
                re.M | re.S,
            )
        )
        if len(programs) != 1:
            return None
        program = programs[0]
        if not re.match(
            r"On [^\n]+, the Company[’']s board of directors authorized [^\n]+"
            r"of its outstanding common stock, [^\n]+\n",
            program["body"],
        ):
            return None
        number = r"\d+(?:,\d{3})*(?:\.\d+)?"
        clause = re.compile(
            rf"(?:^|(?<=[.!?])\s+)(?P<clause>During the six months ended "
            rf"(?P<end>{DATE_PATTERN.pattern}), the Company repurchased "
            rf"(?P<shares>{number}) shares on the open market for an aggregate purchase "
            rf"price of \$\s*{number} million and retired {number} shares\.)",
            re.I | re.M,
        )
        matches = list(clause.finditer(text, program.start("body"), program.end("body")))
        try:
            observations = [
                (
                    m,
                    datetime.strptime(m["end"], "%B %d, %Y").date(),
                    Decimal(m["shares"].replace(",", "")),
                )
                for m in matches
            ]
        except (ValueError, InvalidOperation):
            return None
        if not observations or any(
            end.month != 6 or end.day != 30 or shares <= 0 for _, end, shares in observations
        ):
            return None
        latest = max(end for _, end, _ in observations)
        current = [(m, end, shares) for m, end, shares in observations if end == latest]
        if len({shares for _, _, shares in current}) != 1:
            return None
        # A second current-period issuer assertion must corroborate the same share total.
        for m in re.finditer(
            rf"During the six months ended {latest.strftime('%B %-d, %Y')}, "
            r"(?:the Company|we) (?P<action>[^\n.]+)",
            text,
            re.I,
        ):
            known = re.match(
                rf"repurchased (?P<shares>{number}) shares on the open market "
                r"for an aggregate purchase price of \$",
                m["action"],
                re.I,
            )
            if known is None or Decimal(known["shares"].replace(",", "")) != current[0][2]:
                return None
        # Preserve the full common-stock program assertion in the source span.
        return program, current[0][1], current[0][2]

    @staticmethod
    def _completed_h1_repurchases(text: str, *, issuer: str) -> dict[str, object]:
        """Join separately reported H1 totals, never rounded execution-price arithmetic."""
        notes_defined = DeterministicModelProvider._notes_define_issuer(text, issuer)
        if not notes_defined and not re.search(
            re.escape(issuer) + r",\s+a Delaware corporation\s+\(the\s+[“\"]Company[”\"]\)",
            text,
            re.I,
        ):
            return {}
        number = r"\d+(?:,\d{3})*(?:\.\d+)?"
        share_clause = re.compile(
            rf"(?:Purchased (?P<shares>{number}) shares of the Company[’']s common stock "
            rf"year to date through (?P<end>{DATE_PATTERN.pattern}), "
            rf"at an average price of \${number} per share pursuant to the Company[’']s "
            r"Stock Repurchase Program\.|"
            rf"Year to date through (?P<other_end>{DATE_PATTERN.pattern}), we purchased "
            rf"(?P<other_shares>{number}) shares of Company stock at an average price "
            rf"of \${number} per share under our stock repurchase program\.)"
            rf"(?: As of {DATE_PATTERN.pattern}, (?:the Company|we) had \${number} "
            r"million remaining under (?:the Stock Repurchase Program|the program)\.)?",
            re.I,
        )
        common_assertion = (
            DeterministicModelProvider._reported_h1_common_shares(text) if notes_defined else None
        )
        if notes_defined and common_assertion is None:
            return {}
        reported: set[tuple[date, Decimal]] = (
            {(common_assertion[1], common_assertion[2])} if common_assertion else set()
        )
        for line in () if notes_defined else re.finditer(r"[^\n]+", text):
            if not re.search(
                r"\brepurchas(?:e[ds]?|ing)\b|"
                r"\bpurchas(?:e[ds]?|ing)\b[^\n.]{0,100}\b(?:shares|stock)\b",
                line[0],
                re.I,
            ):
                continue
            if re.match(r"^Repurchases of common stock\s*\|", line[0], re.I):
                continue
            match = share_clause.fullmatch(line[0])
            if match is None:
                return {}
            try:
                end = datetime.strptime(match["end"] or match["other_end"], "%B %d, %Y").date()
                shares = Decimal((match["shares"] or match["other_shares"]).replace(",", ""))
            except (ValueError, InvalidOperation):
                return {}
            if end.month != 6 or end.day != 30 or shares <= 0:
                return {}
            reported.add((end, shares))
            if match["shares"] is not None and common_assertion is None:
                common_assertion = line, end, shares
        if len(reported) != 1 or common_assertion is None:
            return {}
        # Generic transcript wording corroborates the totals, never their share class.
        share_line, period_end, shares = common_assertion
        cash_terms = DeterministicModelProvider._completed_h1_repurchase_cash(
            text, issuer=issuer, period_end=period_end
        )
        if not cash_terms:
            return {}
        cash_term = cash_terms["repurchase_cash"]
        assert isinstance(cash_term, EventUnderwritingTerm)
        return cash_terms | {
            "repurchased_shares": EventUnderwritingTerm(
                value=shares,
                unit="shares",
                evidence=EvidenceSpan(
                    start=share_line.start(), end=share_line.end(), text=share_line[0]
                ),
                conditions=cash_term.conditions,
            ),
        }

    @staticmethod
    def _completed_h1_repurchase_cash(
        text: str, *, issuer: str, period_end: date
    ) -> dict[str, object]:
        """Source statement cash and its full H1 period, independent of share-count evidence."""
        if period_end.month != 6 or period_end.day != 30:
            return {}
        number = r"\d+(?:,\d{3})*(?:\.\d+)?"
        titles = [
            match
            for match in re.finditer(r"[^\n]+", text)
            if re.sub(r"\s", "", match[0]).casefold()
            == "condensedconsolidatedstatementsofcashflows"
        ]
        if len(titles) != 1:
            return {}
        title = titles[0]
        issuer_start = text.rfind("\n", 0, title.start() - 1) + 1
        if (
            text[issuer_start : title.start()].strip().rstrip(".").casefold()
            != issuer.rstrip(".").casefold()
        ):
            return {}
        header = re.match(
            r"\s*\((?:Amounts in|In) thousands\)\s*\(unaudited\)\s*"
            r"[| \t]*\n[| \t]*Six Months Ended June 30,[| \t]*\n"
            r"[| \t]*(?P<current>20\d{2})[| \t]+(?P<prior>20\d{2})[| \t]*\n"
            r"(?:CASH FLOWS FROM )?OPERATING ACTIVITIES:?",
            text[title.end() :],
            re.I,
        )
        if header is None or (int(header["current"]), int(header["prior"])) != (
            period_end.year,
            period_end.year - 1,
        ):
            return {}
        statement_end = text.upper().find("SUPPLEMENTAL DISCLOSURE", title.end())
        ending_cash = re.search(
            r"^Cash, cash equivalents and restricted cash — End of period[^\n]*$",
            text[title.end() :],
            re.M,
        )
        if ending_cash is not None:
            statement_end = title.end() + ending_cash.end()
        if statement_end < 0:
            return {}
        statement = text[title.end() : statement_end]
        # This statement contract has numeric table rows, not free-form unit footnotes.
        # Unknown declarations cannot silently change a domestic dollar basis.
        for table_line in statement[header.end() :].splitlines():
            if not table_line.strip():
                continue
            label, *statement_cells = table_line.split("|")
            if not statement_cells:
                if not re.fullmatch(
                    r"(?:Amounts are in|Currency\s*:?)\s*"
                    r"(?:USD|U\.?S\.? dollars|United States dollars)",
                    label.strip(),
                    re.I,
                ):
                    return {}
                continue
            # A denomination header may itself have numeric year columns.
            if re.search(
                r"\b(?:amounts?|dollars?|denominated)\b|"
                r"^\s*(?:values?|figures?|(?:reporting\s+)?currency)\b",
                label,
                re.I,
            ):
                return {}
            values = "".join(statement_cells).strip()
            if not re.fullmatch(r"[\d,().$\s—-]*", values):
                return {}
            if (
                not values
                and label.strip()
                and not re.fullmatch(
                    r"(?:CASH FLOWS FROM )?(?:OPERATING|INVESTING|FINANCING) ACTIVITIES:?|"
                    r"Adjustments to reconcile net income to net cash provided "
                    r"by operating activities:|"
                    r"Changes in (?:operating )?assets and liabilities(?:, net of acquisition)?:",
                    label.strip(),
                    re.I,
                )
            ):
                return {}
        if (
            len(re.findall(r"Months Ended", statement, re.I)) != 1
            or len(
                re.findall(
                    r"(?:Amounts in|Dollars in|\bIn) (?:thousands|millions|billions)",
                    statement,
                    re.I,
                )
            )
            != 1
        ):
            return {}
        financing = re.search(
            r"^(?:CASH FLOWS FROM )?FINANCING ACTIVITIES:?[^\n]*\n(?P<rows>.*?)"
            r"^Net cash used in financing activities[^\n]*$",
            statement,
            re.I | re.M | re.S,
        )
        if financing is None or not re.search(r"\$", statement):
            return {}
        rows = list(re.finditer(r"^Repurchases of common stock[^\n]*$", statement, re.I | re.M))
        if (
            len(rows) != 1
            or len(re.findall(r"^Repurchases of common stock\s*\|", text, re.I | re.M)) != 1
            or not financing.start("rows") <= rows[0].start() < financing.end("rows")
        ):
            return {}
        row = rows[0]
        cells = " ".join(cell.strip() for cell in row[0].split("|")[1:] if cell.strip())
        amounts = re.fullmatch(
            rf"\(\s*(?P<cash>{number})\s*\)\s+(?:-|—|\(\s*{number}\s*\)|0)", cells
        )
        if amounts is None:
            return {}
        cash = Decimal(amounts["cash"].replace(",", "")) * 1000
        if cash <= 0:
            return {}
        header_end = title.end() + header.end()
        cash_end = title.end() + row.end()
        conditions = (
            "Domestic issuer dollar statement: current H1 cash outflow in thousands, "
            "scaled to USD absolute; separately reported common shares. "
            "Rounded average execution price is not used or reconciled; "
            "no transaction-date allocation."
        )
        return {
            "repurchase_cash": EventUnderwritingTerm(
                value=cash,
                unit="USD_absolute",
                evidence=EvidenceSpan(
                    start=issuer_start, end=cash_end, text=text[issuer_start:cash_end]
                ),
                conditions=conditions,
            ),
            "repurchase_period_end": period_end,
            "repurchase_period_end_evidence": EvidenceSpan(
                start=issuer_start, end=header_end, text=text[issuer_start:header_end]
            ),
            "repurchase_period_basis": "completed_reported_period",
        }

    def _corporate_agreement_terms(self, text: str, *, issuer: str) -> dict[str, object]:
        """Read common contractual disclosure clauses, retaining conditional incidence.

        A defined Company must be the named issuer, and the signed transaction must
        merge into that Company. This does not convert bids or buyer disclosures into
        cash consideration payable to the listed security.
        """

        def source_search(pattern: str) -> re.Match[str] | None:
            return re.search(pattern.replace(r"\ ", " ").replace(" ", r"\s+"), text, re.I | re.S)

        issuer_pattern = re.escape(issuer)
        legal_suffix = re.fullmatch(
            r"(.+?)\s+(Inc(?:orporated)?|Corp(?:oration)?)\.?", issuer, re.I
        )
        if legal_suffix:
            suffix = (
                r"Inc(?:orporated)?"
                if legal_suffix[2].lower().startswith("inc")
                else r"Corp(?:oration)?"
            )
            issuer_pattern = re.escape(legal_suffix[1]) + r"\s+" + suffix + r"\.?"
        company_definition = source_search(
            issuer_pattern + r",\s+(?:a|an)\s+[^()]{1,100}\(the\s+[“\"]\s*Company\s*[”\"]\)",
        )
        target_merger = source_search(r"Merger Sub will merge with and into the Company")
        if company_definition is None or target_merger is None:
            return {}
        if not source_search(r"entered into an Agreement and Plan of Merger"):
            return {}
        result: dict[str, object] = {}

        def evidence(match: re.Match[str]) -> EvidenceSpan:
            return EvidenceSpan(start=match.start(), end=match.end(), text=match.group())

        consideration = source_search(
            r"Subject to the terms and conditions of the Merger Agreement,"
            r".{0,350}?each share of common stock,?.{0,300}?of the Company"
            r".{0,900}?will (?:automatically )?be converted into the right to receive "
            r"\$(?P<value>\d+(?:\.\d+)?)\s+in cash, without interest(?P<tail>[^.]*)\.",
        )
        if consideration and not re.search(
            r"\b(?:stock|shares?|units?|equity)\b", consideration["tail"], re.I
        ):
            result["cash_consideration_per_share"] = EventUnderwritingTerm(
                value=Decimal(consideration["value"]),
                unit="USD_per_share",
                recipient="issuer_shareholders",
                evidence=evidence(consideration),
                conditions=(
                    "Payable only on merger completion; excluded shares follow the agreement"
                ),
            )
        fee = source_search(
            r"In certain circumstances in connection with the termination of the Merger Agreement,"
            r"(?:(?!\n\n).){0,1200}?the Company would be required to pay "
            r"[^.]{1,150}?a termination fee of \$(?P<value>[\d,]+(?:\.\d+)?) in cash\.",
        )
        fee = fee or source_search(
            r"The Company will be obligated to pay Parent a termination fee "
            r"of \$(?P<value>[\d,]+(?:\.\d+)?) \(the [“\"]Company Termination Fee[”\"]\) "
            r"if the Merger Agreement is terminated[^.]{1,1800}\."
        )
        if fee:
            result["termination_fee"] = EventUnderwritingTerm(
                value=Decimal(fee["value"].replace(",", "")),
                unit="USD_absolute",
                payer="issuer_target",
                recipient="transaction_counterparty",
                evidence=evidence(fee),
                conditions=fee.group(),
            )
        close = source_search(
            r"Both the Company and [^.]{1,100}?may terminate the Merger Agreement "
            r"under certain specified circumstances,.{0,150}?if the Merger is not consummated by "
            rf"(?P<date>{DATE_PATTERN.pattern}), subject to an extension for "
            r"(?P<months>one|two|three|six|nine|twelve|\d{1,2}) months? "
            r"in order to obtain required regulatory approvals",
        )
        if close:
            outside = datetime.strptime(close["date"], "%B %d, %Y").date()
            month_words = {"one": 1, "two": 2, "three": 3, "six": 6, "nine": 9, "twelve": 12}
            months = month_words.get(close["months"].lower())
            if months is None:
                months = int(close["months"])
            if 0 < months <= 12:
                year, month0 = divmod(outside.year * 12 + outside.month - 1 + months, 12)
                result["close_window_end"] = date(
                    year, month0 + 1, min(outside.day, calendar.monthrange(year, month0 + 1)[1])
                )
                result["close_window_end_evidence"] = evidence(close)
                result["close_window_basis"] = (
                    "contractual_outside_date_including_disclosed_extension"
                )
        else:
            unextended = source_search(
                r"Both the Company and [^.]{1,100}?may terminate the Merger Agreement "
                r"under certain specified circumstances,.{0,150}?"
                r"if the Merger is not consummated by "
                rf"(?P<date>{DATE_PATTERN.pattern})(?=\s*(?:\.|;|,?\s*\(ii\)))"
            )
            if unextended:
                result["close_window_end"] = datetime.strptime(
                    unextended["date"], "%B %d, %Y"
                ).date()
                result["close_window_end_evidence"] = evidence(unextended)
                result["close_window_basis"] = "contractual_outside_date"
        if not result.get("close_window_end"):
            outside_clause = source_search(
                r"The Merger Agreement contains certain customary termination rights "
                r"for each of the Company and Parent, including,.{0,200}?"
                r"if the Merger has not been consummated on or before "
                rf"(?P<date>{DATE_PATTERN.pattern}) \(the [“\"]Outside Date[”\"]\),\s*\(iii\)"
            )
            if outside_clause and not source_search(r"Outside Date.{0,250}\bextend(?:ed|s|ing)?\b"):
                result["close_window_end"] = datetime.strptime(
                    outside_clause["date"], "%B %d, %Y"
                ).date()
                result["close_window_end_evidence"] = evidence(outside_clause)
                result["close_window_basis"] = "contractual_outside_date"
        conditions = source_search(
            r"Under the terms of the Merger Agreement, the completion of the Merger "
            r"is subject to certain customary closing conditions,.{0,3500}?prior to the closing\.",
        )
        conditions = conditions or source_search(
            r"The consummation of the Merger is subject to certain customary closing conditions "
            r"set forth in the Merger Agreement, including:.{1,3500}?"
            r"The Merger is not subject to any financing condition\."
        )
        if conditions:
            result["conditions"] = (evidence(conditions),)
        return result

    @staticmethod
    def _date(sentence: str) -> date | None:
        match = DATE_PATTERN.search(sentence)
        return datetime.strptime(match.group(0), "%B %d, %Y").date() if match else None

    @staticmethod
    def _term(
        sentence: str,
        match: re.Match[str],
        *,
        start: int,
        unit: str | None = None,
        payer: str | None = None,
        recipient: str | None = None,
    ) -> EventUnderwritingTerm:
        raw_unit = unit or (
            f"USD_{match.group('unit') or 'reported'}"
            if match.group("prefix")
            else match.group("unit") or "reported"
        )
        return EventUnderwritingTerm(
            value=Decimal(match.group("value").replace(",", "")),
            unit=raw_unit,
            evidence=EvidenceSpan(start=start, end=start + len(sentence), text=sentence),
            payer=payer,
            recipient=recipient,
        )

    def _claims(self, text: str, actor: str) -> list[ExtractedClaim]:
        claims: list[ExtractedClaim] = []
        # Preserve SEC table-row boundaries. Treating an entire filing table as
        # one sentence makes years and unrelated cells look like metric values.
        sentences = re.split(r"(?<=[.!?])\s+|\n+", text)
        cursor = 0
        for sentence in sentences:
            start = text.find(sentence, cursor)
            cursor = start + len(sentence)
            if start < 0 or len(sentence) < 12:
                continue
            lowered = sentence.lower()
            if not any(
                token in lowered
                for token in (
                    "revenue",
                    "margin",
                    "cash flow",
                    "guidance",
                    "debt",
                    "repurchase",
                    "savings",
                    "headcount",
                    "acquire",
                    "acquisition",
                    "merger",
                    "purchase agreement",
                    "tender offer",
                    "own shares",
                    "shares purchased",
                    "price paid per share",
                    "financial results",
                    "outlook",
                    "senior notes",
                    "bond offering",
                    "insurance",
                    "litigation",
                    "settlement",
                    "earnout",
                    "recovery",
                    "indemnification",
                )
            ):
                continue
            if (
                lowered.startswith("consolidated statements")
                or "cash flow hedg" in lowered
                or "discounted cash flow" in lowered
            ):
                continue
            kind = (
                ClaimKind.GUIDANCE
                if "guidance" in lowered or "expects" in lowered
                else ClaimKind.FACT
            )
            metrics: list[str | None] = list(_metrics_in_sentence(lowered))
            if not metrics:
                metrics = [None]
            number_matches = _usable_number_matches(sentence)
            assignments = _assign_number_matches(metrics, lowered, number_matches)
            for metric_index, metric in enumerate(metrics):
                if claim_numeric_attribution_issue(sentence, actor, metric):
                    metric = None
                number_match = assignments.get(metric_index) if metric is not None else None
                value: Decimal | None = None
                unit: str | None = None
                if number_match:
                    try:
                        value = Decimal(number_match.group("value").replace(",", ""))
                        if number_match.group("paren_open") and number_match.group("paren_close"):
                            value = -abs(value)
                    except InvalidOperation:
                        value = None
                    unit = number_match.group("unit")
                    if number_match.group("prefix"):
                        unit = f"USD_{unit or 'reported'}"
                    elif metric == "share_count" and unit is None:
                        unit = "shares"
                    elif metric == "purchase_price" and unit is None and "(p)" in lowered:
                        unit = "GBp/share"
                claims.append(
                    ExtractedClaim(
                        actor=actor,
                        action=sentence[:240],
                        kind=kind,
                        metric=metric,
                        value=value,
                        unit=unit,
                        evidence=EvidenceSpan(
                            start=start,
                            end=start + len(sentence),
                            text=sentence,
                        ),
                        confidence=0.82 if value is not None else 0.70,
                    )
                )
        return claims[:20]

    def _drivers(self, text: str, issuer: str) -> list[str]:
        sentences = re.split(r"(?<=[.!?])\s+|\n+", text)
        mapping = {
            "revenue": ("revenue", "sales", "bookings"),
            "margin": ("margin", "cost savings", "restructuring"),
            "free_cash_flow": ("free cash flow", "cash flow"),
            "debt": ("debt", "notes", "refinancing", "credit facility"),
            "dilution": ("share issuance", "stock compensation", "dilution"),
            "share_count": ("repurchase", "buyback"),
            "tax": ("tax",),
        }
        return [
            driver
            for driver, tokens in mapping.items()
            if any(
                any(token in sentence.lower() for token in tokens)
                and not claim_numeric_attribution_issue(
                    sentence, issuer, "cash flow" if driver == "free_cash_flow" else driver
                )
                for sentence in sentences
            )
        ]
