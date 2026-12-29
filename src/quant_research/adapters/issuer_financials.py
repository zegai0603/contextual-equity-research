"""Bounded free issuer-report originals and central-bank reference FX."""

import asyncio
import calendar
import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any
from urllib.parse import quote, urljoin, urlsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from quant_research.adapters.http import RateLimitedHttpClient, https_origin
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.normalize import PdfFontDependency, _html_to_text

# A reviewed distributor identity is source provenance, never financial qualification.
ISSUER_DISTRIBUTORS = {"0000924613": ("Nokia Oyj", "Nokia Corporation")}
DISTRIBUTOR_ORIGIN = "https://rss.globenewswire.com"
ATTACHMENT_ORIGIN = "https://ml-eu.globenewswire.com"
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
ECB_NAMESPACE = "http://www.ecb.int/vocabulary/2002-08-01/eurofxref"

# Reviewed source locations and nontext interpretations, never a report/issuer exemption.
ISSUER_FONT_LIBRARIES: dict[str, dict[str, Any]] = {
    "0000021076": {
        "issuer_name": "The Clorox Company",
        "year": 2026,
        "index_url": "https://investors.thecloroxcompany.com/feed/FinancialReport.svc/"
        "GetFinancialReportList?LanguageId=1&reportTypes=Annual+Report&reportSubType=Annual+Report&"
        "reportSubTypeList=Annual+Report&pageSize=2&pageNumber=0&includeTags=true&year=2026&"
        "excludeSelection=1",
        "index_document_title": "Executive Summary",
        "attachment_origin": "https://s204.q4cdn.com",
        "attachment_prefix": "/178752512/files/doc_financials/2026/ar/",
        "maximum_font_bytes": 20_000_000,
        "interpreted_paint": {
            "pages": 28,
            "images_sha256": "1e2b6371c65cdbd929c0295cc73f373e99bdf939e61bfd7e565570ea839b6d6b",
            "vectors_sha256": "1f977d15270b8df3de5409fd4d1383a0e3cbfe5e413f5aae0cbb8a9fc2c8a2d5",
            "clipped_glyphs_sha256": (
                "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
            ),
            "reviewed_content_sha256": (
                "40a67c76938354c4780dce9c45d2a4b3edc6791b806a1c1c85d2382b591c2e70"
            ),
        },
        "interpreted_at": "2026-10-14T00:58:09.100331+00:00",
        "interpretation": "All28 original pages:7 exact primary-image transcripts;124 mixed "
        "image executions and source vectors;18 exact punctuation/ligature programs and "
        "18 chart labels bound to82 actual rotated glyph invocations. Photographic microcopy "
        "has finite nonfinancial interpretation. Changed/unaccounted content refuses.",
    },
    "0000703351": {
        "issuer_name": "Brinker International, Inc.",
        "year": 2026,
        "index_url": "https://investors.brinker.com/financials/annual-reports/default.aspx",
        "attachment_origin": "https://s21.q4cdn.com",
        "attachment_prefix": "/420141687/files/",
        "reviewed_replay": {
            "original_sha256": "9851a03ccba784e2042678445c7b2c60b3fc50b49203a8d2f5f9ca2e8e60d028",
            "decoder_sha256": "6cb19d67e24515eeac3e072f7f8b72a9374571b50a0de8f2561adc2c4205309d",
            "normalization_contract_sha256": (
                "8e59029e94606eeed85816a4f8f0b6d42c42e257fe03fe887870fcbd3724666c"
            ),
            "normalized_text_sha256": (
                "ae58144afddcca335a5de82995d1a523f3bfabc66ab181388af1eeb94764f82e"
            ),
            "section_offsets_sha256": (
                "b02e9b494df277c3399e4e788e7f6e54684d14d069af703fad69669c3449e23a"
            ),
            "font_sha256": "652b42ab8fd87e642b13e8877ac0f288754cc164a1d5c44adc5fef0593b44049",
            "fonttools_version": "4.60.1",
            "profile_sha256": "85123ee2282131f327f84cc03551786d6d0716940aea4bb0150aed36b6f0d9a3",
        },
        "interpreted_paint": {
            "pages": 100,
            "images_sha256": "d2dc08df9f29938abe65eaad7526071e589ac1fd905886c5977f0b1412d6038f",
            "vectors_sha256": "bc2f60e3f11674faab04a6f027773ca6c34f1d665f1cfcdb6e1b19f2494f0347",
        },
        "interpreted_at": "2026-10-13T21:53:51+00:00",
        "interpretation": (
            "Executed logos on pages 1/5/100; CEO signature on page 4; shareholder-return "
            "graph on page 33 duplicates the decoded source table; exact remaining rules "
            "and rectangles. Added, changed or unaccounted paint is unsupported."
        ),
    },
    "0000799233": {
        "issuer_name": "Heartland Express",
        "year": 2025,
        "published_year": 2026,
        "index_url": "https://www.heartlandexpress.com/financials",
        "index_title": "Financial Information — Heartland Express",
        "annual_link_texts": ["2025", "2025 Annual Report"],
        "attachment_origin": "https://www.heartlandexpress.com",
        "attachment_prefix": "/s/Heartland-Express-Annual-Report-2025.pdf",
        "redirect_origin": "https://static1.squarespace.com",
        "redirect_pattern": "https://static1\\.squarespace\\.com/static/55bb7b86e4b07fa7600fb97b/t/[0-9a-f]{24}/[0-9]{13}/Heartland\\+Express\\+Annual\\+Report\\+2025\\.pdf",
        "maximum_font_bytes": 10000000,
        "reviewed_replay": {
            "original_sha256": "1b5d007a9fad8174451a6176de4ce6c1308f6c61448b7475d3343d11503e5166",
            "decoder_sha256": "6cb19d67e24515eeac3e072f7f8b72a9374571b50a0de8f2561adc2c4205309d",
            "normalization_contract_sha256": (
                "8e59029e94606eeed85816a4f8f0b6d42c42e257fe03fe887870fcbd3724666c"
            ),
            "normalized_text_sha256": (
                "744450332ef136725a497f792a1afbe4e98fca93311fb96d308e051a1715987f"
            ),
            "section_offsets_sha256": (
                "38edb85dacda1be2e6a723c540a12f4d22adc7ab7bae7ccade1f091a553e639b"
            ),
            "font_sha256": "6f0908c39e005d0042bea2f1a1e3e464850d94a7412b449aa1bfa1671bb7e54e",
            "fonttools_version": "4.60.1",
            "profile_sha256": "7de5e2e7c7c067ab5da763c9306f1436b47270925573ea2b4034da0cc8b3c7ba",
        },
        "interpreted_paint": {
            "pages": 76,
            "images_sha256": "9c55110a156f80ad940cb039b79f611c005db53f92f1730b3f12cf2e77f5e7cf",
            "vectors_sha256": "0e19db3370d22e19a148bb7e4dc72cbef8750b9b1c7af5c7dacad468de0acea4",
            "clipped_glyphs_sha256": (
                "d3c2e26b15f2be19bfc94d90e528cfd491b11b94e9e66c741e750a249ec271ef"
            ),
            "reviewed_content_sha256": (
                "8446c26837380e57290e024892a80251d14f41a01234ef1346b4e766db839dac"
            ),
        },
        "interpreted_at": "2026-10-13T23:09:11.218306+00:00",
        "interpretation": "All 76 original pages: 22 exact image-only primary transcripts; "
        "20 reviewed "
        "mixed images and exact vectors; source glyphs remain authoritative. Added, "
        "changed or unaccounted paint is unsupported.",
    },
}


