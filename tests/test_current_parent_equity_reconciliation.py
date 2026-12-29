"""Current SEC balance sheets must prove that historical outside ownership is retired."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.normalization import normalize_companyfacts

FIXTURES = Path(__file__).parent / "fixtures" / "current_parent_equity"
CUTOFF = datetime(2026, 10, 8, 11, tzinfo=UTC)


def _source(ticker: str) -> tuple[dict, RawDocument]:
    payload = json.loads((FIXTURES / f"{ticker}.json").read_text())
    document = payload["document"]
    document["raw_bytes"] = document.pop("raw_text").encode()
    return payload["companyfacts"], RawDocument.model_validate(document)


@pytest.mark.parametrize(
    ("ticker", "assets", "liabilities", "parent_equity"),
    [
        ("LW", "7323300000", "5516600000", "1806700000"),
        ("SHW", "26951400000", "23096700000", "3854700000"),
        ("FBIN", "6342000000", "4033600000", "2308400000"),
        ("PNR", "7072000000", "3261900000", "3810100000"),
        ("SYK", "47930000000", "23942000000", "23988000000"),
    ],
)
def test_current_parent_equity_retires_only_reconciled_historical_interests(
    ticker: str, assets: str, liabilities: str, parent_equity: str
) -> None:
    facts, document = _source(ticker)
    unsupported = normalize_companyfacts(facts, CUTOFF)["noncontrolling_ownership"]
    assert unsupported["status"] == "reported_interests"
    ownership = normalize_companyfacts(facts, CUTOFF, primary_documents=(document,))[
        "noncontrolling_ownership"
    ]
    assert ownership["status"] == "current_parent_equity_reconciled"
    assert ownership["observations"] == unsupported["observations"]
    identity = ownership["primary_reconciliation"]["balance_sheet_identity"]
    assert Decimal(identity["Assets"]) == Decimal(assets)
    assert Decimal(identity["Liabilities"]) == Decimal(liabilities)
    assert Decimal(identity["StockholdersEquity"]) == Decimal(parent_equity)


@pytest.mark.parametrize("ticker", ["LW", "SHW", "FBIN", "PNR", "SYK"])
@pytest.mark.parametrize("damage", ["liability", "currency", "issuer", "authentication"])
def test_historical_interest_cannot_clear_without_complete_current_balance_proof(
    ticker: str, damage: str
) -> None:
    facts, document = _source(ticker)
    if damage == "authentication":
        document = document.model_copy(
            update={"provider_metadata": document.provider_metadata | {"authenticated_origin": ""}}
        )
    else:
        soup = BeautifulSoup(document.raw_bytes, "lxml")
        if damage == "liability":
            items = soup.find_all(
                "ix:nonfraction",
                attrs={
                    "name": [
                        "us-gaap:AccountsPayableCurrent",
                        "us-gaap:AccountsPayableTradeCurrent",
                    ]
                },
            )
            assert items
            for item in items:
                item.string = "1"
        elif damage == "currency":
            for item in soup.find_all("xbrli:measure"):
                if item.get_text() == "iso4217:USD":
                    item.string = "iso4217:EUR"
        else:
            for item in soup.find_all("xbrli:identifier"):
                item.string = "0000000001"
        document = document.model_copy(update={"raw_bytes": str(soup).encode()})
    ownership = normalize_companyfacts(facts, CUTOFF, primary_documents=(document,))[
        "noncontrolling_ownership"
    ]
    assert ownership["status"] == "reported_interests"


@pytest.mark.parametrize("ticker", ["FBIN", "PNR", "SYK"])
@pytest.mark.parametrize("damage", ["amount", "unknown_component", "additional_component"])
def test_aggregate_equity_requires_every_parent_component_to_reconcile(
    ticker: str, damage: str
) -> None:
    facts, document = _source(ticker)
    soup = BeautifulSoup(document.raw_bytes, "lxml")
    items = soup.find_all(
        "ix:nonfraction", attrs={"name": "us-gaap:RetainedEarningsAccumulatedDeficit"}
    )
    assert items
    if damage == "additional_component":
        from copy import deepcopy

        row = deepcopy(items[0].find_parent("tr"))
        for item in row.find_all("ix:nonfraction"):
            item["name"] = "issuer:UnresolvedEquityComponent"
            item.string = "0"
        items[0].find_parent("tr").insert_after(row)
    else:
        for item in items:
            if damage == "amount":
                item.string = "1"
            else:
                item["name"] = "issuer:UnresolvedEquityComponent"
    document = document.model_copy(update={"raw_bytes": str(soup).encode()})
    ownership = normalize_companyfacts(facts, CUTOFF, primary_documents=(document,))[
        "noncontrolling_ownership"
    ]
    assert ownership["status"] == "reported_interests"


def test_current_redeemable_interest_is_not_replaced_by_balance_sheet_residual() -> None:
    facts, document = _source("LIND")
    ownership = normalize_companyfacts(facts, CUTOFF, primary_documents=(document,))[
        "noncontrolling_ownership"
    ]
    assert ownership["status"] == "reported_interests"
    assert (
        ownership["observations"]["redeemable_noncontrolling_interest_book_equity"]["value"]
        == "33372000"
    )


@pytest.mark.parametrize(
    "concept",
    [
        "MinorityInterest",
        "RedeemableNoncontrollingInterestEquityCommonCarryingAmount",
        "RedeemableNoncontrollingInterestEquityCarryingAmount",
    ],
)
def test_current_outside_claim_cannot_be_hidden_by_an_otherwise_complete_parent_identity(
    concept: str,
) -> None:
    from copy import deepcopy

    facts, document = _source("LW")
    soup = BeautifulSoup(document.raw_bytes, "lxml")
    equity = soup.find("ix:nonfraction", attrs={"name": "us-gaap:StockholdersEquity"})
    row = deepcopy(equity.find_parent("tr"))
    for item in row.find_all("ix:nonfraction"):
        item["name"] = "us-gaap:" + concept
        item.string = "1"
    equity.find_parent("tr").insert_before(row)
    document = document.model_copy(update={"raw_bytes": str(soup).encode()})
    ownership = normalize_companyfacts(facts, CUTOFF, primary_documents=(document,))[
        "noncontrolling_ownership"
    ]
    assert ownership["status"] == "reported_interests"
