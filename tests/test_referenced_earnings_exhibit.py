"""Original-byte exhibit association; the financial H1 join stays independent."""

import base64
import gzip
import json
import re
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.normalize import normalize_document, sec_submission_documents
from quant_research.services.sec_event_terms import (
    _current_report_period,
    _earnings_announcement_period,
    associated_earnings_source,
)


def source(ticker):
    packet = json.loads(
        gzip.decompress(
            (Path(__file__).parent / "fixtures/sec/referenced-earnings.json.gz").read_bytes()
        )
    )[ticker]
    values = []
    for key in ("event", "periodic"):
        item = packet[key]
        body = gzip.decompress(base64.b64decode(item["original_gzip_base64"]))
        assert sha256(body).hexdigest() == item["sha256"]
        values.append(
            RawDocument.model_validate(
                {k: v for k, v in item.items() if k in RawDocument.model_fields}
                | {"raw_bytes": body}
            )
        )
    event, periodic = values
    cutoff = max(event.retrieved_at, periodic.retrieved_at) + timedelta(seconds=1)
    selection = {
        "status": "selected",
        "event_accession": event.provider_id,
        "periodic_accession": periodic.provider_id,
        "periodic_sha256": sha256(periodic.raw_bytes).hexdigest(),
        "period_end": _current_report_period(periodic, packet["cik"]).isoformat(),
    }
    return packet, event, periodic, cutoff, selection


def bind(ticker, mutate=lambda raw: raw):
    packet, event, periodic, cutoff, selection = source(ticker)
    return associated_earnings_source(
        mutate(event), periodic, packet["issuer"], packet["cik"], cutoff, selection
    )


@pytest.mark.parametrize("ticker,period", [("JACK", "2026-07-05"), ("MA", "2026-06-30")])
def test_exact_primary_reference_exhibit_and_current_period_reproduce(ticker, period):
    packet, event, periodic, cutoff, selection = source(ticker)
    assert (
        _earnings_announcement_period(
            normalize_document(event).text, packet["issuer"], as_of=cutoff.date()
        )
        is None
    )
    receipt = bind(ticker)
    assert receipt["status"] == "verified"
    assert receipt["period_end"] == period
    assert receipt == bind(ticker)
    proof = receipt["referenced_exhibit"]
    parts = list(sec_submission_documents(event.raw_bytes))
    for prefix in ["primary", "exhibit"]:
        selected = next(p for p in parts if p.filename == proof[prefix + "_filename"])
        assert sha256(selected.content).hexdigest() == proof[prefix + "_sha256"]
    for clock in ["published_at", "first_seen_at", "retrieved_at"]:
        assert receipt[clock] == getattr(event, clock).isoformat()
    assert proof["purpose"] == "source_association_only_not_financial_period_or_cash_authority"
    assert not all("second quarter ended" in s.casefold() for s in receipt["announcement_spans"])