def issuer_font_profile(anchor: RawDocument) -> dict[str, Any] | None:
    issuer = str(anchor.provider_metadata.get("issuer_cik", "")).zfill(10)
    profile = ISSUER_FONT_LIBRARIES.get(issuer)
    if (
        profile is None
        or anchor.source_name != "sec_edgar"
        or anchor.source_type != SourceType.SEC
        or anchor.provider_metadata.get("form") != "ARS"
        or "pdf" not in anchor.content_type.lower()
        or anchor.published_at.year != profile.get("published_year", profile["year"])
    ):
        return None
    return profile


def issuer_font_attachment(index: RawDocument, anchor: RawDocument) -> str:
    profile = issuer_font_profile(anchor)
    issuer = str(anchor.provider_metadata.get("issuer_cik", "")).zfill(10)
    if (
        profile is None
        or str(index.canonical_url) != profile["index_url"]
        or index.source_name != "issuer_ir"
        or index.source_type != SourceType.ISSUER_IR
        or index.evidence_tier != EvidenceTier.PRIMARY
        or index.provider_metadata.get("authenticated_origin") != https_origin(profile["index_url"])
        or index.provider_metadata.get("issuer_cik") != issuer
        or index.provider_metadata.get("financial_source_role") != "pdf_font_index"
        or index.provider_metadata.get("sec_anchor_accession") != anchor.provider_id
        or index.provider_metadata.get("sec_anchor_sha256") != sha256(anchor.raw_bytes).hexdigest()
        or len(index.raw_bytes) > 1_000_000
    ):
        raise ValueError("untrusted original-font index")
    if "index_document_title" in profile:
        payload = json.loads(index.raw_bytes)
        rows = payload.get("GetFinancialReportListResult") if isinstance(payload, dict) else None
        if (
            "json" not in index.content_type.lower()
            or not isinstance(rows, list)
            or len(rows) != 1
            or not isinstance(rows[0], dict)
            or rows[0].get("ReportYear") != profile["year"]
            or rows[0].get("ReportTitle") != f"{profile['year']} Annual Report"
            or rows[0].get("ReportSubType") != "Annual Report"
            or rows[0].get("LanguageId") != 1
        ):
            raise ValueError("original-font annual report is missing or ambiguous")
        documents = rows[0].get("Documents")
        if (
            not isinstance(documents, list)
            or not documents
            or not all(isinstance(row, dict) for row in documents)
        ):
            raise ValueError("original-font document inventory differs")
        selected = [
            row for row in documents if row.get("DocumentTitle") == profile["index_document_title"]
        ]
        if (
            len(selected) != 1
            or any(
                selected[0].get(key) != value
                for key, value in {
                    "DocumentFileType": "PDF",
                    "DocumentType": "File",
                    "LanguageId": 1,
                }.items()
            )
            or not isinstance(selected[0].get("DocumentPath"), str)
        ):
            raise ValueError("original-font attachment is missing or ambiguous")
        # ReportDate is an edition label, never the dependency's observation clock.
        return _font_attachment_url(selected[0]["DocumentPath"], profile)
    soup = BeautifulSoup(index.raw_bytes, "lxml")
    try:
        if soup.title is None or " ".join(soup.title.get_text().split()) != profile.get(
            "index_title", profile["issuer_name"] + " - Financial Info - Annual Reports"
        ):
            raise ValueError("original-font index issuer differs")
        if "annual_link_texts" in profile:
            labels = profile["annual_link_texts"]
            links = [
                a
                for a in soup.find_all("a", href=True)
                if a["href"] and " ".join(a.get_text().split()) in labels
            ]
            if len(links) != len(labels) or {" ".join(a.get_text().split()) for a in links} != set(
                labels
            ):
                raise ValueError("original-font annual report is missing or ambiguous")
        else:
            label = (
                f"Annual Report of {profile['year']} Annual Report, PDF file, opens in new window"
            )
            links = soup.find_all("a", attrs={"aria-label": label}, href=True)
            if len(links) != 1 or links[0].get("title") != label:
                raise ValueError("original-font annual report is missing or ambiguous")
        if any(
            node.has_attr("hidden")
            or re.search(
                r"display\s*:\s*none|visibility\s*:\s*hidden", str(node.get("style", "")), re.I
            )
            for link in links
            for node in [link, *link.parents]
        ):
            raise ValueError("original-font index link is hidden")
        urls = {urljoin(str(profile["index_url"]), str(link["href"])) for link in links}
        if len(urls) != 1:
            raise ValueError("original-font annual report is missing or ambiguous")
        return _font_attachment_url(urls.pop(), profile)
    finally:
        soup.decompose()


