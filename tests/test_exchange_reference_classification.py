"""Actual instrument identities must not inherit their issuer's common-stock model."""

import gzip
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from quant_research.adapters import nasdaq
from quant_research.adapters.alpaca import AlpacaAssetReference
from quant_research.adapters.nasdaq import NasdaqDirectorySource, parse_nasdaq_directory
from quant_research.config import Settings
from quant_research.db.models import Security, SecurityEligibilitySnapshot
from quant_research.domain.source_schemas import SecurityInput
from quant_research.orchestration import market_refresh_assets as assets
from quant_research.services.universe import assess_security_eligibility, infer_security_type


@pytest.mark.parametrize(
    "name",
    [
        "Alphabet Inc. Depositary Shares representing a 1/20th Interest in a Share of "
        "Series A Mandatory Convertible Preferred Stock",
        "Issuer American Depositary Shares representing Preferred Shares",
        "Issuer Non-Cumulative Perpetual Preferred Stock, Series A",
    ],
)
def test_explicit_preferred_interest_is_not_ordinary_adr(name):
    assert infer_security_type(name) == "other"


FIXTURES = Path(__file__).parent / "fixtures/reference"
OBSERVED = datetime(2026, 10, 13, 15, 5, 7, tzinfo=UTC)
MODIFIED = "Tue, 13 Oct 2026 15:02:49 GMT"
SERVED = "Tue, 13 Oct 2026 15:05:06 GMT"


def original():
    return gzip.decompress((FIXTURES / "nasdaqtraded-20261013.txt.gz").read_bytes())


def parse(raw=None, **overrides):
    return parse_nasdaq_directory(
        original() if raw is None else raw,
        **(
            {
                "observed_at": OBSERVED,
                "last_modified": MODIFIED,
                "http_date": SERVED,
            }
            | overrides
        ),
    )


def test_authentic_directory_positive_flags_and_exact_identity():
    directory = parse()
    assert (
        directory.receipt["raw_sha256"]
        == "e96ee5f574c3188e78ccb115e4e152716aa0a0619c703b40d3bf099c3dae7044"
    )
    for symbol in ("KOLD", "GLDM"):
        assert directory.etf_row(symbol, "ARCA")["ETF"] == "Y"
        assert directory.etf_row(symbol, "NYSE") is None
        assert directory.etf_row(symbol.lower(), "ARCA") is None
        assert directory.etf_row(symbol + ".", "ARCA") is None
    for symbol in ("BMO", "NWS", "NWSA", "NOK", "GOOGM"):
        assert directory.etf_row(symbol, "NYSE") is None


@pytest.mark.parametrize(
    "change",
    [
        "duplicate",
        "missing-footer",
        "missing-header",
        "unknown-flag",
        "missing-name",
        "missing-field",
        "future-footer",
        "truncated",
        "unknown-exchange",
        "blank-symbol",
        "oversized",
    ],
)
def test_directory_rejects_partial_or_ambiguous_inventory(change):
    raw = original()
    lines = raw.splitlines()
    k = next(i for i, x in enumerate(lines) if x.startswith(b"Y|KOLD|"))
    if change == "duplicate":
        lines.insert(-1, lines[k])
    elif change == "missing-footer":
        lines.pop()
    elif change == "missing-header":
        lines[0] = b"Wrong header"
    elif change == "unknown-flag":
        lines[k] = lines[k].replace(b"|Y|100|", b"|?|100|")
    elif change == "missing-name":
        parts = lines[k].split(b"|")
        parts[2] = b""
        lines[k] = b"|".join(parts)
    elif change == "missing-field":
        lines[k] = lines[k].rsplit(b"|", 1)[0]
    elif change == "future-footer":
        lines[-1] = b"File Creation Time: 1014202611:02|||||"
    elif change == "truncated":
        lines = lines[:100] + lines[-1:]
    elif change == "unknown-exchange":
        parts = lines[k].split(b"|")
        parts[3] = b"?"
        lines[k] = b"|".join(parts)
    elif change == "blank-symbol":
        parts = lines[k].split(b"|")
        parts[1] = b""
        lines[k] = b"|".join(parts)
    elif change == "oversized":
        lines = [b"x" * 5_000_001]
    with pytest.raises(ValueError):
        parse(b"\n".join(lines))


