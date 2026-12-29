"""Investing-section row classification and the investing-section reader."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from functools import partial
from typing import Any

from bs4 import BeautifulSoup

from quant_research.processing.inline_xbrl import (
    primary_earnings_namespace,
    primary_hidden_element,
    primary_signed_row,
)
from quant_research.processing.normalize import _html_to_text

# Matched after parentheses are removed: "net cash (used for) provided by", "net cash provided
# by/(used in)", "cash used by", "net cash and cash equivalents from" and "net cash from" all
# caption the same tagged subtotal.
_INVESTING_CASH_DIRECTION = r"(?:used|provided)(?: (?:in|for|by|from))?"
PRIMARY_INVESTING_SUBTOTAL_PATTERN = (
    r"(?:net )?cash(?: and cash equivalents)?(?: flows?)?"
    rf"(?: {_INVESTING_CASH_DIRECTION}(?:(?: ?/ ?| ){_INVESTING_CASH_DIRECTION})?)?"
    r"(?: from)? investing activities"
)
# Casefolded section heading: "investing activities", "cash flows from investing activities:",
# "cash flows provided by (used in) investing activities:", "cash flows - investing activities:".
PRIMARY_INVESTING_HEADER_PATTERN = (
    r"(?:cash flows?(?: from| used in| provided by| \(used in\)| -| –| —)+ )?"
    r"investing activities:?\s*"
)


def primary_investing_row_classification(row: dict[str, Any]) -> str | None:
    """Classify an exact cash row; its QName, caption and displayed direction must agree."""
    concept = str(row.get("concept", ""))
    label = str(row.get("source_text", ""))
    value = Decimal(str(row["cash_value"]))
    if not value.is_finite():
        return None
    paired = {
        ("PaymentsToAcquirePropertyPlantAndEquipment", "additions to property and equipment"): (
            "capital_expenditure_ppe",
            -1,
        ),
        (
            "PaymentsToAcquirePropertyPlantAndEquipment",
            "additions to property, plant, and equipment",
        ): (
            "capital_expenditure_ppe",
            -1,
        ),
        ("PaymentsToAcquirePropertyPlantAndEquipment", "capital expenditures"): (
            "capital_expenditure_ppe",
            -1,
        ),
        (
            "ProceedsFromSaleOfProductiveAssets",
            "proceeds from sale/disposal of long-lived assets",
        ): (
            "asset_disposal",
            1,
        ),
        (
            "ProceedsFromSaleOfPropertyPlantAndEquipment",
            "proceeds from sale of property and equipment",
        ): (
            "asset_disposal",
            1,
        ),
        ("ProceedsFromSaleOfEquitySecuritiesFvNi", "proceeds from sale of equity securities"): (
            "financial_investment_receipt",
            1,
        ),
        (
            "PaymentForContingentConsiderationLiabilityInvestingActivities",
            "additional consideration paid on prior year acquisitions",
        ): (
            "business_acquisition",
            -1,
        ),
        (
            "PaymentsToAcquirePropertyPlantAndEquipment",
            "purchases of property, equipment and software",
        ): ("capital_expenditure_ppe", -1),
        (
            "PaymentsToAcquireAvailableForSaleSecuritiesDebt",
            "purchases of marketable securities — available-for-sale",
        ): ("financial_investment", -1),
        (
            "ProceedsFromSaleAndMaturityOfAvailableForSaleSecurities",
            "sales and maturities of marketable securities — available-for-sale",
        ): ("financial_investment_receipt", 1),
        (
            "ProceedsFromSaleAndMaturityOfMarketableSecurities",
            "sales and maturities of marketable securities",
        ): ("financial_investment_receipt", 1),
        ("ProceedsFromSaleAndMaturityOfOtherInvestments", "maturities of other investments"): (
            "financial_investment_receipt",
            1,
        ),
        ("PaymentsToAcquireBusinessesNetOfCashAcquired", "acquisition, net of cash received"): (
            "business_acquisition",
            -1,
        ),
        (
            "PaymentsToAcquirePropertyPlantAndEquipment",
            "purchase and development of fixed assets",
        ): ("capital_expenditure_ppe", -1),
        ("PaymentsToAcquireIntangibleAssets", "cash paid for other intangibles"): (
            "capital_expenditure_intangibles",
            -1,
        ),
        ("PaymentsToAcquireShortTermInvestments", "purchase of investments"): (
            "financial_investment",
            -1,
        ),
        (
            "ProceedsFromSaleMaturityAndCollectionsOfInvestments",
            "proceeds from sale and maturity of investments",
        ): ("financial_investment_receipt", 1),
        ("ProceedsFromDivestitureOfBusinesses", "proceeds from sale of disposal group"): (
            "asset_disposal",
            1,
        ),
        (
            "ProceedsFromSaleOfTradingSecuritiesHeldforinvestment",
            "proceeds from sale of equity investment",
        ): ("financial_investment_receipt", 1),
        ("PaymentsToAcquireLifeInsurancePolicies", "payments to fund deferred compensation plan"): (
            "financial_investment",
            -1,
        ),
        (
            "ProceedsFromLifeInsurancePolicies",
            "proceeds from settlements of company-owned life insurance policies",
        ): ("financial_investment_receipt", 1),
        (
            "PaymentsToAcquireBusinessesNetOfCashAcquired",
            "cash paid for acquisitions, net of cash and restricted cash received",
        ): ("business_acquisition", -1),
        ("PaymentsToAcquireEquipmentOnLease", "rental equipment expenditures"): (
            "capital_expenditure_rental_equipment",
            -1,
        ),
        ("PaymentsToAcquirePropertyPlantAndEquipment", "non-rental capital expenditures"): (
            "capital_expenditure_ppe",
            -1,
        ),
        (
            "ProceedsFromSaleOfPropertyPlantAndEquipment",
            "proceeds from disposal of property and equipment",
        ): ("asset_disposal", 1),
        ("ProceedsFromDivestitureOfBusinesses", "proceeds from disposal of business, net"): (
            "asset_disposal",
            1,
        ),
    }
    if (
        concept.split(":")[-1] == "PaymentsForProceedsFromOtherInvestingActivities"
        and label == "other investing activities"
    ):
        return (
            "reported_zero_other_investing"
            if re.fullmatch(r"https?://fasb\.org/us-gaap/\d{4}", str(row.get("namespace_uri", "")))
            and Decimal(row["value"]) == value == 0
            else None
        )
    issuer_receipts = {
        "ProceedsFromTheSaleOfEquipmentOnLease": (
            "proceeds from disposal of rental equipment",
            "asset_disposal",
        ),
        "ProceedsFromGrantPropertyPlantAndEquipment": (
            "grant proceeds for property, plant, and equipment",
            "productive_asset_grant_receipt",
        ),
    }
    if (receipt := issuer_receipts.get(concept.split(":")[-1])) is not None:
        tagged = Decimal(row["value"])
        return (
            receipt[1]
            if row.get("issuer_namespace") is True
            and ":" in concept
            and row.get("qname") == concept
            and not concept.startswith("us-gaap:")
            and label == receipt[0]
            and tagged.is_finite()
            and tagged >= 0
            and value == tagged
            else None
        )
    matched = paired.get((concept.split(":")[-1], label))
    if matched is not None:
        tagged = Decimal(row["value"])
        return (
            matched[0]
            if (
                re.fullmatch(r"https?://fasb\.org/us-gaap/\d{4}", str(row.get("namespace_uri", "")))
                and tagged.is_finite()
                and tagged >= 0
                and value == matched[1] * tagged
            )
            else None
        )
    if concept.split(":")[-1] == "AdditionsToCapitalizedSoftware":
        tagged = Decimal(row["value"])
        return (
            "capital_expenditure_software"
            if (
                row.get("issuer_namespace") is True
                and ":" in concept
                and row.get("qname") == concept
                and not concept.startswith("us-gaap:")
                and label == "additions to capitalized software"
                and tagged.is_finite()
                and tagged >= 0
                and value == -tagged
            )
            else None
        )
    if label == "cash received for working capital settlement of prior year acquisition":
        return (
            "reported_zero_acquisition_adjustment"
            if (
                row.get("issuer_namespace") is True
                and ":" in concept
                and not concept.startswith("us-gaap:")
                and Decimal(row["value"]) == value == 0
            )
            else None
        )
    rules = (
        (
            "capital_expenditure_ppe",
            r"purchases? of property(?:,? plant,?)? and equipment",
            {"PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsForCapitalImprovements"},
            -1,
        ),
        (
            "capital_expenditure_ppe",
            r"additions to property, plant(?:, and| &| and) equipment",
            {"PaymentsToAcquirePropertyAndEquipmentNet"},
            -1,
        ),
        (
            "capital_expenditure_software",
            r"capitalized costs included in intangible assets"
            r"|payments associated with capitalized software development",
            {"PaymentsForSoftware"},
            -1,
        ),
        (
            "capital_expenditure_reported_total",
            r"capital expenditures",
            {"PaymentsToAcquireProductiveAssets"},
            -1,
        ),
        (
            "business_acquisition",
            r"(?:acquisitions?|acquisitions? of (?:new )?businesses|business acquisitions?"
            r"|cash paid for acquisitions)(?:, net of cash acquired)?"
            r"|payments for acquisitions, net of cash acquired",
            {
                "PaymentsToAcquireBusinessesNetOfCashAcquired",
                "PaymentsForProceedsFromBusinessesAndInterestInAffiliates",
            },
            0,  # Net cash acquired can exceed acquisition payments.
        ),
        (
            "business_acquisition_receipt",
            r"business acquisition",
            {"ProceedsFromBusinessAcquisition"},
            1,
        ),
        (
            "business_acquisition_adjustment",
            r"acquisition working capital adjustments",
            {"AcquisitionWorkingCapitalAdjustments"},
            0,
        ),
        (
            "financial_investment",
            r"purchases? of (?:marketable securities|available-for-sale investments)",
            {
                "PaymentsToAcquireMarketableSecurities",
                "PaymentsToAcquireAvailableForSaleSecuritiesDebt",
            },
            -1,
        ),
        (
            "financial_investment_receipt",
            r"(?:sales of available-for-sale investments"
            r"|proceeds from (?:sale|sales|maturities) of marketable securities)",
            {
                "ProceedsFromSaleOfAvailableForSaleSecuritiesDebt",
                "ProceedsFromSaleAndMaturityOfMarketableSecurities",
                "ProceedsFromMaturitiesPrepaymentsAndCallsOfAvailableForSaleSecurities",
            },
            1,
        ),
        (
            "financial_investment_distribution",
            r"distributions from equity method investments?|sale of equity method investment",
            {
                "ProceedsFromEquityMethodInvestmentDividendsOrDistributionsReturnOfCapital",
                "ProceedsFromSaleOfEquityMethodInvestments",
            },
            1,
        ),
        (
            "financial_investment_scope_required",
            r"purchases? of other investments",
            {"PaymentsToAcquireOtherInvestments"},
            -1,
        ),
        (
            "financial_investment_receipt",
            r"proceeds from sale of non-marketable equity investments",
            {"ProceedsFromTheSaleOfNonmarketableEquityInvestments"},
            1,
        ),
        (
            "asset_disposal",
            r"proceeds from sale of fixed assets|proceeds from sales of assets(?: and businesses)?",
            {
                "ProceedsFromSaleOfPropertyPlantAndEquipment",
                "ProceedsFromSalesOfAssetsInvestingActivities",
            },
            1,
        ),
        (
            "reported_zero_investment",
            r"purchases of investments",
            {"PaymentsToAcquireInvestments"},
            0,
        ),
        (
            "reported_zero_investment",
            r"sales and maturities of investments",
            {"ProceedsFromSaleMaturityAndCollectionsOfInvestments"},
            0,
        ),
        (
            "reported_zero_real_estate",
            r"purchase of real estate",
            {"PaymentsToAcquireRealEstate"},
            0,
        ),
        (
            "unclassified",
            r"other(?:, net)?",
            {
                "PaymentsForProceedsFromOtherInvestingActivities",
                "ProceedsFromPaymentsForOtherInvestingActivities",
            },
            0,
        ),
    )
    local = concept.split(":")[-1]
    for classification, caption, concepts, direction in rules:
        if local in concepts and re.fullmatch(caption, label) and value * direction >= 0:
            if classification.startswith("capital_expenditure_") and Decimal(row["value"]) < 0:
                return None
            if classification == "reported_zero_real_estate" and value != 0:
                return None
            if classification == "reported_zero_investment":
                tagged = Decimal(row["value"])
                if (
                    concept not in {local, f"us-gaap:{local}"}
                    or not tagged.is_finite()
                    or value != 0
                    or tagged != 0
                ):
                    return None
            if label == "payments for acquisitions, net of cash acquired" and (
                local != "PaymentsToAcquireBusinessesNetOfCashAcquired"
                or concept not in {local, f"us-gaap:{local}"}
                or value != -Decimal(row["value"])
            ):
                return None
            return classification
    return _standard_investing_row_classification(row)


# A standard US GAAP investing concept names the economic role; the caption only has to agree
# with it. (role, concepts, required caption terms, contrary caption terms, cash sign):
# payments display as the negated tag (-1), receipts as the tag (1), and acquisitions net of
# cash acquired may be either (0, still the negated tag). Captions are searched, so wording
# ("capital investments", "property additions", "expenditures for property") and footnote
# markers vary freely, but a caption naming another role holds the row.
_STANDARD_INVESTING_ROWS: tuple[tuple[str, frozenset[str], str, str, int], ...] = (
    (
        "capital_expenditure_ppe",
        frozenset({"PaymentsToAcquirePropertyPlantAndEquipment"}),
        r"propert(?:y|ies)|plant|equipment|fixed assets|capital (?:expenditures?|investments?"
        r"|additions?|spending)",
        # "Acquire" or "acquisition of" the asset itself is a purchase; anything else acquired
        # (a business, or assets taken over in one) is not.
        r"acqui(?!re (?:propert|plant|equipment|fixed)|sitions? of (?:propert|plant|equipment"
        r"|fixed))|business|sales?\b|sold|proceeds|dispos|divest|securities|investments in",
        -1,
    ),
    (
        "capital_expenditure_intangibles",
        frozenset({"PaymentsToAcquireIntangibleAssets"}),
        r"intangible|patents?|trademarks?|licen[cs]es?|software",
        r"acqui(?!re (?:intangible|patent|trademark|licen|software)|sitions? of (?:intangible"
        r"|patent|trademark|licen|software))|business|sales?\b|sold|proceeds|dispos|divest"
        r"|securities|investments in",
        -1,
    ),
    (
        "capital_expenditure_reported_total",
        frozenset({"PaymentsToAcquireProductiveAssets"}),
        r"capital expenditures?|propert(?:y|ies)|equipment|capital investments?"
        r"|capitalized software",
        r"acqui|business|sales?\b|sold|proceeds|dispos|divest|securities",
        -1,
    ),
    (
        "asset_disposal",
        frozenset(
            {
                "ProceedsFromSaleOfPropertyPlantAndEquipment",
                "ProceedsFromSaleOfProductiveAssets",
                "ProceedsFromSaleOfOtherProductiveAssets",
                "ProceedsFromSaleOfMachineryAndEquipment",
                "ProceedsFromSalesOfAssetsInvestingActivities",
            }
        ),
        r"(?:sales?|sold|disposals?|dispositions?)\b.*\b(?:assets?|propert(?:y|ies)|plant"
        r"|equipment)|(?:assets?|propert(?:y|ies)|equipment)\b.*\b(?:sales?|sold|disposals?)\b",
        r"business|subsidiar|securities|investments?\b|contingent|licen[cs]e|leaseback",
        1,
    ),
    (
        "asset_disposal",
        frozenset(
            {
                "ProceedsFromDivestitureOfBusinesses",
                "ProceedsFromDivestitureOfBusinessesNetOfCashDivested",
                "ProceedsFromDivestitureOfBusinessesAndInterestsInAffiliates",
            }
        ),
        r"divestitures?|dispositions?|disposals?|sales? of (?:a |the )?(?:business|subsidiar)",
        r"securities|propert(?:y|ies)|equipment|contingent",
        1,
    ),
    (
        "business_acquisition",
        frozenset(
            {"PaymentsToAcquireBusinessesNetOfCashAcquired", "PaymentsToAcquireBusinessesGross"}
        ),
        r"acqui|purchases? of (?:a |the )?business",
        r"propert(?:y|ies)|equipment|intangible|software|securities|repayment|floor ?plan",
        0,
    ),
    (
        "financial_investment",
        frozenset(
            {
                "PaymentsToAcquireMarketableSecurities",
                "PaymentsToAcquireShortTermInvestments",
                "PaymentsToAcquireAvailableForSaleSecuritiesDebt",
                "PaymentsToAcquireAvailableForSaleSecurities",
                "PaymentsToAcquireHeldToMaturitySecurities",
            }
        ),
        r"investments?|securities|marketable|time deposits?",
        r"business|propert(?:y|ies)|equipment|affiliate|joint venture|equity method|"
        r"non-?marketable|strategic|\bother\b",
        -1,
    ),
    (
        "financial_investment_receipt",
        frozenset(
            {
                "ProceedsFromSaleOfAvailableForSaleSecuritiesDebt",
                "ProceedsFromSaleOfAvailableForSaleSecurities",
                "ProceedsFromSaleAndMaturityOfMarketableSecurities",
                "ProceedsFromSaleAndMaturityOfAvailableForSaleSecurities",
                "ProceedsFromMaturitiesPrepaymentsAndCallsOfAvailableForSaleSecurities",
                "ProceedsFromMaturitiesPrepaymentsAndCallsOfShorttermInvestments",
                "ProceedsFromMaturitiesPrepaymentsAndCallsOfHeldToMaturitySecurities",
                "ProceedsFromSaleAndMaturityOfHeldToMaturitySecurities",
                "ProceedsFromSaleOfShortTermInvestments",
            }
        ),
        r"(?:proceeds|sales?|maturit\w*|redemptions?|collections?|calls?)\b.*\b(?:investments?"
        r"|securities|marketable|time deposits?)",
        r"business|propert(?:y|ies)|equipment|affiliate|joint venture|equity method|"
        r"non-?marketable|strategic|\bother\b",
        1,
    ),
)


def _standard_investing_row_classification(row: dict[str, Any]) -> str | None:
    concept = str(row.get("concept", ""))
    local = concept.split(":")[-1]
    if (
        concept not in {local, f"us-gaap:{local}"}
        or row.get("qname") != f"us-gaap:{local}"
        or not re.fullmatch(r"https?://fasb\.org/us-gaap/\d{4}", str(row.get("namespace_uri", "")))
    ):
        return None
    label = str(row.get("source_text", ""))
    cash, tagged = Decimal(str(row["cash_value"])), Decimal(str(row["value"]))
    if not cash.is_finite() or not tagged.is_finite():
        return None
    for role, concepts, required, contrary, sign in _STANDARD_INVESTING_ROWS:
        if local not in concepts:
            continue
        if not re.search(required, label) or re.search(contrary, label):
            return None
        if role == "capital_expenditure_intangibles" and cash == 0:
            return None  # A zero row stays an immaterial unknown beside a broad capex total.
        if sign == 0:
            return role if cash == -tagged else None
        return role if tagged >= 0 and cash == sign * tagged else None
    return None


def primary_financial_investment_scope(
    period: dict[str, Any], rows: list[dict[str, Any]], paragraphs: Iterable[str]
) -> list[str] | None:
    """Bind other-investment cash to the disclosed financial instruments and period."""
    other = [r for r in rows if r["classification"] == "financial_investment_scope_required"]
    if not other:
        return []
    paragraphs = tuple(" ".join(p.split()) for p in paragraphs)
    nature = [
        p
        for p in paragraphs
        if re.search(
            r"non-marketable equity investments accounted for using the "
            r"measurement alternative",
            p,
            re.I,
        )
    ]
    end = date.fromisoformat(period["end"])
    annual = 350 <= (end - date.fromisoformat(period["start"])).days <= 380
    date_label = (
        str(end.year) if annual else end.strftime("%B ") + str(end.day) + end.strftime(", %Y")
    )
    prefix = rf"During {date_label}" if annual else rf"During the six months ended {date_label}"
    cash = []
    for p in paragraphs:
        if not re.search(r"net cash used in investing activities", p, re.I):
            continue
        for sentence in re.findall(prefix + r",?.*?(?=\.\s+[A-Z]|$)", p, re.I):
            if re.search(r"\b(?:not|expects?|will|plans?|anticipates?)\b", sentence, re.I):
                continue
            amounts = re.findall(
                r"purchased (?:strategic investments|an investment) of \$([\d.]+) million",
                sentence,
                re.I,
            )
            if (
                len(amounts) == 1
                and len(other) == 1
                and (-Decimal(other[0]["cash_value"]) / Decimal(1_000_000)).quantize(Decimal("0.1"))
                == Decimal(amounts[0])
            ):
                cash.append(p)
    return list(dict.fromkeys(nature + cash)) if nature and len(set(cash)) == 1 else None


def primary_operating_deposit_review(
    soup: BeautifulSoup, period: dict[str, Any]
) -> dict[str, Any] | None:
    """Identify source-positive operating funding with unfinished customer settlement."""
    end = date.fromisoformat(period["end"])
    period_label = f"{end.strftime('%B')} {end.day}, {end.year}".casefold()
    paragraphs = list(
        dict.fromkeys(
            _html_to_text(str(node).encode())[0].casefold()
            for node in soup.find_all(["div", "p"])
            if not node.find(["div", "p"])
            and re.search(r"(?:client|customer) deposits", node.get_text(" ", strip=True), re.I)
            and not any(primary_hidden_element(parent) for parent in (node, *node.parents))
        )
    )
    support = [
        text
        for text in paragraphs
        if (
            period_label in text
            and re.search(r"cash provided by (?:operating activities|operations)", text)
            and re.search(
                r"increase.{0,800}primarily (?:related|attributable) to receipts of "
                r"(?:client|customer) deposits",
                text,
            )
        )
    ]
    unsettled = []
    for text in paragraphs:
        if (
            "refund" not in text
            or "incremental invoice" not in text
            or not re.search(
                r"(?:currently|expects).{0,250}(?:finalize|approval and settlement)", text
            )
        ):
            continue
        for assertion in re.finditer(
            r"remaining (?:[1-9]\d*|one|two|three|four|five|six|seven|eight|nine) "
            r".{0,100}reconciliation",
            text,
        ):
            dates = list(
                re.finditer(
                    r"(?:as of|months ended|year ended|period ended) "
                    r"([a-z]+ \d{1,2}, \d{4})",
                    text[: assertion.start()],
                )
            )
            if not dates or dates[-1][1] == period_label:
                unsettled.append(text)
                break
    if support and unsettled:
        return {
            "status": "normalization_required",
            "reason": "operating_customer_deposit_refund_reconciliation_required",
            "start": period["start"],
            "end": period["end"],
            "source_excerpts": list(dict.fromkeys(support + unsettled)),
        }
    return None


def primary_operating_settlement_review(
    soup: BeautifulSoup, period: dict[str, Any]
) -> dict[str, Any] | None:
    """Hold actually received, source-linked operating litigation cash for reconciliation."""
    end = date.fromisoformat(period["end"])
    start = date.fromisoformat(period["start"])
    paragraphs = list(
        dict.fromkeys(
            _html_to_text(str(node).encode())[0].casefold()
            for node in soup.find_all(["div", "p"])
            if not node.find(["div", "p"])
            and "settlement" in node.get_text(" ", strip=True).casefold()
            and not any(primary_hidden_element(parent) for parent in (node, *node.parents))
        )
    )
    date_pattern = r"(?:months|year|period) ended ([a-z]+ \d{1,2}, \d{4})"
    definitions = {
        name
        for text in paragraphs
        if "litigation" in text
        for name in re.findall(r'["“]([a-z0-9][a-z0-9 -]{0,60} settlement agreement)["”]', text)
    }
    for name in sorted(definitions):
        received, operating = [], []
        for text in paragraphs:
            cash = re.search(
                r"\b(?:we|the company) received \$ ?[\d,.]+ "
                r"(?:million|billion|thousand) cash from (?:the )?" + re.escape(name),
                text,
            )
            if cash is not None:
                dates = list(re.finditer(date_pattern, text[: cash.start()]))
                if dates:
                    try:
                        receipt_end = datetime.strptime(dates[-1][1], "%B %d, %Y").date()
                    except ValueError:
                        continue
                    if start <= receipt_end <= end and not re.search(
                        r"\b(?:if|would|could|may|might|will|not)\b",
                        re.split(r"(?<=[.;!?])\s+", text[: cash.start()])[-1],
                    ):
                        received.append(text)
            clauses = re.split(r"(?<=[.;!?])\s+", text)
            for index, clause in enumerate(clauses):
                if not re.search(r"cash provided by (?:operating activities|operations)", clause):
                    continue
                duration = re.search(date_pattern, clause)
                if duration is None:
                    continue
                try:
                    funding_end = datetime.strptime(duration[1], "%B %d, %Y").date()
                except ValueError:
                    continue
                if funding_end != end:
                    continue
                candidates = [clause]
                if index + 1 < len(clauses) and re.match(
                    r"(?:\$ ?[\d,.]+ (?:million|billion|thousand) of )?"
                    r"the increase (?:was|is) due to ",
                    clauses[index + 1],
                ):
                    candidates.append(clauses[index + 1])
                for candidate in candidates:
                    causal = re.search(
                        r"\b(?:increased|increase (?:was|is)) "
                        r"(?:by \$ ?[\d,.]+ (?:million|billion|thousand) )?"
                        r"due to ([^.;]+)",
                        candidate,
                    )
                    if causal is None or re.search(
                        r"\b(?:if|would|could|may|might|will|not)\b",
                        candidate[: causal.start()],
                    ):
                        continue
                    named_receipt = re.match(
                        r"(?:the )?(?:" + re.escape(name) + r"\b"
                        r"|(?:cash )?(?:received|receipts|proceeds) (?:from|under) "
                        r"(?:the )?" + re.escape(name) + r"\b"
                        r"|(?:[^.;]{1,80} settlement )?net proceeds received as a result of "
                        r"(?:the )?" + re.escape(name) + r"\b)",
                        causal[1],
                    )
                    if named_receipt is not None:
                        operating.append(text)
                        break
        if received and operating:
            return {
                "status": "normalization_required",
                "reason": "nonrecurring_operating_cash_receipt_reconciliation_required",
                "start": period["start"],
                "end": period["end"],
                "source_excerpts": list(
                    dict.fromkeys(
                        received + operating + [text for text in paragraphs if name in text]
                    )
                ),
            }
    return None


def _rental_capex_rows_are_disjoint(rows: list[dict[str, Any]]) -> bool:
    rental = [r for r in rows if r.get("classification") == "capital_expenditure_rental_equipment"]
    ppe = [r for r in rows if r.get("classification") == "capital_expenditure_ppe"]
    return not (ppe and any(Decimal(r["cash_value"]) < 0 for r in rental)) or all(
        r.get("source_text") == "non-rental capital expenditures" for r in ppe
    )


# Assumed-capex forecasts only: (US GAAP concept, caption, role, cash = factor * tagged,
# direction, combined-cost forecast may use it). Normalized coverage never sees
# these roles; any other caption, an issuer concept or the other direction stays unclassified.
_FORECAST_INVESTING_ROWS = (
    (
        "PaymentsForProceedsFromOtherInvestingActivities",
        r"other investing activities",
        "unspecified_net_investing_receipt",
        -1,
        1,
        True,
    ),
    (
        "PaymentsForProceedsFromOtherInvestingActivities",
        r"other, net",
        "unspecified_net_investing_receipt",
        -1,
        1,
        False,
    ),
    (
        "PaymentsToAcquireBusinessesNetOfCashAcquired",
        r"acquisitions? of (?:a )?business(?:es)?, net of cash acquired",
        "business_acquisition",
        -1,
        0,
        False,
    ),
    (
        "ProceedsFromSaleOfPropertyPlantAndEquipment",
        r"proceeds from (?:the )?sales? of property, plant,? and equipment",
        "asset_disposal",
        1,
        0,
        False,
    ),
)


def _forecast_investing_row_classification(row: dict[str, Any]) -> tuple[str, bool] | None:
    """Role and combined-forecast eligibility of an exact non-productive forecast-only row.

    Direction 1 requires a cash receipt; direction 0 requires a nonnegative tagged value.
    """
    if row.get("qname") != "us-gaap:" + str(row.get("concept")) or not re.fullmatch(
        r"https?://fasb\.org/us-gaap/\d{4}", str(row.get("namespace_uri", ""))
    ):
        return None
    cash, tagged = Decimal(str(row["cash_value"])), Decimal(str(row["value"]))
    if not cash.is_finite() or not tagged.is_finite():
        return None
    for concept, caption, role, factor, direction, combined in _FORECAST_INVESTING_ROWS:
        if (
            row["concept"] == concept
            and re.fullmatch(caption, str(row["source_text"]))
            and cash == factor * tagged
            and (cash > 0 if direction else tagged >= 0)
        ):
            return role, combined
    return None


# Standard US GAAP elements whose definitions exclude productive spending: financial and
# equity-method investments, notes receivable, derivative and hedge settlements, trust funds,
# insurance and business sales. The element fixes the role, so any caption and size is read as
# "non_capital_investing" when the caption names no productive asset and the cash has the
# element's direction (payments are the negated tag, receipts the tag, net elements either).
# Only the capex reading uses this role; forecast sections keep their own classifier.
_NON_CAPITAL_INVESTING_CONCEPTS: dict[str, int] = {
    **dict.fromkeys(
        (
            "PaymentsToAcquireInvestments",
            "PaymentsToAcquireOtherInvestments",
            "PaymentsToAcquireLongtermInvestments",
            "PaymentsToAcquireRestrictedInvestments",
            "PaymentsToAcquireEquityMethodInvestments",
            "PaymentsToAcquireEquitySecuritiesFvNi",
            "PaymentsToAcquireAvailableForSaleSecuritiesEquity",
            "PaymentsToAcquireTradingSecuritiesHeldforinvestment",
            "PaymentsToAcquireNotesReceivable",
            "PaymentsToAcquireInterestInSubsidiariesAndAffiliates",
            "PaymentsToInvestInDecommissioningFund",
        ),
        -1,
    ),
    **dict.fromkeys(
        (
            "ProceedsFromSaleMaturityAndCollectionsOfInvestments",
            "ProceedsFromSaleAndMaturityOfOtherInvestments",
            "ProceedsFromSaleOfOtherInvestments",
            "ProceedsFromSaleMaturityAndCollectionOfLongtermInvestments",
            "ProceedsFromSaleOfLongtermInvestments",
            "ProceedsFromSaleOfRestrictedInvestments",
            "ProceedsFromSaleOfEquityMethodInvestments",
            "ProceedsFromSaleOfEquitySecuritiesFvNi",
            "ProceedsFromSaleOfHeldToMaturitySecurities",
            "ProceedsFromSaleOfTradingSecuritiesHeldforinvestment",
            "ProceedsFromCollectionOfNotesReceivable",
            "ProceedsFromDecommissioningFund",
            "ProceedsFromLifeInsurancePolicies",
            "ProceedsFromEquityMethodInvestmentDividendsOrDistributionsReturnOfCapital",
            "ProceedsFromSalesOfBusinessAffiliateAndProductiveAssets",
            "ProceedsFromInsuranceSettlementInvestingActivities",
        ),
        1,
    ),
    **dict.fromkeys(
        (
            "PaymentsForProceedsFromDerivativeInstrumentInvestingActivities",
            "PaymentsForProceedsFromHedgeInvestingActivities",
            "PaymentsForProceedsFromInvestments",
            "PaymentsForProceedsFromShortTermInvestments",
        ),
        0,
    ),
}
_NON_CAPITAL_PRODUCTIVE_CAPTION = re.compile(
    r"propert(?:y|ies)|plant|equipment|fixed assets?|capital (?:expenditure|addition|spending)"
    r"|capitali[sz]|software|intangible|develop|oil|gas|mineral|drilling"
)


def _non_capital_investing_classification(row: dict[str, Any]) -> str | None:
    concept = str(row.get("concept", ""))
    local = concept.split(":")[-1]
    sign = _NON_CAPITAL_INVESTING_CONCEPTS.get(local)
    if (
        sign is None
        or concept not in {local, f"us-gaap:{local}"}
        or row.get("qname") != f"us-gaap:{local}"
        or not re.fullmatch(r"https?://fasb\.org/us-gaap/\d{4}", str(row.get("namespace_uri", "")))
        or _NON_CAPITAL_PRODUCTIVE_CAPTION.search(str(row.get("source_text", "")))
    ):
        return None
    cash, tagged = Decimal(str(row["cash_value"])), Decimal(str(row["value"]))
    if not cash.is_finite() or not tagged.is_finite():
        return None
    if sign == 0:
        return "non_capital_investing" if cash == -tagged else None
    return "non_capital_investing" if tagged >= 0 and cash == sign * tagged else None


# An investing row no rule recognizes could be capital spending under another name. When all
# such rows together move less cash than this share of the section's recognized capex, they
# are carried as "immaterial_unclassified" (capex is understated by less than that share) rather
# than holding the issuer; larger unknown rows, or unknown rows with no recognized capex, hold.
IMMATERIAL_UNCLASSIFIED_INVESTING_SHARE = Decimal("0.05")
# A nonzero row whose element names productive spending is known capex the reader could not
# place, not noise; it holds whatever its size.
_PRODUCTIVE_SPENDING_CONCEPT = re.compile(
    r"Payments\w*(?:Property|Plant|Equipment|ProductiveAsset|Intangible|Software|RealEstate"
    r"|CapitalImprovement|OilAndGas|Mining|Timber|Develop|Capitaliz)"
)


def _primary_investing_section(
    table: Any,
    soup: BeautifulSoup,
    period: dict[str, Any],
    issuer: str,
    contexts: dict[str, tuple[str, str, bool]],
    units: dict[str, str],
    *,
    forecast: bool = False,
) -> dict[str, Any] | None:
    """Reproduce every selected monetary cell between one investing header and subtotal."""
    rows = table.find_all("tr")
    labels = [
        " ".join(r.find_all("td", recursive=False)[0].stripped_strings).casefold()
        if r.find_all("td", recursive=False)
        else ""
        for r in rows
    ]
    heads = [
        i for i, label in enumerate(labels) if re.fullmatch(PRIMARY_INVESTING_HEADER_PATTERN, label)
    ]
    ends = [
        i
        for i, r in enumerate(rows)
        if r.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:NetCashProvidedByUsedInInvestingActivities",
                "contextref": set(contexts),
            },
        )
    ]
    anchor = table.find(
        "ix:nonfraction",
        attrs={"name": f"us-gaap:{period['concept']}", "contextref": set(contexts)},
    )
    # Some statements caption the tagged subtotal like the heading ("cash flows from
    # investing activities"); that row closes the section and cannot open it.
    heads = [i for i in heads if i not in ends]
    if len(heads) != 1 or len(ends) != 1 or heads[0] >= ends[0] or anchor is None:
        return None
    read = partial(primary_signed_row, issuer=issuer, contexts=contexts, units=units)
    operating = read(anchor.find_parent("tr"), concept=period["concept"])
    subtotal = read(rows[ends[0]], concept="NetCashProvidedByUsedInInvestingActivities")
    if (
        operating is None
        or subtotal is None
        or not re.fullmatch(
            PRIMARY_INVESTING_SUBTOTAL_PATTERN,
            re.sub(r"[()]", "", subtotal["source_text"]),
        )
        or any(
            re.fullmatch(
                r"https?://fasb\.org/us-gaap/\d{4}", primary_earnings_namespace(item) or ""
            )
            is None
            for item in (
                anchor,
                rows[ends[0]].find("ix:nonfraction", attrs={"contextref": subtotal["context_id"]}),
            )
        )
    ):
        return None
    selected, blanks = [], []
    for r in rows[heads[0] + 1 : ends[0]]:
        cells = r.find_all("td", recursive=False)
        items = r.find_all("ix:nonfraction", attrs={"contextref": set(contexts)})
        if not items:
            if not cells or not any(c.get_text(strip=True) for c in cells):
                continue
            column = operating["column_index"]
            if len(cells) <= column or cells[column].get_text(strip=True) not in {
                "",
                "—",
                "–",
                "-",
            }:
                return None
            if any(r.find_all("ix:nonfraction")):
                blanks.append(
                    {
                        "source_line": " ".join(
                            (" | ".join(" ".join(c.stripped_strings) for c in cells)).split()
                        ),
                        "column_index": column,
                    }
                )
                continue
            if any(re.search(r"\d", c.get_text()) for c in cells[1:]):
                return None
            continue
        concept = str(items[0].get("name") or "").removeprefix("us-gaap:")
        parsed = read(r, concept=concept)
        if parsed is None or parsed["column_index"] != operating["column_index"]:
            return None
        item = items[0]
        namespace = primary_earnings_namespace(item)
        qname = str(item.get("name") or "")
        prefix = qname.partition(":")[0]
        root = soup.find("html")
        root_namespace = str(root.get("xmlns:" + prefix, "")) if root is not None else ""
        if not namespace or (
            qname.startswith("us-gaap:")
            and re.fullmatch(r"https?://fasb\.org/us-gaap/\d{4}", namespace) is None
        ):
            return None
        parsed |= {
            "qname": qname,
            "namespace_uri": namespace,
            "issuer_namespace": namespace == root_namespace
            and re.fullmatch(r"https?://fasb\.org/us-gaap/\d{4}", namespace) is None,
        }
        parsed["classification"] = primary_investing_row_classification(parsed)
        if forecast and parsed["classification"] in {None, "unclassified"}:
            forecast_role = _forecast_investing_row_classification(parsed)
            parsed["classification"] = forecast_role[0] if forecast_role else None
            if forecast_role and not forecast_role[1]:
                parsed["ppe_only_reserve_role"] = True  # Never read by the combined forecast.
        if parsed["classification"] is None and not forecast:
            parsed["classification"] = _non_capital_investing_classification(parsed)
        if parsed["classification"] is None:
            # Only a sound fact in the FASB or the filer's own namespace can be carried.
            if (
                forecast
                or (
                    _PRODUCTIVE_SPENDING_CONCEPT.match(str(parsed["concept"]).split(":")[-1])
                    and Decimal(parsed["cash_value"]) != 0
                )
                or not (
                    parsed["issuer_namespace"]
                    or re.fullmatch(r"https?://fasb\.org/us-gaap/\d{4}", namespace)
                )
            ):
                return None
            parsed["classification"] = "immaterial_unclassified"  # Bounded below.
        selected.append(parsed)
    if (
        not selected
        or not _rental_capex_rows_are_disjoint(selected)
        or sum((Decimal(r["cash_value"]) for r in selected), Decimal(0))
        != Decimal(subtotal["cash_value"])
    ):
        return None
    unknown = [r for r in selected if r["classification"] == "immaterial_unclassified"]
    materiality: dict[str, str] = {}
    if unknown:
        capex = -sum(
            (
                Decimal(r["cash_value"])
                for r in selected
                if str(r["classification"]).startswith("capital_expenditure_")
            ),
            Decimal(0),
        )
        facts = [(r["qname"], r["context_id"]) for r in selected]
        if any(facts.count((r["qname"], r["context_id"])) > 1 for r in unknown):
            return None  # The same fact on two rows is not an unknown row; it is inconsistent.
        unknown_cash = sum((abs(Decimal(r["cash_value"])) for r in unknown), Decimal(0))
        if unknown_cash and unknown_cash >= IMMATERIAL_UNCLASSIFIED_INVESTING_SHARE * capex:
            return None
        materiality = {
            "unclassified_cash": str(unknown_cash),
            "recognized_capital_expenditure": str(capex),
            "limit_share": str(IMMATERIAL_UNCLASSIFIED_INVESTING_SHARE),
        }
    financial_scope: list[str] | None = []
    if any(r["classification"] == "financial_investment_scope_required" for r in selected):
        financial_scope = primary_financial_investment_scope(
            period,
            selected,
            (
                " ".join(p.stripped_strings)
                for p in soup.find_all(["p", "div"])
                if p.find(["p", "div", "table"]) is None
            ),
        )
    if financial_scope is None and not forecast:
        return None
    return {
        "operating_cash_row": operating,
        "investing_rows": selected,
        "comparative_blank_rows": blanks,
        "cash_subtotal": subtotal,
        "financial_investment_evidence": financial_scope or [],
        "source_lines": [
            line
            for r in rows[heads[0] : ends[0] + 1]
            if (line := _html_to_text(str(r).encode())[0])
        ],
    } | ({"immaterial_unclassified_bound": materiality} if materiality else {})