def _font_attachment_url(url: str, profile: dict[str, Any]) -> str:
    parsed = urlsplit(url)
    if (
        https_origin(url) != profile["attachment_origin"]
        or not parsed.path.startswith(profile["attachment_prefix"])
        or not parsed.path.lower().endswith(".pdf")
        or parsed.query
        or parsed.fragment
        or "%" in parsed.path
        or any(part in {".", ".."} for part in parsed.path.split("/"))
    ):
        raise ValueError("untrusted original-font attachment")
    return url


def issuer_font_dependency(
    anchor: RawDocument, index: RawDocument, font: RawDocument
) -> PdfFontDependency:
    profile = issuer_font_profile(anchor)
    attachment = issuer_font_attachment(index, anchor)
    if (
        profile is None
        or str(font.canonical_url) != attachment
        or font.source_name != "issuer_ir"
        or font.source_type != SourceType.ISSUER_IR
        or font.evidence_tier != EvidenceTier.PRIMARY
        or "pdf" not in font.content_type.lower()
        or not font.raw_bytes.startswith(b"%PDF-")
        or len(font.raw_bytes) > profile.get("maximum_font_bytes", 5_000_000)
        or font.provider_metadata.get("authenticated_origin") != profile["attachment_origin"]
        or (
            "redirect_pattern" in profile
            and re.fullmatch(
                profile["redirect_pattern"],
                str(font.provider_metadata.get("authenticated_final_url", "")),
            )
            is None
        )
        or font.provider_metadata.get("financial_source_role") != "pdf_font_source"
        or font.provider_metadata.get("issuer_cik") != index.provider_metadata.get("issuer_cik")
        or font.provider_metadata.get("sec_anchor_accession") != anchor.provider_id
        or font.provider_metadata.get("sec_anchor_sha256") != sha256(anchor.raw_bytes).hexdigest()
        or font.provider_metadata.get("linked_font_index")
        != {
            "url": str(index.canonical_url),
            "raw_sha256": sha256(index.raw_bytes).hexdigest(),
            "provider_id": index.provider_id,
        }
    ):
        raise ValueError("original-font dependency differs")
    for source in (index, font):
        if (
            any(
                clock.utcoffset() is None
                for clock in (
                    source.published_at,
                    source.effective_at,
                    source.first_seen_at,
                    source.retrieved_at,
                )
            )
            or not source.published_at
            <= source.first_seen_at
            <= source.retrieved_at
            <= datetime.now(UTC)
            or source.effective_at != source.published_at
        ):
            raise ValueError("original-font dependency observation differs")
    return PdfFontDependency(
        index,
        font,
        dict(profile["interpreted_paint"]),
        datetime.fromisoformat(profile["interpreted_at"]),
    )


