from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.services.dividend_currency import resolve_dividend_currencies
from quant_research.services.fundamentals import persist_fundamentals
from quant_research.services.price_basis import cash_action_currency, frozen_price_basis
from tests.test_price_basis import _Intent
from tests.trade_ready_support import _security

FIXTURES = json.loads((Path(__file__).parent / "fixtures/sec_dividend_currency.json").read_text())
NOW = datetime(2026, 9, 9, 12, tzinfo=UTC)


def _source(ticker: str) -> RawDocument:
    source = FIXTURES[ticker]
    published = datetime.fromisoformat(source["public_available_at"])
    return RawDocument(
        provider_id=source["accession"],
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=f"https://www.sec.gov/Archives/edgar/data/{int(source['issuer_cik'])}/"
        f"{source['accession'].replace('-', '')}/{source['primary_document']}",
        title=f"{ticker} 10-Q exact dividend excerpt",
        raw_bytes=source["raw_excerpt"].encode(),
        published_at=published,
        first_seen_at=NOW,
        retrieved_at=NOW,
        effective_at=published,
        provider_metadata={
            "accession": source["accession"],
            "issuer_cik": source["issuer_cik"],
            "form": "10-Q",
            "primary_document": source["primary_document"],
            "primary_document_resolved": True,
            "authenticated_origin": "https://www.sec.gov",
        },
    )


def _coverage(ticker: str) -> dict:
    return {
        "contract": "share-actions.v1",
        "complete": True,
        "start": "2026-07-01",
        "end": "2026-09-09",
        "source": "alpaca_corporate_actions",
        "source_reference": "fixture:raw-provider-no-currency",
        "observed_at": NOW.isoformat(),
        "availability_basis": "historical_public_source",
        "actions": [
            {
                "id": "b09795a3-5a77-4dbf-8f62-6707459814ea"
                if ticker == "DINO"
                else "1a860336-dd49-4c68-855c-90209d478994",
                "type": "cash_dividends",
                "initiating_symbol": ticker,
                "cash": "0.525" if ticker == "DINO" else "0.2",
                "currency": None,
                "record_date": "2026-08-11" if ticker == "DINO" else "2026-08-21",
                "effective_date": "2026-08-11" if ticker == "DINO" else "2026-08-21",
                "payable_date": "2026-09-02" if ticker == "DINO" else "2026-09-04",
                "process_date": "2026-09-02" if ticker == "DINO" else "2026-09-04",
                "retrieved_at": NOW.isoformat(),
                "source_reference": "fixture:provider-action",
            }
        ],
    }


def _resolve(
    ticker: str,
    *,
    source: RawDocument | None = None,
    coverage: dict | None = None,
    cutoff: datetime = NOW,
) -> dict:
    return resolve_dividend_currencies(
        coverage or _coverage(ticker),
        ticker=ticker,
        issuer_cik=FIXTURES[ticker]["issuer_cik"],
        primary_documents=(source or _source(ticker),),
        cutoff=cutoff,
    )


@pytest.mark.parametrize("ticker", ["DINO", "BBWI"])
def test_actual_inline_dividend_unit_resolves_provider_currency_without_default(
    ticker: str,
) -> None:
    original = _coverage(ticker)
    resolved = _resolve(ticker)
    row = resolved["actions"][0]
    assert original["actions"][0]["currency"] is row["currency"] is None
    assert cash_action_currency(original["actions"][0], cutoff=NOW) is None
    assert cash_action_currency(row, cutoff=NOW) == "USD"
    assert row["currency_resolution"]["unit_id"] == "usdPerShare"
    assert _resolve(ticker, coverage=resolved) == resolved
    intent = _Intent(uuid4(), datetime(2026, 8, 10, 20, tzinfo=UTC))
    basis = frozen_price_basis(intent, resolved, price_as_of=NOW, source_cutoff=NOW)  # type: ignore[arg-type]
    assert basis.valuation_available
    assert basis.valuation_price(Decimal("100")) == 100 - Decimal(row["cash"])
    assert basis.price(Decimal("100")) == 100  # Dividend cannot rewrite historical fill costs.


