from __future__ import annotations

import asyncio
import gzip
import json
import re
import zlib
from base64 import b64decode, b64encode
from collections.abc import Mapping, MutableMapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from itertools import groupby
from typing import cast
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
from zoneinfo import ZoneInfo

import feedparser
from bs4 import BeautifulSoup
from dateutil.parser import parse as parse_datetime
from httpx import HTTPStatusError, RequestError

from quant_research.adapters.http import (
    ProviderResponseTooLargeError,
    ProviderSafetyError,
    RateLimitedHttpClient,
    https_origin,
)
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument, SecurityInput
from quant_research.processing.normalize import _html_to_text


class SecCurrentFilingsError(RuntimeError):
    """A sanitized SEC poll failure that cannot safely advance the filing cursor."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


_SEC_ACCESSION = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_SEC_CIK = re.compile(r"^\d{10}$")
_SEC_PRIMARY_DOCUMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*$")
_PERIODIC_FORMS = {"10-K", "10-Q", "20-F", "40-F"}
_PUBLIC_RELEASE_FILER_FORMS = _PERIODIC_FORMS | {"8-K", "6-K", "DRS", "CORRESP"}
SEC_ISSUER_MANIFEST_MAX_FILINGS = 100
SEC_QUARTERLY_INDEX_MAX_ROWS = 500_000
# An acquisition bound, not a claim that dissemination happens within this interval.
SEC_PUBLIC_INDEX_LOOKAHEAD_DAYS = 7
SEC_PUBLIC_INDEX_MAX_BYTES = 18_000_000
SEC_PUBLIC_OBSERVED_BASIS = "sec_public_archive_observed_by"
_SEC_INDEX_PATH = re.compile(
    r"^edgar/data/\d+/(?:\d{18}|\d{10}-\d{2}-\d{6})(?:/\d{10}-\d{2}-\d{6})?\.txt$"
)
_SEC_ACCEPTANCE_HEADER = re.compile(rb"<ACCEPTANCE-DATETIME>(\d{14})")
_SEC_HEADER_OPEN = re.compile(rb"<SEC-HEADER\b[^>]*>", re.IGNORECASE)
_SEC_HEADER_CLOSE = re.compile(rb"</SEC-HEADER\s*>", re.IGNORECASE)
_SEC_HEADER_ACCESSION = re.compile(rb"ACCESSION NUMBER:\s*([^\r\n]+)")
_SEC_HEADER_CIK = re.compile(rb"CENTRAL INDEX KEY:\s*([^\r\n]+)")
_SEC_HEADER_FORM = re.compile(rb"CONFORMED SUBMISSION TYPE:\s*([^\r\n]+)")
_SEC_HEADER_ACCESSION_TAG = re.compile(rb"<ACCESSION-NUMBER>\s*([^\r\n<]+)", re.IGNORECASE)
_SEC_HEADER_CIK_TAG = re.compile(rb"<CIK>\s*([^\r\n<]+)", re.IGNORECASE)
_SEC_HEADER_FORM_TAG = re.compile(rb"<TYPE>\s*([^\r\n<]+)", re.IGNORECASE)


@dataclass(frozen=True)
class SecSubmissionHeader:
    accession: str
    cik: str
    filer_ciks: tuple[str, ...]
    form: str
    accepted_at: datetime
    issuer_ciks: tuple[str, ...] = ()
    subject_company_ciks: tuple[str, ...] = ()
    filed_by_ciks: tuple[str, ...] = ()
    reporting_owner_ciks: tuple[str, ...] = ()
    filed_for_ciks: tuple[str, ...] = ()
    private_to_public: bool = False
    public_release_date: date | None = None
    archive_date: date | None = None


def _sec_header_role_ciks(header: bytes, role: bytes) -> tuple[str, ...]:
    tags = tuple(re.finditer(rb"<" + role + rb">.*?</" + role + rb">", header, re.I | re.S))
    blocks = tags or tuple(
        re.finditer(
            rb"(?ms)^"
            + (role if role == b"REPORTING-OWNER" else role.replace(b"-", b" "))
            + rb":[ \t\r]*$.*?(?=^[A-Z][A-Z -]*:[ \t\r]*$|\Z)",
            header,
        )
    )
    pattern = _SEC_HEADER_CIK_TAG if tags else _SEC_HEADER_CIK
    return tuple(
        dict.fromkeys(
            match.group(1).decode("ascii", errors="ignore").strip().zfill(10)
            for block in blocks
            for match in pattern.finditer(block.group())
            if _SEC_CIK.fullmatch(match.group(1).decode("ascii", errors="ignore").strip().zfill(10))
        )
    )


@dataclass(frozen=True)
class SecAcceptanceClock:
    """An authenticated header clock paired with immutable API provenance."""

    accepted_at: datetime
    api_accepted_at: datetime
    public_available_at: datetime
    public_availability_basis: str


def sec_submission_header(content: bytes) -> SecSubmissionHeader | None:
    """Parse the authenticated SEC submission header using SEC's Eastern clock."""

    # Index-header HTML can include a PRE/comment preamble.  Bound every field
    # lookup to the actual SEC header so filing text cannot add a spoofed FILER.
    prefix = content[:1_000_000]
    opening = _SEC_HEADER_OPEN.search(prefix)
    if opening is None:
        return None
    closing = _SEC_HEADER_CLOSE.search(prefix, opening.end())
    if closing is None:
        return None
    header = prefix[opening.start() : closing.end()]
    acceptance = _SEC_ACCEPTANCE_HEADER.search(header)
    accession = _SEC_HEADER_ACCESSION.search(header) or _SEC_HEADER_ACCESSION_TAG.search(header)
    cik = _SEC_HEADER_CIK.search(header) or _SEC_HEADER_CIK_TAG.search(header)
    form = _SEC_HEADER_FORM.search(header) or _SEC_HEADER_FORM_TAG.search(header)
    if None in {acceptance, accession, cik, form}:
        return None
    assert acceptance is not None and accession is not None and cik is not None and form is not None
    parsed_accession = accession.group(1).decode("ascii", errors="ignore").strip()
    parsed_cik = cik.group(1).decode("ascii", errors="ignore").strip().zfill(10)
    parsed_form = form.group(1).decode("ascii", errors="ignore").strip().upper()
    if not _SEC_ACCESSION.fullmatch(parsed_accession) or not _SEC_CIK.fullmatch(parsed_cik):
        return None
    accepted_at = (
        datetime.strptime(acceptance.group(1).decode(), "%Y%m%d%H%M%S")
        .replace(tzinfo=ZoneInfo("America/New_York"))
        .astimezone(UTC)
    )
    release = re.findall(rb"(?im)^[ \t]*<PUBLIC-REL-DATE>([^\r\n<]*)[ \t\r]*$", header)
    archive = re.match(
        rb"<SEC-HEADER\b[^>]*>" + parsed_accession.encode() + rb"\.hdr\.sgml : (\d{8})[ \t\r]*$",
        header.split(b"\n", 1)[0],
        re.I,
    )
    try:
        if len(release) > 1:
            return None
        release_date = datetime.strptime(release[0].decode(), "%Y%m%d").date() if release else None
        archive_date = datetime.strptime(archive[1].decode(), "%Y%m%d").date() if archive else None
    except ValueError:
        return None
    return SecSubmissionHeader(
        parsed_accession,
        parsed_cik,
        _sec_header_role_ciks(header, b"FILER"),
        parsed_form,
        accepted_at,
        _sec_header_role_ciks(header, b"ISSUER"),
        _sec_header_role_ciks(header, b"SUBJECT-COMPANY"),
        _sec_header_role_ciks(header, b"FILED-BY"),
        _sec_header_role_ciks(header, b"REPORTING-OWNER"),
        _sec_header_role_ciks(header, b"FILED-FOR"),
        bool(re.search(rb"(?im)^[ \t]*<PRIVATE-TO-PUBLIC>[ \t\r]*$", header)),
        release_date,
        archive_date,
    )


