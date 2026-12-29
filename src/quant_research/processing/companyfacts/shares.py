"""Share counts and class-share inventory."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any

from bs4 import BeautifulSoup

from quant_research.adapters.sec import sec_submission_header
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.facts import (
    CURRENT_SHARE_CONCEPTS,
    DILUTED_SHARE_CONCEPTS,
    _fact_payload,
    _latest_point_in_time,
    _parse_date,
)
from quant_research.processing.financial_metric_payload import sec_metric_id
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    authenticated_sec_submission_document,
    inline_primary_number,
    primary_contexts_and_units,
    primary_hidden_element,
    primary_namespace,
    primary_proof,
)
from quant_research.processing.normalize import _html_to_text, sec_submission_documents


def _share_count_metrics(companyfacts: dict[str, Any], as_of: datetime) -> dict[str, Any]:
    if as_of.utcoffset() is None:
        return {}
    as_of = as_of.astimezone(UTC)
    try:
        current = _latest_point_in_time(companyfacts, CURRENT_SHARE_CONCEPTS, as_of)
    except (AttributeError, TypeError, ValueError):
        current = None
    if current is not None:
        current_end = _parse_date(current.get("end"))
        current_filed = _parse_date(current.get("filed"))
        # A missing diluted series cannot make an obsolete outstanding count current.
        if not (
            current_end is not None
            and current_filed is not None
            and current_end <= current_filed <= as_of.date()
            and 0 <= (as_of.date() - current_end).days <= 370
        ):
            current = None
    diluted = _latest_point_in_time(companyfacts, DILUTED_SHARE_CONCEPTS, as_of)
    if current is not None and diluted is not None:
        current_filed = _parse_date(current.get("filed"))
        diluted_filed = _parse_date(diluted.get("filed"))
        current_end = _parse_date(current.get("end"))
        diluted_end = _parse_date(diluted.get("end"))
        if (
            current_filed is not None
            and diluted_filed is not None
            and abs((current_filed - diluted_filed).days) > 370
        ) or (
            current_end is not None
            and diluted_end is not None
            and abs((current_end - diluted_end).days) > 370
        ):
            current = None
    if current is None and diluted is None:
        return {}
    ratio = None
    if current is not None and diluted is not None:
        current_value = Decimal(str(current["val"]))
        diluted_value = Decimal(str(diluted["val"]))
        minimum = min(current_value, diluted_value)
        ratio = max(current_value, diluted_value) / minimum if minimum > 0 else None
    quality = {
        "status": (
            "missing_current_outstanding"
            if current is None
            else "definition_difference_requires_reconciliation"
            if ratio is not None and ratio >= Decimal("1.20")
            else "ok"
        ),
        "selected_method": "point_in_time_current_outstanding_for_spot_market_cap",
        "current_outstanding": _fact_payload(current) if current else None,
        "weighted_average_diluted": _fact_payload(diluted) if diluted else None,
        "definition_ratio": str(ratio) if ratio is not None else None,
    }
    result: dict[str, Any] = {"share_count_quality": quality}
    if current is not None:
        result["current_shares"] = _fact_payload(current)
    if diluted is not None:
        result["weighted_average_diluted_shares"] = _fact_payload(diluted)
    return result


def primary_class_share_inventory(
    soup: BeautifulSoup, issuer: str, cutoff: datetime
) -> dict[str, Any] | None:
    """Read only the current DEI cover assertion, preserving every class and context."""
    contexts, _ = primary_contexts_and_units(soup)
    paragraphs = []
    for node in soup.find_all(["p", "div"]):
        if node.find(["p", "div"]):
            continue
        text = " ".join(node.get_text(" ", strip=True).split())
        facts = node.find_all(
            "ix:nonfraction", attrs={"name": "dei:EntityCommonStockSharesOutstanding"}
        )
        if facts and re.match(r"As of .{1,40}, there were ", text) and "shares outstanding" in text:
            paragraphs.append((node, text, facts))
    if len(paragraphs) != 1:
        return None
    node, text, facts = paragraphs[0]
    assertion = re.fullmatch(
        r"As of (?P<date>[A-Za-z]+ \d{1,2}, \d{4}), there were "
        r"(?P<a>[\d,]+) shares outstanding of the registrant[’']s Class A common stock, "
        r"par value \$[\d.]+ per share; and (?P<b>[\d,]+) shares outstanding of the "
        r"registrant[’']s Class B common stock, par value \$[\d.]+ per share\.",
        text,
    )
    if (
        len(facts) != 2
        or assertion is None
        or any(primary_hidden_element(parent) for parent in (node, *node.parents))
        or any(primary_hidden_element(parent) for fact in facts for parent in (fact, *fact.parents))
    ):
        return None
    components = {}
    ends = set()
    for fact in facts:
        if not re.fullmatch(
            r"https?://xbrl.sec.gov/dei/\d{4}", primary_namespace(fact, "dei") or ""
        ):
            return None
        context_id = str(fact.get("contextref"))
        context_nodes = soup.find_all("xbrli:context", attrs={"id": context_id})
        if len(context_nodes) != 1:
            return None
        context = context_nodes[0]
        identifier = context.find_all("xbrli:identifier")
        periods = context.find_all("xbrli:period")
        if (
            len(identifier) != 1
            or identifier[0].get("scheme") != "http://www.sec.gov/CIK"
            or len(periods) != 1
            or [child.name for child in periods[0].find_all(recursive=False)] != ["xbrli:instant"]
        ):
            return None
        end, subject, aggregate = contexts.get(context_id, ("", "", True))
        try:
            day = date.fromisoformat(end)
        except ValueError:
            return None
        members = context.find_all("xbrldi:explicitmember")
        if subject != issuer or aggregate or day > cutoff.date() or len(members) != 1:
            return None
        member = members[0]
        name = member.get_text(strip=True)
        if (
            member.get("dimension") != "us-gaap:StatementClassOfStockAxis"
            or name not in {"us-gaap:CommonClassAMember", "us-gaap:CommonClassBMember"}
            or not re.fullmatch(
                r"https?://fasb.org/us-gaap/\d{4}", primary_namespace(member, "us-gaap") or ""
            )
            or primary_namespace(member, "xbrldi") != "http://xbrl.org/2006/xbrldi"
            or context.find("xbrldi:typedmember")
            or context.find("xbrli:scenario")
        ):
            return None
        unit = soup.find_all("xbrli:unit", attrs={"id": str(fact.get("unitref"))})
        if len(unit) != 1 or len(unit[0].find_all(recursive=False)) != 1:
            return None
        measure = unit[0].find("xbrli:measure")
        value = inline_primary_number(fact)
        if (
            measure is None
            or measure.get_text(strip=True) != "xbrli:shares"
            or primary_namespace(measure, "xbrli") != "http://www.xbrl.org/2003/instance"
            or value is None
            or value <= 0
            or value != value.to_integral_value()
            or name in components
        ):
            return None
        components[name] = {"value": str(value), "context_id": context_id, "end": end}
        ends.add(end)
    if len(ends) != 1 or set(components) != {
        "us-gaap:CommonClassAMember",
        "us-gaap:CommonClassBMember",
    }:
        return None
    try:
        assertion_end = datetime.strptime(assertion["date"], "%B %d, %Y").date().isoformat()
    except ValueError:
        return None
    if assertion_end != next(iter(ends)) or any(
        Decimal(assertion[label.lower()].replace(",", ""))
        != Decimal(components[f"us-gaap:CommonClass{label}Member"]["value"])
        for label in ("A", "B")
    ):
        return None
    return {
        "end": next(iter(ends)),
        "classes": components,
        "cover_assertion": text,
        "value": str(sum(Decimal(item["value"]) for item in components.values())),
    }


def primary_common_class_shares(
    companyfacts: dict[str, Any],
    as_of: datetime,
    primary_documents: Iterable[RawDocument],
    supplementary_documents: Iterable[RawDocument],
) -> dict[str, Any] | None:
    issuer = str(companyfacts.get("cik") or "").zfill(10)
    candidates = []
    periodic_clocks = []
    for raw in primary_documents:
        form = str(raw.provider_metadata.get("form"))
        if (
            form not in {"10-K", "10-Q"}
            or not authenticated_primary_document(
                raw, companyfacts, accession=raw.provider_id, form=form
            )
            or max(raw.published_at, raw.first_seen_at, raw.retrieved_at) > as_of
        ):
            continue
        periodic_clocks.append(raw.published_at)
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        try:
            inventory = primary_class_share_inventory(soup, issuer, as_of)
        finally:
            soup.decompose()
        if inventory is not None:
            candidates.append((raw, inventory))
    if not candidates:
        return None
    latest = max(periodic_clocks)
    chosen = [(raw, inventory) for raw, inventory in candidates if raw.published_at == latest]
    if len(chosen) != 1:
        return None
    current, inventory = chosen[0]
    rights = []
    for raw in supplementary_documents:
        header = sec_submission_header(raw.raw_bytes)
        if (
            not authenticated_sec_submission_document(
                raw, companyfacts, accession=raw.provider_id, form="10-K"
            )
            or not raw.published_at <= current.published_at <= as_of
            or (current.published_at - raw.published_at).days > 370
            or max(raw.first_seen_at, raw.retrieved_at) > as_of
            or header is None
            or (header.cik, header.accession, header.form, header.accepted_at)
            != (issuer, raw.provider_id, "10-K", raw.published_at)
        ):
            continue
        for part in sec_submission_documents(raw.raw_bytes):
            if not re.fullmatch(r"EX-4(?:\.\d+)?", part.document_type):
                continue
            assertions = (
                "Dividend Rights . Our Class A common stock and Class B common stock share equally "
                "(on a per share basis) in any dividend declared by our board of directors, "
                "subject to any preferential or other rights of any outstanding preferred stock "
                "and to the distinction that any stock dividends will be paid in shares of "
                "Class A common stock to the holders of our Class A common stock (or rights, "
                "options or warrants to purchase or otherwise acquire Class A common stock) "
                "and in shares of Class B common stock to the holders of our Class B common "
                "stock (or rights, options or warrants to purchase or otherwise acquire "
                "Class A common stock).",
                "Liquidation Rights . Upon liquidation, dissolution or winding up, "
                "our Class A common stock and Class B common stock will be entitled to receive "
                "ratably the assets available for distribution to the stockholders after "
                "payment of liabilities and payment of preferential and other amounts, "
                "if any, payable on any outstanding preferred stock.",
                "Conversion Right of Class B Common Stock . Subject to the provisions of our "
                "amended and restated certificate of incorporation that prohibit our members "
                "and former members, and any person that is an operator, member or licensee of "
                "any competing general purpose payment card system, and any affiliate of any "
                "such person, from beneficially owning any share of Class A common stock or of "
                "any other class of our stock with general voting power, "
                "each share of Class B common stock will be convertible, at the holder’s option, "
                "into a share of Class A common stock on a one-for-one basis.",
            )
            soup = BeautifulSoup(part.content, "lxml")
            try:
                paragraphs = [
                    " ".join(_html_to_text(str(node).encode())[0].split())
                    for node in soup.find_all(["p", "div"])
                    if not node.find(["p", "div"])
                    and not any(primary_hidden_element(p) for p in (node, *node.parents))
                ]
            finally:
                soup.decompose()
            relevant = [
                paragraph
                for paragraph in paragraphs
                if re.match(
                    r"(?:Dividend Rights|Liquidation Rights|"
                    r"Conversion Right of Class B Common Stock)\s*\.",
                    paragraph,
                )
            ]
            if len(relevant) == 3 and all(
                relevant.count(assertion) == 1 for assertion in assertions
            ):
                rights.append(
                    {
                        "accession": raw.provider_id,
                        "raw_sha256": sha256(raw.raw_bytes).hexdigest(),
                        "source_url": str(raw.canonical_url),
                        "accepted_at": raw.published_at.isoformat(),
                        "exhibit_filename": part.filename,
                        "exhibit_sha256": sha256(part.content).hexdigest(),
                        "assertions": list(assertions),
                        "source_identity": primary_proof(raw)
                        | {"provider_id": raw.provider_id, "form": "10-K"},
                    }
                )
    if len(rights) != 1:
        return None
    components = {
        key: value
        | {
            "unit": "shares",
            "form": current.provider_metadata["form"],
            "accession": current.provider_id,
            "concept": key,
            "filed": current.published_at.date().isoformat(),
        }
        for key, value in inventory["classes"].items()
    }
    for key, component in components.items():
        component["metric_id"] = sec_metric_id(f"current_shares.{key}", component)
    return {
        "value": inventory["value"],
        "unit": "shares",
        "concept": "EntityCommonStockSharesOutstanding",
        "end": inventory["end"],
        "filed": current.published_at.date().isoformat(),
        "form": "calculated",
        "source_form": current.provider_metadata["form"],
        "calculation": "sum_source_proven_equal_economic_classes",
        "components": components,
        "accession": current.provider_id,
        "class_share_reconciliation": {
            "contract": "primary-equal-economic-class-shares.v1",
            "issuer_cik": issuer,
            "cover": inventory,
            "cover_raw_sha256": sha256(current.raw_bytes).hexdigest(),
            "rights": rights[0],
            "source_documents": [
                primary_proof(current)
                | {"provider_id": current.provider_id, "form": current.provider_metadata["form"]},
                rights[0]["source_identity"],
            ],
            "limitation": "Equal economic rights do not imply equal voting or transfer rights.",
        },
    }
