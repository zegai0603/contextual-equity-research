"""Authentic SEC image filings retain every reviewed page and refuse source variation."""

import gzip
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing import reviewed_images
from quant_research.processing.normalize import normalize_document
from quant_research.processing.reviewed_images import ReviewedImageDependency


def originals():
    folder = Path(__file__).parent / "fixtures" / "reviewed_images"
    accession = "0001205613-26-000055"
    base = "https://www.sec.gov/Archives/edgar/data/314590/000120561326000055/"
    public = datetime(2026, 9, 1, 12, 52, 41, tzinfo=UTC)
    original = RawDocument(
        provider_id=accession,
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=base + "sasol_edgar.htm",
        title="SEC 6-K " + accession,
        raw_bytes=gzip.decompress((folder / "SSL055-primary.htm.gz").read_bytes()),
        content_type="text/html",
        published_at=public,
        effective_at=public,
        first_seen_at=datetime.fromisoformat("2026-10-13T12:36:54.227664+00:00"),
        retrieved_at=datetime.fromisoformat("2026-10-13T12:36:54.227664+00:00"),
        provider_metadata={
            "issuer_cik": "0000314590",
            "accession": accession,
            "form": "6-K",
            "authenticated_origin": "https://www.sec.gov",
            "primary_document": "sasol_edgar.htm",
        },
    )
    submission = original.model_copy(
        update={
            "provider_id": accession + ":complete-submission",
            "canonical_url": base + accession + ".txt",
            "raw_bytes": gzip.decompress((folder / "SSL055-complete.txt.gz").read_bytes()),
            "content_type": "text/plain",
            "first_seen_at": datetime.fromisoformat("2026-10-13T21:45:21.260139+00:00"),
            "retrieved_at": datetime.fromisoformat("2026-10-13T21:45:21.260139+00:00"),
            "provider_metadata": original.provider_metadata | {"complete_submission": True},
        }
    )
    return original, submission


def test_complete_authentic_transcription_and_observation_clocks():
    original, submission = originals()
    assert normalize_document(original).text == ""
    dependency = ReviewedImageDependency(submission)
    text, sections = dependency.text_and_sections(original)
    assert list(sections) == ["page:1", "page:2", "page:3"]
    assert text[sections["page:3"][0] :].startswith("SIGNATURE")
    assert "Note to holders of Domestic Medium-Term Notes" in text
    assert "have accordingly been replaced" in text
    assert "No __X__" in text
    assert text.endswith("Title: Group Company Secretary")
    assert (
        sha256(text.encode()).hexdigest()
        == reviewed_images._RECORDS[original.provider_id]["normalized_text_sha256"]
    )
    receipt = dependency.receipt(original)
    assert receipt["known_by"] == submission.retrieved_at.isoformat()
    assert receipt["reviewed_at"] == "2026-10-13T21:40:44.210815+00:00"


def second_originals():
    original, submission = originals()
    folder = Path(__file__).parent / "fixtures" / "reviewed_images"
    clocks = json.loads((folder / "SSL061-clocks.json").read_text())
    metadata = original.provider_metadata | {"accession": "0001205613-26-000061"}
    original = original.model_copy(
        update={
            "provider_id": metadata["accession"],
            "canonical_url": str(original.canonical_url).replace("26000055", "26000061"),
            "raw_bytes": gzip.decompress((folder / "SSL061-primary.htm.gz").read_bytes()),
            "provider_metadata": metadata,
            **{key: datetime.fromisoformat(value) for key, value in clocks["primary"].items()},
        }
    )
    submission = original.model_copy(
        update={
            "provider_id": original.provider_id + ":complete-submission",
            "canonical_url": str(submission.canonical_url)
            .replace("26000055", "26000061")
            .replace("26-000055", "26-000061"),
            "raw_bytes": gzip.decompress((folder / "SSL061-complete.txt.gz").read_bytes()),
            "content_type": "text/plain",
            "first_seen_at": datetime.fromisoformat(clocks["complete_retrieved_at"]),
            "retrieved_at": datetime.fromisoformat(clocks["complete_retrieved_at"]),
            "provider_metadata": metadata | {"complete_submission": True},
        }
    )
    return original, submission


def test_identical_html_frame_does_not_substitute_another_filings_images():
    original, submission = second_originals()
    assert original.raw_bytes == originals()[0].raw_bytes
    text, sections = ReviewedImageDependency(submission).text_and_sections(original)
    assert "1 953 | 195,46 | 381 733,38" in text
    assert "Report on Form 6-K for 10 September, 2026" in text
    assert "9 September 2026\nSandton" in text
    assert len(sections) == 3
    receipt = ReviewedImageDependency(submission).receipt(original)
    assert receipt["known_by"] == receipt["reviewed_at"]
    with pytest.raises(ValueError):
        ReviewedImageDependency(originals()[1]).text_and_sections(original)