def reconciled_sec_acceptance_clock(
    api_accepted_at: datetime,
    header: SecSubmissionHeader | None,
    *,
    accession: str,
    cik: str,
    form: str,
    public_release_index: object = None,
    public_observation: RawDocument | None = None,
) -> SecAcceptanceClock | None:
    """Return a header-backed clock only for one authenticated issuer filing."""

    expected_cik = cik.zfill(10)
    if (
        api_accepted_at.tzinfo is None
        or header is None
        or header.accession != accession
        or header.form != form.upper()
    ):
        return None
    # SEC ownership and specified subject-company forms use distinct roles.
    # Periodic and 8-K filings still require the actual FILER.
    base_form = header.form.removesuffix("/A")
    if base_form == "UPLOAD":
        if not header.private_to_public:
            return None
        applicable_ciks = header.filed_for_ciks
    elif base_form in {"3", "4", "5"}:
        applicable_ciks = header.issuer_ciks + header.reporting_owner_ciks
    elif base_form == "144":
        applicable_ciks = header.subject_company_ciks + header.reporting_owner_ciks
    elif base_form in {"FWP", "425", "SC TO-C", "SC TO-T"}:
        applicable_ciks = header.subject_company_ciks + header.filed_by_ciks
    elif base_form in {"DFAN14A", "F-X"}:
        if len(header.subject_company_ciks) != 1 or len(header.filed_by_ciks) > 1:
            return None
        applicable_ciks = header.subject_company_ciks + header.filed_by_ciks
    elif base_form in {
        "25-NSE",
        "PX14A6G",
        "F-N",
        "SC TO-I",
        "SC14D9C",
        "SC 14D9",
        "SC 13E3",
        "PREC14A",
        "PRRN14A",
        "DEFC14A",
        "DEFN14A",
        "F-6 POS",
        "F-6EF",
        "DFRN14A",
        "CB",
    }:
        applicable_ciks = header.subject_company_ciks
    elif base_form in {"SC 13D", "SC 13G", "SCHEDULE 13D", "SCHEDULE 13G"}:
        # Submissions may list a company as the investment subject or the
        # reporting institution; FILED-BY authenticates the latter separately.
        applicable_ciks = header.subject_company_ciks + header.filed_by_ciks
    else:
        applicable_ciks = header.filer_ciks
    if expected_cik not in applicable_ciks:
        return None
    available_at = header.accepted_at
    basis = "sec_acceptance_header"
    if header.private_to_public:
        release_day = header.public_release_date or header.archive_date
        index_day = None
        if isinstance(public_release_index, dict):
            match = re.search(
                r"/master\.(\d{8})\.idx(?:\.gz)?$", str(public_release_index.get("source_url", ""))
            )
            if match:
                with suppress(ValueError):
                    index_day = datetime.strptime(match[1], "%Y%m%d").date()
        release_valid = (
            release_day is not None
            and index_day is not None
            and release_day
            <= index_day
            <= release_day + timedelta(days=SEC_PUBLIC_INDEX_LOOKAHEAD_DAYS)
            and release_day >= header.accepted_at.astimezone(ZoneInfo("America/New_York")).date()
            and _sec_release_index_matches(
                public_release_index, index_day, accession, expected_cik, header.form
            )
        )
        if not release_valid:
            raw = public_observation
            if (
                public_release_index is not None
                or raw is None
                or base_form not in {"UPLOAD", "CORRESP", "DRS"}
                or sec_acceptance_header_source_failure(raw, accession=accession, form=form)
                is not None
                or sec_submission_header(raw.raw_bytes) != header
                or raw.provider_metadata.get("public_availability_basis")
                != SEC_PUBLIC_OBSERVED_BASIS
            ):
                return None
            proof = raw.provider_metadata.get("public_observation")
            if not isinstance(proof, dict):
                return None
            try:
                requested = datetime.fromisoformat(proof["requested_at"])
                observed = datetime.fromisoformat(proof["verified_at"])
            except (KeyError, TypeError, ValueError):
                return None
            if (
                type(proof.get("http_status")) is not int
                or proof["http_status"] != 200
                or proof.get("source_url") != str(raw.canonical_url)
                or proof.get("raw_sha256") != sha256(raw.raw_bytes).hexdigest()
                or any(
                    t.tzinfo is None
                    for t in (
                        requested,
                        observed,
                        raw.published_at,
                        raw.first_seen_at,
                        raw.retrieved_at,
                        raw.effective_at,
                    )
                )
                or not header.accepted_at <= requested <= observed
                or observed > datetime.now(UTC)
                or raw.effective_at != header.accepted_at
                or not raw.published_at == raw.first_seen_at == raw.retrieved_at == observed
            ):
                return None
            return SecAcceptanceClock(
                header.accepted_at, api_accepted_at, observed, SEC_PUBLIC_OBSERVED_BASIS
            )
        assert index_day is not None
        available_at = datetime.combine(
            index_day + timedelta(days=1), datetime.min.time(), ZoneInfo("America/New_York")
        ).astimezone(UTC)
        basis = "sec_daily_public_release_next_midnight_et"
    return SecAcceptanceClock(
        accepted_at=header.accepted_at,
        api_accepted_at=api_accepted_at,
        public_available_at=available_at,
        public_availability_basis=basis,
    )


def _sec_release_index_matches(
    proof: object, day: date, accession: str, cik: str, form: str
) -> bool:
    """Bind the release day to the SEC's complete daily index, not its date-filed column."""
    if not isinstance(proof, dict):
        return False
    expected_url = (
        f"https://www.sec.gov/Archives/edgar/daily-index/{day.year}/"
        f"QTR{(day.month - 1) // 3 + 1}/master.{day:%Y%m%d}.idx"
    )
    if (
        proof.get("source_url") not in {expected_url, expected_url + ".gz"}
        or proof.get("authenticated_origin") != "https://www.sec.gov"
    ):
        return False
    encoded = proof.get("raw_bytes_base64")
    if not isinstance(encoded, str) or len(encoded) > 24_000_000:
        return False
    try:
        content = b64decode(encoded, validate=True)
    except ValueError:
        return False
    if sha256(content).hexdigest() != proof.get("sha256"):
        return False
    if proof.get("source_url") == expected_url + ".gz":
        try:
            with gzip.GzipFile(fileobj=BytesIO(content)) as compressed:
                content = compressed.read(SEC_PUBLIC_INDEX_MAX_BYTES + 1)
        except (OSError, EOFError, zlib.error):
            return False
    if len(content) > SEC_PUBLIC_INDEX_MAX_BYTES:
        return False
    expected_path = f"edgar/data/{int(cik)}/{accession}.txt"
    in_body = False
    matching_dates: set[str] = set()
    for index, raw_line in enumerate(BytesIO(content)):
        if index > SEC_QUARTERLY_INDEX_MAX_ROWS:
            return False
        line = raw_line.decode("latin-1").strip()
        if line.startswith("---"):
            in_body = True
            continue
        if not in_body or not line:
            continue
        fields = line.split("|", 4)
        if len(fields) != 5 or not _SEC_INDEX_PATH.fullmatch(fields[4]):
            return False
        if fields[4] == expected_path:
            if fields[0].zfill(10) != cik or fields[2].upper() != form:
                return False
            # SEC can repeat one filing under an issuer's old and new names.
            # Names are display metadata; identity and filed date must still agree.
            matching_dates.add(fields[3])
    return len(matching_dates) == 1


def sec_acceptance_header_source_failure(
    raw: RawDocument, *, accession: str, form: str
) -> str | None:
    """Authenticate a retained SEC acceptance-header envelope before trusting its bytes.

    The structural FILER block is checked separately by
    :func:`reconciled_sec_acceptance_clock`: a combined filing may legitimately name
    a co-registrant in its envelope metadata.  This check only binds the immutable
    source itself to SEC, the exact accession, and its stated form.
    """

    if raw.source_name != "sec_edgar":
        return "sec_header_authentication_failed:source_name_mismatch"
    if raw.source_type != SourceType.SEC:
        return "sec_header_authentication_failed:source_type_mismatch"
    if raw.evidence_tier != EvidenceTier.PRIMARY:
        return "sec_header_authentication_failed:evidence_tier_mismatch"
    if raw.provider_id != accession:
        return "sec_header_authentication_failed:provider_id_mismatch"
    metadata = raw.provider_metadata
    if metadata.get("authenticated_origin") != "https://www.sec.gov":
        return "sec_header_authentication_failed:authenticated_origin_mismatch"
    if metadata.get("accession") != accession:
        return "sec_header_authentication_failed:metadata_accession_mismatch"
    if str(metadata.get("form") or "").upper() != form.upper():
        return "sec_header_authentication_failed:metadata_form_mismatch"
    metadata_cik = str(metadata.get("issuer_cik") or "").zfill(10)
    if not _SEC_CIK.fullmatch(metadata_cik):
        return "sec_header_authentication_failed:metadata_issuer_cik_invalid"
    parsed = urlparse(str(raw.canonical_url))
    if parsed.scheme != "https" or parsed.netloc != "www.sec.gov":
        return "sec_header_authentication_failed:canonical_url_not_sec_archive"
    prefix = "/Archives/edgar/data/"
    if not parsed.path.startswith(prefix):
        return "sec_header_authentication_failed:canonical_url_not_sec_archive"
    relative = parsed.path.removeprefix(prefix)
    parts = relative.split("/")
    if len(parts) < 2 or not parts[0].isdigit():
        return "sec_header_authentication_failed:canonical_url_not_sec_archive"
    url_cik = parts[0].zfill(10)
    if not _SEC_CIK.fullmatch(url_cik) or metadata_cik != url_cik:
        return "sec_header_authentication_failed:metadata_issuer_cik_mismatch"
    accession_path = accession.replace("-", "")
    remainder = "/".join(parts[1:])
    if remainder not in {
        f"{accession}.txt",
        f"{accession_path}.txt",
        f"{accession_path}/{accession}.txt",
        f"{accession_path}/{accession_path}.txt",
        f"{accession_path}/{accession}-index-headers.html",
        f"{accession_path}/{accession}.hdr.sgml",
    }:
        return "sec_header_authentication_failed:accession_path_mismatch"
    return None


@dataclass(frozen=True)
class SecIssuerFiling:
    accession: str
    form: str
    accepted_at: datetime
    primary_document: str
    api_accepted_at: str | None = None
    public_available_at: datetime | None = None

    @property
    def available_at(self) -> datetime:
        return self.public_available_at or self.accepted_at


@dataclass(frozen=True)
class SecIssuerFilingManifest:
    cik: str
    cutoff: datetime
    window_start: datetime | None
    latest_periodic_accession: str | None
    filings: tuple[SecIssuerFiling, ...]
    metadata_complete: bool
    incomplete_reason: str | None = None
    clock_candidates: tuple[SecIssuerFiling, ...] = ()
    periodic_history: dict[str, object] | None = None


