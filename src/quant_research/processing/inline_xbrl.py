"""Read authenticated SEC primary documents and their inline-XBRL facts."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from hashlib import sha256
from typing import Any, cast
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from bs4.element import Tag

from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.normalize import _html_to_text

# One normalize_companyfacts call parses each primary body once and shares the tree with every
# read-only extractor; sites that decompose or edit a tree keep parsing their own copy.
_PARSED: ContextVar[dict[tuple[str, int], tuple[object, Any]] | None] = ContextVar(
    "companyfacts_parsed", default=None
)
# shortcut: lxml trees are ~14x their source, so at most 40 MB of source stays cached
# (~0.6 GB of trees); further bodies re-parse per use. Raise only with peak-RSS measurements.
_PARSE_CACHE_MAX_BYTES = 40_000_000


def parse_primary(raw_bytes: bytes) -> BeautifulSoup:
    cache = _PARSED.get()
    if cache is None:
        return BeautifulSoup(raw_bytes, "lxml")
    entry = cache.get(("soup", id(raw_bytes)))
    # Holding the bytes in the entry keeps their id from being reused within the call.
    if entry is not None and entry[0] is raw_bytes:
        return cast(BeautifulSoup, entry[1])
    soup = BeautifulSoup(raw_bytes, "lxml")
    cached = sum(len(cast(bytes, item[0])) for key, item in cache.items() if key[0] == "soup")
    if cached + len(raw_bytes) <= _PARSE_CACHE_MAX_BYTES:
        cache[("soup", id(raw_bytes))] = (raw_bytes, soup)
        cache[("retained", id(soup))] = (soup, None)  # contexts may be cached for this tree
    return soup


@contextmanager
def primary_parse_cache() -> Iterator[None]:
    """Share each parsed primary body across the read-only extractors of one scope."""
    token = _PARSED.set({})
    try:
        yield
    finally:
        _PARSED.reset(token)


def primary_namespace(node: Any, prefix: str) -> str | None:
    """Resolve the nearest original element/QName binding, including local overrides."""

    for ancestor in (node, *node.parents):
        value = ancestor.get("xmlns:" + prefix)
        if value is not None:
            return value if isinstance(value, str) else None
    return None


def primary_contexts_and_units(
    soup: BeautifulSoup,
) -> tuple[dict[str, tuple[str, str, bool]], dict[str, str]]:
    """Return exact XBRL instant/entity contexts and units from one parsed primary body."""
    cache = _PARSED.get()
    retained = cache.get(("retained", id(soup))) if cache is not None else None
    if cache is None or retained is None or retained[0] is not soup:
        return _read_primary_contexts_and_units(soup)  # never extend an uncached tree's life
    entry = cache.get(("contexts", id(soup)))
    if entry is None or entry[0] is not soup:
        entry = cache[("contexts", id(soup))] = (soup, _read_primary_contexts_and_units(soup))
    contexts, units = cast(tuple[dict[str, tuple[str, str, bool]], dict[str, str]], entry[1])
    return dict(contexts), dict(units)  # callers may edit their copies


def _read_primary_contexts_and_units(
    soup: BeautifulSoup,
) -> tuple[dict[str, tuple[str, str, bool]], dict[str, str]]:

    def child_text(parent: Any, name: str) -> str:
        child = parent.find(lambda tag: tag.name and tag.name.casefold() == name)
        return str(child.get_text(" ", strip=True)) if child is not None else ""

    contexts: dict[str, tuple[str, str, bool]] = {}
    seen_contexts = set()
    for context in soup.find_all(lambda tag: tag.name and tag.name.casefold() == "xbrli:context"):
        context_id = str(context.get("id") or "")
        if context_id in seen_contexts:
            contexts.pop(context_id, None)
            continue
        seen_contexts.add(context_id)
        if any(
            not node.name.casefold().startswith("xbrli:")
            or primary_namespace(node, "xbrli") != "http://www.xbrl.org/2003/instance"
            for node in (
                context,
                *context.find_all(
                    lambda tag: (
                        tag.name
                        and (
                            tag.name.casefold().startswith("xbrli:")
                            or tag.name.casefold().split(":")[-1]
                            in {
                                "entity",
                                "identifier",
                                "period",
                                "instant",
                                "startdate",
                                "enddate",
                                "segment",
                                "scenario",
                            }
                        )
                    )
                ),
            )
        ):
            continue
        contexts[context_id] = (
            child_text(context, "xbrli:instant"),
            child_text(context, "xbrli:identifier").zfill(10),
            context.find(
                lambda tag: tag.name and tag.name.casefold() in {"xbrli:segment", "xbrli:scenario"}
            )
            is None,
        )
    units: dict[str, str] = {}
    seen_units = set()
    for unit in soup.find_all(lambda tag: tag.name and tag.name.casefold() == "xbrli:unit"):
        unit_id = str(unit.get("id") or "")
        if unit_id in seen_units:
            units.pop(unit_id, None)
            continue
        seen_units.add(unit_id)
        children = unit.find_all(recursive=False)
        if (
            len(children) != 1
            or children[0].name.casefold() != "xbrli:measure"
            or any(
                primary_namespace(node, "xbrli") != "http://www.xbrl.org/2003/instance"
                for node in (unit, children[0])
            )
        ):
            continue
        measure = children[0]
        prefix, separator, denomination = measure.get_text(strip=True).partition(":")
        namespace = primary_namespace(measure, prefix)
        if separator and namespace == "http://www.xbrl.org/2003/iso4217":
            units[unit_id] = f"iso4217:{denomination}"
    return contexts, units


def inline_primary_number(item: Any) -> Decimal | None:
    """Decode only supported finite inline numbers, resolving QNames at the fact."""

    if str(item.name).casefold() != "ix:nonfraction" or primary_namespace(item, "ix") not in {
        "http://www.xbrl.org/2008/inlineXBRL",
        "http://www.xbrl.org/2013/inlineXBRL",
    }:
        return None

    if str(item.get("name") or "").startswith("us-gaap:") and not re.fullmatch(
        r"https?://fasb\.org/us-gaap/\d{4}", primary_namespace(item, "us-gaap") or ""
    ):
        return None

    for attribute, value in item.attrs.items():
        if attribute.split(":")[-1] == "nil" and (
            ":" not in attribute
            or primary_namespace(item, attribute.split(":")[0])
            != "http://www.w3.org/2001/XMLSchema-instance"
            or value not in {"false", "0"}
        ):
            return None
    raw = item.get_text(" ", strip=True).replace(",", "").replace("$", "")
    transform = str(item.get("format") or "")
    if transform:
        prefix, separator, name = transform.partition(":")
        resolved = primary_namespace(item, prefix)
        if not separator or resolved not in {
            "http://www.xbrl.org/inlineXBRL/transformation/2010-04-20",
            "http://www.xbrl.org/inlineXBRL/transformation/2011-07-31",
            "http://www.xbrl.org/inlineXBRL/transformation/2015-02-26",
            "http://www.xbrl.org/inlineXBRL/transformation/2020-02-12",
            "http://www.xbrl.org/inlineXBRL/transformation/2022-02-16",
        }:
            return None
        if (
            name == "fixed-zero"
            and resolved
            in {
                "http://www.xbrl.org/inlineXBRL/transformation/2020-02-12",
                "http://www.xbrl.org/inlineXBRL/transformation/2022-02-16",
            }
            and raw in {"—", "-", "–", "0"}
        ):
            raw = "0"
        elif name not in {"num-dot-decimal", "numdotdecimal"}:
            return None
        elif re.fullmatch(r"[0-9 ,\u00a0]*(?:\.[0-9 \u00a0]+)?", raw):
            raw = raw.replace(" ", "").replace("\u00a0", "")
    negative = raw.startswith("(") and raw.endswith(")")
    sign = str(item.get("sign") or "")
    scale_text = str(item.get("scale", "0"))
    if (
        sign not in {"", "+", "-"}
        or (sign == "-" and (negative or raw.startswith("-")))
        or (negative and raw[1:-1].startswith(("+", "-")))
        or not re.fullmatch(r"[+-]?\d{1,2}", scale_text)
        or abs(int(scale_text)) > 18
        or len(raw) > 250
        or not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", raw[1:-1] if negative else raw)
    ):
        return None
    value = Decimal(raw.strip("() ")) * (Decimal(10) ** int(scale_text))
    return -value if negative or sign == "-" else value


def inline_primary_values(
    table: Any,
    *,
    period_end: str,
    issuer_cik: str,
    contexts: dict[str, tuple[str, str, bool]],
    units: dict[str, str],
    require_aggregate_context: bool = False,
) -> dict[str, set[Decimal]]:
    """Read finite inline-XBRL facts from one exact table or row context/unit."""

    output: dict[str, set[Decimal]] = {}
    inline_items = (
        [table]
        if getattr(table, "name", "") == "ix:nonfraction"
        else table.find_all(lambda tag: tag.name and tag.name.casefold() == "ix:nonfraction")
    )
    for item in inline_items:
        if (
            (context := contexts.get(str(item.get("contextref") or ""))) is None
            or context[:2] != (period_end, issuer_cik)
            or (require_aggregate_context and not context[2])
            or units.get(str(item.get("unitref") or "")) != "iso4217:USD"
        ):
            continue
        concept = str(item.get("name") or "").removeprefix("us-gaap:")
        if (value := inline_primary_number(item)) is not None:
            output.setdefault(concept, set()).add(value)
    return output


def authenticated_primary_document(
    raw: RawDocument,
    companyfacts: dict[str, Any],
    *,
    accession: str,
    form: str | None,
) -> bool:
    if not authenticated_sec_submission_document(raw, companyfacts, accession=accession, form=form):
        return False
    metadata = raw.provider_metadata
    parsed = urlparse(str(raw.canonical_url))
    accession_path = accession.replace("-", "")
    return bool(
        metadata.get("primary_document_resolved") is True
        and str(metadata.get("primary_document") or "") == parsed.path.rsplit("/", 1)[-1]
        and parsed.path.startswith(
            f"/Archives/edgar/data/{int(str(companyfacts.get('cik') or '').zfill(10))}/"
            f"{accession_path}/"
        )
    )


def authenticated_sec_submission_document(
    raw: RawDocument,
    companyfacts: dict[str, Any],
    *,
    accession: str,
    form: str | None,
) -> bool:
    issuer_cik = str(companyfacts.get("cik") or "").zfill(10)
    if len(issuer_cik) != 10 or not issuer_cik.isdigit():
        return False
    metadata = raw.provider_metadata
    parsed = urlparse(str(raw.canonical_url))
    expected_path = f"/Archives/edgar/data/{int(issuer_cik)}/"
    return bool(
        raw.provider_id == accession
        and raw.source_name == "sec_edgar"
        and raw.source_type == SourceType.SEC
        and raw.evidence_tier == EvidenceTier.PRIMARY
        and metadata.get("authenticated_origin") == "https://www.sec.gov"
        and str(metadata.get("accession") or "") == accession
        and str(metadata.get("issuer_cik") or "").zfill(10) == issuer_cik
        and (form is None or str(metadata.get("form") or "") == form)
        and parsed.scheme == "https"
        and parsed.netloc == "www.sec.gov"
        and parsed.path.startswith(expected_path)
    )


def primary_proof(raw: RawDocument) -> dict[str, Any]:
    return {
        "contract": "sec-primary-financial-presentation.v1",
        "accession": raw.provider_id,
        "source_url": str(raw.canonical_url),
        "accepted_at": raw.published_at.isoformat(),
        "raw_sha256": sha256(raw.raw_bytes).hexdigest(),
    }


def primary_duration_rows(
    soup: BeautifulSoup, period: dict[str, Any], issuer: str
) -> tuple[dict[str, tuple[str, str, bool]], dict[str, str]]:
    contexts, units = primary_contexts_and_units(soup)
    selected = {
        str(context.get("id")): contexts[str(context.get("id"))]
        for context in soup.find_all("xbrli:context")
        if contexts.get(str(context.get("id"))) == ("", issuer, True)
        and (start := context.find("xbrli:startdate")) is not None
        and (end := context.find("xbrli:enddate")) is not None
        and (start.get_text(), end.get_text()) == (period["start"], period["end"])
    }
    return selected, units


@lru_cache(maxsize=256)
def _primary_hidden_projection(projection: str) -> bool:
    return _html_to_text(projection.encode())[0] != "visible"


def primary_hidden_element(element: Tag) -> bool:
    # Reuse document visibility without changing its global normalization fingerprint.
    if element.name == "[document]":
        return False
    projection = Tag(name=element.name, attrs=element.attrs)
    if element.name in {"tr", "head"}:
        cell = Tag(name={"tr": "td", "head": "title"}[element.name])
        cell.append("visible")
        projection.append(cell)
    else:
        projection.append("visible")
    return _primary_hidden_projection(str(projection))


def primary_signed_row(
    row: Any,
    concept: str,
    issuer: str,
    contexts: dict[str, tuple[str, str, bool]],
    units: dict[str, str],
    period_end: str = "",
    *,
    require_aggregate_context: bool = True,
) -> dict[str, Any] | None:
    items = row.find_all("ix:nonfraction", attrs={"contextref": set(contexts)})
    expected_name = concept if ":" in concept else f"us-gaap:{concept}"
    expected = [item for item in items if item.get("name") == expected_name]
    if not expected or (cell := expected[0].find_parent("td")) is None:
        return None
    item = expected[0]
    cell_items = cell.find_all("ix:nonfraction")
    # An exactly co-tagged displayed amount is one observation, not two operands.
    if (len(items) != 1 or len(cell_items) != 1) and (
        len(items) != 2
        or len(cell_items) != 2
        or any(not any(fact is selected for selected in items) for fact in cell_items)
        or {fact.get("name") for fact in items}
        not in (
            {expected_name},
            {
                "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                "us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
            },
        )
        or not any(parent is items[0] for parent in items[1].parents)
        or any(
            items[0].get(attribute) != items[1].get(attribute)
            for attribute in ("contextref", "unitref", "scale", "sign", "format", "decimals")
        )
        or any(inline_primary_number(fact) is None for fact in items)
        or inline_primary_number(items[0]) != inline_primary_number(items[1])
        or any(
            primary_hidden_element(element) for fact in items for element in (fact, *fact.parents)
        )
    ):
        return None
    if any(primary_hidden_element(element) for element in (item, *item.parents)):
        return None
    if item.get("xsi:nil", "false") not in {"false", "0"}:
        return None
    values = inline_primary_values(
        row,
        period_end=period_end,
        issuer_cik=issuer,
        contexts=contexts,
        units=units,
        require_aggregate_context=require_aggregate_context,
    ).get(concept, set())
    if len(values) != 1 or (cell := item.find_parent("td")) is None:
        return None
    cells = [
        cell for cell in row.find_all("td", recursive=False) if not primary_hidden_element(cell)
    ]
    displayed = re.sub(r"[\s,$\u200b]", "", cell.get_text(" ", strip=True))
    # Some SEC tables put the closing parenthesis in the immediately next cell.
    index = next(index for index, entry in enumerate(cells) if entry is cell)
    if displayed.startswith("(") and not displayed.endswith(")"):
        if index + 1 >= len(cells) or cells[index + 1].get_text(strip=True) != ")":
            return None
        displayed += ")"
    try:
        tagged = next(iter(values))
        signed = Decimal("0" if displayed in {"—", "-", "–"} else displayed.strip("()")) * Decimal(
            10
        ) ** int(item.get("scale", "0"))
        if displayed.startswith("(") and displayed.endswith(")"):
            signed = -signed
    except (InvalidOperation, ValueError):
        return None
    if not signed.is_finite() or abs(signed) != abs(tagged):
        return None
    return {
        "concept": concept,
        "context_id": item["contextref"],
        "source_text": " ".join(cells[0].stripped_strings).casefold(),
        "source_line": _html_to_text(str(row).encode())[0],
        "column_index": index,
        "scale": str(Decimal(10) ** int(item.get("scale", "0"))),
        "value": str(tagged),
        "cash_value": str(signed),
    }


def primary_earnings_namespace(item: Any) -> str | None:
    name = str(item.get("name") or "")
    if name.count(":") != 1:
        return None
    prefix, _ = name.split(":")
    for ancestor in (item, *item.parents):
        if f"xmlns:{prefix}" in getattr(ancestor, "attrs", {}):
            return str(ancestor[f"xmlns:{prefix}"])
    return None


def primary_earnings_row(
    row: Any, issuer: str, contexts: dict[str, tuple[str, str, bool]], units: dict[str, str]
) -> dict[str, Any] | None:
    items = row.find_all("ix:nonfraction", attrs={"contextref": set(contexts)})
    if len(items) != 1:
        return None
    item = items[0]
    name = str(item.get("name") or "")
    namespace = primary_earnings_namespace(item)
    if not namespace or (
        name.startswith("us-gaap:")
        and re.fullmatch(r"https?://fasb\.org/us-gaap/\d{4}", namespace) is None
    ):
        return None
    parsed = primary_signed_row(row, name.removeprefix("us-gaap:"), issuer, contexts, units)
    return parsed | {"namespace_uri": namespace} if parsed is not None else None


def primary_earnings_has_fact(table: Any, name: str, contexts: dict[str, Any]) -> bool:
    return any(
        str(item.get("name") or "").partition(":")[2] == name
        and re.fullmatch(
            r"https?://fasb\.org/us-gaap/\d{4}", primary_earnings_namespace(item) or ""
        )
        for item in table.find_all(
            "ix:nonfraction",
            attrs={
                "name": re.compile(r"[^:]+:" + re.escape(name) + r"$"),
                "contextref": set(contexts),
            },
        )
    )


def primary_earnings_other_income_ambiguous(statement: str, rows: list[dict[str, Any]]) -> bool:
    """Unknown source income cannot disappear through an unsupported QName or missing row."""
    pattern = re.compile(r"other.{0,20}?(income|expense)|investment.{0,10}?(income)", re.I)
    for row in rows:
        concept = str(row["concept"])
        standard = ":" not in concept or re.fullmatch(
            r"https?://fasb\.org/us-gaap/\d{4}", str(row.get("namespace_uri") or "")
        )
        if (
            standard
            and concept.rsplit(":", 1)[-1]
            in {"OtherOperatingIncomeExpenseNet", "OtherNonoperatingIncomeExpense"}
            and Decimal(row["value"]) > 0
        ):
            return True
    bound_rows = {row["source_line"]: row for row in rows}
    for line in statement.splitlines():
        label, _, cells = line.partition("|")
        signal = pattern.search(label)
        if signal is None or not re.search(r"\d", cells):
            continue
        selected = bound_rows.get(line)
        if selected is None:
            return True  # No selected-period cell; comparative amounts cannot substitute.
        if (
            (
                ":" not in str(selected["concept"])
                or re.fullmatch(
                    r"https?://fasb\.org/us-gaap/\d{4}", str(selected.get("namespace_uri") or "")
                )
            )
            and str(selected["concept"]).rsplit(":", 1)[-1]
            in {"OtherOperatingIncomeExpenseNet", "OtherNonoperatingIncomeExpense"}
            and Decimal(selected["value"]) <= 0
        ):
            continue  # Standard negative Income(Expense) is a cost, even with opposite display.
        direction = -1 if "expense" in signal.groups() else 1
        if direction * Decimal(selected["cash_value"]) > 0 or (
            not (
                ":" not in str(selected["concept"])
                or re.fullmatch(
                    r"https?://fasb\.org/us-gaap/\d{4}", str(selected.get("namespace_uri") or "")
                )
            )
            and direction == 1
            and Decimal(selected["value"]) > 0
        ):
            return True
    return False


def treasury_duration_context(context: Any, issuer: str) -> tuple[str, str] | None:
    """Check the complete context shape before interpreting a statement-only detail."""
    if context is None or [x.name for x in context.find_all(recursive=False)] != [
        "xbrli:entity",
        "xbrli:period",
    ]:
        return None
    entity, period = context.find_all(recursive=False)
    if (
        [x.name for x in entity.find_all(recursive=False)]
        not in (["xbrli:identifier"], ["xbrli:identifier", "xbrli:segment"])
        or [x.name for x in period.find_all(recursive=False)]
        != ["xbrli:startdate", "xbrli:enddate"]
        or entity.find("xbrli:identifier").get("scheme") != "http://www.sec.gov/CIK"
        or entity.find("xbrli:identifier").get_text() != issuer
        or any(
            node.find(recursive=False) is not None
            for node in (entity.find("xbrli:identifier"), *period.find_all(recursive=False))
        )
        or any(
            primary_namespace(node, "xbrli") != "http://www.xbrl.org/2003/instance"
            for node in (context, entity, period, *period.find_all(recursive=False))
        )
    ):
        return None
    bounds = tuple(child.get_text() for child in period.find_all(recursive=False))
    if not all(value and date.fromisoformat(value) for value in bounds):
        return None
    return bounds[0], bounds[1]