@pytest.mark.parametrize(
    "overrides",
    [
        {"observed_at": OBSERVED.replace(tzinfo=None)},
        {"observed_at": OBSERVED + timedelta(days=4)},
        {"observed_at": OBSERVED - timedelta(minutes=10)},
        {"http_date": "Wed, 14 Oct 2026 15:05:06 GMT"},
        {"last_modified": "Tue, 13 Oct 2026 14:02:49 GMT"},
        {"last_modified": "Tue, 13 Oct 2026 15:02:49"},
        {"http_date": ""},
    ],
)
def test_source_clock_refusal(overrides):
    with pytest.raises(ValueError):
        parse(**overrides)


def test_same_instant_offset_and_dst_clocks():
    assert parse(observed_at=OBSERVED.astimezone(timezone(timedelta(hours=8)))) == parse()
    raw = original().replace(b"1013202611:02", b"1102202501:30")
    # Both repeated local minutes are bound by the explicit origin UTC Last-Modified.
    for hour in (5, 6):
        clock = f"Sun, 02 Nov 2025 0{hour}:30:30 GMT"
        result = parse(
            raw,
            observed_at=datetime(2025, 11, 2, hour, 31, tzinfo=UTC),
            last_modified=clock,
            http_date=clock,
        )
        assert result.receipt["file_at"] == f"2025-11-02T0{hour}:30:00+00:00"
    raw = original().replace(b"1013202611:02", b"0308202602:30")
    with pytest.raises(ValueError):
        parse(
            raw,
            observed_at=datetime(2026, 3, 8, 8, tzinfo=UTC),
            last_modified="Sun, 08 Mar 2026 07:30:00 GMT",
            http_date="Sun, 08 Mar 2026 07:30:00 GMT",
        )


@pytest.mark.parametrize("flag", ["ETF", "Test Issue", "Nasdaq Traded"])
def test_no_positive_exclusion_from_negative_or_test_flag(flag):
    lines = original().splitlines()
    fields = lines[0].decode().split("|")
    k = next(i for i, x in enumerate(lines) if x.startswith(b"Y|KOLD|"))
    parts = lines[k].split(b"|")
    parts[fields.index(flag)] = b"Y" if flag == "Test Issue" else b"N"
    lines[k] = b"|".join(parts)
    assert parse(b"\n".join(lines)).etf_row("KOLD", "ARCA") is None


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Preferred Bank Common Stock", "common_stock"),
        ("Acme Realty Trust Common Stock", "common_stock"),
        ("Nokia Corporation Sponsored American Depositary Shares", "adr"),
        ("News Corporation Class A Common Stock", "common_stock"),
    ],
)
def test_existing_ordinary_and_depositary_types(name, expected):
    assert infer_security_type(name) == expected