def _periodic_history_rows(recent: object, cutoff: datetime) -> bool:
    """Validate the complete aligned metadata used only for a no-history disposition."""
    fields = ("accessionNumber", "form", "acceptanceDateTime", "primaryDocument")
    if (
        cutoff.utcoffset() is None
        or not isinstance(recent, dict)
        or not set(fields).issubset(recent)
        or any(not isinstance(v, list) for v in recent.values())
        or len({len(v) for v in recent.values()}) != 1
        or not 0 < len(recent["form"]) <= 1000
    ):
        return False
    seen = set()
    for accession, form, accepted, filename in zip(*(recent[k] for k in fields), strict=True):
        if (
            not all(isinstance(v, str) for v in (accession, form, accepted, filename))
            or not _SEC_ACCESSION.fullmatch(accession)
            or accession in seen
            or not re.fullmatch(r"[A-Z0-9][A-Z0-9 /-]{0,31}", form)
            or form.removesuffix("/A") in _PERIODIC_FORMS
            or not _SEC_PRIMARY_DOCUMENT.fullmatch(filename)
            or ".." in filename.split("/")
        ):
            return False
        try:
            clock = datetime.fromisoformat(accepted.replace("Z", "+00:00"))
            if clock.utcoffset() is None or clock > cutoff:
                return False
        except (TypeError, ValueError, OverflowError):
            return False
        seen.add(accession)
    return True


def periodic_history_receipt(
    submissions: dict[str, object], cik: str, cutoff: datetime
) -> dict[str, object] | None:
    """Record an explicit empty SEC history index, never financial completeness."""
    filings = submissions.get("filings")
    recent = filings.get("recent") if isinstance(filings, dict) else None
    if (
        not _SEC_CIK.fullmatch(cik)
        or str(submissions.get("cik") or "").zfill(10) != cik
        or not isinstance(filings, dict)
        or filings.get("files") != []
        or not _periodic_history_rows(recent, cutoff)
    ):
        return None
    assert isinstance(recent, dict)
    try:
        original = json.dumps(submissions, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None
    return {
        "contract": "sec-periodic-history.v1",
        "status": "no_periodic_history",
        "issuer_cik": cik,
        "source_url": f"https://data.sec.gov/submissions/CIK{cik}.json",
        "observed_at": cutoff.astimezone(UTC).isoformat(),
        "canonical_submissions_sha256": sha256(original.encode()).hexdigest(),
        "digest_basis": "canonical_json_serialization_not_original_response_bytes",
        "history_files": [],
        "recent": {
            field: list(recent[field])
            for field in ("accessionNumber", "form", "acceptanceDateTime", "primaryDocument")
        },
    }


def periodic_history_receipt_valid(receipt: object, cik: str, cutoff: datetime) -> bool:
    """Replay the typed inventory; its containing manifest binds the source digest."""
    if not isinstance(receipt, dict) or set(receipt) != {
        "contract", "status", "issuer_cik", "source_url", "observed_at",
        "canonical_submissions_sha256", "digest_basis", "history_files", "recent",
    }:
        return False
    try:
        observed = datetime.fromisoformat(str(receipt["observed_at"]))
        return bool(
            cutoff.utcoffset() is not None
            and observed.utcoffset() is not None
            and observed == cutoff
            and receipt["contract"] == "sec-periodic-history.v1"
            and receipt["status"] == "no_periodic_history"
            and receipt["issuer_cik"] == cik
            and receipt["source_url"] == f"https://data.sec.gov/submissions/CIK{cik}.json"
            and receipt["history_files"] == []
            and receipt["digest_basis"] == "canonical_json_serialization_not_original_response_bytes"
            and re.fullmatch(r"[a-f0-9]{64}", str(receipt["canonical_submissions_sha256"]))
            and _periodic_history_rows(receipt["recent"], observed)
        )
    except (TypeError, ValueError, OverflowError):
        return False


@dataclass(frozen=True)
class SecHistoricalFiling:
    cik: str
    company_name: str
    form: str
    filed_date: date
    archive_path: str

    @property
    def accession(self) -> str:
        stem = self.archive_path.rsplit("/", 1)[-1].removesuffix(".txt")
        if _SEC_ACCESSION.fullmatch(stem):
            return stem
        digits = stem
        return f"{digits[:10]}-{digits[10:12]}-{digits[12:]}"


def _indexed_submission_header(filing: SecHistoricalFiling, content: bytes) -> SecSubmissionHeader:
    header = sec_submission_header(content)
    if (
        header is None
        or header.accession != filing.accession
        or filing.cik.zfill(10) not in header.filer_ciks
        or header.form != filing.form.upper()
    ):
        raise SecCurrentFilingsError(
            "historical_filing_authentication",
            "submission header does not match indexed filing",
        )
    return header


def indexed_submission_filing(cik: str, filing: SecIssuerFiling) -> SecHistoricalFiling:
    """Address a complete SEC submission using its actual acceptance date."""

    padded_cik = cik.zfill(10)
    return SecHistoricalFiling(
        cik=padded_cik,
        company_name="",
        form=filing.form,
        filed_date=filing.accepted_at.astimezone(ZoneInfo("America/New_York")).date(),
        archive_path=f"edgar/data/{int(padded_cik)}/{filing.accession}.txt",
    )


def issuer_filing_manifest(
    submissions: dict[str, object],
    cik: str,
    cutoff: datetime,
    *,
    max_filings: int | None = SEC_ISSUER_MANIFEST_MAX_FILINGS,
    acceptance_overrides: Mapping[str, datetime] | None = None,
    public_availability_overrides: Mapping[str, datetime] | None = None,
    required_accessions: frozenset[str] = frozenset(),
    required_since: datetime | None = None,
) -> SecIssuerFilingManifest:
    """Build one issuer's bounded filing manifest from authenticated SEC submissions metadata."""

    padded_cik = cik.zfill(10)
    observed_at = cutoff if cutoff.tzinfo else cutoff.replace(tzinfo=UTC)
    if required_since is not None and (
        required_since.tzinfo is None or required_since > observed_at
    ):
        raise ValueError("required filing coverage start must be known by the cutoff")
    submissions_cik = str(submissions.get("cik") or "").zfill(10)
    if not _SEC_CIK.fullmatch(padded_cik) or submissions_cik != padded_cik:
        return SecIssuerFilingManifest(
            cik=padded_cik,
            cutoff=observed_at,
            window_start=None,
            latest_periodic_accession=None,
            filings=(),
            metadata_complete=False,
            incomplete_reason="issuer_cik_mismatch",
        )
    filings = submissions.get("filings")
    recent = filings.get("recent") if isinstance(filings, dict) else None
    if not isinstance(recent, dict):
        return SecIssuerFilingManifest(
            cik=padded_cik,
            cutoff=observed_at,
            window_start=None,
            latest_periodic_accession=None,
            filings=(),
            metadata_complete=False,
            incomplete_reason="missing_recent_filing_manifest",
        )
    fields = ("accessionNumber", "form", "acceptanceDateTime", "primaryDocument")
    columns = {field: recent.get(field) for field in fields}
    if any(not isinstance(value, list) for value in columns.values()):
        return SecIssuerFilingManifest(
            cik=padded_cik,
            cutoff=observed_at,
            window_start=None,
            latest_periodic_accession=None,
            filings=(),
            metadata_complete=False,
            incomplete_reason="invalid_recent_filing_manifest_columns",
        )
    lengths = {len(value) for value in columns.values() if isinstance(value, list)}
    if len(lengths) != 1:
        return SecIssuerFilingManifest(
            cik=padded_cik,
            cutoff=observed_at,
            window_start=None,
            latest_periodic_accession=None,
            filings=(),
            metadata_complete=False,
            incomplete_reason="misaligned_recent_filing_manifest",
        )
    accessions = columns["accessionNumber"]
    forms = columns["form"]
    acceptance_times = columns["acceptanceDateTime"]
    primary_documents = columns["primaryDocument"]
    assert isinstance(accessions, list)
    assert isinstance(forms, list)
    assert isinstance(acceptance_times, list)
    assert isinstance(primary_documents, list)

    overrides = acceptance_overrides or {}
    availability = public_availability_overrides or {}
    if any(
        not _SEC_ACCESSION.fullmatch(accession)
        or not isinstance(accepted, datetime)
        or accepted.tzinfo is None
        for accession, accepted in (dict(overrides) | dict(availability)).items()
    ):
        return SecIssuerFilingManifest(
            cik=padded_cik,
            cutoff=observed_at,
            window_start=None,
            latest_periodic_accession=None,
            filings=(),
            metadata_complete=False,
            incomplete_reason="invalid_filing_acceptance_override",
        )
    listed_accessions = {str(accession) for accession in accessions}
    if not (set(overrides) | set(availability)).issubset(listed_accessions):
        return SecIssuerFilingManifest(
            cik=padded_cik,
            cutoff=observed_at,
            window_start=None,
            latest_periodic_accession=None,
            filings=(),
            metadata_complete=False,
            incomplete_reason="filing_acceptance_override_accession_missing",
        )

    parsed: list[SecIssuerFiling] = []
    for accession, form, accepted, primary_document in zip(
        accessions, forms, acceptance_times, primary_documents, strict=True
    ):
        accession_text = str(accession)
        try:
            api_time = parse_datetime(str(accepted))
            if api_time.tzinfo is None:
                raise ValueError("SEC acceptance time is missing a timezone")
            accepted_at = overrides.get(accession_text, api_time).astimezone(UTC)
        except (TypeError, ValueError, OverflowError):
            return SecIssuerFilingManifest(
                padded_cik,
                observed_at,
                None,
                None,
                (),
                False,
                f"invalid_filing_acceptance_time:{accession_text}",
            )
        parsed.append(
            SecIssuerFiling(
                accession_text,
                str(form).upper(),
                accepted_at,
                str(primary_document),
                str(accepted),
                availability.get(accession_text),
            )
        )
    available = [filing for filing in parsed if filing.available_at <= observed_at]
    missing_required = required_accessions - {filing.accession for filing in available}
    latest_periodic = next(
        (
            filing
            for filing in sorted(available, key=lambda item: item.available_at, reverse=True)
            if filing.form.removesuffix("/A") in _PERIODIC_FORMS
        ),
        None,
    )
    if latest_periodic is None:
        history = (
            periodic_history_receipt(submissions, padded_cik, cutoff)
            if not missing_required and not overrides and not availability
            else None
        )
        return SecIssuerFilingManifest(
            padded_cik,
            observed_at,
            None,
            None,
            (),
            False,
            "periodic_financial_history_unavailable"
            if history is not None
            else "latest_periodic_filing_not_in_recent_manifest",
            periodic_history=history,
        )
    window_start = min(latest_periodic.available_at, required_since or latest_periodic.available_at)
    in_window = sorted(
        (
            filing
            for filing in available
            if filing.available_at >= window_start or filing.accession in required_accessions
        ),
        key=lambda item: (item.available_at, item.accession),
    )
    selected = {filing.accession for filing in in_window}
    # A private acceptance can precede the current periodic filing by months.
    # Resolve its release before deciding whether it belongs in this public window.
    candidates = tuple(
        filing
        for filing in parsed
        if filing.accession in selected
        or filing.accession in overrides
        or (
            filing.form.removesuffix("/A") in {"UPLOAD", "CORRESP", "DRS"}
            and filing.accepted_at <= observed_at
        )
    )
    candidates = tuple(sorted(candidates, key=lambda item: (item.available_at, item.accession)))
    for filing in candidates:
        if not _SEC_ACCESSION.fullmatch(filing.accession) or not _SEC_PRIMARY_DOCUMENT.fullmatch(
            filing.primary_document
        ):
            return SecIssuerFilingManifest(
                padded_cik,
                observed_at,
                window_start,
                latest_periodic.accession,
                (),
                False,
                f"invalid_filing_metadata:{filing.accession}",
            )
    count = max(len(in_window), len(candidates))
    if max_filings is not None and count > max_filings:
        return SecIssuerFilingManifest(
            padded_cik,
            observed_at,
            window_start,
            latest_periodic.accession,
            tuple(in_window),
            False,
            f"filing_manifest_exceeds_budget:{count}>{max_filings}",
            candidates,
        )
    return SecIssuerFilingManifest(
        padded_cik,
        observed_at,
        window_start,
        latest_periodic.accession,
        tuple(in_window),
        not missing_required,
        "required_financial_filing_unavailable:" + ",".join(sorted(missing_required))
        if missing_required
        else None,
        clock_candidates=candidates,
    )


@dataclass(frozen=True)
class SecCurrentFilingsPollResult:
    documents: tuple[RawDocument, ...]
    next_cursor: datetime
    metadata_pages: int
    metadata_item_count: int
    eligible_item_count: int
    known_replay_item_count: int
    pending_item_count: int
    followup_requests: int
    backlog_remaining: bool
    replay_started_at: datetime
    coverage_through: datetime


@dataclass(frozen=True)
class _SecFilingMetadata:
    provider_id: str
    index_url: str
    title: str
    form: str
    entry_id: object
    published_at: datetime
    cofiling_index_urls: tuple[str, ...]
    cofiling_titles: tuple[str, ...]


def authenticated_complete_event_identity(
    provider_id: str, canonical_url: str, published_at: datetime, metadata: Mapping[str, object]
) -> tuple[str, str] | None:
    """Identify a retained complete public event with its original authenticated clock."""
    accession, cik = str(metadata.get("accession", "")), str(metadata.get("issuer_cik", ""))
    try:
        accepted = datetime.fromisoformat(str(metadata.get("header_accepted_at", "")))
        public = datetime.fromisoformat(str(metadata.get("public_available_at", "")))
    except ValueError:
        return None
    complete = metadata.get("complete_submission")
    legacy_path = f"edgar/data/{int(cik)}/{accession}.txt" if _SEC_CIK.fullmatch(cik) else ""
    filers = metadata.get("filer_ciks")
    legacy = "complete_submission" not in metadata and metadata.get("archive_path") == legacy_path
    if "filer_ciks" not in metadata and legacy:
        filers = [cik]
    if (
        not isinstance(filers, list)
        or not filers
        or any(not isinstance(filer, str) or not _SEC_CIK.fullmatch(filer) for filer in filers)
        or cik not in filers
        or not (complete is True or legacy)
        or str(metadata.get("form", "")).upper().removesuffix("/A") not in {"8-K", "6-K"}
        or not _SEC_ACCESSION.fullmatch(accession)
        or not _SEC_CIK.fullmatch(cik)
        or metadata.get("authenticated_origin") != "https://www.sec.gov"
        or metadata.get("acceptance_source") != "submission_header"
        or accepted.tzinfo is None
        or public.tzinfo is None
        or accepted != public
        or public != (published_at if published_at.tzinfo else published_at.replace(tzinfo=UTC))
        or canonical_url != f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession}.txt"
        or provider_id not in {accession, f"{accession}:complete-submission"}
    ):
        return None
    return cik, accession