def test_unrelated_profile_addition_preserves_selected_contract(monkeypatch):
    original, _ = originals()
    before = reviewed_images.interpretation_contract_sha256(original)
    second = reviewed_images._RECORDS["0001205613-26-000061"]
    monkeypatch.delitem(reviewed_images._RECORDS, "0001205613-26-000061")
    assert reviewed_images.interpretation_contract_sha256(original) == before
    monkeypatch.setitem(reviewed_images._RECORDS, "0001205613-26-000061", second)
    assert reviewed_images.interpretation_contract_sha256(original) == before
    changed = deepcopy(reviewed_images._RECORDS[original.provider_id])
    changed["reviewed_at"] = "2026-10-13T21:41:00+00:00"
    monkeypatch.setitem(reviewed_images._RECORDS, original.provider_id, changed)
    assert reviewed_images.interpretation_contract_sha256(original) != before


@pytest.mark.parametrize(
    "change",
    [
        lambda b: b.replace(b'width="800px"', b'width="1px"', 1),
        lambda b: b.replace(b"page_1.jpg", b"page_2.jpg", 1),
        lambda b: b.replace(b"<img ", b"<p>NOT</p><img ", 1),
        lambda b: b.replace(b"<img ", b'<img style="display:none" ', 1),
        lambda b: b + b"<p>Additional borrowing</p>",
        lambda b: b.replace(b"<TEXT>", b"<TEXT><p>Additional borrowing</p>", 1),
        lambda b: b.replace(b"<TEXT>", b"<p>Additional borrowing</p><TEXT>", 1),
        lambda b: b.replace(b"</TEXT>", b"</TEXT><p>Additional borrowing</p>", 1),
        lambda b: b.replace(b"font-family:arial;", b"font-family:arial;opacity:0;", 1),
    ],
)
def test_changed_primary_content_or_visibility_refuses(change):
    original, submission = originals()
    with pytest.raises(ValueError):
        ReviewedImageDependency(submission).text_and_sections(
            original.model_copy(update={"raw_bytes": change(original.raw_bytes)})
        )


def test_only_established_terminal_delivery_script_can_rotate():
    original, submission = originals()
    raw = original.raw_bytes.replace(
        b"/4k06Qn/dnFL/JpI/pHn/Iugq3uyh/iOOYrc2QkbpcQf3a/SxBdJRdhAQ/bm5/QMTtgcXU",
        b"/new_delivery/opaque",
    )
    assert ReviewedImageDependency(submission).text_and_sections(
        original.model_copy(update={"raw_bytes": raw})
    ) == ReviewedImageDependency(submission).text_and_sections(original)


def test_existing_flat_complete_submission_url_uses_same_exact_original():
    original, submission = originals()
    flat = submission.model_copy(
        update={
            "canonical_url": "https://www.sec.gov/Archives/edgar/data/314590/0001205613-26-000055.txt"
        }
    )
    assert ReviewedImageDependency(flat).text_and_sections(original) == ReviewedImageDependency(
        submission
    ).text_and_sections(original)


@pytest.mark.parametrize(
    "change",
    [
        lambda b: b.replace(b"page_1.jpg", b"page_2.jpg", 1),
        lambda b: b.replace(b"<TYPE>GRAPHIC", b"<TYPE>EX-99.1", 1),
        lambda b: b.replace(b"<DOCUMENT>", b"<DOCUMENT><DOCUMENT>", 1),
        lambda b: b + b"<DOCUMENT><TYPE>6-K<TEXT>NOT</TEXT></DOCUMENT>",
        lambda b: b.replace(b"0000314590", b"0000314591", 1),
        lambda b: b.replace(b"20260901085241", b"20260901085242", 1),
        lambda b: b.replace(b"$!\n\nend", b"  \n\nend", 1),
    ],
)
def test_changed_complete_inventory_or_encoded_bytes_refuses(change):
    original, submission = originals()
    changed = change(submission.raw_bytes)
    assert changed != submission.raw_bytes
    with pytest.raises(ValueError):
        ReviewedImageDependency(
            submission.model_copy(update={"raw_bytes": changed})
        ).text_and_sections(original)


