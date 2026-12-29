"""Balance-sheet cash presentation, segmented cash proof and cash reconciliations."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from quant_research.adapters.sec import sec_submission_header
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.facts import (
    _NONCONTROLLING_CONCEPTS,
    XBRL_METRICS,
    _fact_payload,
    _latest_point_in_time,
    _parse_date,
    _same_source_fact,
)
from quant_research.processing.companyfacts.tables import (
    _primary_statement_cells,
    _statement_cell_position,
)
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    authenticated_sec_submission_document,
    inline_primary_values,
    parse_primary,
    primary_contexts_and_units,
    primary_hidden_element,
    primary_namespace,
    primary_proof,
    primary_signed_row,
)
from quant_research.processing.normalize import sec_submission_documents

_PRIMARY_CASH_RECONCILIATION_CONTRACT = "sec-primary-cash-presentation.v1"
_INCORPORATED_EXHIBIT_CASH_RECONCILIATION_CONTRACT = (
    "sec-incorporated-exhibit-13-cash-presentation.v1"
)
_PRIMARY_CASH_PRESENTATION_LABEL = "cash and cash equivalents"
_PRIMARY_CASH_CONCEPTS = (
    "Cash",
    "CashCashEquivalentsAndShortTermInvestments",
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
)
PRIMARY_SEGMENTED_CASH_CONCEPT = (
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
    "IncludingDisposalGroupAndDiscontinuedOperations"
)


def _cash_presentation_values(
    soup: BeautifulSoup,
    *,
    period_end: str,
    issuer_cik: str,
    contexts: dict[str, tuple[str, str, bool]],
    units: dict[str, str],
    concept: str = "Cash",
    presentation_label: str = _PRIMARY_CASH_PRESENTATION_LABEL,
) -> list[set[Decimal]]:
    values: list[set[Decimal]] = []
    selected_concept_present = False
    for row in soup.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if not cells or " ".join(cells[0].get_text(" ", strip=True).split()).casefold() != (
            presentation_label
        ):
            continue
        found = inline_primary_values(
            row,
            period_end=period_end,
            issuer_cik=issuer_cik,
            contexts=contexts,
            units=units,
            require_aggregate_context=True,
        )
        if presentation_label == "cash" and (concept != "Cash" or set(found) != {"Cash"}):
            continue
        selected_concept_present |= concept in found
        cash_values = set().union(
            *(found.get(name, set()) for name in XBRL_METRICS["cash"] + _PRIMARY_CASH_CONCEPTS)
        )
        if cash_values:
            values.append(cash_values)

    # Some SEC filings render a statement as positioned div cells, without tables.
    # Match only the exact cash caption and its same-row siblings; XBRL still owns
    # issuer, period, unit and scale. Never accept the broader concept name alone.
    for label in soup.find_all("div"):
        if " ".join(label.stripped_strings).casefold() != presentation_label:
            continue
        top, left = _statement_cell_position(label, "top"), _statement_cell_position(label, "left")
        if top is None or left is None or label.parent is None:
            continue
        found = {}
        for cell in label.parent.find_all("div", recursive=False):
            cell_top, cell_left = (
                _statement_cell_position(cell, "top"),
                _statement_cell_position(cell, "left"),
            )
            if (
                cell_top is None
                or cell_left is None
                or abs(cell_top - top) > 1
                or cell_left <= left
            ):
                continue
            for name, amounts in inline_primary_values(
                cell,
                period_end=period_end,
                issuer_cik=issuer_cik,
                contexts=contexts,
                units=units,
                require_aggregate_context=True,
            ).items():
                found.setdefault(name, set()).update(amounts)
        if presentation_label == "cash" and (concept != "Cash" or set(found) != {"Cash"}):
            continue
        selected_concept_present |= concept in found
        cash_values = set().union(
            *(found.get(name, set()) for name in XBRL_METRICS["cash"] + _PRIMARY_CASH_CONCEPTS)
        )
        if cash_values:
            values.append(cash_values)
    return values if selected_concept_present else []


def _supplement_primary_cash_facts(
    companyfacts: dict[str, Any], as_of: datetime, documents: Iterable[RawDocument]
) -> dict[str, Any]:
    """Recover a newer disclosed cash balance when the aggregate SEC API lags its filing."""

    latest = _latest_point_in_time(
        companyfacts, XBRL_METRICS["cash"] + _PRIMARY_CASH_CONCEPTS, as_of
    )
    latest_end = str((latest or {}).get("end") or "")
    observations: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[str, str]] = set()
    for raw in documents:
        form = str(raw.provider_metadata.get("form") or "")
        identity = (raw.provider_id, sha256(raw.raw_bytes).hexdigest())
        if (
            identity in seen
            or raw.published_at > as_of
            or form not in {"10-K", "10-Q", "10-K/A", "10-Q/A"}
            or not authenticated_primary_document(
                raw, companyfacts, accession=raw.provider_id, form=form
            )
        ):
            continue
        seen.add(identity)
        soup = parse_primary(raw.raw_bytes)
        contexts, units = primary_contexts_and_units(soup)
        issuer = str(companyfacts["cik"]).zfill(10)
        periods = sorted(
            {
                end
                for end, cik, aggregate in contexts.values()
                if cik == issuer and aggregate and latest_end < end <= as_of.date().isoformat()
            },
            reverse=True,
        )
        for end in periods:
            for concept in _PRIMARY_CASH_CONCEPTS:
                values = _cash_presentation_values(
                    soup,
                    period_end=end,
                    issuer_cik=issuer,
                    contexts=contexts,
                    units=units,
                    concept=concept,
                )
                if len(values) != 1 or len(values[0]) != 1:
                    continue
                value = next(iter(values[0]))
                if value < 0:
                    continue
                source = {
                    "end": end,
                    "filed": raw.published_at.date().isoformat(),
                    "accn": raw.provider_id,
                    "form": form,
                    "fp": "FY" if form.startswith("10-K") else "Q",
                    "primary_reconciliation": primary_proof(raw),
                }
                observations.setdefault(concept, []).append(source | {"val": str(value)})
                amounts = inline_primary_values(
                    soup,
                    period_end=end,
                    issuer_cik=issuer,
                    contexts=contexts,
                    units=units,
                    require_aggregate_context=True,
                )
                for _, ownership_concept in _NONCONTROLLING_CONCEPTS:
                    ownership = amounts.get(ownership_concept, set())
                    if len(ownership) == 1:
                        observations.setdefault(ownership_concept, []).append(
                            source | {"val": str(next(iter(ownership)))}
                        )
    if not observations:
        return companyfacts
    namespaces = dict(companyfacts.get("facts", {}))
    facts = dict(namespaces.get("us-gaap", {}))
    for concept, additions in observations.items():
        original = facts.get(concept, {})
        fact_units = dict(original.get("units", {}))
        existing = list(fact_units.get("USD", []))
        # Never replace or conceal a contradictory same-filing API observation.
        fact_units["USD"] = existing + [
            item
            for item in additions
            if not any(
                old.get("accn") == item["accn"] and old.get("end") == item["end"]
                for old in existing
            )
        ]
        facts[concept] = original | {"units": fact_units}
    return companyfacts | {"facts": namespaces | {"us-gaap": facts}}


def _primary_segmented_column(table: Any, end: str, *, cashflow: bool = False) -> tuple[int, int]:
    rows = [_primary_statement_cells(r) for r in table.find_all("tr")]
    year = str(date.fromisoformat(end).year)
    headers = [
        row
        for row in rows
        if sum(bool(re.fullmatch(r"\d{4}(?: \*)?", c.get_text(" ", strip=True))) for _, _, c in row)
        == 2
    ]
    if len(headers) != 1:
        raise ValueError("segmented cash year header ambiguous")
    if any(
        primary_hidden_element(n) and n.get_text(strip=True)
        for row in rows[: rows.index(headers[0]) + 1]
        for _, _, c in row
        for n in (c, *c.find_all(True))
    ):
        raise ValueError("segmented cash hidden header")
    years = [
        (a, b, c.get_text(" ", strip=True).rstrip(" *"))
        for a, b, c in headers[0]
        if re.fullmatch(r"\d{4}(?: \*)?", c.get_text(" ", strip=True))
    ]
    if years[0][2] != year or int(years[1][2]) >= int(year):
        raise ValueError("segmented cash current column differs")
    first = years[0][:2]
    day = date.fromisoformat(end).strftime("%B %d").replace(" 0", " ")
    matching = [
        (a, b)
        for row in rows[: rows.index(headers[0])]
        for a, b, c in row
        if c.get_text(" ", strip=True) == day
    ]
    if matching != [(first[0], years[1][1]) if cashflow else first]:
        raise ValueError("segmented cash current date header differs")
    return first


def _primary_segmented_row_reader(
    soup: Any, issuer: str, end: str
) -> Callable[..., tuple[str | None, dict[str, Any]]]:
    contexts, units = primary_contexts_and_units(soup)
    nodes = {str(c.get("id")): c for c in soup.find_all("xbrli:context")}

    def read(
        row: Any, concept: str, scope: tuple[int, int], *, nonnegative: bool = True
    ) -> tuple[str | None, dict[str, Any]]:
        if any(
            primary_hidden_element(n) and n.get_text(strip=True) for n in (row, *row.find_all(True))
        ):
            raise ValueError("segmented cash hidden row")
        spans = _primary_statement_cells(row)
        cells = [c for a, b, c in spans if a >= scope[0] and b <= scope[1]]
        facts = [f for c in cells for f in c.find_all("ix:nonfraction")]
        expected_name = concept if ":" in concept else "us-gaap:" + concept
        if len(facts) != 1 or facts[0].get("name") != expected_name:
            raise ValueError("segmented cash current cell inventory differs")
        fact = facts[0]
        prefix = expected_name.split(":")[0]
        if not primary_namespace(fact, prefix) or (
            prefix != "us-gaap"
            and primary_namespace(fact, prefix) != primary_namespace(soup.find("html"), prefix)
        ):
            raise ValueError("segmented statement fact namespace differs")
        if any(
            c.get_text(" ", strip=True) not in {"", "$"} and not c.find("ix:nonfraction")
            for c in cells
        ):
            raise ValueError("segmented cash unbound current amount")
        key = str(fact.get("contextref"))
        context = nodes.get(key)
        if context is None or key not in contexts or contexts[key][:2] != (end, issuer):
            raise ValueError("segmented cash source period differs")
        entity, period = context.find("xbrli:entity"), context.find("xbrli:period")
        identifier = context.find("xbrli:identifier")
        if (
            [c.name for c in context.find_all(recursive=False)] != ["xbrli:entity", "xbrli:period"]
            or identifier is None
            or identifier.get("scheme") != "http://www.sec.gov/CIK"
            or identifier.get_text() != issuer
            or identifier.find(recursive=False)
            or [c.name for c in period.find_all(recursive=False)] != ["xbrli:instant"]
            or period.find("xbrli:instant").find(recursive=False)
        ):
            raise ValueError("segmented cash context shape differs")
        segment = entity.find("xbrli:segment")
        member = None
        if segment is not None:
            children = segment.find_all(recursive=False)
            if (
                [c.name for c in entity.find_all(recursive=False)]
                != ["xbrli:identifier", "xbrli:segment"]
                or len(children) != 1
                or children[0].name != "xbrldi:explicitmember"
                or children[0].get("dimension") != "us-gaap:StatementBusinessSegmentsAxis"
                or not re.fullmatch(
                    r"https?://fasb\.org/us-gaap/\d{4}",
                    primary_namespace(children[0], "us-gaap") or "",
                )
                or primary_namespace(children[0], "us-gaap")
                != primary_namespace(soup.find("html"), "us-gaap")
                or primary_namespace(children[0], "xbrldi") != "http://xbrl.org/2006/xbrldi"
                or children[0].find(recursive=False)
            ):
                raise ValueError("segmented cash member scope differs")
            member = children[0].get_text(strip=True)
            prefix, separator, local = member.partition(":")
            if (
                not separator
                or not local
                or not primary_namespace(children[0], prefix)
                or primary_namespace(children[0], prefix)
                != primary_namespace(soup.find("html"), prefix)
            ):
                raise ValueError("segmented cash member namespace unavailable")
        elif [c.name for c in entity.find_all(recursive=False)] != ["xbrli:identifier"]:
            raise ValueError("segmented cash aggregate scope differs")
        parsed = primary_signed_row(
            row, concept, issuer, {key: contexts[key]}, units, end, require_aggregate_context=False
        )
        if (
            parsed is None
            or Decimal(parsed["cash_value"]) != Decimal(parsed["value"])
            or (nonnegative and Decimal(parsed["value"]) < 0)
            or parsed["scale"] != "1000000"
        ):
            raise ValueError("segmented cash displayed amount differs")
        return member, parsed

    return read


def primary_segmented_cash_proof(
    soup: Any, issuer: str, end: str, value: Decimal, source: dict[str, Any]
) -> dict[str, Any] | None:
    """Reconcile displayed unrestricted segment cash to both consolidated statements."""
    cash_name = "us-gaap:CashAndCashEquivalentsAtCarryingValue"
    tables = {
        id(t): t
        for f in soup.find_all("ix:nonfraction", attrs={"name": cash_name})
        if (t := f.find_parent("table")) is not None
    }
    if len(tables) != 1:
        return None
    balance = next(iter(tables.values()))
    read = _primary_segmented_row_reader(soup, issuer, end)

    try:
        scope = _primary_segmented_column(balance, end)
        if re.search(r"eliminat|restricted|discontinued", balance.get_text(" ", strip=True), re.I):
            return None
        cash_rows, assets_rows = {}, {}
        total = None
        for row in balance.find_all("tr"):
            label = row.find("td")
            caption = label.get_text(" ", strip=True).casefold() if label else ""
            names = {
                f.get("name")
                for a, b, c in _primary_statement_cells(row)
                if a >= scope[0] and b <= scope[1]
                for f in c.find_all("ix:nonfraction")
            }
            if "cash" in caption or cash_name in names:
                if caption != _PRIMARY_CASH_PRESENTATION_LABEL:
                    raise ValueError("segmented cash caption is not unrestricted cash")
                member, parsed = read(row, "CashAndCashEquivalentsAtCarryingValue", scope)
                if member is None or member in cash_rows:
                    raise ValueError("segmented cash member duplicated or aggregate unexplained")
                cash_rows[member] = parsed
            elif "us-gaap:Assets" in names:
                member, parsed = read(row, "Assets", scope)
                if member is None:
                    if total is not None:
                        raise ValueError("segmented assets aggregate duplicated")
                    total = parsed
                elif member in assets_rows:
                    raise ValueError("segmented assets member duplicated")
                else:
                    assets_rows[member] = parsed
        if len(cash_rows) != 2 or set(cash_rows) != set(assets_rows) or total is None:
            return None
        if sum(Decimal(r["value"]) for r in cash_rows.values()) != value or sum(
            Decimal(r["value"]) for r in assets_rows.values()
        ) != Decimal(total["value"]):
            return None
        endings = [
            r
            for r in soup.find_all("tr")
            if (cell := r.find("td")) is not None
            and cell.get_text(" ", strip=True).casefold()
            == "cash and cash equivalents at end of period"
            and r.find(
                "ix:nonfraction", attrs={"name": "us-gaap:" + PRIMARY_SEGMENTED_CASH_CONCEPT}
            )
        ]
        if len(endings) != 1 or (flow := endings[0].find_parent("table")) is None:
            return None
        if (
            sum(
                (cell := row.find("td")) is not None
                and cell.get_text(" ", strip=True).casefold()
                == "cash and cash equivalents at end of period"
                for row in flow.find_all("tr")
            )
            != 1
        ):
            return None
        member, ending = read(
            endings[0],
            PRIMARY_SEGMENTED_CASH_CONCEPT,
            _primary_segmented_column(flow, end, cashflow=True),
        )
        if member is not None or Decimal(ending["value"]) != value:
            return None
        return {
            "contract": "sec-segmented-unrestricted-cash.v1",
            "source": source,
            "period_end": end,
            "currency": "USD",
            "value": str(value),
            "members": {
                m: {"cash": cash_rows[m], "assets": assets_rows[m]} for m in sorted(cash_rows)
            },
            "assets_total": total,
            "cashflow_ending": ending,
        }
    except ValueError:
        return None


def _primary_cash_candidate(companyfacts: dict[str, Any], as_of: datetime) -> dict[str, Any] | None:
    """Select the primary source to reconcile when standard cash is absent or older."""

    standard = _latest_point_in_time(companyfacts, XBRL_METRICS["cash"], as_of)
    candidates = [
        candidate
        for concept in (*_PRIMARY_CASH_CONCEPTS, PRIMARY_SEGMENTED_CASH_CONCEPT)
        if (candidate := _latest_point_in_time(companyfacts, (concept,), as_of)) is not None
        and (standard is None or str(candidate.get("end") or "") > str(standard.get("end") or ""))
    ]
    if not candidates:
        return None
    cash = max(
        candidates, key=lambda item: (str(item.get("end") or ""), str(item.get("filed") or ""))
    )
    accession = str(cash.get("accn") or "")
    end = str(cash.get("end") or "")
    if not accession or not end or str(cash.get("unit") or "") != "USD":
        return None
    return cash


def _primary_cash_reconciliation(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    primary_documents: Iterable[RawDocument],
) -> dict[str, Any] | None:
    """Validate the exact primary cash presentation, excluding restricted/composite balances."""

    cash = _primary_cash_candidate(companyfacts, as_of)
    if cash is None:
        return None
    accession = str(cash.get("accn") or "")
    end = str(cash.get("end") or "")
    if _same_source_fact(companyfacts, str(cash["concept"]), accession=accession, end=end) is None:
        return None
    try:
        value = Decimal(str(cash["val"]))
    except (InvalidOperation, KeyError):
        return None
    if not value.is_finite():
        return None
    document = next(
        (
            raw
            for raw in primary_documents
            if raw.provider_id == accession
            and raw.published_at <= as_of
            and raw.published_at.date() == _parse_date(str(cash.get("filed") or ""))
            and authenticated_primary_document(
                raw,
                companyfacts,
                accession=accession,
                form=str(cash.get("form") or "") or None,
            )
        ),
        None,
    )
    if document is None:
        return None
    soup = BeautifulSoup(document.raw_bytes, "lxml")
    if cash["concept"] == PRIMARY_SEGMENTED_CASH_CONCEPT:
        try:
            if (
                as_of.utcoffset() is None
                or any(
                    clock.utcoffset() is None
                    for clock in (
                        document.effective_at,
                        document.published_at,
                        document.first_seen_at,
                        document.retrieved_at,
                    )
                )
                or not document.effective_at
                <= document.published_at
                <= document.first_seen_at
                <= document.retrieved_at
                <= as_of
            ):
                return None
            proof = primary_segmented_cash_proof(
                soup,
                str(companyfacts.get("cik") or "").zfill(10),
                end,
                value,
                primary_proof(document),
            )
            return _fact_payload(cash) | {"primary_reconciliation": proof} if proof else None
        finally:
            soup.decompose()
    contexts, units = primary_contexts_and_units(soup)
    issuer_cik = str(companyfacts.get("cik") or "").zfill(10)
    presentations = {
        label: values
        for label in (
            (_PRIMARY_CASH_PRESENTATION_LABEL, "cash")
            if cash["concept"] == "Cash"
            else (_PRIMARY_CASH_PRESENTATION_LABEL,)
        )
        if (
            values := _cash_presentation_values(
                soup,
                period_end=end,
                issuer_cik=issuer_cik,
                contexts=contexts,
                units=units,
                concept=str(cash["concept"]),
                presentation_label=label,
            )
        )
    }
    if len(presentations) != 1 or next(iter(presentations.values())) != [{value}]:
        return None
    return _fact_payload(cash) | {
        "primary_reconciliation": {
            "contract": _PRIMARY_CASH_RECONCILIATION_CONTRACT,
            "accession": accession,
            "accepted_at": document.published_at.isoformat(),
            "raw_sha256": sha256(document.raw_bytes).hexdigest(),
            "period_end": end,
            "currency": "USD",
            "concept": cash["concept"],
            "presentation_label": next(iter(presentations)).capitalize(),
        }
    }


def _incorporated_exhibit_cash_reconciliation(
    companyfacts: dict[str, Any],
    metrics: dict[str, Any],
    as_of: datetime,
    supplementary_documents: Iterable[RawDocument],
) -> dict[str, Any] | None:
    """Accept one incorporated 10-K Exhibit 13 cash presentation, never a synthetic primary."""

    cash = _primary_cash_candidate(companyfacts, as_of)
    if (
        cash is None
        or cash.get("concept") == PRIMARY_SEGMENTED_CASH_CONCEPT
        or str(cash.get("form") or "").upper() != "10-K"
    ):
        return None
    accession = str(cash.get("accn") or "")
    end = str(cash.get("end") or "")
    if _same_source_fact(companyfacts, str(cash["concept"]), accession=accession, end=end) is None:
        return None
    filed = _parse_date(str(cash.get("filed") or ""))
    issuer_cik = str(companyfacts.get("cik") or "").zfill(10)
    try:
        value = Decimal(str(cash["val"]))
    except (InvalidOperation, KeyError):
        return None
    if not value.is_finite() or filed is None:
        return None
    matching_hashes = {
        sha256(raw.raw_bytes).hexdigest()
        for raw in supplementary_documents
        if raw.provider_id == accession
    }
    if len(matching_hashes) > 1:
        return None
    for raw in supplementary_documents:
        header = sec_submission_header(raw.raw_bytes)
        metadata = raw.provider_metadata
        if not (
            header is not None
            and raw.provider_id == accession
            and raw.source_name == "sec_edgar"
            and raw.source_type == SourceType.SEC
            and raw.evidence_tier == EvidenceTier.PRIMARY
            and raw.published_at == header.accepted_at
            and raw.effective_at <= as_of
            and authenticated_sec_submission_document(
                raw, companyfacts, accession=accession, form="10-K"
            )
        ):
            continue
        if not (
            header.accession == accession
            and header.cik == issuer_cik
            and header.form == "10-K"
            and header.accepted_at <= as_of
            and header.accepted_at.date() == filed
            and str(metadata.get("accession") or "") == accession
            and str(metadata.get("issuer_cik") or "").zfill(10) == issuer_cik
            and str(metadata.get("form") or "").upper() == "10-K"
            and metadata.get("acceptance_source") == "submission_header"
            and urlparse(str(raw.canonical_url)).path
            == (f"/Archives/edgar/data/{int(issuer_cik)}/{accession}.txt")
        ):
            continue
        roots = []
        exhibits = []
        for document in sec_submission_documents(raw.raw_bytes):
            if document.document_type == "10-K":
                roots.append(document)
            elif document.document_type == "EX-13":
                exhibits.append(document)
        if len(roots) != 1 or len(exhibits) != 1:
            continue
        root_soup = BeautifulSoup(roots[0].content, "lxml")
        incorporation_paragraphs = [
            " ".join(" ".join(element.stripped_strings).split()).casefold()
            for element in root_soup.find_all(["p", "div"])
            if not element.find(["p", "div"]) and len(element.get_text(" ", strip=True)) <= 1_000
        ]
        if not any(
            "annual report to shareholders" in paragraph
            and "exhibit 13 to this form 10-k" in paragraph
            and "incorporated by reference" in paragraph
            for paragraph in incorporation_paragraphs
        ):
            continue
        exhibit = exhibits[0]
        if (
            not exhibit.filename
            or exhibit.filename != exhibit.filename.strip()
            or "/" in exhibit.filename
            or "\\" in exhibit.filename
        ):
            continue
        soup = BeautifulSoup(exhibit.content, "lxml")
        root_contexts, root_units = primary_contexts_and_units(root_soup)
        exhibit_contexts, exhibit_units = primary_contexts_and_units(soup)
        if any(
            context_id in exhibit_contexts
            and root_contexts[context_id] != exhibit_contexts[context_id]
            for context_id in root_contexts
        ) or any(
            unit_id in exhibit_units and root_units[unit_id] != exhibit_units[unit_id]
            for unit_id in root_units
        ):
            continue
        contexts = root_contexts | exhibit_contexts
        units = root_units | exhibit_units
        values = _cash_presentation_values(
            soup,
            period_end=end,
            issuer_cik=issuer_cik,
            contexts=contexts,
            units=units,
            concept=str(cash.get("concept") or ""),
        )
        if values != [{value}]:
            continue
        return _fact_payload(cash) | {
            "primary_reconciliation": {
                "contract": _INCORPORATED_EXHIBIT_CASH_RECONCILIATION_CONTRACT,
                "accession": accession,
                "accepted_at": header.accepted_at.isoformat(),
                "canonical_url": str(raw.canonical_url),
                "raw_sha256": sha256(raw.raw_bytes).hexdigest(),
                "published_at": raw.published_at.isoformat(),
                "effective_at": raw.effective_at.isoformat(),
                "first_seen_at": raw.first_seen_at.isoformat(),
                "retrieved_at": raw.retrieved_at.isoformat(),
                "captured_first_seen_at": metadata.get("captured_first_seen_at"),
                "captured_retrieved_at": metadata.get("captured_retrieved_at"),
                "replay_availability_basis": metadata.get("replay_availability_basis"),
                "supplementary_object_key": metadata.get("supplementary_object_key"),
                "period_end": end,
                "currency": "USD",
                "concept": "Cash",
                "presentation_label": "Cash and cash equivalents",
                "exhibit_filename": exhibit.filename,
                "exhibit_document_span": list(exhibit.document_span),
                "exhibit_content_span": list(exhibit.content_span),
            }
        }
    return None


def primary_cash_reconciliation_accession(
    companyfacts: dict[str, Any],
    as_of: datetime,
    metrics: dict[str, Any] | None = None,
) -> str | None:
    cash = _primary_cash_candidate(companyfacts, as_of)
    if cash is None:
        return None
    return str(cash.get("accn") or "") or None


def primary_cash_reconciliation_candidate(
    companyfacts: dict[str, Any],
    as_of: datetime,
    metrics: dict[str, Any] | None = None,
) -> bool:
    """Check whether an exact `Cash` fact warrants fetching a primary body."""

    return primary_cash_reconciliation_accession(companyfacts, as_of, metrics) is not None
