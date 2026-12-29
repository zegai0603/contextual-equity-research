from __future__ import annotations

import re
from dataclasses import dataclass

from quant_research.domain.enums import EventArchetype
from quant_research.domain.source_schemas import EventUnderwritingTerms


@dataclass(frozen=True)
class EventClassification:
    archetype: EventArchetype
    subtype: str
    confidence: float


_SPACE = re.compile(r"\s+")
_CURRENT_ACTION = (
    r"\b(?:announc(?:e[ds]?|ing)|report(?:ed|s)|issu(?:e[ds]?|ing)|"
    r"enter(?:ed|s)?\s+into|sign(?:ed|s)|commenc(?:e[ds]?|ing)|"
    r"complet(?:e[ds]?|ing)|authoriz(?:e[ds]?|ing)|approv(?:e[ds]?|ing)|"
    r"rais(?:e[ds]?|ing)|lower(?:ed|s|ing)|reaffirm(?:ed|s|ing)|"
    r"launch(?:ed|es|ing)|purchas(?:e[ds]?|ing)|repurchas(?:e[ds]?|ing)|"
    r"declar(?:e[ds]?|ing)|appoint(?:ed|s|ing)|resign(?:ed|s|ing))\b"
)


def _normalized(text: str) -> str:
    return _SPACE.sub(" ", text.casefold()).strip()


def _matches(text: str, pattern: str) -> bool:
    return re.search(pattern, text, re.IGNORECASE) is not None


def classify_event(
    text: str, title: str = "", *, underwriting_terms: EventUnderwritingTerms | None = None
) -> EventClassification:
    """Classify a current event from bounded semantic evidence, never keyword density.

    Specific compound events are checked before their financing or accounting vocabulary so
    acquisition funding remains attached to the acquisition and historical 10-Q references do
    not become new merger events.
    """

    normalized = _normalized(f"{title}\n{text}")

    # A periodic filing is a container for historical, accounting and risk disclosures, not a
    # new event by itself. Event-specific 8-K/6-K or issuer releases remain eligible below.
    if _matches(normalized[:500], r"\b(?:form\s+)?10-q\b|quarterly report pursuant"):
        return EventClassification(
            EventArchetype.EARNINGS_GUIDANCE, "periodic_filing_no_current_event", 0.30
        )

    acquisition_agreement = _matches(
        normalized,
        r"(?:signed|entered into|announced)[^.]{0,240}(?:purchase|merger) agreement"
        r"[^.]{0,240}(?:will acquire|acquisition)",
    ) or _matches(
        normalized,
        r"(?:purchase|merger) agreement[^.]{0,240}(?:will acquire|acquisition)",
    )
    acquisition_funding = _matches(
        normalized,
        r"debt commitment|committed to provide[^.]{0,260}(?:term loan|credit facility|debt)",
    )
    if acquisition_agreement and acquisition_funding:
        return EventClassification(EventArchetype.CORPORATE_ACTION, "acquisition_financing", 0.94)

    if _matches(
        normalized,
        r"cash tender offers?[^.]{0,180}(?:debt securities|notes)",
    ) or _matches(
        normalized,
        r"(?:debt securities|notes)[^.]{0,180}cash tender offers?",
    ):
        return EventClassification(EventArchetype.FINANCING, "debt_tender", 0.93)

    if (
        underwriting_terms is not None
        and underwriting_terms.repurchase_period_basis == "completed_reported_period"
        and underwriting_terms.repurchase_period_end is not None
        and underwriting_terms.repurchase_cash is not None
        and underwriting_terms.repurchased_shares is not None
    ):
        return EventClassification(EventArchetype.CAPITAL_ALLOCATION, "share_repurchase", 0.93)

    if _matches(
        normalized,
        r"transactions? in own shares|number of shares purchased|"
        r"(?:repurchase|buyback)[^.]{0,180}(?:authorized|announced|completed|purchased)",
    ):
        return EventClassification(EventArchetype.CAPITAL_ALLOCATION, "share_repurchase", 0.93)

    if _matches(
        normalized,
        rf"{_CURRENT_ACTION}[^.]{{0,180}}(?:restructuring|headcount reduction|"
        r"layoffs?|cost savings|strategic review)",
    ):
        return EventClassification(EventArchetype.RESTRUCTURING, "restructuring", 0.90)

    if _matches(
        normalized,
        rf"{_CURRENT_ACTION}[^.]{{0,180}}(?:repurchase|buyback|dividend|"
        r"capital return|equity issuance)",
    ):
        subtype = "dividend" if "dividend" in normalized else "capital_return"
        return EventClassification(EventArchetype.CAPITAL_ALLOCATION, subtype, 0.90)

    if _matches(
        normalized,
        rf"{_CURRENT_ACTION}[^.]{{0,220}}(?:refinancing|term loan|senior notes|"
        r"credit (?:facility|agreement)|debt offering|bond offering)",
    ):
        return EventClassification(EventArchetype.FINANCING, "financing", 0.90)

    if _matches(
        normalized,
        rf"{_CURRENT_ACTION}[^.]{{0,220}}(?:merger|acquisition|spin[- ]?off|"
        r"divestiture|purchase agreement)",
    ) or _matches(
        normalized,
        r"(?:purchase|merger) agreement[^.]{0,220}(?:will acquire|acquisition)",
    ):
        return EventClassification(EventArchetype.CORPORATE_ACTION, "acquisition", 0.91)

    if _matches(
        normalized,
        rf"{_CURRENT_ACTION}[^.]{{0,160}}(?:chief executive officer|"
        r"chief financial officer|management change)",
    ):
        subtype = "resignation" if "resign" in normalized else "management_change"
        return EventClassification(EventArchetype.CORPORATE_ACTION, subtype, 0.88)

    if _matches(
        normalized,
        rf"{_CURRENT_ACTION}[^.]{{0,180}}(?:earnings|guidance|financial results|"
        r"revenue outlook|outlook)",
    ) or _matches(
        normalized,
        r"(?:raises|raised|lowers|lowered|reaffirms|reaffirmed)[^.]{0,100}guidance",
    ):
        subtype = "guidance" if "guidance" in normalized else "earnings"
        return EventClassification(EventArchetype.EARNINGS_GUIDANCE, subtype, 0.90)

    return EventClassification(EventArchetype.EARNINGS_GUIDANCE, "unclassified", 0.25)


def classify_archetype(
    text: str, title: str = "", *, underwriting_terms: EventUnderwritingTerms | None = None
) -> tuple[EventArchetype, str, float]:
    classification = classify_event(text, title, underwriting_terms=underwriting_terms)
    return (
        classification.archetype,
        classification.subtype,
        classification.confidence,
    )