@pytest.mark.parametrize(
    "field", ["source_name", "source_type", "evidence_tier", "provider_id", "canonical_url"]
)
def test_dependency_identity_refuses(field):
    original, submission = originals()
    with pytest.raises(ValueError):
        ReviewedImageDependency(submission.model_copy(update={field: "wrong"})).text_and_sections(
            original
        )


@pytest.mark.parametrize("field", ["published_at", "effective_at", "first_seen_at", "retrieved_at"])
def test_naive_or_future_clocks_refuse(field):
    original, submission = originals()
    for stamp in (datetime.now(), datetime.now(UTC) + timedelta(days=1)):
        with pytest.raises(ValueError):
            ReviewedImageDependency(submission.model_copy(update={field: stamp})).text_and_sections(
                original
            )


@pytest.mark.parametrize("fault", ["gap", "overlap", "text", "omit", "image", "encoded"])
def test_reviewed_interpretation_cannot_silently_change(monkeypatch, fault):
    original, submission = originals()
    profiles = deepcopy(reviewed_images._RECORDS)
    page = profiles[original.provider_id]["pages"][0]
    if fault in {"gap", "overlap"}:
        page["regions"][1]["rectangle"][1] += 1 if fault == "gap" else -1
    elif fault == "text":
        page["regions"][0]["primary_text"] += " NOT"
    elif fault == "omit":
        page["regions"].pop()
    else:
        page[f"{fault}_sha256" if fault == "image" else "graphic_content_sha256"] = "0" * 64
    monkeypatch.setattr(reviewed_images, "_RECORDS", profiles)
    with pytest.raises(ValueError):
        ReviewedImageDependency(submission).text_and_sections(original)


def additional_originals(number):
    folder = Path(__file__).parent / "fixtures" / "reviewed_images"
    source = json.loads((folder / f"SSL{number}-sources.json").read_text())
    original, submission = originals()
    primary_bytes = gzip.decompress((folder / f"SSL{number}-primary.htm.gz").read_bytes())
    complete_bytes = gzip.decompress((folder / f"SSL{number}-complete.txt.gz").read_bytes())
    assert sha256(primary_bytes).hexdigest() == source["primary_sha256"]
    assert sha256(complete_bytes).hexdigest() == source["complete_sha256"]
    original = original.model_copy(
        update={
            "provider_id": source["accession"],
            "canonical_url": source["primary_url"],
            "title": "SEC 6-K " + source["accession"],
            "raw_bytes": primary_bytes,
            "provider_metadata": original.provider_metadata | {"accession": source["accession"]},
            **{
                key: datetime.fromisoformat(value)
                for key, value in source["primary_clocks"].items()
            },
        }
    )
    submission = original.model_copy(
        update={
            "provider_id": source["accession"] + ":complete-submission",
            "canonical_url": source["complete_url"],
            "content_type": "text/plain",
            "raw_bytes": complete_bytes,
            "first_seen_at": datetime.fromisoformat(source["complete_retrieved_at"]),
            "retrieved_at": datetime.fromisoformat(source["complete_retrieved_at"]),
            "provider_metadata": original.provider_metadata | {"complete_submission": True},
        }
    )
    return original, submission


ADDITIONAL_FILINGS = sorted(
    p.name[3:6]
    for p in (Path(__file__).parent / "fixtures/reviewed_images").glob("SSL*-sources.json")
)


@pytest.mark.parametrize("number", ADDITIONAL_FILINGS)
def test_additional_reviewed_originals_reproduce_every_page_and_fail_changed_source(number):
    original, submission = additional_originals(number)
    profile = reviewed_images._RECORDS[original.provider_id]
    normalized = normalize_document(original, image_dependency=ReviewedImageDependency(submission))
    assert sha256(normalized.text.encode()).hexdigest() == profile["normalized_text_sha256"]
    assert len(normalized.section_offsets) == len(profile["pages"])
    assert normalized.text.endswith("Title: Group Company Secretary")
    with pytest.raises(ValueError):
        ReviewedImageDependency(
            submission.model_copy(update={"raw_bytes": submission.raw_bytes + b"extra obligation"})
        ).text_and_sections(original)


def test_every_selected_profile_has_an_independently_captured_source_fixture():
    assert set(reviewed_images._RECORDS) == {
        "0001205613-26-000" + number for number in ["055", "061", *ADDITIONAL_FILINGS]
    } | {notice_originals(ticker)[0].provider_id for ticker in [*NOTICE_FILINGS, "MDT", "MMED"]}
    with pytest.raises(ValueError, match="ambiguous"):
        json.loads('{"source": 1, "source": 2}', object_pairs_hook=reviewed_images._unique_object)


