"""Reconcile missing dividend currency to the exact issuer's primary inline-XBRL fact."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup, Tag

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.inline_xbrl import authenticated_primary_document

CONTRACT = "sec-dividend-currency.v1"
_CONCEPT = "us-gaap:CommonStockDividendsPerShareDeclared"
_DATE = r"([A-Z][a-z]+\s+\d{1,2},\s+\d{4})"
_AMOUNT = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)"
_PARAGRAPH_BOUNDARIES = {"p", "div", "td", "th", "li", "section", "article", "table", "tr"}


def _aware(value: datetime | date) -> datetime:
    if not isinstance(value, datetime):
        return datetime.combine(value, time.max, UTC)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _child(parent: Tag, name: str) -> Tag | None:
    return parent.find(lambda tag: tag.name and tag.name.casefold() == name)


def _currency_conflict(text: str, currency: str, amount: Decimal) -> bool:
    # Bare "$" is ambiguous. Explicit ISO denominations or qualified dollar names
    # cannot be overridden by an unrelated inline fact's currency unit.
    labels = set()
    for code, value in re.findall(r"\b([A-Z]{3})\s*\$?\s*(" + _AMOUNT + r")(?![\d.,])", text):
        if Decimal(value.replace(",", "")) == amount:
            labels.add(code)
    for value, code in re.findall(r"(?<![\d.,])(" + _AMOUNT + r")\s*([A-Z]{3})\b", text):
        if Decimal(value.replace(",", "")) == amount:
            labels.add(code)
    for pattern, code in (
        (r"\b(?:US\$|U\.S\. dollars?)", "USD"),
        (r"\b(?:C\$|Canadian dollars?)", "CAD"),
    ):
        if re.search(pattern, text, re.I):
            labels.add(code)
    return bool(labels - {currency})


def _numeric_facts(soup: BeautifulSoup) -> list[Tag]:
    return soup.find_all(lambda t: t.name and t.name.casefold() == "ix:nonfraction")


def _matches(
    soup: BeautifulSoup,
    action: Mapping[str, Any],
    issuer_cik: str,
    facts: list[Tag] | None = None,
) -> list[dict[str, Any]]:
    """Keep context, unit and declared amount attached to the same dated dividend paragraph."""
    output = []
    try:
        amount = Decimal(str(action["cash"]))
        record = date.fromisoformat(str(action["record_date"]))
        payable = date.fromisoformat(str(action["payable_date"]))
        effective = date.fromisoformat(str(action["effective_date"]))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return []
    if not amount.is_finite() or amount <= 0 or effective > payable or record > payable:
        return []
    for fact in _numeric_facts(soup) if facts is None else facts:
        if str(fact.get("name")) != _CONCEPT or fact.get("sign") in {"-", "+"}:
            continue
        try:
            scale = int(str(fact.get("scale", "0")))
            if not -6 <= scale <= 6:
                continue
            value = Decimal(fact.get_text(strip=True).replace(",", "")) * Decimal(10) ** scale
        except (ValueError, InvalidOperation):
            continue
        if value != amount:
            continue
        contexts = soup.find_all(id=str(fact.get("contextref") or ""))
        units = soup.find_all(id=str(fact.get("unitref") or ""))
        if len(contexts) != 1 or len(units) != 1:
            continue
        context, unit = contexts[0], units[0]
        identifier = _child(context, "xbrli:identifier")
        if identifier is None or identifier.get_text(strip=True).zfill(10) != issuer_cik:
            continue
        members = context.find_all(
            lambda t: t.name and t.name.casefold() == "xbrldi:explicitmember"
        )
        if any(
            member.get_text(strip=True) != "us-gaap:SubsequentEventMember" for member in members
        ):
            continue
        if _child(context, "xbrldi:typedmember") is not None:
            continue
        numerator = _child(unit, "xbrli:unitnumerator")
        denominator = _child(unit, "xbrli:unitdenominator")
        if numerator is None or denominator is None:
            continue
        numerator_measures = numerator.find_all(
            lambda t: t.name and t.name.casefold() == "xbrli:measure"
        )
        denominator_measures = denominator.find_all(
            lambda t: t.name and t.name.casefold() == "xbrli:measure"
        )
        if len(numerator_measures) != 1 or len(denominator_measures) != 1:
            continue
        currency_measure = numerator_measures[0].get_text(strip=True)
        if (
            not re.fullmatch(r"iso4217:[A-Z]{3}", currency_measure)
            or denominator_measures[0].get_text(strip=True) != "xbrli:shares"
        ):
            continue
        paragraph = fact.parent
        while isinstance(paragraph, Tag) and paragraph.name != "[document]":
            text = " ".join(paragraph.get_text(" ", strip=True).split())
            if len(text) > 2000:
                break
            marked = BeautifulSoup(str(paragraph), "html.parser")
            marked_fact = marked.find(id=str(fact.get("id") or ""))
            if marked_fact is None:
                break
            marked_fact.replace_with("DIVIDEND_AMOUNT_MARKER")
            marked_text = " ".join(marked.get_text(" ", strip=True).split())
            prefix, _, suffix = marked_text.partition("DIVIDEND_AMOUNT_MARKER")
            attached_declaration = bool(
                re.search(r"\bdeclared\b[^.;!?]{0,200}\bdividend\b[^.;!?]{0,120}$", prefix, re.I)
            )
            # A later declaration cannot supply the dates for an earlier tagged amount.
            suffix = re.split(r"\bdeclared\b", suffix, maxsplit=1, flags=re.I)[0]
            pay_dates = re.findall(r"payable on\s+" + _DATE, suffix, re.I)
            record_dates = re.findall(
                r"(?:holders|shareholders) of record.{0,80}?\bon\s+" + _DATE, suffix, re.I
            )
            try:
                dated_match = (
                    len(pay_dates) == len(record_dates) == 1
                    and datetime.strptime(pay_dates[0], "%B %d, %Y").date() == payable
                    and datetime.strptime(record_dates[0], "%B %d, %Y").date() == record
                )
            except ValueError:
                dated_match = False
            if (
                dated_match
                and attached_declaration
                and not _currency_conflict(text, currency_measure.removeprefix("iso4217:"), amount)
            ):
                output.append(
                    {
                        "currency": currency_measure.removeprefix("iso4217:"),
                        "fact_id": str(fact.get("id") or ""),
                        "unit_id": str(unit.get("id")),
                        "context_id": str(context.get("id")),
                        "unit_xml": str(unit),
                        "context_xml": str(context),
                        "paragraph_html": str(paragraph),
                        "evidence_text": text,
                    }
                )
                break
            # Inline wrappers may split one sentence, but a neighboring paragraph or
            # table cell cannot donate declaration dates to this fact.
            if paragraph.name.casefold() in _PARAGRAPH_BOUNDARIES:
                break
            paragraph = paragraph.parent
    return output


def _fingerprint(proof: Mapping[str, Any]) -> str:
    return sha256(
        json.dumps(
            {key: value for key, value in proof.items() if key != "proof_sha256"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def resolve_dividend_currencies(
    coverage: dict[str, Any],
    *,
    ticker: str,
    issuer_cik: str,
    primary_documents: Iterable[RawDocument],
    cutoff: datetime,
) -> dict[str, Any]:
    """Enrich only exact matches; preserve the unmodified native provider currency field."""
    issuer_cik = issuer_cik.zfill(10)
    actions: list[Any] = []
    candidates: dict[int, list[dict[str, Any]]] = {}
    for original in coverage.get("actions", []):
        action = dict(original) if isinstance(original, dict) else original
        if isinstance(action, dict):
            # Rebuild proofs from the current immutable sources.
            action.pop("currency_resolution", None)
            if (
                action.get("type") == "cash_dividends"
                and action.get("initiating_symbol") == ticker
                and isinstance(action.get("id"), str)
                and action["id"]
            ):
                candidates[len(actions)] = []
        actions.append(action)
    if not candidates:
        return dict(coverage) | {"actions": actions}
    for raw in primary_documents:
        if _aware(raw.published_at) > _aware(cutoff) or not authenticated_primary_document(
            raw,
            {"cik": issuer_cik},
            accession=raw.provider_id,
            form=str(raw.provider_metadata.get("form") or ""),
        ):
            continue
        try:
            public_at = _aware(raw.published_at)
            accepted_at = _aware(raw.effective_at or raw.published_at)
            if public_at < accepted_at or (
                raw.provider_metadata.get("public_available_at")
                and _aware(
                    datetime.fromisoformat(
                        str(raw.provider_metadata["public_available_at"]).replace("Z", "+00:00")
                    )
                )
                != public_at
            ):
                continue
        except (TypeError, ValueError):
            continue
        soup = BeautifulSoup(raw.raw_bytes, "html.parser")
        source = {
            "accession": raw.provider_id,
            "source_url": str(raw.canonical_url),
            "raw_sha256": sha256(raw.raw_bytes).hexdigest(),
            "public_available_at": public_at.isoformat(),
            "header_accepted_at": accepted_at.isoformat(),
        }
        try:
            facts = _numeric_facts(soup)  # one tree walk per document, not per dividend
            for index, matches in candidates.items():
                matches.extend(
                    source | match for match in _matches(soup, actions[index], issuer_cik, facts)
                )
        finally:
            soup.decompose()
    for index, matches in candidates.items():
        action = actions[index]
        currencies = {match["currency"] for match in matches}
        declared = {
            str(value).strip().upper()
            for value in (action.get("currency"), action.get("provider_currency"))
            if value
        }
        if len(currencies) == 1 and not (declared - currencies):
            # Repeated corroboration does not change a previously available source fact.
            matched = min(
                matches,
                key=lambda match: (
                    match["public_available_at"],
                    match["accession"],
                    match["fact_id"],
                ),
            )
            proof = {
                "contract": CONTRACT,
                "status": "resolved",
                "issuer_cik": issuer_cik,
                "ticker": ticker,
                "action_id": action["id"],
                "cash": str(action["cash"]),
                "record_date": action["record_date"],
                "payable_date": action["payable_date"],
                "effective_date": action["effective_date"],
                **matched,
            }
            proof["proof_sha256"] = _fingerprint(proof)
            action["currency_resolution"] = proof
        elif matches:
            action["currency_resolution"] = {
                "contract": CONTRACT,
                "status": "conflict",
                "source_currencies": sorted(currencies),
                "provider_currencies": sorted(declared),
            }
    return dict(coverage) | {"actions": actions}


def resolved_dividend_currency(
    action: Mapping[str, Any], *, cutoff: datetime | date | None
) -> str | None:
    """Validate a proof from the canonical immutable snapshot/archive at the decision cutoff.

    The checksum detects changed fields, not an attacker who replaces and rehashes the
    entire source envelope. Source authenticity belongs to the canonical writer and
    historical archive reconstruction, which rerun the resolver on independent raw bytes.
    """
    kind = str(
        action.get("type") or action.get("provider_action_type") or action.get("action_type") or ""
    )
    if kind not in {"cash_dividends", "dividend"}:
        return None
    proof = action.get("currency_resolution")
    if isinstance(proof, str):
        try:
            proof = json.loads(proof)
        except ValueError:
            return None
    if not isinstance(proof, dict) or cutoff is None:
        return None
    try:
        if (
            proof.get("contract") != CONTRACT
            or proof.get("status") != "resolved"
            or proof.get("proof_sha256") != _fingerprint(proof)
            or _aware(datetime.fromisoformat(proof["public_available_at"])) > _aware(cutoff)
        ):
            return None
        parsed = urlparse(str(proof["source_url"]))
        expected_path = (
            f"/Archives/edgar/data/{int(proof['issuer_cik'])}/"
            f"{proof['accession'].replace('-', '')}/"
        )
        if (
            parsed.scheme != "https"
            or parsed.netloc != "www.sec.gov"
            or not parsed.path.startswith(expected_path)
            or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", str(proof["accession"]))
            or not re.fullmatch(r"[a-f0-9]{64}", str(proof["raw_sha256"]))
            or _aware(datetime.fromisoformat(proof["public_available_at"]))
            < _aware(datetime.fromisoformat(proof["header_accepted_at"]))
        ):
            return None
        identity = str(action.get("id") or action.get("provider_action_id") or "")
        ticker = str(
            action.get("initiating_symbol") or action.get("symbol") or action.get("ticker") or ""
        )
        if (
            proof["action_id"] != identity
            or proof["ticker"] != ticker
            or Decimal(proof["cash"]) != Decimal(str(action["cash"]))
            or any(
                str(proof[field]) != str(action[field])
                for field in ("record_date", "payable_date", "effective_date")
            )
        ):
            return None
        matches = _matches(
            BeautifulSoup(
                proof["unit_xml"] + proof["context_xml"] + proof["paragraph_html"], "html.parser"
            ),
            action,
            proof["issuer_cik"],
        )
        if len(matches) != 1 or matches[0]["currency"] != proof["currency"]:
            return None
        return str(proof["currency"])
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
