"""Read senior-claim amounts the issuer tagged in its own periodic filing.

Keyword hits say a claim may exist; a tagged balance-sheet fact says how large it is, or that it
is zero. Only instant USD facts of the issuer at the balance-sheet date count. Extension and
dimensional facts are read too, because companyfacts drops both.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from quant_research.processing.inline_xbrl import (
    inline_primary_number,
    primary_contexts_and_units,
    primary_namespace,
)

TAGGED_SENIOR_CLAIMS_CONTRACT = "sec-tagged-senior-claims.v1"
FAMILIES = (
    "preferred",
    "temporary_equity",
    "contingent_consideration_liability",
    "contingent_consideration_asset",
    "convertible_debt",
    "noncontrolling",
    "tra_liability",
)
_STANDARD = {
    "PreferredStockValue": "preferred",
    "PreferredStockValueOutstanding": "preferred",
    "PreferredStockLiquidationPreferenceValue": "preferred",
    "PreferredStockRedemptionAmount": "preferred",
    "TemporaryEquityCarryingAmountAttributableToParent": "temporary_equity",
    "TemporaryEquityCarryingAmountIncludingPortionAttributableToNoncontrollingInterests": (
        "temporary_equity"
    ),
    "TemporaryEquityLiquidationPreference": "temporary_equity",
    "BusinessCombinationContingentConsiderationLiability": "contingent_consideration_liability",
    "BusinessCombinationContingentConsiderationLiabilityCurrent": (
        "contingent_consideration_liability"
    ),
    "BusinessCombinationContingentConsiderationLiabilityNoncurrent": (
        "contingent_consideration_liability"
    ),
    "BusinessCombinationContingentConsiderationAsset": "contingent_consideration_asset",
    "BusinessCombinationContingentConsiderationAssetCurrent": "contingent_consideration_asset",
    "BusinessCombinationContingentConsiderationAssetNoncurrent": "contingent_consideration_asset",
    "ConvertibleDebt": "convertible_debt",
    "ConvertibleDebtCurrent": "convertible_debt",
    "ConvertibleDebtNoncurrent": "convertible_debt",
    "ConvertibleNotesPayable": "convertible_debt",
    "ConvertibleNotesPayableCurrent": "convertible_debt",
    "ConvertibleSeniorNotesNoncurrent": "convertible_debt",
    "ConvertibleLongTermNotesPayable": "convertible_debt",
    "ConvertibleSubordinatedDebt": "convertible_debt",
    "ConvertibleSubordinatedDebtNoncurrent": "convertible_debt",
    "MinorityInterest": "noncontrolling",
    "RedeemableNoncontrollingInterestEquityCarryingAmount": "noncontrolling",
    "RedeemableNoncontrollingInterestEquityCommonCarryingAmount": "noncontrolling",
    "RedeemableNoncontrollingInterestEquityFairValue": "noncontrolling",
}
# Current + noncurrent parts add up to the total; every other concept is an alternative total.
_PARTS = {
    "contingent_consideration_liability": (
        "BusinessCombinationContingentConsiderationLiabilityCurrent",
        "BusinessCombinationContingentConsiderationLiabilityNoncurrent",
    ),
    "contingent_consideration_asset": (
        "BusinessCombinationContingentConsiderationAssetCurrent",
        "BusinessCombinationContingentConsiderationAssetNoncurrent",
    ),
    "convertible_debt": ("ConvertibleDebtCurrent", "ConvertibleDebtNoncurrent"),
}
_INSTRUMENT_DEBT_CONCEPTS = {
    "DebtInstrumentCarryingAmount",
    "DebtInstrumentFaceAmount",
    "LongTermDebt",
    "LongTermDebtNoncurrent",
    "ConvertibleDebt",
    "ConvertibleNotesPayable",
}
_STANDARD_PREFIXES = {"us-gaap", "dei", "srt"}
_CONSIDERATION = re.compile(
    r"ContingentConsideration|Earn[Oo]ut|DeferredConsideration|DeferredPurchase(?:Price|Consideration)"
)
_ASSET_SIDE = re.compile(r"Asset|Receivable")
_LIABILITY_SIDE = re.compile(r"Liabilit|Payable|Obligation")
_PER_UNIT = re.compile(r"PerShare|PerUnit|Price1?$|Rate$|Percentage|Shares(?:Issued|Outstanding)?$")


def _extension_family(local: str) -> str | None:
    if _PER_UNIT.search(local):
        return None
    if "TaxReceivableAgreement" in local and _LIABILITY_SIDE.search(local):
        return "tra_liability"
    if _CONSIDERATION.search(local):
        if _ASSET_SIDE.search(local):
            return "contingent_consideration_asset"
        if _LIABILITY_SIDE.search(local):
            return "contingent_consideration_liability"
        return None
    if re.search(r"TemporaryEquity|MezzanineEquity|Redeemable(?:Convertible)?Preferred", local):
        return "temporary_equity"
    if "PreferredStock" in local and re.search(
        r"(?:Value|CarryingAmount|LiquidationPreference|RedemptionAmount)(?:Outstanding)?$", local
    ):
        return "preferred"
    return None


def _context_members(soup: Any) -> dict[str, tuple[tuple[str, str], ...]]:
    members: dict[str, tuple[tuple[str, str], ...]] = {}
    for context in soup.find_all(lambda tag: tag.name and tag.name.casefold() == "xbrli:context"):
        explicit = context.find_all(
            lambda tag: tag.name and tag.name.casefold() == "xbrldi:explicitmember"
        )
        members[str(context.get("id") or "")] = tuple(
            sorted(
                (str(item.get("dimension") or ""), item.get_text(strip=True)) for item in explicit
            )
        )
    return members


def statement_class_values(table: Any, name: str, period_end: str, issuer_cik: str) -> set[Decimal]:
    """Values of one concept on a statement whose row is tagged by stock class only.

    Some filers tag the displayed mezzanine row with one StatementClassOfStockAxis member and no
    aggregate fact. Any other dimension, or a second displayed value, returns nothing.
    """
    soup = table
    while soup.parent is not None:
        soup = soup.parent
    contexts, units = primary_contexts_and_units(soup)
    members = _context_members(soup)
    values: set[Decimal] = set()
    for item in table.find_all(
        lambda tag: tag.name and tag.name.casefold() == "ix:nonfraction" and tag.get("name") == name
    ):
        context_id = str(item.get("contextref") or "")
        context = contexts.get(context_id)
        if (
            context is None
            or context[:2] != (period_end, issuer_cik.zfill(10))
            or units.get(str(item.get("unitref") or "")) != "iso4217:USD"
        ):
            continue
        dims = members.get(context_id, ())
        if not context[2] and (
            len(dims) != 1 or not dims[0][0].endswith(":StatementClassOfStockAxis")
        ):
            return set()
        value = inline_primary_number(item)
        if value is None:
            return set()
        values.add(value)
    return values if len(values) == 1 else set()


def _total(family: str, by_concept: dict[str, set[Decimal]]) -> Decimal:
    """The largest reported total, counting current plus noncurrent parts as one total."""
    totals = [max(values) for concept, values in by_concept.items() if values]
    parts = _PARTS.get(family)
    if parts and all(by_concept.get(part) for part in parts):
        totals.append(sum((max(by_concept[part]) for part in parts), Decimal(0)))
    return max(totals, default=Decimal(0))


def tagged_senior_claims(soup: Any, issuer_cik: str, period_end: str) -> dict[str, Any]:
    """Summarize each claim family the filing tags at ``period_end``.

    A family is ``tagged_zero`` when every fact for it is zero, ``tagged_amount`` when any is not,
    and ``untagged`` when the filing carries none. Conflicting aggregate values keep the larger.
    """
    issuer = issuer_cik.zfill(10)
    contexts, units = primary_contexts_and_units(soup)
    members = _context_members(soup)
    aggregate: dict[str, dict[str, set[Decimal]]] = {family: {} for family in FAMILIES}
    dimensional: dict[str, dict[str, set[Decimal]]] = {family: {} for family in FAMILIES}
    instruments: dict[str, dict[str, set[Decimal]]] = {}
    for item in soup.find_all(lambda tag: tag.name and tag.name.casefold() == "ix:nonfraction"):
        context_id = str(item.get("contextref") or "")
        context = contexts.get(context_id)
        if (
            context is None
            or context[:2] != (period_end, issuer)
            or units.get(str(item.get("unitref") or "")) != "iso4217:USD"
        ):
            continue
        prefix, _, local = str(item.get("name") or "").rpartition(":")
        if not prefix or primary_namespace(item, prefix) is None:
            continue
        value = inline_primary_number(item)
        if value is None:
            continue
        family = _STANDARD.get(local) if prefix in _STANDARD_PREFIXES else _extension_family(local)
        dims = members.get(context_id, ())
        if local in _INSTRUMENT_DEBT_CONCEPTS and prefix == "us-gaap":
            convertible = [
                member
                for dimension, member in dims
                if dimension.endswith(":DebtInstrumentAxis") and "convertible" in member.casefold()
            ]
            if len(convertible) == 1 and len(dims) == 1:
                instruments.setdefault(convertible[0], {}).setdefault(local, set()).add(value)
                continue
        if family is None:
            continue
        target = aggregate if context[2] else dimensional
        target[family].setdefault(f"{prefix}:{local}", set()).add(value)
    families: dict[str, Any] = {}
    for family in FAMILIES:
        by_concept = {
            name.split(":", 1)[1] if name.startswith("us-gaap:") else name: values
            for name, values in aggregate[family].items()
        }
        dimensional_total = sum(
            (max(values) for values in dimensional[family].values()), Decimal(0)
        )
        observed = [
            value
            for source in (aggregate[family], dimensional[family])
            for values in source.values()
            for value in values
        ]
        amount = max(_total(family, by_concept), dimensional_total)
        if family == "convertible_debt":
            instrument_total = sum(
                (
                    max(max(values) for values in concepts.values())
                    for concepts in instruments.values()
                ),
                Decimal(0),
            )
            observed.extend(
                value for concepts in instruments.values() for v in concepts.values() for value in v
            )
            amount = max(amount, instrument_total)
        families[family] = {
            "status": (
                "untagged"
                if not observed
                else "tagged_amount"
                if any(value != 0 for value in observed)
                else "tagged_zero"
            ),
            "amount": str(amount),
            "facts": sorted(
                (
                    {
                        "concept": name,
                        "values": sorted(str(value) for value in values),
                        "aggregate": source is aggregate[family],
                    }
                    for source in (aggregate[family], dimensional[family])
                    for name, values in source.items()
                ),
                key=lambda fact: (not fact["aggregate"], fact["concept"]),
            ),
        }
        if family == "convertible_debt":
            families[family]["instruments"] = [
                {
                    "member": member,
                    "values": {
                        concept: sorted(str(v) for v in values)
                        for concept, values in sorted(concepts.items())
                    },
                }
                for member, concepts in sorted(instruments.items())
            ]
    return {
        "contract": TAGGED_SENIOR_CLAIMS_CONTRACT,
        "issuer_cik": issuer,
        "period_end": period_end,
        "currency": "USD",
        "families": families,
    }