NOTICE_FILINGS = ["DCI", "CSR", "IRT"]


def notice_originals(ticker):
    folder = Path(__file__).parent / "fixtures" / "reviewed_images"
    if ticker in {"IRT", "MMED"}:
        _, submission = notice_originals({"IRT": "CSR", "MMED": "MDT"}[ticker])
        source = json.loads((folder / f"{ticker}-sources.json").read_text())
        primary = gzip.decompress((folder / f"{ticker}-primary.htm.gz").read_bytes())
        assert sha256(primary).hexdigest() == source["primary_sha256"]
        return RawDocument.model_validate(source["source"] | {"raw_bytes": primary}), submission
    source = json.loads((folder / f"{ticker}-sources.json").read_text())
    primary = gzip.decompress((folder / f"{ticker}-primary.htm.gz").read_bytes())
    complete = gzip.decompress((folder / f"{ticker}-complete.txt.gz").read_bytes())
    assert sha256(primary).hexdigest() == source["primary_sha256"]
    assert sha256(complete).hexdigest() == source["complete_sha256"]
    original = RawDocument.model_validate(source["source"] | {"raw_bytes": primary})
    submission = original.model_copy(
        update={
            "provider_id": original.provider_id + ":complete-submission",
            "canonical_url": source["complete_url"],
            "content_type": "text/plain",
            "raw_bytes": complete,
            "first_seen_at": datetime.fromisoformat(source["complete_retrieved_at"]),
            "retrieved_at": datetime.fromisoformat(source["complete_retrieved_at"]),
            "provider_metadata": original.provider_metadata | {"complete_submission": True},
        }
    )
    return original, submission


@pytest.mark.parametrize("ticker", NOTICE_FILINGS)
def test_notice_transcription_preserves_all_pages_and_rejects_changed_graphic(ticker):
    original, submission = notice_originals(ticker)
    dependency = ReviewedImageDependency(submission)
    normalized = normalize_document(original, image_dependency=dependency)
    profile = reviewed_images._RECORDS[original.provider_id]
    assert len(normalized.section_offsets) == len(profile["pages"]) == 2
    assert sha256(normalized.text.encode()).hexdigest() == profile["normalized_text_sha256"]
    assert normalized.raw.provider_metadata[reviewed_images.IMAGE_INTERPRETATION_METADATA_KEY][
        "known_by"
    ] == max(
        profile["reviewed_at"],
        submission.retrieved_at.isoformat(),
        original.retrieved_at.isoformat(),
    )
    changed = submission.raw_bytes.replace(b"begin 644", b"begin 600", 1)
    assert changed != submission.raw_bytes
    with pytest.raises(ValueError):
        ReviewedImageDependency(
            submission.model_copy(update={"raw_bytes": changed})
        ).text_and_sections(original)


@pytest.mark.parametrize("role", ["subject_company_ciks", "filed_by_ciks", "filer_ciks"])
def test_merger_notice_requires_exact_reviewed_subject_and_filed_by_roles(monkeypatch, role):
    from dataclasses import replace

    from quant_research.adapters import sec

    original, submission = notice_originals("CSR")
    header = sec.sec_submission_header(submission.raw_bytes)
    assert header and header.filer_ciks == ()
    changed = replace(header, **{role: ("0000000001",)})
    monkeypatch.setattr(sec, "sec_submission_header", lambda _: changed)
    with pytest.raises(ValueError, match="header"):
        ReviewedImageDependency(submission).text_and_sections(original)


@pytest.mark.parametrize("ticker", ["CSR", "IRT"])
@pytest.mark.parametrize("change", ["issuer", "url", "complete_issuer", "complete_url"])
def test_shared_merger_notice_requires_each_exact_source_identity(ticker, change):
    original, submission = notice_originals(ticker)
    if change == "issuer":
        original = original.model_copy(
            update={"provider_metadata": original.provider_metadata | {"issuer_cik": "0000000001"}}
        )
    elif change == "url":
        original = original.model_copy(
            update={"canonical_url": str(original.canonical_url).replace("irt20261007", "other")}
        )
    elif change == "complete_issuer":
        submission = submission.model_copy(
            update={
                "provider_metadata": submission.provider_metadata | {"issuer_cik": "0001466085"}
            }
        )
    else:
        submission = submission.model_copy(
            update={"canonical_url": str(submission.canonical_url).replace("798359", "1466085")}
        )
    with pytest.raises(ValueError):
        ReviewedImageDependency(submission).text_and_sections(original)