def test_bbwi_currency_not_available_before_controlling_filing_publication() -> None:
    public = _source("BBWI").published_at
    before = public - timedelta(microseconds=1)
    assert "currency_resolution" not in _resolve("BBWI", cutoff=before)["actions"][0]
    row = _resolve("BBWI")["actions"][0]
    assert cash_action_currency(row, cutoff=before) is None
    assert cash_action_currency(row, cutoff=public) == "USD"
    assert cash_action_currency(row) is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("cash", "0.21"),
        ("record_date", "2026-08-20"),
        ("payable_date", "2026-09-05"),
        ("record_date", None),
        ("initiating_symbol", "OTHER"),
        ("currency", "CAD"),
    ],
)
def test_identity_amount_dates_and_provider_currency_conflicts_fail_closed(
    field: str, value: str | None
) -> None:
    coverage = _coverage("BBWI")
    coverage["actions"][0][field] = value
    row = _resolve("BBWI", coverage=coverage)["actions"][0]
    assert cash_action_currency(row, cutoff=NOW) is None


@pytest.mark.parametrize(
    "old,new",
    [
        ("iso4217:USD", "iso4217:CAD"),
        ("xbrli:shares", "xbrli:pure"),
        ("0000701985", "0001915657"),
        ("us-gaap:CommonStockDividendsPerShareDeclared", "us-gaap:EarningsPerShareBasic"),
        ("SubsequentEventMember", "PreferredStockMember"),
    ],
)
def test_wrong_source_unit_entity_or_concept_cannot_resolve_usd(old: str, new: str) -> None:
    raw = _source("BBWI")
    raw = raw.model_copy(update={"raw_bytes": raw.raw_bytes.replace(old.encode(), new.encode())})
    assert cash_action_currency(_resolve("BBWI", source=raw)["actions"][0], cutoff=NOW) is None


def test_forged_and_conflicting_source_proofs_fail_at_money_reader() -> None:
    row = _resolve("BBWI")["actions"][0]
    forged = deepcopy(row)
    forged["currency_resolution"]["cash"] = "0.21"
    assert cash_action_currency(forged, cutoff=NOW) is None
    forged = deepcopy(row)
    forged["currency_resolution"]["unit_xml"] = forged["currency_resolution"]["unit_xml"].replace(
        "USD", "CAD"
    )
    assert cash_action_currency(forged, cutoff=NOW) is None
    raw = _source("BBWI")
    conflicting = raw.model_copy(
        update={"raw_bytes": raw.raw_bytes.replace(b"iso4217:USD", b"iso4217:CAD")}
    )
    coverage = resolve_dividend_currencies(
        _coverage("BBWI"),
        ticker="BBWI",
        issuer_cik=FIXTURES["BBWI"]["issuer_cik"],
        primary_documents=(raw, conflicting),
        cutoff=NOW,
    )
    assert coverage["actions"][0]["currency_resolution"]["status"] == "conflict"
    assert cash_action_currency(coverage["actions"][0], cutoff=NOW) is None


def test_canonical_fundamental_writer_persists_resolution_without_changing_provider_currency(
    session: Session,
) -> None:
    security = _security(session)
    security.ticker = "BBWI"
    security.cik = FIXTURES["BBWI"]["issuer_cik"]
    snapshot = persist_fundamentals(
        session,
        security,
        {"cik": security.cik, "facts": {}},
        NOW,
        share_actions_coverage=_coverage("BBWI"),
        primary_filing_documents=(_source("BBWI"),),
    )
    row = snapshot.metrics["share_actions_coverage"]["actions"][0]
    assert row["currency"] is None
    assert cash_action_currency(row, cutoff=NOW) == "USD"