def _report_title(issuer_name: str, period_end: date) -> re.Pattern[str]:
    quarter = (period_end.month + 2) // 3
    return re.compile(
        rf"{re.escape(issuer_name)} (?:Interim )?Report for Q{quarter}"
        rf"(?: and (?:Half Year|nine months))? {period_end.year}",
        re.I,
    )


def issuer_report_identity(raw: RawDocument) -> tuple[str, date] | None:
    issuer = str(raw.provider_metadata.get("issuer_cik", "")).zfill(10)
    if issuer not in ISSUER_DISTRIBUTORS or raw.provider_metadata.get("form") not in {
        "6-K",
        "6-K/A",
    }:
        return None
    text = _html_to_text(raw.raw_bytes)[0]
    matches = set(
        re.findall(r"Report for Q([1-3])(?: and (?:Half Year|nine months))? (20\d{2})", text, re.I)
    )
    if len(matches) != 1:
        return None
    quarter, year = next(iter(matches))
    month = int(quarter) * 3
    return issuer, date(int(year), month, calendar.monthrange(int(year), month)[1])


def ecb_reference_rate(raw: RawDocument, *, source_currency: str = "EUR") -> tuple[date, Decimal]:
    """Return USD per native currency from one authenticated ECB reference day."""
    if source_currency not in {"EUR", "GBP", "CAD"}:
        raise ValueError("unsupported ECB equity currency pair")
    if (
        str(raw.canonical_url) != ECB_URL
        or raw.source_name != "ecb_fx"
        or raw.source_type != SourceType.MARKET_DATA
        or raw.evidence_tier != EvidenceTier.PRIMARY
        or raw.provider_metadata.get("authenticated_origin") != "https://www.ecb.europa.eu"
        or len(raw.raw_bytes) > 100_000
        or re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", raw.raw_bytes, re.I)
    ):
        raise ValueError("untrusted ECB reference source")
    root = ElementTree.fromstring(raw.raw_bytes)
    envelope = "http://www.gesmes.org/xml/2002-08-01"
    if (
        root.tag != f"{{{envelope}}}Envelope"
        or root.findtext(f"{{{envelope}}}Sender/{{{envelope}}}name") != "European Central Bank"
        or any(
            clock.utcoffset() is None
            for clock in (raw.published_at, raw.effective_at, raw.first_seen_at, raw.retrieved_at)
        )
    ):
        raise ValueError("invalid ECB envelope or observation clock")
    days = root.findall(f".//{{{ECB_NAMESPACE}}}Cube[@time]")
    if len(days) != 1:
        raise ValueError("ambiguous ECB reference date")
    if any(n.get("currency") == "EUR" for n in days[0]):
        raise ValueError("ambiguous ECB reference base currency")
    rates = {"EUR": Decimal(1)}
    for currency in {"USD", source_currency} - {"EUR"}:
        nodes = days[0].findall(f"{{{ECB_NAMESPACE}}}Cube[@currency='{currency}']")
        if len(nodes) != 1:
            raise ValueError("missing or ambiguous ECB reference leg")
        value = nodes[0].get("rate", "")
        if len(value) > 32 or not re.fullmatch(r"\d+(?:\.\d+)?", value):
            raise ValueError("invalid ECB reference rate")
        rates[currency] = Decimal(value)
        if not rates[currency].is_finite() or rates[currency] <= 0:
            raise ValueError("invalid ECB reference rate")
    day = date.fromisoformat(days[0].attrib["time"])
    if day > raw.retrieved_at.astimezone(UTC).date():
        raise ValueError("invalid ECB reference observation")
    return day, rates["USD"] / rates[source_currency]