@pytest.mark.parametrize("ticker", ["JACK", "MA"])
@pytest.mark.parametrize(
    "defect",
    [
        "wrong_cover",
        "wrong_actor",
        "wrong_exhibit_issuer",
        "prospective",
        "negation",
        "reference",
        "duplicate_exhibit",
        "duplicate_filename",
        "missing_document_end",
        "missing_text_end",
        "wrong_part_type",
        "future_clock",
        "release_clock",
        "conflicting_statement",
        "wrong_item",
    ],
)
def test_untrusted_or_ambiguous_parts_do_not_associate(ticker, defect):
    def change(raw):
        parts = list(sec_submission_documents(raw.raw_bytes))
        primary = next(p for p in parts if p.document_type == "8-K")
        exhibit = next(p for p in parts if p.document_type == "EX-99.1")
        body = raw.raw_bytes
        if defect in {
            "wrong_cover",
            "wrong_actor",
            "wrong_item",
            "prospective",
            "negation",
            "reference",
        }:
            content = primary.content
            if defect == "wrong_cover":
                content = content.replace(b"Exact name of registrant", b"Former name of registrant")
            elif defect == "wrong_actor":
                content = content.replace(b" issued ", b" Other Corporation issued ")
            elif defect == "wrong_item":
                content = content.replace(b"2.02", b"2.03")
            elif defect == "prospective":
                content = content.replace(b" issued ", b" will issue ")
            elif defect == "negation":
                content = content.replace(b" issued ", b" has not issued ")
            else:
                content = content.replace(exhibit.filename.encode(), b"other-release.htm")
            assert content != primary.content
            body = body.replace(primary.content, content, 1)
        elif defect == "wrong_exhibit_issuer":
            content = exhibit.content.replace(
                b"Jack in the Box Inc.", b"Other Corporation"
            ).replace(b"Mastercard Incorporated", b"Other Corporation")
            assert content != exhibit.content
            body = body.replace(exhibit.content, content, 1)
        elif defect == "duplicate_exhibit":
            body += body[exhibit.document_span[0] : exhibit.document_span[1]]
        elif defect == "duplicate_filename":
            body = body.replace(
                b"<FILENAME>" + primary.filename.encode(),
                b"<FILENAME>" + exhibit.filename.encode(),
                1,
            )
        elif defect == "missing_document_end":
            body = body.replace(b"</DOCUMENT>", b"", 1)
        elif defect == "missing_text_end":
            body = body.replace(b"</TEXT>", b"", 1)
        elif defect == "wrong_part_type":
            body = body.replace(b"<TYPE>EX-99.1", b"<TYPE>EX-99.2", 1)
        elif defect == "future_clock":
            return raw.model_copy(update={"retrieved_at": raw.retrieved_at + timedelta(days=1)})
        elif defect == "release_clock":
            return raw.model_copy(update={"published_at": raw.published_at + timedelta(days=1)})
        else:
            statement = (
                (
                    b"<p>Jack in the Box Inc. announced financial results for "
                    b"the third quarter ended July 6, 2026.</p>"
                )
                if ticker == "JACK"
                else (
                    b"<p>Mastercard Incorporated announced financial results for "
                    b"the second quarter ended March 31, 2026.</p>"
                )
            )
            content = re.sub(
                rb"</body>", lambda m: statement + m[0], exhibit.content, count=1, flags=re.I
            )
            assert content != exhibit.content
            body = body.replace(exhibit.content, content, 1)
        return raw.model_copy(update={"raw_bytes": body})

    assert bind(ticker, change)["status"] == "uncertain"


@pytest.mark.parametrize(
    "defect", ["comparison_year", "wrong_header", "non_gaap", "invalid_day", "table_removed"]
)
def test_exact_gaap_table_current_column_required(defect):
    def change(raw):
        parts = list(sec_submission_documents(raw.raw_bytes))
        exhibit = next(p for p in parts if p.document_type == "EX-99.1")
        content = exhibit.content
        if defect == "comparison_year":
            content = content.replace(b">2026<", b">2027<")
        elif defect == "wrong_header":
            content = content.replace(b"June 30,", b"March 31,")
        elif defect == "non_gaap":
            content = content.replace(
                b"Consolidated Statements of Operations",
                b"Non-GAAP Consolidated Statements of Operations",
            )
        elif defect == "invalid_day":
            content = content.replace(b"June 30,", b"June 99,")
        else:
            content = content.replace(
                b"Consolidated Statements of Operations", b"Selected Adjusted Results"
            )
        assert content != exhibit.content
        return raw.model_copy(
            update={"raw_bytes": raw.raw_bytes.replace(exhibit.content, content, 1)}
        )

    assert bind("MA", change)["status"] == "uncertain"


@pytest.mark.parametrize("header", [b"June 30,", b"March 31,", b"June 99,"])
def test_narrative_date_cannot_override_current_gaap_header(header):
    def change(raw):
        exhibit = next(
            p for p in sec_submission_documents(raw.raw_bytes) if p.document_type == "EX-99.1"
        )
        content = exhibit.content.replace(b"June 30,", header).replace(
            b"financial results for the second quarter 2026.",
            b"financial results for the second quarter ended June 30, 2026.",
        )
        assert content != exhibit.content
        return raw.model_copy(
            update={"raw_bytes": raw.raw_bytes.replace(exhibit.content, content, 1)}
        )

    assert bind("MA", change)["status"] == ("verified" if header == b"June 30," else "uncertain")