def test_malformed_public_clock_and_duplicate_units_fail_closed() -> None:
    raw = _source("BBWI")
    bad_clock = raw.model_copy(
        update={"provider_metadata": raw.provider_metadata | {"public_available_at": "invalid"}}
    )
    assert "currency_resolution" not in _resolve("BBWI", source=bad_clock)["actions"][0]
    from bs4 import BeautifulSoup

    unit = BeautifulSoup(raw.raw_bytes, "html.parser").find(id="usdPerShare")
    duplicate = raw.model_copy(update={"raw_bytes": raw.raw_bytes + str(unit).encode()})
    assert "currency_resolution" not in _resolve("BBWI", source=duplicate)["actions"][0]


def test_rehashed_metadata_is_checked_and_canonical_source_rebuild_is_authority() -> None:
    from quant_research.services.dividend_currency import _fingerprint

    original = _resolve("BBWI")
    for field, value in (
        ("public_available_at", "2026-08-01T00:00:00+00:00"),
        ("source_url", "https://www.sec.gov/Archives/edgar/data/1915657/wrong.htm"),
        ("raw_sha256", "invalid"),
    ):
        forged = deepcopy(original)
        row = forged["actions"][0]
        row["currency_resolution"][field] = value
        row["currency_resolution"]["proof_sha256"] = _fingerprint(row["currency_resolution"])
        assert cash_action_currency(row, cutoff=NOW) is None
        assert _resolve("BBWI", coverage=forged) == original
    forged = deepcopy(original)
    proof = forged["actions"][0]["currency_resolution"]
    proof["raw_sha256"] = "a" * 64
    proof["proof_sha256"] = _fingerprint(proof)
    # A self-contained Mapping cannot authenticate a substituted, self-consistent source
    # envelope. Canonical ingestion/replay always rebuilds from independent archived bytes.
    assert cash_action_currency(forged["actions"][0], cutoff=NOW) == "USD"
    assert _resolve("BBWI", coverage=forged) == original


def test_repeated_retrieval_does_not_change_source_proof() -> None:
    raw = _source("BBWI")
    later = raw.model_copy(update={"retrieved_at": NOW + timedelta(hours=1)})
    assert _resolve("BBWI", source=later) == _resolve("BBWI", source=raw)


def test_dividend_writer_releases_each_primary_tree_before_loading_the_next(monkeypatch) -> None:
    import quant_research.services.dividend_currency as module

    parser = module.BeautifulSoup
    alive = 0
    seen = 0

    def tracked_parser(markup, *args, **kwargs):
        nonlocal alive, seen
        tree = parser(markup, *args, **kwargs)
        if isinstance(markup, bytes):
            alive += 1
            seen += 1
            assert alive == 1
            release = tree.decompose

            def decompose():
                nonlocal alive
                release()
                alive -= 1

            tree.decompose = decompose
        return tree

    monkeypatch.setattr(module, "BeautifulSoup", tracked_parser)
    source = _source("BBWI")
    resolved = resolve_dividend_currencies(
        _coverage("BBWI"),
        ticker="BBWI",
        issuer_cik=FIXTURES["BBWI"]["issuer_cik"],
        primary_documents=(source for _ in range(20)),
        cutoff=NOW,
    )
    assert seen == 20 and alive == 0
    assert (
        resolved["actions"][0]["currency_resolution"]
        == _resolve("BBWI")["actions"][0]["currency_resolution"]
    )