def issuer_release_attachment(raw: RawDocument, issuer: str, period_end: date) -> str:
    if (
        issuer not in ISSUER_DISTRIBUTORS
        or raw.source_name != "issuer_ir"
        or raw.source_type != SourceType.ISSUER_IR
        or raw.evidence_tier != EvidenceTier.PRIMARY
        or https_origin(str(raw.canonical_url)) != DISTRIBUTOR_ORIGIN
        or raw.provider_metadata.get("authenticated_origin") != DISTRIBUTOR_ORIGIN
    ):
        raise ValueError("untrusted issuer distributor")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        organization, issuer_name = ISSUER_DISTRIBUTORS[issuer]
        authors = {n.get("content") for n in soup.find_all("meta", attrs={"name": "author"})}
        titles = {n.get("content") for n in soup.find_all("meta", attrs={"name": "title"})}
        times = {
            n.get("content")
            for n in soup.find_all("meta", attrs={"property": "og:article:published_time"})
        }
        if any(
            clock.utcoffset() is None
            for clock in (raw.published_at, raw.effective_at, raw.first_seen_at, raw.retrieved_at)
        ):
            raise ValueError("unknown issuer release clock")
        if (
            authors != {organization}
            or len(titles) != 1
            or not _report_title(issuer_name, period_end).fullmatch(str(next(iter(titles))))
            or times != {raw.published_at.astimezone(UTC).isoformat().replace("+00:00", "Z")}
            or raw.effective_at != raw.published_at
            or period_end >= raw.published_at.astimezone(UTC).date()
        ):
            raise ValueError("issuer release identity/period/publication differs")
        links = {
            str(a["href"])
            for a in soup.find_all("a", href=True)
            if re.fullmatch(
                r"https://ml-eu\.globenewswire\.com/Resource/Download/[0-9a-f-]{36}", str(a["href"])
            )
        }
        if len(links) != 1:
            raise ValueError("issuer report attachment unavailable or ambiguous")
        return links.pop()
    finally:
        soup.decompose()


