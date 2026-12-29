"""Finite reviewed image text, reproduced from the complete SEC original."""

from __future__ import annotations

import binascii
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing import sec_delivery
from quant_research.processing.sec_delivery import _TERMINAL_DELIVERY_SCRIPT

IMAGE_INTERPRETATION_METADATA_KEY = "_contextual_image_interpretation"
_RECORD_BYTES = Path(__file__).with_name("reviewed_image_filings.json").read_bytes()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous reviewed image profile")
    return result


_RECORDS: dict[str, dict[str, Any]] = json.loads(_RECORD_BYTES, object_pairs_hook=_unique_object)
_INTERPRETER_BYTES = Path(__file__).read_bytes() + Path(sec_delivery.__file__).read_bytes()


def reviewed_image_profile(original: RawDocument) -> dict[str, Any] | None:
    profile = _RECORDS.get(original.provider_id)
    if (
        profile is None
        or original.source_name != "sec_edgar"
        or original.source_type != SourceType.SEC
        or original.evidence_tier != EvidenceTier.PRIMARY
        or original.provider_metadata.get("form") != profile["form"]
        or str(original.canonical_url)
        != profile.get("issuer_urls", {profile["issuer_cik"]: profile["primary_url"]}).get(
            original.provider_metadata.get("issuer_cik")
        )
        or "html" not in original.content_type.lower()
    ):
        return None
    return profile