class SecCurrentFilingsSource:
    """Incremental EDGAR current-filings reader with conservative rate limiting."""

    name = "sec_edgar"
    base_url = "https://www.sec.gov/cgi-bin/browse-edgar"
    allowed_forms = {"8-K", "10-Q", "10-K", "6-K", "20-F", "40-F"}
    allowed_origin = "https://www.sec.gov"
    # Metadata is cheap relative to filing bodies. A higher explicit cap lets a
    # frozen cursor be located before spending the bounded document budget.
    max_pages = 100
    # Deep unfiltered offsets repeatedly return HTTP503; native form streams
    # avoid unrelated ownership volume without changing the admitted forms.
    unfiltered_offset_limit = 5_000
    # Live metadata catch-up can consume most of the 180-second poll deadline.
    # Keep filing-body work small enough to commit one proven boundary per run.
    max_documents = 50
    max_followups = 1_000
    total_deadline_seconds = 180
    publication_lag = timedelta(minutes=15)
    replay_window = timedelta(hours=6)

    @staticmethod
    def _same_accession_alias(existing: _SecFilingMetadata, repeated: _SecFilingMetadata) -> bool:
        """Recognize SEC multi-registrant aliases without merging ambiguous filings."""

        if (
            existing.provider_id != repeated.provider_id
            or existing.form != repeated.form
            or existing.published_at != repeated.published_at
            or existing.entry_id != repeated.entry_id
        ):
            return False
        accession = existing.provider_id
        suffix = next(
            (value for value in ("-index.htm", "-index.html") if accession.endswith(value)),
            None,
        )
        if suffix is None:
            return False
        expected_directory = accession.removesuffix(suffix).replace("-", "")
        for index_url in (existing.index_url, repeated.index_url):
            path_parts = urlparse(index_url).path.rstrip("/").split("/")
            if len(path_parts) < 2 or tuple(path_parts[-2:]) != (
                expected_directory,
                accession,
            ):
                return False
        return True

    def __init__(
        self,
        user_agent: str,
        requests_per_second: int = 8,
        page_size: int = 100,
        retry_attempts: int = 4,
    ) -> None:
        if not 1 <= page_size <= 100:
            raise ValueError("SEC page size must be between 1 and 100")
        self.client = RateLimitedHttpClient(
            requests_per_second=requests_per_second,
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            # Keep each socket attempt short enough for configured transient-failure
            # retries to fit inside the request and poll deadlines below.
            timeout=10,
            retry_attempts=retry_attempts,
            allowed_origins={self.allowed_origin},
            max_response_bytes=20_000_000,
            total_deadline_seconds=45,
        )
        self.page_size = page_size

    @staticmethod
    def _primary_document_url(index_url: str, index_html: bytes, form: str) -> str | None:
        """Resolve the filing body rather than treating the SEC index page as evidence."""

        soup = BeautifulSoup(index_html, "lxml")
        for row in soup.find_all("tr"):
            cells = row.find_all("td")
            if not cells:
                continue
            cell_text = [" ".join(cell.stripped_strings) for cell in cells]
            if form not in cell_text:
                continue
            link = row.find("a", href=True)
            if link is not None:
                href = str(link["href"])
                parsed = urlparse(href)
                inline_document = parse_qs(parsed.query).get("doc")
                if inline_document:
                    resolved = urljoin(index_url, inline_document[0])
                else:
                    resolved = urljoin(index_url, href)
                if https_origin(resolved) != SecCurrentFilingsSource.allowed_origin:
                    raise ProviderSafetyError("SEC primary document origin is not allowlisted")
                return resolved
        return None

    async def poll(
        self,
        cursor: datetime | None = None,
        *,
        known_provider_ids: frozenset[str] = frozenset(),
    ) -> SecCurrentFilingsPollResult:
        cursor = cursor or datetime.now(UTC).replace(hour=0, minute=0, second=0)
        results: list[RawDocument] = []
        eligible_by_accession: dict[str, _SecFilingMetadata] = {}
        start = 0
        now = datetime.now(UTC)
        coverage_through = now - self.publication_lag
        replay_started_at = min(cursor, coverage_through - self.replay_window)

        pages = 0
        followups = 0
        metadata_item_count = 0
        feed_exhausted = False
        reached_replay_floor = False
        form_streams = iter(sorted(self.allowed_forms))
        form_filter = None
        selected: list[_SecFilingMetadata] = []
        pending: list[_SecFilingMetadata] = []
        backlog_remaining = False
        try:
            async with asyncio.timeout(self.total_deadline_seconds):
                # First locate the prior cursor using metadata only. Fetching filing
                # bodies before this boundary can waste the batch. The moving
                # offset feed is replayed conservatively and never represented as
                # gap-free coverage.
                while not reached_replay_floor and pages < self.max_pages:
                    if form_filter is None and start >= self.unfiltered_offset_limit:
                        form_filter = next(form_streams)
                        start = 0
                    pages += 1
                    query = urlencode(
                        {
                            "action": "getcurrent",
                            "count": self.page_size,
                            "start": start,
                            "output": "atom",
                            **({"type": form_filter} if form_filter is not None else {}),
                        }
                    )
                    response = await self.client.get(f"{self.base_url}?{query}")
                    feed = feedparser.parse(response.content)
                    if feed.bozo or feed.version != "atom10":
                        raise SecCurrentFilingsError(
                            "invalid_current_feed", "SEC returned an invalid Atom feed"
                        )
                    if len(feed.entries) > self.page_size:
                        raise RuntimeError("SEC feed exceeded the declared page-size budget")
                    page_timestamps: list[datetime] = []
                    for entry in feed.entries:
                        published = parse_datetime(entry.updated).astimezone(UTC)
                        metadata_item_count += 1
                        page_timestamps.append(published)
                        if published <= replay_started_at or published > coverage_through:
                            continue
                        form = str(entry.get("category", "")).split()[0]
                        if (
                            form_filter is not None
                            and form.removesuffix("/A") in self.allowed_forms
                            and form.removesuffix("/A") != form_filter
                        ):
                            raise SecCurrentFilingsError(
                                "current_feed_filter_mismatch",
                                "SEC form stream returned a different admitted form",
                            )
                        if form.removesuffix("/A") not in self.allowed_forms:
                            continue
                        index_url = str(entry.link)
                        if https_origin(index_url) != self.allowed_origin:
                            raise ProviderSafetyError("SEC filing index origin is not allowlisted")
                        accession = index_url.rstrip("/").split("/")[-1]
                        item = _SecFilingMetadata(
                            provider_id=accession,
                            index_url=index_url,
                            title=str(entry.title),
                            form=form,
                            entry_id=entry.get("id"),
                            published_at=published,
                            cofiling_index_urls=(index_url,),
                            cofiling_titles=(str(entry.title),),
                        )
                        existing = eligible_by_accession.get(accession)
                        if existing is not None:
                            same_metadata = (
                                existing.form == item.form
                                and existing.published_at == item.published_at
                                and existing.entry_id == item.entry_id
                            )
                            if not same_metadata or (
                                existing.index_url != item.index_url
                                and not self._same_accession_alias(existing, item)
                            ):
                                raise SecCurrentFilingsError(
                                    "duplicate_accession_conflict",
                                    "SEC feed repeated an accession with conflicting metadata",
                                )
                            index_urls = tuple(
                                sorted(
                                    set(existing.cofiling_index_urls)
                                    | set(item.cofiling_index_urls)
                                )
                            )
                            titles = tuple(
                                sorted(set(existing.cofiling_titles) | set(item.cofiling_titles))
                            )
                            eligible_by_accession[accession] = _SecFilingMetadata(
                                provider_id=existing.provider_id,
                                index_url=index_urls[0],
                                title=titles[0],
                                form=existing.form,
                                entry_id=existing.entry_id,
                                published_at=existing.published_at,
                                cofiling_index_urls=index_urls,
                                cofiling_titles=titles,
                            )
                        else:
                            eligible_by_accession[accession] = item
                    stream_finished = not page_timestamps or all(
                        published <= replay_started_at for published in page_timestamps
                    )
                    if stream_finished:
                        if form_filter is None:
                            feed_exhausted = not page_timestamps
                            reached_replay_floor = bool(page_timestamps)
                            break
                        form_filter = next(form_streams, None)
                        if form_filter is None:
                            reached_replay_floor = True
                            break
                        start = 0
                    else:
                        start += self.page_size

                if not reached_replay_floor and not feed_exhausted:
                    raise SecCurrentFilingsError(
                        "cursor_not_reached",
                        "SEC filing metadata did not reach a completed replay page "
                        "within the budget",
                    )

                # Oldest-first batches converge without skipping newer filings. A
                # timestamp group is indivisible, so a persisted cursor proves every
                # allowed filing at that exact boundary was processed.
                batch_limit = min(self.max_documents, self.max_followups // 2)
                eligible = list(eligible_by_accession.values())
                pending = [item for item in eligible if item.provider_id not in known_provider_ids]
                reserved_followups = 0
                for _, timestamp_group_iter in groupby(
                    sorted(pending, key=lambda item: item.published_at),
                    key=lambda item: item.published_at,
                ):
                    timestamp_group = list(timestamp_group_iter)
                    group_followups = sum(
                        3 if item.form.removesuffix("/A") in {"8-K", "6-K"} else 2
                        for item in timestamp_group
                    )
                    if len(timestamp_group) > batch_limit or group_followups > self.max_followups:
                        raise SecCurrentFilingsError(
                            "timestamp_group_exceeds_budget",
                            "SEC filing timestamp group exceeded the bounded document budget",
                        )
                    if (
                        len(selected) + len(timestamp_group) > batch_limit
                        or reserved_followups + group_followups > self.max_followups
                    ):
                        break
                    selected.extend(timestamp_group)
                    reserved_followups += group_followups

                backlog_remaining = len(selected) < len(pending)
                for item in selected:
                    followups += 1
                    submission_metadata: dict[str, object] = {}
                    primary_url = None
                    if item.form.removesuffix("/A") in {"8-K", "6-K"}:
                        path = re.fullmatch(
                            r"/Archives/edgar/data/(?P<cik>\d{1,10})/(?P<directory>\d{18})/"
                            r"(?P<accession>\d{10}-\d{2}-\d{6})-index\.html?",
                            urlparse(item.index_url).path,
                        )
                        if path is None or path["directory"] != path["accession"].replace("-", ""):
                            raise SecCurrentFilingsError(
                                "current_filing_authentication", "invalid SEC event index path"
                            )
                        indexed = indexed_submission_filing(
                            path["cik"],
                            SecIssuerFiling(path["accession"], item.form, item.published_at, ""),
                        )
                        canonical_url = f"https://www.sec.gov/Archives/{indexed.archive_path}"
                        try:
                            filing = await self.client.get(canonical_url)
                        except ProviderResponseTooLargeError:
                            submission_metadata = {
                                "complete_submission": False,
                                "complete_submission_limitation": "provider_response_too_large",
                            }
                            followups += 1
                        else:
                            header = _indexed_submission_header(indexed, filing.content)
                            if (
                                header.private_to_public
                                or header.accepted_at != item.published_at
                                or any(
                                    re.fullmatch(
                                        r"/Archives/edgar/data/\d{1,10}/"
                                        + path["directory"]
                                        + "/"
                                        + re.escape(path["accession"])
                                        + r"-index\.html?",
                                        urlparse(alias).path,
                                    )
                                    is None
                                    or urlparse(alias).path.split("/")[4].zfill(10)
                                    not in header.filer_ciks
                                    for alias in item.cofiling_index_urls
                                )
                            ):
                                raise SecCurrentFilingsError(
                                    "current_filing_authentication",
                                    "event submission does not prove the feed public clock",
                                )
                            submission_metadata = {
                                "accession": indexed.accession,
                                "feed_provider_id": item.provider_id,
                                "issuer_cik": indexed.cik,
                                "filer_ciks": list(header.filer_ciks),
                                "header_accepted_at": header.accepted_at.isoformat(),
                                "public_available_at": item.published_at.isoformat(),
                                "acceptance_source": "submission_header",
                                "complete_submission": True,
                            }
                    if submission_metadata.get("complete_submission") is not True:
                        index = await self.client.get(item.index_url)
                        primary_url = self._primary_document_url(
                            item.index_url, index.content, item.form
                        )
                        if primary_url:
                            followups += 1
                            if followups > self.max_followups:
                                raise SecCurrentFilingsError(
                                    "followup_budget_exceeded",
                                    "SEC filing poll exceeded the follow-up request budget",
                                )
                        filing = index
                        if primary_url:
                            try:
                                filing = await self.client.get(primary_url)
                            except ProviderResponseTooLargeError:
                                # One oversized body must not fail the poll and pin the cursor;
                                # keep the index page as an unresolved primary instead.
                                submission_metadata = submission_metadata | {
                                    "primary_document_limitation": "provider_response_too_large"
                                }
                                primary_url = None
                        canonical_url = primary_url or item.index_url
                    results.append(
                        RawDocument(
                            provider_id=(
                                f"{submission_metadata['accession']}:complete-submission"
                                if submission_metadata.get("complete_submission") is True
                                else item.provider_id
                            ),
                            source_name=self.name,
                            source_type=SourceType.SEC,
                            evidence_tier=EvidenceTier.PRIMARY,
                            canonical_url=canonical_url,
                            title=item.title,
                            raw_bytes=filing.content,
                            content_type=filing.headers.get("content-type", "text/html"),
                            published_at=item.published_at,
                            first_seen_at=now,
                            retrieved_at=now,
                            effective_at=item.published_at,
                            provider_metadata={
                                "form": item.form,
                                "entry_id": item.entry_id,
                                "filing_index_url": item.index_url,
                                "cofiling_index_urls": list(item.cofiling_index_urls),
                                "cofiling_titles": list(item.cofiling_titles),
                                "primary_document_resolved": primary_url is not None,
                                "authenticated_origin": self.allowed_origin,
                                **submission_metadata,
                            },
                        )
                    )
        except TimeoutError:
            raise SecCurrentFilingsError(
                "provider_deadline",
                "SEC poll exceeded its bounded request or total deadline",
            ) from None
        next_cursor = (
            max(cursor, selected[-1].published_at)
            if backlog_remaining and selected
            else coverage_through
        )
        return SecCurrentFilingsPollResult(
            documents=tuple(results),
            next_cursor=next_cursor,
            metadata_pages=pages,
            metadata_item_count=metadata_item_count,
            eligible_item_count=len(eligible),
            known_replay_item_count=len(eligible) - len(pending),
            pending_item_count=len(pending),
            followup_requests=followups,
            backlog_remaining=backlog_remaining,
            replay_started_at=replay_started_at,
            coverage_through=coverage_through,
        )


def sec_xml_primary_url(
    index_url: str,
    index_body: bytes,
    *,
    issuer_cik: str,
    accession: str,
    form: str,
    primary_document: str,
) -> str:
    """Bind a SEC stylesheet display to the original XML listed in that filing."""
    match = re.fullmatch(r"xsl[A-Za-z0-9_-]+/([A-Za-z0-9][A-Za-z0-9._-]*\.xml)", primary_document)
    if (
        match is None
        or not _SEC_CIK.fullmatch(issuer_cik.zfill(10))
        or not _SEC_ACCESSION.fullmatch(accession)
        or len(index_body) > 1_000_000
    ):
        raise ValueError("SEC XML primary identity is invalid")
    base = (
        f"https://www.sec.gov/Archives/edgar/data/{int(issuer_cik)}/{accession.replace('-', '')}/"
    )
    if index_url != f"{base}{accession}-index.htm":
        raise ValueError("SEC XML filing index identity differs")
    links: list[tuple[str, str]] = []
    for row in BeautifulSoup(index_body, "lxml").select("table.tableFile tr"):
        cells = row.find_all("td")
        if len(cells) < 4 or cells[3].get_text(strip=True) != form:
            continue
        anchors = row.find_all("a", href=True)
        if len(anchors) != 1:
            raise ValueError("SEC XML primary index is ambiguous")
        links.append((cells[0].get_text(strip=True), urljoin(index_url, str(anchors[0]["href"]))))
    original = base + match[1]
    if len(links) != 2 or set(links) != {("1", base + primary_document), ("1", original)}:
        raise ValueError("SEC XML primary originals differ from the filing index")
    return original


def sec_filing_component_inventory(
    content: bytes, *, cik: str, filing: SecIssuerFiling
) -> list[dict[str, object]]:
    """Authenticate the complete declared component inventory, without reading graphics."""
    if len(content) > 1_000_000 or not _SEC_CIK.fullmatch(cik.zfill(10)):
        raise ValueError("SEC component index limit or issuer differs")
    base = (
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{filing.accession.replace('-', '')}/"
    )
    rows: list[dict[str, object]] = []
    complete_rows = 0
    soup = BeautifulSoup(content, "lxml")
    try:
        accepted = [
            node.find_next_sibling()
            for node in soup.select(".infoHead")
            if node.get_text(strip=True) == "Accepted"
        ]
        filer = soup.select(".companyName")
        if (
            soup.title is None
            or soup.title.get_text(strip=True) != f"EDGAR Filing Documents for {filing.accession}"
            or len(accepted) != 1
            or accepted[0] is None
            or datetime.strptime(accepted[0].get_text(strip=True), "%Y-%m-%d %H:%M:%S")
            .replace(tzinfo=ZoneInfo("America/New_York"))
            .astimezone(UTC)
            != filing.accepted_at
            or len(filer) != 1
            or re.search(
                r"\(Filer\) CIK : " + cik.zfill(10) + r"\b", filer[0].get_text(" ", strip=True)
            )
            is None
        ):
            raise ValueError("SEC component index issuer or public clock differs")
        for row in soup.select("table.tableFile tr"):
            cells = row.find_all("td", recursive=False)
            if not cells:
                continue
            values = [cell.get_text(" ", strip=True) for cell in cells]
            if len(values) != 5:
                raise ValueError("SEC component index row differs")
            sequence, description, filename, form, size = values
            links = row.find_all("a", href=True)
            if description == "Complete submission text file":
                complete_rows += 1
                if (
                    sequence
                    or form
                    or filename != filing.accession + ".txt"
                    or len(links) != 1
                    or urljoin(base, str(links[0]["href"])) != base + filename
                    or not size.isdecimal()
                    or int(size) <= 0
                ):
                    raise ValueError("SEC complete submission index row differs")
                continue
            if (
                not sequence.isdecimal()
                or int(sequence) < 1
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", filename) is None
                or len(links) != 1
                or urljoin(base, str(links[0]["href"])) != base + filename
                or not size.isdecimal()
                or int(size) <= 0
                or (
                    form != filing.form
                    and form != "GRAPHIC"
                    and not re.fullmatch(r"EX-\d+(?:\.\d+)?", form)
                )
            ):
                raise ValueError("SEC component identity or type differs")
            rows.append(
                {
                    "sequence": int(sequence),
                    "filename": filename,
                    "form": form,
                    "declared_bytes": int(size),
                    "url": base + filename,
                }
            )
    finally:
        soup.decompose()
    selected = [row for row in rows if row["form"] != "GRAPHIC"]
    if (
        not rows
        or complete_rows != 1
        or len(rows) > 1000
        or not 1 <= len(selected) <= 16
        or len({row["sequence"] for row in rows}) != len(rows)
        or len({str(row["filename"]).casefold() for row in rows}) != len(rows)
        or [row for row in rows if row["sequence"] == 1 or row["form"] == filing.form]
        != [
            row
            for row in rows
            if row["sequence"] == 1
            and row["form"] == filing.form
            and row["filename"] == filing.primary_document
        ]
        or len([row for row in rows if row["sequence"] == 1]) != 1
        or any(int(str(row["declared_bytes"])) > 100_000_000 for row in selected)
        or sum(int(str(row["declared_bytes"])) for row in selected) > 200_000_000
    ):
        raise ValueError("SEC component inventory is ambiguous or exceeds its budget")
    return rows


def sec_primary_document_url_matches(
    canonical_url: str,
    metadata: Mapping[str, object],
    *,
    issuer_cik: str,
    accession: str,
    form: str,
    primary_document: str,
) -> bool:
    if canonical_url.rstrip("/").endswith(f"/{primary_document}"):
        return True
    proof = metadata.get("xml_primary_index")
    if not isinstance(proof, dict):
        return False
    try:
        encoded = proof["raw_bytes_base64"]
        if not isinstance(encoded, str) or len(encoded) > 1_333_336:
            return False
        body = b64decode(encoded, validate=True)
        return sha256(body).hexdigest() == proof["sha256"] and canonical_url == sec_xml_primary_url(
            proof["source_url"],
            body,
            issuer_cik=issuer_cik,
            accession=accession,
            form=form,
            primary_document=primary_document,
        )
    except (KeyError, TypeError, ValueError):
        return False


class SecCompanyFactsSource:
    name = "sec_companyfacts"

    def __init__(
        self,
        user_agent: str,
        requests_per_second: int = 8,
        retry_attempts: int = 4,
        maximum_response_bytes: int = 50_000_000,
        filing_body_maximum_response_bytes: int | None = None,
        complete_submission_maximum_response_bytes: int | None = None,
    ) -> None:
        self._filing_body_maximum_response_bytes = (
            maximum_response_bytes
            if filing_body_maximum_response_bytes is None
            else filing_body_maximum_response_bytes
        )
        if self._filing_body_maximum_response_bytes <= 0:
            raise ValueError("SEC filing body byte budget must be positive")
        self._complete_submission_maximum_response_bytes = (
            self._filing_body_maximum_response_bytes
            if complete_submission_maximum_response_bytes is None
            else complete_submission_maximum_response_bytes
        )
        if self._complete_submission_maximum_response_bytes <= 0:
            raise ValueError("SEC complete submission byte budget must be positive")
        self.client = RateLimitedHttpClient(
            requests_per_second=requests_per_second,
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            retry_attempts=retry_attempts,
            allowed_origins={"https://data.sec.gov", "https://www.sec.gov"},
            max_response_bytes=maximum_response_bytes,
            total_deadline_seconds=60,
        )
        self._public_release_indexes: dict[date, dict[str, object]] = {}

    async def get_companyfacts(self, cik: str) -> dict[str, object]:
        padded = cik.zfill(10)
        response = await self.client.get(
            f"https://data.sec.gov/api/xbrl/companyfacts/CIK{padded}.json"
        )
        return cast(dict[str, object], response.json())

    async def get_submissions(self, cik: str) -> dict[str, object]:
        padded = cik.zfill(10)
        response = await self.client.get(f"https://data.sec.gov/submissions/CIK{padded}.json")
        return cast(dict[str, object], response.json())

    async def get_primary_filing(
        self,
        cik: str,
        filing: SecIssuerFiling,
    ) -> RawDocument:
        """Fetch an exact primary filing body named by the issuer submissions manifest."""

        padded = cik.zfill(10)
        if not _SEC_CIK.fullmatch(padded) or not _SEC_ACCESSION.fullmatch(filing.accession):
            raise ValueError("SEC issuer filing identity is invalid")
        if not _SEC_PRIMARY_DOCUMENT.fullmatch(filing.primary_document):
            raise ValueError("SEC primary filing filename is invalid")
        accession_path = filing.accession.replace("-", "")
        accession_filer_cik = filing.accession.split("-", 1)[0]
        issuer_path = str(int(padded))
        canonical_url = (
            f"https://www.sec.gov/Archives/edgar/data/{issuer_path}/"
            f"{accession_path}/{filing.primary_document}"
        )
        index_url = (
            f"https://www.sec.gov/Archives/edgar/data/{issuer_path}/"
            f"{accession_path}/{filing.accession}-index.htm"
        )
        if https_origin(canonical_url) != "https://www.sec.gov":
            raise ProviderSafetyError("SEC primary document origin is not allowlisted")
        response = await self.client.get(
            canonical_url, max_response_bytes=self._filing_body_maximum_response_bytes
        )
        xml_index: dict[str, object] = {}
        if (
            re.fullmatch(
                r"xsl[A-Za-z0-9_-]+/[A-Za-z0-9][A-Za-z0-9._-]*\.xml", filing.primary_document
            )
            and not _html_to_text(
                response.content,
                xml="xml" in response.headers.get("content-type", "")
                or response.content.lstrip().startswith(b"<?xml"),
            )[0]
        ):
            index = await self.client.get(index_url, max_response_bytes=1_000_000)
            canonical_url = sec_xml_primary_url(
                index_url,
                index.content,
                issuer_cik=padded,
                accession=filing.accession,
                form=filing.form,
                primary_document=filing.primary_document,
            )
            xml_index = {
                "xml_primary_index": {
                    "source_url": index_url,
                    "sha256": sha256(index.content).hexdigest(),
                    "raw_bytes_base64": b64encode(index.content).decode(),
                }
            }
            response = await self.client.get(
                canonical_url, max_response_bytes=self._filing_body_maximum_response_bytes
            )
        retrieved_at = datetime.now(UTC)
        return RawDocument(
            provider_id=filing.accession,
            source_name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=canonical_url,
            title=f"SEC {filing.form} {filing.accession}",
            raw_bytes=response.content,
            content_type=response.headers.get("content-type", "text/html"),
            published_at=filing.available_at,
            first_seen_at=retrieved_at,
            retrieved_at=retrieved_at,
            effective_at=filing.accepted_at,
            provider_metadata={
                "form": filing.form,
                "accession": filing.accession,
                "issuer_cik": padded,
                "accession_filer_cik": accession_filer_cik,
                "filing_index_url": index_url,
                "primary_document": filing.primary_document,
                "primary_document_resolved": True,
                "authenticated_origin": "https://www.sec.gov",
                "manifest_source": "sec_submissions",
                "header_accepted_at": filing.accepted_at.isoformat(),
                "public_available_at": filing.available_at.isoformat(),
                **xml_index,
            },
        )

    async def get_filing_index_header(
        self,
        cik: str,
        filing: SecIssuerFiling,
    ) -> RawDocument:
        """Fetch an authenticated filing header, using the complete archive when needed."""

        padded = cik.zfill(10)
        if not _SEC_CIK.fullmatch(padded) or not _SEC_ACCESSION.fullmatch(filing.accession):
            raise ValueError("SEC issuer filing identity is invalid")
        accession_path = filing.accession.replace("-", "")
        requested_at = datetime.now(UTC)
        # Older archives may have a usable SGML header but an absent or incomplete HTML sidecar.
        # Fetching it avoids downloading exhibits just to authenticate the clock.
        for suffix, acceptance_source in (
            ("-index-headers.html", "index_header"),
            (".hdr.sgml", "sgml_header"),
            (".txt", "submission_header"),
        ):
            url = (
                f"https://www.sec.gov/Archives/edgar/data/{int(padded)}/"
                f"{accession_path}/{filing.accession}{suffix}"
            )
            if https_origin(url) != "https://www.sec.gov":
                raise ProviderSafetyError("SEC filing index header origin is not allowlisted")
            try:
                response = await self.client.get(url)
                header = sec_submission_header(response.content)
                if acceptance_source == "index_header" and header is None:
                    continue
                break
            except HTTPStatusError as error:
                if error.response.status_code != 404 or acceptance_source == "submission_header":
                    raise
        observed_at = datetime.now(UTC)
        document = RawDocument(
            provider_id=filing.accession,
            source_name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=url,
            title=f"SEC index header {filing.form} {filing.accession}",
            raw_bytes=response.content,
            content_type=response.headers.get("content-type", "text/html"),
            published_at=observed_at,
            first_seen_at=observed_at,
            retrieved_at=observed_at,
            effective_at=header.accepted_at if header is not None else filing.accepted_at,
            provider_metadata={
                "form": filing.form,
                "accession": filing.accession,
                "issuer_cik": padded,
                "authenticated_origin": "https://www.sec.gov",
                "acceptance_source": acceptance_source,
                "public_availability_basis": SEC_PUBLIC_OBSERVED_BASIS,
                "public_observation": {
                    "source_url": url,
                    "raw_sha256": sha256(response.content).hexdigest(),
                    "http_status": response.status_code,
                    "requested_at": requested_at.isoformat(),
                    "verified_at": observed_at.isoformat(),
                },
            },
        )
        release_index = None
        try:
            async with asyncio.timeout(10):
                if (
                    header is not None
                    and header.private_to_public
                    and header.accession == filing.accession
                    and header.form == filing.form.upper()
                    and (
                        (header.form == "UPLOAD" and padded in header.filed_for_ciks)
                        or (
                            header.form.removesuffix("/A") in _PUBLIC_RELEASE_FILER_FORMS
                            and padded in header.filer_ciks
                        )
                    )
                ):
                    release_day = header.public_release_date or header.archive_date
                    if release_day is not None:
                        for offset in range(SEC_PUBLIC_INDEX_LOOKAHEAD_DAYS + 1):
                            index_day = release_day + timedelta(days=offset)
                            if index_day > datetime.now(ZoneInfo("America/New_York")).date():
                                break
                            candidate = self._public_release_indexes.get(index_day)
                            if candidate is None:
                                release_url = (
                                    f"https://www.sec.gov/Archives/edgar/daily-index/{index_day.year}/"
                                    f"QTR{(index_day.month - 1) // 3 + 1}/"
                                    f"master.{index_day:%Y%m%d}.idx"
                                )
                                try:
                                    release_response = await self.client.get(
                                        release_url, max_response_bytes=SEC_PUBLIC_INDEX_MAX_BYTES
                                    )
                                except HTTPStatusError as error:
                                    if error.response.status_code not in {403, 404}:
                                        raise
                                    # Historical daily editions are also distributed as gzip files.
                                    release_url += ".gz"
                                    try:
                                        release_response = await self.client.get(
                                            release_url,
                                            max_response_bytes=SEC_PUBLIC_INDEX_MAX_BYTES,
                                        )
                                    except HTTPStatusError as compressed_error:
                                        if compressed_error.response.status_code in {403, 404}:
                                            continue
                                        raise
                                candidate = {
                                    "source_url": release_url,
                                    "authenticated_origin": "https://www.sec.gov",
                                    "sha256": sha256(release_response.content).hexdigest(),
                                    "raw_bytes_base64": b64encode(
                                        release_response.content
                                    ).decode(),
                                }
                                if len(self._public_release_indexes) >= 16:
                                    self._public_release_indexes.pop(
                                        next(iter(self._public_release_indexes))
                                    )
                                self._public_release_indexes[index_day] = candidate
                            if _sec_release_index_matches(
                                candidate, index_day, filing.accession, padded, header.form
                            ):
                                release_index = candidate
                                break
        except (TimeoutError, RequestError, HTTPStatusError, ProviderResponseTooLargeError):
            # The already authenticated public header remains usable at its true observation.
            pass
        clock = reconciled_sec_acceptance_clock(
            filing.accepted_at,
            header,
            accession=filing.accession,
            cik=padded,
            form=filing.form,
            public_release_index=release_index,
            public_observation=document,
        )
        if clock is None:
            unresolved_public_clock = (
                header is not None
                # UPLOAD identity may be authentic even without a release marker.
                # Neither that identity nor the archive date proves public availability.
                and (header.private_to_public or header.form == "UPLOAD")
                and header.accession == filing.accession
                and header.form == filing.form.upper()
                and (
                    (header.form == "UPLOAD" and padded in header.filed_for_ciks)
                    or (
                        header.form.removesuffix("/A") in _PUBLIC_RELEASE_FILER_FORMS
                        and padded in header.filer_ciks
                    )
                )
            )
            raise SecCurrentFilingsError(
                "filing_public_availability_unresolved"
                if unresolved_public_clock
                else "filing_index_header_authentication",
                "filing has no authenticated public availability clock"
                if unresolved_public_clock
                else f"index header does not authenticate issuer {padded}, "
                f"accession {filing.accession}, form {filing.form}",
            )
        document = document.model_copy(
            update={
                "published_at": clock.public_available_at,
                "effective_at": clock.accepted_at,
                "provider_metadata": document.provider_metadata
                | {
                    "api_accepted_at": clock.api_accepted_at.astimezone(UTC).isoformat(),
                    "header_accepted_at": clock.accepted_at.isoformat(),
                    "public_available_at": clock.public_available_at.isoformat(),
                    "public_availability_basis": clock.public_availability_basis,
                    **(
                        {"public_release_index": release_index} if release_index is not None else {}
                    ),
                    "index_header_raw_sha256": sha256(response.content).hexdigest(),
                },
            }
        )
        if (
            sec_acceptance_header_source_failure(
                document, accession=filing.accession, form=filing.form
            )
            is not None
        ):
            raise SecCurrentFilingsError(
                "filing_index_header_authentication",
                "index header source envelope is invalid",
            )
        return document

    async def get_quarterly_filing_index(
        self,
        year: int,
        quarter: int,
        *,
        forms: frozenset[str] | None = None,
        ciks: frozenset[str] | None = None,
    ) -> tuple[SecHistoricalFiling, ...]:
        """Fetch one bounded SEC master index without depending on current issuer status."""

        if year < 1994 or quarter not in {1, 2, 3, 4}:
            raise ValueError("SEC index year/quarter is outside the supported archive")
        response = await self.client.get(
            f"https://www.sec.gov/Archives/edgar/full-index/{year}/QTR{quarter}/master.idx"
        )
        rows: list[SecHistoricalFiling] = []
        in_body = False
        normalized_ciks = {cik.zfill(10) for cik in ciks} if ciks is not None else None
        for raw_bytes in BytesIO(response.content):
            raw_line = raw_bytes.decode("latin-1").rstrip("\r\n")
            if raw_line.startswith("---"):
                in_body = True
                continue
            if not in_body or not raw_line.strip():
                continue
            fields = raw_line.split("|", 4)
            if len(fields) != 5 or not _SEC_INDEX_PATH.fullmatch(fields[4]):
                raise SecCurrentFilingsError("invalid_historical_index", "malformed master row")
            cik = fields[0].zfill(10)
            form = fields[2].upper()
            if (forms is not None and form not in forms) or (
                normalized_ciks is not None and cik not in normalized_ciks
            ):
                continue
            try:
                rows.append(
                    SecHistoricalFiling(
                        cik=cik,
                        company_name=fields[1],
                        form=form,
                        filed_date=date.fromisoformat(fields[3]),
                        archive_path=fields[4],
                    )
                )
            except ValueError as error:
                raise SecCurrentFilingsError(
                    "invalid_historical_index", "malformed master row"
                ) from error
            if len(rows) > SEC_QUARTERLY_INDEX_MAX_ROWS:
                raise SecCurrentFilingsError(
                    "historical_index_budget", "master index exceeded its row budget"
                )
        if not rows:
            raise SecCurrentFilingsError("invalid_historical_index", "empty master index")
        return tuple(rows)

    async def get_filing_components(
        self,
        cik: str,
        filing: SecIssuerFiling,
        destination: MutableMapping[str, RawDocument | BaseException],
    ) -> None:
        """Obtain bounded genuine exhibit originals when the SGML transport is oversized."""
        base = (
            f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
            f"{filing.accession.replace('-', '')}/"
        )
        index_url = f"{base}{filing.accession}-index.htm"
        async with asyncio.timeout(60):
            response = await self.client.get(index_url, max_response_bytes=1_000_000)
            inventory = sec_filing_component_inventory(response.content, cik=cik, filing=filing)
            observed = datetime.now(UTC)
            index_hash = sha256(response.content).hexdigest()
            identity = {
                "contract": "sec-indexed-components.v1",
                "accession": filing.accession,
                "issuer_cik": cik.zfill(10),
                "parent_form": filing.form,
                "primary_document": filing.primary_document,
                "index_sha256": index_hash,
            }
            index = RawDocument(
                provider_id=filing.accession + ":component-index",
                source_name="sec_edgar",
                source_type=SourceType.SEC,
                evidence_tier=EvidenceTier.PRIMARY,
                canonical_url=index_url,
                title=f"SEC component index {filing.accession}",
                raw_bytes=response.content,
                content_type="text/html",
                published_at=filing.available_at,
                effective_at=filing.accepted_at,
                first_seen_at=observed,
                retrieved_at=observed,
                provider_metadata={
                    "form": "COMPONENT-INDEX",
                    "issuer_cik": cik.zfill(10),
                    "accession": filing.accession,
                    "authenticated_origin": "https://www.sec.gov",
                    "sec_component": identity
                    | {
                        "kind": "index",
                        "inventory": inventory,
                        "raw_index_base64": b64encode(response.content).decode(),
                        "graphics_scope": (
                            "index-declared GRAPHIC originals unacquired and unparsed"
                        ),
                    },
                },
            )
            destination[index.provider_id] = index
            total = int(
                str(next(row["declared_bytes"] for row in inventory if row["sequence"] == 1))
            )
            for row in inventory:
                if row["sequence"] == 1 or row["form"] == "GRAPHIC":
                    continue
                body = await self.client.get(
                    str(row["url"]), max_response_bytes=min(100_000_000, 200_000_000 - total)
                )
                from quant_research.services.sec_filing_components import component_body_proof

                body_proof = component_body_proof(
                    body.content, row, body.headers.get("content-type", "")
                )
                total += len(body.content)
                if total > 200_000_000:
                    raise ValueError("SEC component aggregate byte limit")
                at = datetime.now(UTC)
                raw = RawDocument(
                    provider_id=filing.accession + ":component:" + str(row["filename"]),
                    source_name="sec_edgar",
                    source_type=SourceType.SEC,
                    evidence_tier=EvidenceTier.PRIMARY,
                    canonical_url=str(row["url"]),
                    title=f"SEC {row['form']} {filing.accession}",
                    raw_bytes=body.content,
                    content_type=body.headers.get("content-type", "application/octet-stream"),
                    published_at=filing.available_at,
                    effective_at=filing.accepted_at,
                    first_seen_at=at,
                    retrieved_at=at,
                    provider_metadata={
                        "form": row["form"],
                        "issuer_cik": cik.zfill(10),
                        "accession": filing.accession,
                        "authenticated_origin": "https://www.sec.gov",
                        "sec_component": identity
                        | {"kind": "document", "row": row, "body": body_proof},
                    },
                )
                destination[raw.provider_id] = raw

    async def get_indexed_filing(self, filing: SecHistoricalFiling) -> RawDocument:
        """Fetch an exact submission and use its SEC acceptance header as availability."""

        if not _SEC_INDEX_PATH.fullmatch(filing.archive_path):
            raise ValueError("SEC indexed filing path is invalid")
        url = f"https://www.sec.gov/Archives/{filing.archive_path}"
        response = await self.client.get(
            url, max_response_bytes=self._complete_submission_maximum_response_bytes
        )
        header = _indexed_submission_header(filing, response.content)
        accepted_at = header.accepted_at
        public_at = accepted_at
        public_metadata: dict[str, object] = {}
        if header.private_to_public:
            clock_raw = await self.get_filing_index_header(
                filing.cik,
                SecIssuerFiling(filing.accession, filing.form, accepted_at, "submission.txt"),
            )
            public_at = clock_raw.published_at
            public_metadata = {
                key: clock_raw.provider_metadata[key]
                for key in (
                    "public_available_at",
                    "public_availability_basis",
                    "public_release_index",
                )
            }
        return RawDocument(
            provider_id=filing.accession,
            source_name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=url,
            title=f"SEC {filing.form} {filing.accession}",
            raw_bytes=response.content,
            content_type=response.headers.get("content-type", "text/plain"),
            published_at=public_at,
            first_seen_at=datetime.now(UTC),
            retrieved_at=datetime.now(UTC),
            effective_at=accepted_at,
            provider_metadata={
                "form": filing.form,
                "header_accepted_at": accepted_at.isoformat(),
                "public_available_at": public_at.isoformat(),
                **public_metadata,
                "accession": filing.accession,
                "issuer_cik": filing.cik,
                "filer_ciks": list(header.filer_ciks),
                "archive_path": filing.archive_path,
                "complete_submission": True,
                "authenticated_origin": "https://www.sec.gov",
                "acceptance_source": "submission_header",
            },
        )


class SecTickerReferenceSource:
    """SEC-maintained ticker/CIK/exchange identities for the nightly universe."""

    name = "sec_ticker_reference"

    def __init__(
        self, user_agent: str, requests_per_second: int = 8, retry_attempts: int = 4
    ) -> None:
        self.client = RateLimitedHttpClient(
            requests_per_second=requests_per_second,
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            retry_attempts=retry_attempts,
            allowed_origins={"https://www.sec.gov"},
            max_response_bytes=20_000_000,
            total_deadline_seconds=60,
        )

    async def get_universe(self, as_of: date) -> list[SecurityInput]:
        response = await self.client.get("https://www.sec.gov/files/company_tickers_exchange.json")
        payload = response.json()
        fields = {name: index for index, name in enumerate(payload["fields"])}
        return [
            SecurityInput(
                ticker=str(row[fields["ticker"]]).upper(),
                name=str(row[fields["name"]]),
                cik=str(row[fields["cik"]]).zfill(10),
                exchange=str(row[fields["exchange"]] or "UNKNOWN").upper(),
                active_from=as_of,
            )
            for row in payload["data"]
            if row[fields["ticker"]] and row[fields["exchange"]]
        ]
