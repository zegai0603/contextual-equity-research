from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, time
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from bs4.element import Comment, NavigableString, PageElement, Tag
from pypdf import PdfReader
from pypdf.errors import LimitReachedError
from simhash import Simhash

from quant_research.domain.source_schemas import NormalizedDocument, RawDocument
from quant_research.processing import pdf_fallback
from quant_research.processing.reviewed_images import (
    IMAGE_INTERPRETATION_METADATA_KEY,
    ReviewedImageDependency,
)

PDF_DECODING_METADATA_KEY = "_contextual_pdf_decoding"


def _source_identity(document: RawDocument) -> dict[str, Any]:
    """Stable acquisition identity, excluding only later storage/normalization receipts."""
    value = document.model_dump(mode="json", exclude={"raw_bytes", "provider_metadata"})
    value["raw_sha256"] = sha256(document.raw_bytes).hexdigest()
    value["provider_metadata"] = {
        key: item
        for key, item in document.provider_metadata.items()
        if key
        not in {
            PDF_DECODING_METADATA_KEY,
            IMAGE_INTERPRETATION_METADATA_KEY,
            "_contextual_normalization_proof",
            "supplementary_document_id",
            "supplementary_object_key",
            "document_identity_sha256",
        }
    }
    return value


@dataclass(frozen=True)
class PdfFontDependency:
    """Explicit original font/index inputs; never replacement report text."""

    index: RawDocument
    font: RawDocument
    interpreted_paint: dict[str, Any]
    interpreted_at: datetime

    def receipt(self, original: RawDocument) -> dict[str, Any]:
        clocks = [
            clock
            for source in (original, self.index, self.font)
            for clock in (
                source.published_at,
                source.effective_at,
                source.first_seen_at,
                source.retrieved_at,
            )
        ]
        clocks.append(self.interpreted_at)
        if any(clock.utcoffset() is None for clock in clocks):
            raise ValueError("PDF decoding dependency has no acquisition timezone")
        from quant_research.processing import pdf_type3

        request: dict[str, Any] = {
            "original": _source_identity(original),
            "font_index": _source_identity(self.index),
            "font_source": _source_identity(self.font),
            "interpreted_paint": self.interpreted_paint,
            "interpreted_at": self.interpreted_at.isoformat(),
        }
        return {
            "contract": "pdf-type3-original-font-decoding.v1",
            "decoder_sha256": sha256(Path(pdf_type3.__file__).read_bytes()).hexdigest(),
            "normalization_contract_sha256": NORMALIZATION_CONTRACT_SHA256,
            "request_sha256": sha256(
                json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "original_sha256": request["original"]["raw_sha256"],
            "font_index": request["font_index"],
            "font_source": request["font_source"],
            "source_documents": {
                role: {
                    "document_id": source.provider_metadata.get("supplementary_document_id"),
                    "document_identity_sha256": source.provider_metadata.get(
                        "document_identity_sha256"
                    ),
                }
                for role, source in (("font_index", self.index), ("font_source", self.font))
            },
            "interpreted_paint": self.interpreted_paint,
            "interpreted_at": self.interpreted_at.isoformat(),
            "known_by": max(clocks).isoformat(),
        }


def reuse_pdf_normalization(
    original: RawDocument, dependency: PdfFontDependency, normalized: NormalizedDocument
) -> NormalizedDocument:
    """Validate a request-local executed result; never accept provider replacement text."""
    expected = dependency.receipt(original) | {
        "normalized_text_sha256": sha256(normalized.text.encode()).hexdigest(),
        "section_offsets_sha256": sha256(
            json.dumps(normalized.section_offsets, sort_keys=True).encode()
        ).hexdigest(),
    }
    if (
        normalized.sha256 != sha256(original.raw_bytes).hexdigest()
        or _source_identity(normalized.raw) != _source_identity(original)
        or normalized.raw.provider_metadata.get(PDF_DECODING_METADATA_KEY) != expected
    ):
        raise ValueError("cached PDF normalization differs from exact original/dependency request")
    return normalized


_SEC_DOCUMENT_START = re.compile(rb"<DOCUMENT>\s*", re.IGNORECASE)
_SEC_DOCUMENT_END = re.compile(rb"</DOCUMENT>", re.IGNORECASE)
_SEC_DOCUMENT_TYPE = re.compile(rb"<TYPE>\s*([^\r\n<]+)", re.IGNORECASE)
_SEC_TEXT_START = re.compile(rb"<TEXT>\s*", re.IGNORECASE)
_SEC_TEXT_END = re.compile(rb"</TEXT>", re.IGNORECASE)
_SEC_DOCUMENT_FILENAME = re.compile(rb"<FILENAME>\s*([^\r\n<]+)", re.IGNORECASE)


@dataclass(frozen=True)
class SecSubmissionDocument:
    document_type: str
    filename: str
    content: bytes
    document_span: tuple[int, int]
    content_span: tuple[int, int]


def sec_submission_documents(content: bytes) -> Iterator[SecSubmissionDocument]:
    """Return bounded SEC submission parts without changing their native bytes."""

    for document in _SEC_DOCUMENT_START.finditer(content):
        end_match = _SEC_DOCUMENT_END.search(content, document.end())
        if end_match is None:
            break
        document_end = end_match.start()
        header_end = min(document.end() + 8_192, document_end)
        type_match = _SEC_DOCUMENT_TYPE.search(content, document.end(), header_end)
        filename_match = _SEC_DOCUMENT_FILENAME.search(content, document.end(), header_end)
        text_open = _SEC_TEXT_START.search(content, document.end(), document_end)
        if type_match is None or text_open is None:
            continue
        text_close = _SEC_TEXT_END.search(content, text_open.end(), document_end)
        payload_end = text_close.start() if text_close is not None else document_end
        yield SecSubmissionDocument(
            document_type=type_match.group(1).decode("ascii", errors="ignore").strip().upper(),
            filename=(
                filename_match.group(1).decode("utf-8", errors="replace").strip()
                if filename_match is not None
                else ""
            ),
            content=content[text_open.end() : payload_end],
            document_span=(document.start(), end_match.end()),
            content_span=(text_open.end(), payload_end),
        )


def _html_to_text(content: bytes, *, xml: bool = False) -> tuple[str, dict[str, tuple[int, int]]]:
    soup = BeautifulSoup(content, "xml" if xml else "lxml")
    for element in list(soup.find_all(True)):
        if element.attrs is None:
            continue
        style = re.sub(r"\s+", "", str(element.get("style", "")).lower())
        if (
            element.name
            in {"head", "title", "script", "style", "noscript", "svg", "ix:hidden", "ix:header"}
            or (element.prefix == "ix" and element.name in {"hidden", "header"})
            or element.has_attr("hidden")
            or re.search(r"(?:^|;)(?:display:none|visibility:hidden)(?:!important)?(?:;|$)", style)
        ):
            element.decompose()
    sections: dict[str, tuple[int, int]] = {}
    parts: list[str] = []
    inline: list[str] = []
    position = 0

    def emit(text: str, *, heading: bool = False) -> None:
        nonlocal position
        text = "\n".join(" ".join(line.split()) for line in text.splitlines()).strip()
        text = re.sub(r"\n{3,}", "\n\n", text)
        if not text:
            return
        start = position
        parts.append(text)
        position += len(text) + 1
        if heading:
            sections[text[:120]] = (start, position - 1)

    def flush() -> None:
        emit(" ".join(inline))
        inline.clear()

    blocks = {
        "address",
        "article",
        "aside",
        "blockquote",
        "body",
        "caption",
        "dd",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "ul",
    }
    headings = {"h1", "h2", "h3", "h4", "h5", "h6"}

    def visit(element: PageElement) -> None:
        if isinstance(element, Comment):
            return
        if isinstance(element, NavigableString):
            inline.append(str(element))
            return
        if not isinstance(element, Tag):
            return
        if element.name in headings or element.name == "tr":
            flush()
            if element.name == "tr":
                cells = element.find_all(["th", "td"], recursive=False)
                emit(" | ".join(" ".join(cell.stripped_strings) for cell in cells))
            else:
                emit(" ".join(element.stripped_strings), heading=True)
            return
        boundary = element.name in blocks or element.name == "br"
        if boundary:
            flush()
        for child in element.children:
            visit(child)
        if boundary:
            flush()

    visit(soup.body or soup)
    flush()
    return "\n".join(parts), sections


def _plain_text(content: bytes) -> str:
    return content.decode("utf-8", errors="replace")


def _sec_submission_to_text(content: bytes) -> tuple[str, dict[str, tuple[int, int]]]:
    parts: list[str] = []
    sections: dict[str, tuple[int, int]] = {}
    position = 0
    for document in sec_submission_documents(content):
        document_type = document.document_type
        if document_type in {"GRAPHIC", "ZIP", "EXCEL", "PDF", "JSON", "XML", "XBRL"} or (
            document_type.startswith("EX-101")
        ):
            continue
        payload = document.content
        if payload.lstrip().upper().startswith((b"<PDF>", b"<GRAPHIC>")):
            continue
        head = payload[:8_192].lower()
        if any(marker in head for marker in (b"<html", b"<!doctype html", b"<table", b"<p")):
            text, document_sections = _html_to_text(payload)
        else:
            text, document_sections = _plain_text(payload), {}
        text = text.strip()
        if not text:
            continue
        if parts:
            position += 2
        parts.append(text)
        for name, (start, end) in document_sections.items():
            sections[f"{document_type}:{name}"] = (position + start, position + end)
        position += len(text)
    return "\n\n".join(parts), sections


def _pdf_to_text(
    content: bytes, *, dependency: PdfFontDependency | None = None, timeout_seconds: float = 30
) -> tuple[str, dict[str, tuple[int, int]]]:
    if dependency is not None:
        return _pdf_page_text(
            pdf_fallback.bounded_type3_pages(
                content,
                dependency.font.raw_bytes,
                dependency.interpreted_paint,
                timeout_seconds=timeout_seconds,
            )
        )
    reader = PdfReader(BytesIO(content))
    page_count = 0
    extracted: list[str] = []
    limited = False
    try:
        page_count = len(reader.pages)
        for page in reader.pages:
            try:
                extracted.append(
                    page.extract_text(extraction_mode="layout", layout_mode_strip_rotated=False)
                    or ""
                )
            except ZeroDivisionError:
                # Some valid PDF fonts have zero space width; plain extraction still reads them.
                extracted.append(page.extract_text() or "")
    except LimitReachedError:
        limited = True
    finally:
        reader.close()
    if limited:
        extracted = pdf_fallback.bounded_pdf_pages(content, page_count)
    return _pdf_page_text(extracted)


def _pdf_page_text(extracted: list[str]) -> tuple[str, dict[str, tuple[int, int]]]:
    pages: list[str] = []
    offsets: dict[str, tuple[int, int]] = {}
    position = 0
    for page_number, text in enumerate(extracted, start=1):
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if text:
            if pages:
                position += 1
            pages.append(text)
        offsets[f"page:{page_number}"] = (position, position + len(text))
        position += len(text)
    return "\n".join(pages), offsets


def _market_session(document: RawDocument) -> str:
    eastern = document.effective_at.astimezone(ZoneInfo("America/New_York"))
    if eastern.weekday() >= 5:
        return "weekend"
    if eastern.time() < time(9, 30):
        return "pre_market"
    if eastern.time() <= time(16, 0):
        return "regular"
    return "after_hours"


def normalize_document(
    document: RawDocument,
    *,
    pdf_font_dependency: PdfFontDependency | None = None,
    image_dependency: ReviewedImageDependency | None = None,
    timeout_seconds: float = 30,
) -> NormalizedDocument:
    content_type = document.content_type.lower()
    if pdf_font_dependency is not None and "pdf" not in content_type:
        raise ValueError("PDF font dependency supplied to another representation")
    if pdf_font_dependency is not None and image_dependency is not None:
        raise ValueError("ambiguous source interpretation")
    is_xml = "xml" in content_type or document.raw_bytes.lstrip().startswith(b"<?xml")
    if image_dependency is not None:
        text, sections = image_dependency.text_and_sections(document)
    elif b"<SEC-DOCUMENT>" in document.raw_bytes[:4_096].upper() or (
        document.source_name == "sec_edgar"
        and document.raw_bytes.lstrip().upper().startswith(b"<DOCUMENT>")
    ):
        text, sections = _sec_submission_to_text(document.raw_bytes)
    elif "html" in content_type or is_xml:
        text, sections = _html_to_text(document.raw_bytes, xml=is_xml)
    elif "pdf" in content_type:
        text, sections = _pdf_to_text(
            document.raw_bytes, dependency=pdf_font_dependency, timeout_seconds=timeout_seconds
        )
    else:
        text, sections = _plain_text(document.raw_bytes), {}
    if image_dependency is None:
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
    # Preserve unknown glyph positions; PostgreSQL text cannot store U+0000.
    text = text.replace("\x00", "\ufffd")
    sections = {name.replace("\x00", "\ufffd"): span for name, span in sections.items()}
    metadata = {
        key: value
        for key, value in document.provider_metadata.items()
        if key not in {PDF_DECODING_METADATA_KEY, IMAGE_INTERPRETATION_METADATA_KEY}
    }
    if pdf_font_dependency is not None:
        metadata[PDF_DECODING_METADATA_KEY] = pdf_font_dependency.receipt(document) | {
            "normalized_text_sha256": sha256(text.encode()).hexdigest(),
            "section_offsets_sha256": sha256(
                json.dumps(sections, sort_keys=True).encode()
            ).hexdigest(),
        }
    if image_dependency is not None:
        metadata[IMAGE_INTERPRETATION_METADATA_KEY] = image_dependency.receipt(document) | {
            "normalized_text_sha256": sha256(text.encode()).hexdigest(),
            "section_offsets_sha256": sha256(
                json.dumps(sections, sort_keys=True).encode()
            ).hexdigest(),
        }
    if metadata != document.provider_metadata:
        document = document.model_copy(update={"provider_metadata": metadata})
    digest = sha256(document.raw_bytes).hexdigest()
    fingerprint = Simhash(text.lower().split()).value
    signed_fingerprint = fingerprint if fingerprint < 2**63 else fingerprint - 2**64
    return NormalizedDocument(
        raw=document,
        text=text,
        sha256=digest,
        simhash=signed_fingerprint,
        market_session=_market_session(document),
        section_offsets=sections,
    )


NORMALIZATION_CONTRACT_SHA256 = sha256(
    Path(__file__).read_bytes()
    + Path(pdf_fallback.__file__).read_bytes()
    + b"\0"
    + "\0".join(
        f"{package}=={version(package)}"
        for package in ("beautifulsoup4", "lxml", "pypdf", "simhash")
    ).encode()
).hexdigest()