def interpretation_contract_sha256(original: RawDocument) -> str:
    from quant_research.adapters import sec

    profile = reviewed_image_profile(original)
    if profile is None:
        raise ValueError("reviewed image source unavailable")
    return sha256(
        _INTERPRETER_BYTES
        + Path(sec.__file__).read_bytes()
        + json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _decode_graphic(content: bytes, filename: str) -> bytes:
    lines = content.splitlines()
    if (
        len(lines) < 3
        or lines[0] != ("begin 644 " + filename).encode()
        or lines[-2:] != [b"", b"end"]
    ):
        raise ValueError("reviewed image UU envelope differs")
    chunks = []
    for line in lines[1:-2]:
        count = (line[0] - 32) & 63 if line else 0
        if (
            not 1 <= count <= 45
            or not 1 <= len(line) <= 1 + 4 * ((count + 2) // 3)
            or any(not 32 <= byte <= 96 for byte in line)
        ):
            raise ValueError("reviewed image UU line differs")
        # The full hash binds SEC's trimmed zero spaces and unused final padding.
        chunks.append(binascii.a2b_uu(line[: (count * 4 + 5) // 3]))
    return b"".join(chunks)


@dataclass(frozen=True)
class ReviewedImageDependency:
    submission: RawDocument

    def validate_identity(self, original: RawDocument) -> None:
        profile = reviewed_image_profile(original)
        if profile is None:
            raise ValueError("reviewed image source unavailable")
        source = self.submission
        accepted = datetime.fromisoformat(profile["accepted_at"])
        accession = profile["accession"]
        urls = {
            profile["primary_url"].rsplit("/", 1)[0] + "/" + accession + ".txt",
            f"https://www.sec.gov/Archives/edgar/data/{int(profile['issuer_cik'])}/{accession}.txt",
        }
        if (
            source.source_name != "sec_edgar"
            or source.source_type != SourceType.SEC
            or source.evidence_tier != EvidenceTier.PRIMARY
            or source.provider_id not in {accession, accession + ":complete-submission"}
            or str(source.canonical_url) not in urls
            or source.content_type.partition(";")[0].strip().lower() != "text/plain"
            or source.provider_metadata.get("complete_submission") is not True
        ):
            raise ValueError("reviewed image complete original differs")
        for raw in (original, source):
            clocks = (raw.effective_at, raw.published_at, raw.first_seen_at, raw.retrieved_at)
            if (
                any(clock.utcoffset() is None for clock in clocks)
                or not accepted
                == clocks[0]
                == clocks[1]
                <= clocks[2]
                <= clocks[3]
                <= datetime.now(UTC)
                or (
                    raw is source
                    and raw.provider_metadata.get("issuer_cik") != profile["issuer_cik"]
                )
                or raw.provider_metadata.get("accession") != accession
                or raw.provider_metadata.get("form") != profile["form"]
                or raw.provider_metadata.get("authenticated_origin") != "https://www.sec.gov"
            ):
                raise ValueError("reviewed image attribution or clocks differ")

    def text_and_sections(self, original: RawDocument) -> tuple[str, dict[str, tuple[int, int]]]:
        from quant_research.adapters.sec import (
            reconciled_sec_acceptance_clock,
            sec_submission_header,
        )
        from quant_research.processing.normalize import sec_submission_documents

        self.validate_identity(original)
        profile = reviewed_image_profile(original)
        assert profile is not None
        source = self.submission
        accession = profile["accession"]
        accepted = datetime.fromisoformat(profile["accepted_at"])
        if (
            len(source.raw_bytes) != profile["complete_bytes"]
            or sha256(source.raw_bytes).hexdigest() != profile["complete_sha256"]
        ):
            raise ValueError("reviewed image complete original differs")
        header = sec_submission_header(source.raw_bytes)
        if (
            header is None
            or header.accession != accession
            or reconciled_sec_acceptance_clock(
                accepted,
                header,
                accession=accession,
                cik=original.provider_metadata["issuer_cik"],
                form=profile["form"],
            )
            is None
            or (
                (
                    bool(header.filer_ciks)
                    or header.subject_company_ciks != tuple(profile["subject_company_ciks"])
                    or header.filed_by_ciks != tuple(profile["filed_by_ciks"])
                )
                if profile["form"] == "425"
                else header.filer_ciks != (profile["issuer_cik"],)
            )
            or header.form != profile["form"]
            or header.accepted_at != accepted
            or header.private_to_public
        ):
            raise ValueError("reviewed image complete header differs")
        parts = list(sec_submission_documents(source.raw_bytes))
        image_names = [page["html_image"]["src"] for page in profile["pages"]]
        complete_names = profile.get("complete_graphic_order", image_names)
        if (
            len(set(image_names)) != len(image_names)
            or len(complete_names) != len(image_names)
            or set(complete_names) != set(image_names)
        ):
            raise ValueError("reviewed image complete inventory differs")
        expected = [(profile["form"], profile["primary_document"])] + [
            ("GRAPHIC", name) for name in complete_names
        ]
        if [(part.document_type, part.filename) for part in parts] != expected:
            raise ValueError("reviewed image complete inventory differs")
        primary = _TERMINAL_DELIVERY_SCRIPT.sub(b"", original.raw_bytes)
        if primary.lstrip().startswith(b"<DOCUMENT>"):
            primary = sec_delivery.primary_document_content(
                primary, profile["form"], profile["primary_document"]
            )
        if (
            primary != parts[0].content
            or sha256(primary).hexdigest() != profile["primary_content_sha256"]
        ):
            raise ValueError("reviewed image primary frame differs")
        if "complete_graphic_order" in profile:
            from bs4 import BeautifulSoup

            frame = BeautifulSoup(primary, "html.parser")
            images = [dict(tag.attrs) for tag in frame.find_all("img")]
            frame.decompose()
            if images != [page["html_image"] for page in profile["pages"]]:
                raise ValueError("reviewed image execution order differs")
        pages = []
        sections = {}
        position = 0
        graphics = {part.filename: part for part in parts[1:]}
        for number, page in enumerate(profile["pages"], 1):
            part = graphics[page["html_image"]["src"]]
            if sha256(part.content).hexdigest() != page["graphic_content_sha256"]:
                raise ValueError("reviewed image encoded original differs")
            image = _decode_graphic(part.content, part.filename)
            if (
                len(image) != page["image_bytes"]
                or sha256(image).hexdigest() != page["image_sha256"]
            ):
                raise ValueError("reviewed image pixels differ")
            width, height = page["size"]
            top = 0
            texts = []
            for region in page["regions"]:
                left, start, right, bottom = region["rectangle"]
                text = region["primary_text"]
                if (
                    (left, start, right) != (0, top, width)
                    or not top < bottom <= height
                    or not text.strip() == text
                    or sha256(text.encode()).hexdigest() != region["primary_text_sha256"]
                ):
                    raise ValueError("reviewed image region interpretation differs")
                texts.append(text)
                top = bottom
            if top != height:
                raise ValueError("reviewed image region coverage differs")
            page_text = "\n\n".join(texts)
            sections[f"page:{number}"] = (position, position + len(page_text))
            position += len(page_text) + 2
            pages.append(page_text)
        text = "\n\n".join(pages)
        if sha256(text.encode()).hexdigest() != profile["normalized_text_sha256"]:
            raise ValueError("reviewed image complete transcription differs")
        return text, sections

    def receipt(self, original: RawDocument) -> dict[str, Any]:
        from quant_research.processing.normalize import (
            NORMALIZATION_CONTRACT_SHA256,
            _source_identity,
        )

        self.text_and_sections(original)
        profile = reviewed_image_profile(original)
        assert profile is not None
        source = self.submission
        review = datetime.fromisoformat(profile["reviewed_at"])
        clocks = [
            clock
            for raw in (original, source)
            for clock in (raw.published_at, raw.effective_at, raw.first_seen_at, raw.retrieved_at)
        ]
        if review.utcoffset() is None or review > datetime.now(UTC):
            raise ValueError("reviewed image interpretation clock differs")
        identity = _source_identity(source)
        request = {"original": _source_identity(original), "complete_submission": identity}
        return {
            "contract": "reviewed-primary-image-regions.v1",
            "interpretation_contract_sha256": interpretation_contract_sha256(original),
            "normalization_contract_sha256": NORMALIZATION_CONTRACT_SHA256,
            "request_sha256": sha256(
                json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "original_sha256": sha256(original.raw_bytes).hexdigest(),
            "complete_submission": identity,
            "source_documents": {
                "complete_submission": {
                    "document_id": source.provider_metadata.get("supplementary_document_id"),
                    "document_identity_sha256": source.provider_metadata.get(
                        "document_identity_sha256"
                    ),
                }
            },
            "review_record_sha256": profile["review_record_sha256"],
            "reviewed_at": review.isoformat(),
            "known_by": max(*clocks, review).isoformat(),
        }