class IssuerFinancialSource:
    def __init__(self, user_agent: str) -> None:
        self.client = RateLimitedHttpClient(
            2,
            headers={"User-Agent": user_agent},
            retry_attempts=2,
            allowed_origins={DISTRIBUTOR_ORIGIN, ATTACHMENT_ORIGIN, "https://www.ecb.europa.eu"}
            | {https_origin(p["index_url"]) for p in ISSUER_FONT_LIBRARIES.values()}
            | {p["attachment_origin"] for p in ISSUER_FONT_LIBRARIES.values()}
            | {
                p["redirect_origin"]
                for p in ISSUER_FONT_LIBRARIES.values()
                if "redirect_origin" in p
            },
            max_response_bytes=5_000_000,
            total_deadline_seconds=20,
        )

    async def _raw(
        self,
        url: str,
        *,
        source: str,
        title: str,
        published_at: datetime | None = None,
        metadata: dict[str, Any] | None = None,
        maximum_bytes: int | None = None,
        final_url_pattern: str | None = None,
    ) -> RawDocument:
        response = await self.client.get(url, max_response_bytes=maximum_bytes)
        observed = datetime.now(UTC)
        if final_url_pattern is not None:
            if re.fullmatch(final_url_pattern, str(response.url)) is None:
                raise ValueError("untrusted original-font response redirect")
            metadata = (metadata or {}) | {"authenticated_final_url": str(response.url)}
        return RawDocument(
            provider_id=sha256(
                (url + ":" + sha256(response.content).hexdigest()).encode()
            ).hexdigest(),
            source_name=source,
            source_type=SourceType.ISSUER_IR if source == "issuer_ir" else SourceType.MARKET_DATA,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=url,
            title=title,
            raw_bytes=response.content,
            content_type=response.headers.get("content-type", "application/octet-stream"),
            published_at=published_at or observed,
            effective_at=published_at or observed,
            first_seen_at=observed,
            retrieved_at=observed,
            provider_metadata={"authenticated_origin": https_origin(url)} | (metadata or {}),
        )

    async def font_report(self, anchor: RawDocument) -> PdfFontDependency | None:
        profile = issuer_font_profile(anchor)
        if profile is None:
            return None
        metadata = {
            "issuer_cik": str(anchor.provider_metadata["issuer_cik"]).zfill(10),
            "sec_anchor_accession": anchor.provider_id,
            "sec_anchor_sha256": sha256(anchor.raw_bytes).hexdigest(),
        }
        async with asyncio.timeout(40):
            index = await self._raw(
                profile["index_url"],
                source="issuer_ir",
                title=f"{profile['issuer_name']} official annual report index",
                metadata=metadata | {"financial_source_role": "pdf_font_index"},
                maximum_bytes=1_000_000,
            )
            attachment = issuer_font_attachment(index, anchor)
            font = await self._raw(
                attachment,
                source="issuer_ir",
                title=f"{profile['issuer_name']} original font-bearing annual report",
                metadata=metadata
                | {
                    "financial_source_role": "pdf_font_source",
                    "linked_font_index": {
                        "url": str(index.canonical_url),
                        "raw_sha256": sha256(index.raw_bytes).hexdigest(),
                        "provider_id": index.provider_id,
                    },
                },
                maximum_bytes=profile.get("maximum_font_bytes", 5_000_000),
                final_url_pattern=profile.get("redirect_pattern"),
            )
            return issuer_font_dependency(anchor, index, font)

    async def report(self, anchor: RawDocument) -> list[RawDocument]:
        identity = issuer_report_identity(anchor)
        if identity is None:
            return []
        issuer, period_end = identity
        organization, issuer_name = ISSUER_DISTRIBUTORS[issuer]
        encoded = quote(quote(organization, safe=""), safe="")
        index = f"{DISTRIBUTOR_ORIGIN}/en/search/organization/{encoded}"
        pattern = _report_title(issuer_name, period_end)
        async with asyncio.timeout(60):
            for page in range(1, 17):
                response = await self.client.get(f"{index}?page={page}", max_response_bytes=500_000)
                soup = BeautifulSoup(response.content, "lxml")
                links = {
                    urljoin(DISTRIBUTOR_ORIGIN, str(a["href"]))
                    for a in soup.find_all("a", href=True)
                    if pattern.fullmatch(a.get_text(" ", strip=True))
                }
                soup.decompose()
                if not links:
                    continue
                if len(links) != 1:
                    raise ValueError("ambiguous issuer report index")
                url = links.pop()
                if https_origin(url) != DISTRIBUTOR_ORIGIN or not urlsplit(url).path.startswith(
                    "/news-release/"
                ):
                    raise ValueError("untrusted issuer report index link")
                release = await self._raw(
                    url, source="issuer_ir", title=f"{issuer_name} financial release"
                )
                soup = BeautifulSoup(release.raw_bytes, "lxml")
                stamps = {
                    n.get("content")
                    for n in soup.find_all("meta", attrs={"property": "og:article:published_time"})
                }
                soup.decompose()
                if len(stamps) != 1:
                    raise ValueError("missing issuer release clock")
                stamp = datetime.fromisoformat(str(stamps.pop()).replace("Z", "+00:00"))
                if (
                    stamp.utcoffset() is None
                    or stamp > release.retrieved_at
                    or stamp.astimezone(UTC).date() != anchor.published_at.astimezone(UTC).date()
                ):
                    raise ValueError("issuer release does not match SEC current report date")
                metadata = {
                    "issuer_cik": issuer,
                    "report_period_end": period_end.isoformat(),
                    "sec_anchor_accession": anchor.provider_id,
                    "sec_anchor_sha256": sha256(anchor.raw_bytes).hexdigest(),
                }
                release = release.model_copy(
                    update={
                        "published_at": stamp,
                        "effective_at": stamp,
                        "provider_metadata": release.provider_metadata
                        | metadata
                        | {"financial_source_role": "issuer_release"},
                    }
                )
                attachment = issuer_release_attachment(release, issuer, period_end)
                pdf = await self._raw(
                    attachment,
                    source="issuer_ir",
                    title=f"{issuer_name} original financial report",
                    published_at=stamp,
                    metadata=metadata
                    | {
                        "financial_source_role": "issuer_report",
                        "linked_release": {
                            "url": str(release.canonical_url),
                            "raw_sha256": sha256(release.raw_bytes).hexdigest(),
                            "published_at": stamp.isoformat(),
                            "provider_id": release.provider_id,
                        },
                    },
                )
                if not pdf.raw_bytes.startswith(b"%PDF-"):
                    raise ValueError("issuer attachment is not an original PDF")
                return [release, pdf]
        raise ValueError("issuer financial report not found within bounded discovery")

    async def fx(self) -> RawDocument:
        raw = await self._raw(ECB_URL, source="ecb_fx", title="ECB EUR reference exchange rates")
        day, _ = ecb_reference_rate(raw)
        return raw.model_copy(
            update={
                "provider_metadata": raw.provider_metadata
                | {"rate_date": day.isoformat(), "financial_source_role": "reference_fx"}
            }
        )
