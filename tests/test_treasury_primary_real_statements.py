"""Filed statements that once failed to read now reach the economic treasury classification."""

import gzip
import json
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.companyfacts.treasury import (
    primary_treasury_assessment,
    primary_treasury_period,
)

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
FIXTURES = Path(__file__).parent / "fixtures/current_capital_reconciliation"


def _original(name, accession=None):
    payload = json.loads(gzip.decompress((FIXTURES / name).read_bytes()))
    if accession is None:
        return payload["raw_text"]
    (document,) = [item for item in payload["documents"] if item["provider_id"] == accession]
    return document["raw_text"]


# Previously: unit-caption header rows ("unbound numeric row"), a ProfitLoss cash statement
# ("unavailable or ambiguous"). Each still carries other or net nonoperating income, so the
# assessment stays unresolved and the cash-yield fallback keeps applying.
CASES = [
    (
        "TRMB-scope.json.gz",
        None,
        "0000864749",
        [("2026-01-03", "2026-07-03", "515000000"), ("2025-01-04", "2025-07-04", "102100000")],
        "NetIncomeLoss",
        "treasury additional income disclosure unresolved",
    ),
    (
        "WOR-scope.json.gz",
        None,
        "0000108516",
        [("2026-06-01", "2026-08-31", "66731000"), ("2025-06-01", "2025-08-31", "41061000")],
        "ProfitLoss",
        "treasury additional income disclosure unresolved",
    ),
    (
        "KR.json.gz",
        "0001104659-26-108926",
        "0000056873",
        [("2026-02-01", "2026-08-15", "3085000000"), ("2025-02-02", "2025-08-16", "3688000000")],
        "ProfitLoss",
        "treasury net-income forecast incidence unresolved",
    ),
]


@pytest.mark.parametrize(
    ("name", "accession", "issuer", "periods", "earnings", "reason"),
    CASES,
    ids=[case[0].split("-")[0].split(".")[0] for case in CASES],
)
def test_filed_statement_reads_and_ambiguous_income_still_falls_back(
    name, accession, issuer, periods, earnings, reason
):
    soup = BeautifulSoup(_original(name, accession), "lxml")
    try:
        for start, end, value in periods:
            period = primary_treasury_period(
                soup, {"start": start, "end": end, "value": value}, issuer
            )
            assert period["income_rows"][-1]["concept"] == earnings
            assert period["operating_cash_rows"][0]["concept"] == earnings
            with pytest.raises(ValueError, match=reason):
                primary_treasury_assessment({"annual": period})
    finally:
        soup.decompose()
