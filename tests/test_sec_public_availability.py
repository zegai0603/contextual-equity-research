"""Private SEC acceptance never becomes historical public evidence before release."""

from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256

import pytest

from quant_research.adapters.sec import (
    reconciled_sec_acceptance_clock,
    sec_submission_header,
)

CIK = "0002074973"
ACCESSION = "0001213900-26-077755"
ACCEPTED = datetime(2026, 7, 14, 1, 48, 25, tzinfo=UTC)
PUBLIC = datetime(2026, 9, 5, 4, tzinfo=UTC)
INDEX_URL = "https://www.sec.gov/Archives/edgar/daily-index/2026/QTR3/master.20260904.idx"
HEADER = (
    f"<SEC-HEADER>{ACCESSION}.hdr.sgml : 20260904\n"
    "<ACCEPTANCE-DATETIME>20260713214825\n<PRIVATE-TO-PUBLIC>\n"
    f"<ACCESSION-NUMBER>{ACCESSION}\n<TYPE>DRS\n<PUBLIC-REL-DATE>20260904\n"
    f"<FILER>\n<COMPANY-DATA>\n<CIK>{CIK}\n</COMPANY-DATA>\n</FILER>\n</SEC-HEADER>"
).encode()
INDEX = (
    "CIK|Company Name|Form Type|Date Filed|Filename\n---\n"
    f"2074973|Issuer|DRS|2026-07-13|edgar/data/2074973/{ACCESSION}.txt\n"
).encode()


def _proof(content=INDEX):
    return {
        "source_url": INDEX_URL,
        "authenticated_origin": "https://www.sec.gov",
        "sha256": sha256(content).hexdigest(),
        "raw_bytes_base64": b64encode(content).decode(),
    }


def test_private_acceptance_and_conservative_public_release_are_distinct():
    clock = reconciled_sec_acceptance_clock(
        ACCEPTED,
        sec_submission_header(HEADER),
        accession=ACCESSION,
        cik=CIK,
        form="DRS",
        public_release_index=_proof(),
    )
    assert clock is not None
    assert clock.accepted_at == ACCEPTED
    assert clock.public_available_at == PUBLIC
    assert clock.public_availability_basis == "sec_daily_public_release_next_midnight_et"


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "hash",
        "cik",
        "form",
        "path",
        "duplicate",
        "url",
        "conflicting_day",
        "malformed_day",
        "body_day",
        "outside_acquisition_window",
    ],
)
def test_private_release_requires_exact_independent_public_index_and_header(case):
    header, proof = HEADER, _proof()
    if case == "missing":
        proof = None
    elif case == "hash":
        proof["sha256"] = "0" * 64
    elif case == "cik":
        proof = _proof(INDEX.replace(b"2074973|Issuer", b"2074974|Issuer"))
    elif case == "form":
        proof = _proof(INDEX.replace(b"|DRS|", b"|DRS/A|"))
    elif case == "path":
        proof = _proof(INDEX.replace(ACCESSION.encode(), b"0001213900-26-077756"))
    elif case == "duplicate":
        proof = _proof(
            INDEX + INDEX.splitlines(keepends=True)[-1].replace(b"2026-07-13", b"2026-07-14")
        )
    elif case == "url":
        proof["source_url"] = INDEX_URL.replace("20260904", "20260903")
    elif case == "outside_acquisition_window":
        proof["source_url"] = INDEX_URL.replace("20260904", "20260912")
    elif case == "conflicting_day":
        header = HEADER.replace(b"<PUBLIC-REL-DATE>20260904", b"<PUBLIC-REL-DATE>20260905")
    elif case == "malformed_day":
        header = HEADER.replace(b"<PUBLIC-REL-DATE>20260904", b"<PUBLIC-REL-DATE>invalid")
    elif case == "body_day":
        header = HEADER.replace(b" : 20260904", b"").replace(b"<PUBLIC-REL-DATE>20260904\n", b"")
        header += b"<DOCUMENT>\n<PUBLIC-REL-DATE>20260904\n</DOCUMENT>"
    parsed = sec_submission_header(header)
    assert (
        parsed is None
        or reconciled_sec_acceptance_clock(
            ACCEPTED,
            parsed,
            accession=ACCESSION,
            cik=CIK,
            form="DRS",
            public_release_index=proof,
        )
        is None
    )