async def test_adapter_uses_bounded_existing_transport(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return OBSERVED.astimezone(tz)

    monkeypatch.setattr(nasdaq, "datetime", Clock)
    source = NasdaqDirectorySource()
    assert source.client._max_response_bytes == 5_000_000
    assert source.client._total_deadline_seconds == 20
    assert source.client._allowed_origins == frozenset({"https://www.nasdaqtrader.com"})

    async def get(url):
        assert url == "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt"
        return httpx.Response(
            200, content=original(), headers={"last-modified": MODIFIED, "date": SERVED}
        )

    monkeypatch.setattr(source.client, "get", get)
    try:
        result = await source.get_directory()
        assert result.etf_row("KOLD", "ARCA")
    finally:
        await source.client.close()


@pytest.mark.parametrize("directory_available", [True, False])
def test_ordinary_reference_corrects_actual_instruments_and_preserves_controls(
    session, monkeypatch, directory_available
):
    actual = json.loads((FIXTURES / "fund-assets-20261013.json").read_text())
    names = {x["asset"]["symbol"]: x["asset"]["name"] for x in actual["references"]}
    names |= {
        "BMO": "Bank of Montreal Common Stock",
        "NWS": "News Corporation Class B Common Stock",
        "NWSA": "News Corporation Class A Common Stock",
        "NOK": "Nokia Corporation Sponsored American Depositary Shares",
        "REIT": "Acme Realty Trust Common Stock",
        "PREF": "Preferred Bank Common Stock",
        "KEEP": "Existing excluded fund",
    }
    today = datetime.now(UTC).date()
    prior_ids = {}
    adr_clock = datetime.now(UTC) - timedelta(hours=1)
    for symbol, name in names.items():
        row = Security(
            ticker=symbol,
            name=name,
            cik="0000123456",
            exchange="NASDAQ" if symbol == "GOOGM" else "NYSE",
            security_type="adr"
            if symbol in {"GOOGM", "NOK"}
            else "etf"
            if symbol == "KEEP"
            else "common_stock",
            active_from=today,
            adr_ratio=1 if symbol == "NOK" else None,
            adr_ratio_source="authenticated fixture ordinary entitlement"
            if symbol == "NOK"
            else None,
            adr_ratio_as_of=adr_clock if symbol == "NOK" else None,
        )
        session.add(row)
        session.flush()
        prior_ids[symbol] = row.id
    session.commit()
    names |= {f"REF{i}": f"Reference Company {i}" for i in range(1000)}
    identities = [
        SecurityInput(
            ticker=s,
            name=n,
            cik="0000123456",
            exchange="NASDAQ" if s == "GOOGM" else "NYSE",
            active_from=today,
        )
        for s, n in names.items()
    ]
    references = {
        s: AlpacaAssetReference(
            s,
            n,
            "ARCA" if s in {"KOLD", "GLDM"} else "NASDAQ" if s == "GOOGM" else "NYSE",
            "us_equity",
        )
        for s, n in names.items()
    }

    class Reference:
        def __init__(self, *args, **kwargs):
            self.client = self

        async def close(self):
            pass

        async def get_universe(self, as_of):
            return identities

        async def get_tradable_asset_references(self):
            return references

        async def get_directory(self):
            if not directory_available:
                raise TimeoutError("directory deadline")
            return parse()

    for name in ("SecTickerReferenceSource", "AlpacaMarketDataSource", "NasdaqDirectorySource"):
        monkeypatch.setattr(assets, name, Reference)
    monkeypatch.setattr(assets, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(
        assets,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            sec_user_agent="fixture",
            alpaca_api_key="fixture",
            alpaca_api_secret="fixture",
        ),
    )
    refresh = assets.daily_reference_refresh.op.compute_fn.decorated_fn.__wrapped__
    result = refresh(SimpleNamespace(add_output_metadata=lambda x: None))
    assert result["reference_mode"] == "fresh_sec"
    for symbol, security_id in prior_ids.items():
        row = session.get(Security, security_id)
        expected = (
            "other"
            if symbol == "GOOGM"
            else "adr"
            if symbol == "NOK"
            else "etf"
            if symbol == "KEEP" or (directory_available and symbol in {"KOLD", "GLDM"})
            else "common_stock"
        )
        assert row.security_type == expected
        snapshot = session.scalar(
            select(SecurityEligibilitySnapshot)
            .where(SecurityEligibilitySnapshot.security_id == security_id)
            .order_by(SecurityEligibilitySnapshot.captured_at.desc())
            .limit(1)
        )
        assert snapshot.security_type == expected
        assert (
            "unsupported_security_type" in assess_security_eligibility(row).policy_failures
        ) == (expected in {"etf", "other"})
        if symbol == "NOK":
            assert (
                row.adr_ratio == 1
                and row.adr_ratio_source == "authenticated fixture ordinary entitlement"
            )
            assert row.adr_ratio_as_of.replace(tzinfo=UTC) == adr_clock
    assert result["exchange_directory"]["status"] == (
        "ok" if directory_available else "unavailable"
    )
    if directory_available:
        assert {x["Symbol"] for x in result["exchange_directory"]["changed_rows"]} == {
            "KOLD",
            "GLDM",
        }
    changes = result["explicit_instrument_exclusion_changes"]
    assert any(
        row["symbol"] == "GOOGM" and "Preferred Stock" in row["asset_name"] for row in changes
    )
    again = refresh(SimpleNamespace(add_output_metadata=lambda x: None))
    assert again["identity_changes"] == 0
    assert again["exchange_directory"]["changed_rows"] == []


def test_physical_lines_cannot_fabricate_directory_row_coverage():
    lines = original().splitlines()
    name = b'"Fake name' + b"\ncontinued" * 1000 + b'"'
    row = b"Y|KOLD|" + name + b"|P| |Y|100|N||KOLD|KOLD|N"
    forged = b"\n".join([lines[0], row, lines[-1]])
    with pytest.raises(ValueError, match="logical row coverage"):
        parse(forged)