@pytest.mark.parametrize("record", [None, "2024-05-24"])
async def test_native_action_preserves_record_date_without_currency_or_exdate_inference(
    record: str | None,
) -> None:
    from datetime import date

    import httpx
    import respx

    from quant_research.adapters.alpaca import AlpacaMarketDataSource

    row = {
        "id": "historical-cash",
        "symbol": "TEST",
        "rate": 0.2,
        "ex_date": "2024-05-23",
        "record_date": record,
        "payable_date": "2024-06-04",
        "process_date": "2024-06-04",
    }
    with respx.mock:
        respx.get("https://data.alpaca.markets/v1/corporate-actions").mock(
            return_value=httpx.Response(200, json={"corporate_actions": {"cash_dividends": [row]}})
        )
        source = AlpacaMarketDataSource("key", "secret", retry_attempts=1)
        try:
            action = (await source.get_corporate_actions(date(2024, 6, 4), date(2024, 6, 4)))[0]
        finally:
            await source.client.close()
    assert action.currency is None
    assert action.effective_date == date(2024, 5, 23)
    assert action.record_date == (date.fromisoformat(record) if record else None)


@pytest.mark.parametrize(
    "shape",
    [
        "sibling_paragraphs",
        "sibling_cells",
        "same_paragraph",
        "old_declaration",
        "conflicting_denomination",
    ],
)
def test_dated_declaration_cannot_borrow_unrelated_inline_dividend_fact(shape: str) -> None:
    from bs4 import BeautifulSoup

    raw = _source("BBWI")
    soup = BeautifulSoup(raw.raw_bytes, "html.parser")
    fact = soup.find(
        lambda tag: (
            tag.name == "ix:nonfraction"
            and tag.get("name") == "us-gaap:CommonStockDividendsPerShareDeclared"
        )
    )
    assert fact is not None
    context = soup.find(id=fact["contextref"])
    unit = soup.find(id=fact["unitref"])
    previous = "Our previous dividend was " + str(fact) + " USD per share."
    current = (
        "The Company declared a dividend of USD 0.20 per share, payable on September 4, 2026 "
        "to shareholders of record on August 21, 2026."
    )
    if shape == "sibling_paragraphs":
        body = "<div><p>" + previous + "</p><p>" + current.replace("USD", "CAD") + "</p></div>"
    elif shape == "sibling_cells":
        body = "<table><tr><td>" + previous + "</td><td>" + current + "</td></tr></table>"
    elif shape == "same_paragraph":
        body = "<p>" + previous + " " + current + "</p>"
    elif shape == "old_declaration":
        body = (
            "<p>Last quarter the Company declared a dividend of "
            + str(fact)
            + " USD per share. "
            + current
            + "</p>"
        )
    else:
        body = "<p>" + current.replace("USD 0.20", "CAD " + str(fact)) + "</p>"
    changed = raw.model_copy(update={"raw_bytes": (str(context) + str(unit) + body).encode()})
    row = _resolve("BBWI", source=changed)["actions"][0]
    assert "currency_resolution" not in row
    assert cash_action_currency(row, cutoff=NOW) is None


@pytest.mark.parametrize("currency,expected", [("USD", "USD"), ("CAD", None)])
@pytest.mark.parametrize("amount", [".20", "0.20", "1,000.20"])
@pytest.mark.parametrize("placement", ["prefix", "suffix"])
def test_explicit_currency_decimal_formats_match_exact_dividend_unit(
    currency: str,
    expected: str | None,
    amount: str,
    placement: str,
) -> None:
    from bs4 import BeautifulSoup

    raw = _source("BBWI")
    soup = BeautifulSoup(raw.raw_bytes, "html.parser")
    fact = soup.find(
        lambda tag: (
            tag.name == "ix:nonfraction"
            and tag.get("name") == "us-gaap:CommonStockDividendsPerShareDeclared"
        )
    )
    assert fact is not None
    fact.string = amount
    if placement == "prefix":
        # The real source already has "$" before the fact: reproduces "$CAD .20".
        fact.insert_before(currency + " ")
    else:
        fact.insert_after(" " + currency)
    changed = raw.model_copy(update={"raw_bytes": str(soup).encode()})
    coverage = _coverage("BBWI")
    coverage["actions"][0]["cash"] = amount.replace(",", "")
    row = _resolve("BBWI", source=changed, coverage=coverage)["actions"][0]
    assert cash_action_currency(row, cutoff=NOW) == expected
