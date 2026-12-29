from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import Security
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.cash_presentation import (
    primary_cash_reconciliation_candidate,
)
from quant_research.processing.companyfacts.debt import (
    _selected_current_debt_is_zero,
    primary_debt_reconciliation_candidate,
)
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.companyfacts.shares import _share_count_metrics
from quant_research.services.fundamentals import persist_fundamentals
from tests.companyfacts_support import _ltm_flow_observations


def _primary_debt_reconciliation_facts(
    *, accession: str = "0001410578-25-000248", end: str = "2024-12-31"
) -> dict[str, Any]:
    def fact(value: int, concept: str) -> dict[str, Any]:
        return {
            "val": value,
            "end": end,
            "filed": "2025-02-28",
            "form": "10-K",
            "fp": "FY",
            "accn": accession,
            "concept": concept,
        }

    values = {
        "LongTermDebt": 373_951_000,
        "LongTermDebtNoncurrent": 373_951_000,
        "DebtInstrumentCarryingAmount": 375_000_000,
        "DebtInstrumentUnamortizedDiscountPremiumAndDebtIssuanceCostsNet": 1_049_000,
        "FinanceLeaseLiability": 4_249_000,
        "FinanceLeaseLiabilityCurrent": 4_211_000,
        "FinanceLeaseLiabilityNoncurrent": 38_000,
    }
    return {
        "cik": "0000865752",
        "facts": {
            "us-gaap": {
                concept: {"units": {"USD": [fact(value, concept)]}}
                for concept, value in values.items()
            }
        },
    }


def _primary_debt_reconciliation_document(
    *,
    accession: str = "0001410578-25-000248",
    published_at: datetime = datetime(2025, 2, 28, 22, 19, 5, tzinfo=UTC),
    table_principal: str = "375,000",
    table_total_debt: str = "375,000",
    table_total_net_debt: str = "373,951",
    current_debt_value: str = "—",
    lease_current: str = "4,211",
    lease_total: str = "4,249",
    include_other_line: bool = True,
    context_cik: str = "0000865752",
    unit_measure: str = "iso4217:USD",
    dimensioned_context: bool = False,
) -> RawDocument:
    other_line = (
        "As of December 31, 2024, no amount was outstanding on this line of credit."
        if include_other_line
        else ""
    )
    segment = (
        "<xbrli:segment><xbrldi:explicitMember>facility</xbrldi:explicitMember></xbrli:segment>"
        if dimensioned_context
        else ""
    )
    raw = f"""
    <html xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
      xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
      xmlns:us-gaap="http://fasb.org/us-gaap/2024" xmlns:xbrldi="http://xbrl.org/2006/xbrldi"><body>
      <xbrli:context id="current"><xbrli:entity><xbrli:identifier
        scheme="http://www.sec.gov/CIK">{context_cik}</xbrli:identifier></xbrli:entity><xbrli:period>
        <xbrli:instant>2024-12-31</xbrli:instant>{segment}
      </xbrli:period></xbrli:context>
      <xbrli:unit id="usd"><xbrli:measure>{unit_measure}</xbrli:measure></xbrli:unit>
      <table>
        <tr><td></td><td>December 31, 2024</td></tr>
        <tr><td>Term loan</td><td>
          <ix:nonfraction name="us-gaap:DebtInstrumentCarryingAmount" contextRef="current"
            unitRef="usd" scale="3">
            {table_principal}
          </ix:nonfraction>
        </td></tr>
        <tr><td>Revolving credit facility</td><td>—</td></tr>
        <tr><td>Total debt</td><td>
          <ix:nonfraction name="us-gaap:DebtInstrumentCarryingAmount" contextRef="current"
            unitRef="usd" scale="3">{table_total_debt}</ix:nonfraction>
        </td></tr>
        <tr><td>Less: unamortized debt issuance costs</td><td>
          <ix:nonfraction
            name="us-gaap:DebtInstrumentUnamortizedDiscountPremiumAndDebtIssuanceCostsNet"
            contextRef="current" unitRef="usd" scale="3">1,049</ix:nonfraction>
        </td></tr>
        <tr><td>Total debt, net of unamortized debt issuance costs</td><td>
          <ix:nonfraction name="us-gaap:LongTermDebt" contextRef="current" unitRef="usd"
            scale="3">{table_total_net_debt}</ix:nonfraction>
        </td></tr>
        <tr><td>Less: current portion of long-term debt</td><td>{current_debt_value}</td></tr>
        <tr><td>Long-term debt</td><td>
          <ix:nonfraction name="us-gaap:LongTermDebt" contextRef="current" unitRef="usd"
            scale="3">373,951</ix:nonfraction>
        </td></tr>
      </table>
      <table>
        <tr><td>Finance leases:</td><td>Accrued liabilities</td></tr>
        <tr><td>Current lease liabilities</td><td>
          <ix:nonfraction name="us-gaap:FinanceLeaseLiabilityCurrent" contextRef="current"
            unitRef="usd" scale="3">{lease_current}</ix:nonfraction>
        </td></tr>
        <tr><td>Noncurrent lease liabilities</td><td>Other liabilities</td><td>
          <ix:nonfraction name="us-gaap:FinanceLeaseLiabilityNoncurrent" contextRef="current"
            unitRef="usd" scale="3">38</ix:nonfraction>
        </td></tr>
        <tr><td>Total finance lease liabilities</td><td>
          <ix:nonfraction name="us-gaap:FinanceLeaseLiability" contextRef="current"
            unitRef="usd" scale="3">{lease_total}</ix:nonfraction>
        </td></tr>
      </table>
      <p>No borrowings were outstanding under the Revolving Credit Facility as of
      December 31, 2024.</p>
      <p>{other_line}</p>
    </body></html>
    """.encode()
    return RawDocument(
        provider_id=accession,
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=(
            f"https://www.sec.gov/Archives/edgar/data/865752/{accession.replace('-', '')}/x.htm"
        ),
        title="10-K",
        raw_bytes=raw,
        published_at=published_at,
        first_seen_at=published_at,
        retrieved_at=published_at,
        effective_at=published_at,
        provider_metadata={
            "accession": accession,
            "issuer_cik": "0000865752",
            "form": "10-K",
            "authenticated_origin": "https://www.sec.gov",
            "primary_document_resolved": True,
            "primary_document": "x.htm",
        },
    )


def _primary_cash_reconciliation_facts(
    *,
    accession: str = "0000080661-24-000045",
    end: str = "2024-09-30",
    value: int = 136_100_000,
) -> dict[str, Any]:
    return {
        "cik": "0000080661",
        "facts": {
            "us-gaap": {
                "Cash": {
                    "units": {
                        "USD": [
                            {
                                "val": value,
                                "end": end,
                                "filed": "2024-11-04",
                                "form": "10-Q",
                                "fp": "Q3",
                                "accn": accession,
                            }
                        ]
                    }
                }
            }
        },
    }


def _primary_cash_reconciliation_document(
    *,
    accession: str = "0000080661-24-000045",
    end: str = "2024-09-30",
    value: int = 136_100_000,
    label: str = "Cash and cash equivalents",
    context_cik: str = "0000080661",
    unit_measure: str = "iso4217:USD",
    dimensioned_context: bool = False,
    conflicting_value: int | None = None,
    concept: str = "Cash",
    published_at: datetime = datetime(2024, 11, 4, tzinfo=UTC),
) -> RawDocument:
    segment = (
        "<xbrli:segment><xbrldi:explicitMember>cash</xbrldi:explicitMember></xbrli:segment>"
        if dimensioned_context
        else ""
    )
    conflicting_row = (
        f'<tr><td>{label}</td><td><ix:nonfraction name="us-gaap:Cash" '
        f'contextRef="current" unitRef="usd">{conflicting_value}</ix:nonfraction></td></tr>'
        if conflicting_value is not None
        else ""
    )
    raw = f"""
    <html xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
      xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
      xmlns:us-gaap="http://fasb.org/us-gaap/2024" xmlns:xbrldi="http://xbrl.org/2006/xbrldi"><body>
      <xbrli:context id="current"><xbrli:entity><xbrli:identifier
        scheme="http://www.sec.gov/CIK">{context_cik}</xbrli:identifier></xbrli:entity><xbrli:period>
        <xbrli:instant>{end}</xbrli:instant>{segment}
      </xbrli:period></xbrli:context>
      <xbrli:unit id="usd"><xbrli:measure>{unit_measure}</xbrli:measure></xbrli:unit>
      <table><tr><td>{label}</td><td><ix:nonfraction name="us-gaap:{concept}"
        contextRef="current" unitRef="usd">{value}</ix:nonfraction></td></tr>
        {conflicting_row}
      </table>
    </body></html>
    """.encode()
    return RawDocument(
        provider_id=accession,
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=(
            f"https://www.sec.gov/Archives/edgar/data/{int(context_cik)}/"
            f"{accession.replace('-', '')}/pgr.htm"
        ),
        title="10-Q",
        raw_bytes=raw,
        published_at=published_at,
        first_seen_at=published_at,
        retrieved_at=published_at,
        effective_at=published_at,
        provider_metadata={
            "accession": accession,
            "issuer_cik": context_cik,
            "form": "10-Q",
            "authenticated_origin": "https://www.sec.gov",
            "primary_document_resolved": True,
            "primary_document": "pgr.htm",
        },
    )


def _incorporated_exhibit_cash_document(
    *, incorporated: bool = True, conflicting_root_context: bool = False
) -> RawDocument:
    accession = "0000080661-24-000007"
    accepted_at = datetime(2024, 2, 26, 15, 46, 54, tzinfo=UTC)
    incorporation = (
        "Annual Report to Shareholders included as Exhibit 13 to this Form 10-K "
        "is incorporated by reference."
        if incorporated
        else "Annual Report to Shareholders is furnished with this filing."
    )
    root_context = (
        '<xbrli:context id="current"><xbrli:entity><xbrli:identifier>0000000001'
        "</xbrli:identifier></xbrli:entity><xbrli:period><xbrli:instant>2023-12-31"
        "</xbrli:instant></xbrli:period></xbrli:context>"
        if conflicting_root_context
        else ""
    )
    raw = f"""
<SEC-HEADER>
<ACCEPTANCE-DATETIME>20240226104654
ACCESSION NUMBER: {accession}
CENTRAL INDEX KEY: 0000080661
CONFORMED SUBMISSION TYPE: 10-K
</SEC-HEADER>
<DOCUMENT><TYPE>10-K
<FILENAME>pgr-20231231.htm
<TEXT><html xmlns:xbrli="http://www.xbrl.org/2003/instance"><body>
{root_context}<p>{incorporation}</p></body></html></TEXT></DOCUMENT>
<DOCUMENT><TYPE>EX-13
<FILENAME>pgr-20231231_d2.htm
<TEXT><html xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
xmlns:us-gaap="http://fasb.org/us-gaap/2024"><body>
<xbrli:context id="current"><xbrli:entity><xbrli:identifier>0000080661</xbrli:identifier>
</xbrli:entity><xbrli:period><xbrli:instant>2023-12-31</xbrli:instant></xbrli:period></xbrli:context>
<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
<table><tr><td>Cash and cash equivalents</td><td><ix:nonfraction name="us-gaap:Cash"
contextRef="current" unitRef="usd">84900000</ix:nonfraction></td></tr></table>
</body></html></TEXT></DOCUMENT>
""".encode()
    return RawDocument(
        provider_id=accession,
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=("https://www.sec.gov/Archives/edgar/data/80661/0000080661-24-000007.txt"),
        title="SEC 10-K 0000080661-24-000007",
        raw_bytes=raw,
        content_type="text/plain",
        published_at=accepted_at,
        first_seen_at=accepted_at,
        retrieved_at=accepted_at,
        effective_at=accepted_at,
        provider_metadata={
            "accession": accession,
            "issuer_cik": "0000080661",
            "form": "10-K",
            "authenticated_origin": "https://www.sec.gov",
            "acceptance_source": "submission_header",
        },
    )


def _incorporated_exhibit_cash_facts() -> dict[str, Any]:
    return {
        "cik": "0000080661",
        "facts": {
            "us-gaap": {
                "Cash": {
                    "units": {
                        "USD": [
                            {
                                "val": 84_900_000,
                                "end": "2023-12-31",
                                "filed": "2024-02-26",
                                "form": "10-K",
                                "fp": "FY",
                                "accn": "0000080661-24-000007",
                            }
                        ]
                    }
                }
            }
        },
    }


def test_companyfacts_builds_broad_economic_capex_and_flags_cash_quality() -> None:
    facts = {
        "NetCashProvidedByUsedInOperatingActivities": ("543.7", "213.9", "147.9"),
        "PaymentsToAcquirePropertyPlantAndEquipment": ("38.5", "16.7", "10.9"),
        "PaymentsForSoftware": ("85.0", "39.7", "38.3"),
        "PaymentsToAcquireIntangibleAssets": ("27.3", "31.8", "4.2"),
        "NetIncomeLoss": ("499.6", "141.4", "245.6"),
        "IncomeTaxesPaidNet": ("300.0", "44.2", "265.5"),
    }
    payload = {
        "facts": {
            "us-gaap": {
                concept: {"units": {"USD": _ltm_flow_observations(*values)}}
                for concept, values in facts.items()
            }
        }
    }

    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))

    assert Decimal(metrics["capital_expenditure_ltm"]["value"]) == Decimal("185.6")
    assert metrics["capital_expenditure_ltm"]["coverage"] == {
        "included": [
            "capital_expenditure_ppe",
            "capital_expenditure_software",
            "capital_expenditure_intangibles",
        ],
        "status": "broader_economic_capex",
    }
    assert metrics["cash_flow_quality"]["status"] == "normalization_required"
    assert metrics["cash_flow_quality"]["reasons"] == [
        "ocf_improved_while_net_income_declined",
        "lower_cash_tax_payments_materially_support_ocf_improvement",
    ]


@pytest.mark.parametrize("broad_total", [False, True])
def test_software_development_is_distinct_but_not_added_to_inclusive_software_total(broad_total):
    values = {
        "PaymentsToAcquirePropertyPlantAndEquipment": ("30", "15", "10"),
        "PaymentsToAcquireSoftware": ("20", "8", "5"),
        "PaymentsToDevelopSoftware": ("60", "34", "29"),
    }
    if broad_total:
        values["PaymentsForSoftware"] = ("80", "42", "34")
    payload = {
        "facts": {
            "us-gaap": {
                concept: {"units": {"USD": _ltm_flow_observations(*amounts)}}
                for concept, amounts in values.items()
            }
        }
    }
    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))
    capex = metrics["capital_expenditure_ltm"]
    assert Decimal(capex["value"]) == Decimal("123")  # 35 PPE + 23 acquired + 65 developed.
    assert ("capital_expenditure_software_development" in capex["components"]) is not broad_total
    assert metrics["capital_expenditure_software_development_ltm"]["value"] == "65"


@pytest.mark.parametrize("broad_total", [False, True])
def test_software_components_with_different_period_starts_cannot_form_capex(broad_total):
    values = {
        "PaymentsForSoftware" if broad_total else "PaymentsToAcquireSoftware": "80",
        "PaymentsToDevelopSoftware": "60",
    }
    payload = {
        "facts": {
            "us-gaap": {
                concept: {
                    "units": {
                        "USD": [
                            _ltm_flow_observations(amount, "1", "1")[0]
                            | {
                                "start": "2025-01-02"
                                if concept == "PaymentsToDevelopSoftware"
                                else "2025-01-01"
                            }
                        ]
                    }
                }
                for concept, amount in values.items()
            }
        }
    }
    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))
    assert "capital_expenditure" not in metrics


def test_companyfacts_uses_safe_share_denominator_and_flags_multiclass_gap() -> None:
    payload = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": 252,
                                "end": "2026-07-15",
                                "filed": "2026-07-23",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarterly",
                            }
                        ]
                    }
                }
            },
            "us-gaap": {
                "WeightedAverageNumberOfDilutedSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": 818,
                                "start": "2026-04-01",
                                "end": "2026-06-30",
                                "filed": "2026-07-23",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarterly",
                            }
                        ]
                    }
                }
            },
        }
    }
    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))
    assert metrics["current_shares"]["value"] == "252"
    assert metrics["weighted_average_diluted_shares"]["value"] == "818"
    assert (
        metrics["share_count_quality"]["status"] == "definition_difference_requires_reconciliation"
    )


def test_companyfacts_ignores_stale_current_share_fact_when_diluted_is_current() -> None:
    payload = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": 200,
                                "end": "2010-12-31",
                                "filed": "2011-02-15",
                                "form": "10-K",
                                "fp": "FY",
                                "accn": "stale",
                            }
                        ]
                    }
                }
            },
            "us-gaap": {
                "WeightedAverageNumberOfDilutedSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": 360,
                                "start": "2026-01-01",
                                "end": "2026-06-30",
                                "filed": "2026-07-23",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "current",
                            }
                        ]
                    }
                }
            },
        }
    }
    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))
    assert "current_shares" not in metrics
    assert metrics["weighted_average_diluted_shares"]["value"] == "360"
    assert metrics["share_count_quality"]["status"] == "missing_current_outstanding"


@pytest.mark.parametrize(
    ("end", "filed", "cutoff", "retained"),
    [
        ("2025-10-08", "2025-10-09", "2026-10-13T00:00:00+00:00", True),
        ("2025-10-07", "2025-10-09", "2026-10-13T00:00:00+00:00", False),
        ("2025-10-08", "2025-10-09", "2026-10-13T08:00:00+08:00", True),
        ("2025-10-08", "2025-10-09", "2026-10-12T19:00:00-05:00", True),
        ("2025-10-08", "2026-10-14", "2026-10-13T00:00:00+00:00", False),
        ("2026-10-14", "2026-10-13", "2026-10-13T00:00:00+00:00", False),
        ("2026-10-12", "2026-10-11", "2026-10-13T00:00:00+00:00", False),
        ("2025-10-08", "2025-10-09", "2026-10-13T00:00:00", False),
        (None, "2025-10-09", "2026-10-13T00:00:00+00:00", False),
        ("2025-10-08", None, "2026-10-13T00:00:00+00:00", False),
        ("2025-99-08", "2025-10-09", "2026-10-13T00:00:00+00:00", False),
        ("2025-10-08", "invalid", "2026-10-13T00:00:00+00:00", False),
    ],
)
def test_current_shares_require_their_own_known_current_economic_clock(
    end, filed, cutoff, retained
):
    facts = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {"shares": [{"val": 100, "end": end, "filed": filed, "form": "10-Q"}]}
                }
            }
        }
    }
    metrics = _share_count_metrics(facts, datetime.fromisoformat(cutoff))
    assert ("current_shares" in metrics) is retained
    assert "weighted_average_diluted_shares" not in metrics


@pytest.mark.parametrize("definition", [{}, {"units": {}}, {"units": None}, None])
def test_missing_or_malformed_current_share_tag_stays_unknown(definition):
    facts = {"facts": {"dei": {"EntityCommonStockSharesOutstanding": definition}}}
    assert _share_count_metrics(facts, datetime(2026, 10, 13, tzinfo=UTC)) == {}


def test_companyfacts_aligns_debt_to_cash_period_and_prefers_broad_total() -> None:
    payload = {
        "facts": {
            "us-gaap": {
                "CashAndCashEquivalentsAtCarryingValue": {
                    "units": {
                        "USD": [
                            {
                                "val": 100,
                                "end": "2026-06-30",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarterly",
                            }
                        ]
                    }
                },
                "DebtAndCapitalLeaseObligations": {
                    "units": {
                        "USD": [
                            {
                                "val": 400,
                                "end": "2026-06-30",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarterly",
                            }
                        ]
                    }
                },
                "ShortTermBorrowings": {
                    "units": {
                        "USD": [
                            {
                                "val": 50,
                                "end": "2014-06-30",
                                "filed": "2014-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "stale",
                            }
                        ]
                    }
                },
            }
        }
    }
    metrics = normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))
    assert metrics["debt_total"]["value"] == "400"
    assert "debt_current" not in metrics
    assert "debt_short_term" not in metrics
    # A recognized debt total from an older balance sheet cannot bridge current cash.
    payload["facts"]["us-gaap"]["DebtAndCapitalLeaseObligations"]["units"]["USD"][0]["end"] = (
        "2026-03-31"
    )
    assert "debt_total" not in normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))


def test_companyfacts_distinguishes_restricted_cash_and_nonoverlapping_debt() -> None:
    def normalize(values: dict[str, int]) -> dict:
        payload = {
            "facts": {
                "us-gaap": {
                    concept: {
                        "units": {
                            "USD": [
                                {
                                    "val": value,
                                    "end": "2026-06-30",
                                    "filed": "2026-07-30",
                                    "form": "10-Q",
                                    "fp": "Q2",
                                    "accn": "quarterly",
                                }
                            ]
                        }
                    }
                    for concept, value in values.items()
                }
            }
        }
        return normalize_companyfacts(payload, datetime(2026, 8, 5, tzinfo=UTC))

    metrics = normalize(
        {
            "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": 300,
            "LongTermDebt": 100,
            "LongTermDebtCurrent": 20,
            "ShortTermBorrowings": 30,
        }
    )
    assert "cash" not in metrics
    assert "debt_noncurrent" not in metrics
    assert metrics["debt_total"]["value"] == "130"
    assert set(metrics["debt_total"]["components"]) == {"debt_long_term_total", "debt_short_term"}

    metrics = normalize(
        {
            "CashAndCashEquivalentsAtCarryingValue": 50,
            "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": 300,
            "LongTermDebtNoncurrent": 80,
            "DebtCurrent": 50,
            "LongTermDebtCurrent": 20,
            "ShortTermBorrowings": 30,
        }
    )
    assert metrics["cash"]["value"] == "50"
    assert metrics["debt_total"]["value"] == "130"
    assert set(metrics["debt_total"]["components"]) == {"debt_noncurrent", "debt_current"}
    assert "debt_total" not in normalize({"LongTermDebt": 100})


def test_companyfacts_recovers_manifest_bound_primary_debt_reconciliation() -> None:
    document = _primary_debt_reconciliation_document()
    metrics = normalize_companyfacts(
        _primary_debt_reconciliation_facts(),
        datetime(2025, 3, 1, tzinfo=UTC),
        primary_documents=(document,),
    )

    debt = metrics["debt_total"]
    assert debt["value"] == "378200000"
    assert debt["calculation"] == (
        "primary_total_debt_net_of_issuance_costs_plus_nonoverlapping_finance_lease"
    )
    assert set(debt["components"]) == {
        "debt_carrying",
        "debt_principal",
        "unamortized_debt_issuance_costs",
        "finance_lease",
        "finance_lease_current",
        "finance_lease_noncurrent",
    }
    assert debt["primary_reconciliation"] == {
        "contract": "sec-primary-debt-table.v1",
        "accession": "0001410578-25-000248",
        "accepted_at": "2025-02-28T22:19:05+00:00",
        "raw_sha256": sha256(document.raw_bytes).hexdigest(),
        "period_end": "2024-12-31",
        "currency": "USD",
        "gross_debt_principal": "375000000",
        "unamortized_debt_issuance_costs": "1049000",
        "debt_carrying": "373951000",
        "finance_lease_liability": "4249000",
        "total_carrying_debt": "378200000",
        "current_debt": "0",
        "revolver_outstanding": "0",
        "other_line_outstanding": "0",
    }


def test_fundamental_persistence_uses_primary_debt_reconciliation(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    document = _primary_debt_reconciliation_document()
    snapshot = persist_fundamentals(
        session,
        security,
        _primary_debt_reconciliation_facts(),
        datetime(2025, 3, 1, tzinfo=UTC),
        primary_filing_documents=(document,),
    )

    assert snapshot.metrics["debt_total"]["value"] == "378200000"
    assert (
        snapshot.metrics["debt_total"]["primary_reconciliation"]["raw_sha256"]
        == sha256(document.raw_bytes).hexdigest()
    )


def test_companyfacts_limits_primary_evidence_fetch_to_reconcilable_debt_components() -> None:
    as_of = datetime(2025, 3, 1, tzinfo=UTC)
    assert primary_debt_reconciliation_candidate(_primary_debt_reconciliation_facts(), as_of)

    incomplete = _primary_debt_reconciliation_facts()
    del incomplete["facts"]["us-gaap"]["FinanceLeaseLiabilityNoncurrent"]
    assert not primary_debt_reconciliation_candidate(incomplete, as_of)


def test_companyfacts_recovers_source_validated_cash_and_preserves_provenance() -> None:
    facts = _primary_cash_reconciliation_facts()
    document = _primary_cash_reconciliation_document()

    assert primary_cash_reconciliation_candidate(facts, datetime(2024, 11, 5, tzinfo=UTC))
    metrics = normalize_companyfacts(
        facts,
        datetime(2024, 11, 5, tzinfo=UTC),
        primary_documents=(document,),
    )

    assert metrics["cash"]["value"] == "136100000"
    assert metrics["cash"]["concept"] == "Cash"
    assert metrics["cash"]["primary_reconciliation"] == {
        "contract": "sec-primary-cash-presentation.v1",
        "accession": "0000080661-24-000045",
        "accepted_at": "2024-11-04T00:00:00+00:00",
        "raw_sha256": sha256(document.raw_bytes).hexdigest(),
        "period_end": "2024-09-30",
        "currency": "USD",
        "concept": "Cash",
        "presentation_label": "Cash and cash equivalents",
    }


def test_companyfacts_accepts_source_validated_zero_cash() -> None:
    facts = _primary_cash_reconciliation_facts(value=0)
    metrics = normalize_companyfacts(
        facts,
        datetime(2024, 11, 5, tzinfo=UTC),
        primary_documents=(_primary_cash_reconciliation_document(value=0),),
    )

    assert metrics["cash"]["value"] == "0"
    assert metrics["cash"]["primary_reconciliation"]["concept"] == "Cash"


def test_companyfacts_recovers_only_explicitly_incorporated_exhibit_cash() -> None:
    facts = _incorporated_exhibit_cash_facts()
    document = _incorporated_exhibit_cash_document()
    metrics = normalize_companyfacts(
        facts,
        datetime(2024, 2, 27, tzinfo=UTC),
        supplementary_documents=(document,),
    )

    assert metrics["cash"]["value"] == "84900000"
    reconciliation = metrics["cash"]["primary_reconciliation"]
    assert reconciliation["contract"] == "sec-incorporated-exhibit-13-cash-presentation.v1"
    assert reconciliation["accepted_at"] == "2024-02-26T15:46:54+00:00"
    assert reconciliation["exhibit_filename"] == "pgr-20231231_d2.htm"
    assert reconciliation["raw_sha256"] == sha256(document.raw_bytes).hexdigest()


def test_companyfacts_rejects_unincorporated_exhibit_cash() -> None:
    assert "cash" not in normalize_companyfacts(
        _incorporated_exhibit_cash_facts(),
        datetime(2024, 2, 27, tzinfo=UTC),
        supplementary_documents=(_incorporated_exhibit_cash_document(incorporated=False),),
    )


def test_companyfacts_rejects_conflicting_complete_submission_duplicates() -> None:
    document = _incorporated_exhibit_cash_document()
    conflicting = document.model_copy(update={"raw_bytes": document.raw_bytes + b"\n"})
    assert "cash" not in normalize_companyfacts(
        _incorporated_exhibit_cash_facts(),
        datetime(2024, 2, 27, tzinfo=UTC),
        supplementary_documents=(document, conflicting),
    )


def test_companyfacts_rejects_conflicting_root_and_exhibit_context() -> None:
    assert "cash" not in normalize_companyfacts(
        _incorporated_exhibit_cash_facts(),
        datetime(2024, 2, 27, tzinfo=UTC),
        supplementary_documents=(
            _incorporated_exhibit_cash_document(conflicting_root_context=True),
        ),
    )


def test_fundamental_persistence_uses_source_validated_cash(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    document = _primary_cash_reconciliation_document()

    snapshot = persist_fundamentals(
        session,
        security,
        _primary_cash_reconciliation_facts(),
        datetime(2024, 11, 5, tzinfo=UTC),
        primary_filing_documents=(document,),
    )

    assert snapshot.metrics["cash"]["value"] == "136100000"
    assert (
        snapshot.metrics["cash"]["primary_reconciliation"]["raw_sha256"]
        == sha256(document.raw_bytes).hexdigest()
    )


@pytest.mark.parametrize(
    ("facts", "document"),
    [
        (
            _primary_cash_reconciliation_facts(),
            _primary_cash_reconciliation_document(label="Cash and restricted cash"),
        ),
        (
            _primary_cash_reconciliation_facts(),
            _primary_cash_reconciliation_document(value=136_100_001),
        ),
        (
            _primary_cash_reconciliation_facts(),
            _primary_cash_reconciliation_document(conflicting_value=136_100_001),
        ),
        (
            _primary_cash_reconciliation_facts(),
            _primary_cash_reconciliation_document(context_cik="0000000001"),
        ),
        (
            _primary_cash_reconciliation_facts(),
            _primary_cash_reconciliation_document(unit_measure="iso4217:EUR"),
        ),
        (
            _primary_cash_reconciliation_facts(),
            _primary_cash_reconciliation_document(dimensioned_context=True),
        ),
        (
            _primary_cash_reconciliation_facts(),
            _primary_cash_reconciliation_document(published_at=datetime(2024, 11, 6, tzinfo=UTC)),
        ),
    ],
)
def test_companyfacts_rejects_unproven_primary_cash(
    facts: dict[str, Any], document: RawDocument
) -> None:
    assert "cash" not in normalize_companyfacts(
        facts,
        datetime(2024, 11, 5, tzinfo=UTC),
        primary_documents=(document,),
    )


def test_companyfacts_retains_standard_cash_over_primary_cash_fallback() -> None:
    facts = _primary_cash_reconciliation_facts()
    facts["facts"]["us-gaap"]["CashAndCashEquivalentsAtCarryingValue"] = {
        "units": {
            "USD": [
                {
                    "val": 100,
                    "end": "2024-09-30",
                    "filed": "2024-11-04",
                    "form": "10-Q",
                    "fp": "Q3",
                    "accn": "0000080661-24-000045",
                }
            ]
        }
    }

    assert not primary_cash_reconciliation_candidate(facts, datetime(2024, 11, 5, tzinfo=UTC))
    metrics = normalize_companyfacts(
        facts,
        datetime(2024, 11, 5, tzinfo=UTC),
        primary_documents=(_primary_cash_reconciliation_document(),),
    )

    assert metrics["cash"]["value"] == "100"
    assert "primary_reconciliation" not in metrics["cash"]


def test_companyfacts_recovers_newer_primary_validated_broad_cash_concept() -> None:
    facts = _primary_cash_reconciliation_facts(
        accession="0001860543-25-000001", end="2025-03-31", value=133_431_000
    )
    cash = facts["facts"]["us-gaap"].pop("Cash")
    facts["cik"] = "0001860543"
    cash["units"]["USD"][0].update({"filed": "2025-05-06", "form": "10-Q"})
    facts["facts"]["us-gaap"]["CashCashEquivalentsAndShortTermInvestments"] = cash
    facts["facts"]["us-gaap"]["CashAndCashEquivalentsAtCarryingValue"] = {
        "units": {
            "USD": [
                {
                    "val": 124_933_000,
                    "end": "2024-12-31",
                    "filed": "2025-03-11",
                    "form": "10-K",
                    "fp": "FY",
                    "accn": "0001860543-25-000000",
                }
            ]
        }
    }
    document = _primary_cash_reconciliation_document(
        accession="0001860543-25-000001",
        end="2025-03-31",
        value=133_431_000,
        context_cik="0001860543",
        concept="CashCashEquivalentsAndShortTermInvestments",
        published_at=datetime(2025, 5, 6, tzinfo=UTC),
    )
    metrics = normalize_companyfacts(
        facts, datetime(2025, 5, 7, tzinfo=UTC), primary_documents=(document,)
    )
    assert metrics["cash"]["value"] == "133431000"
    assert metrics["cash"]["concept"] == "CashCashEquivalentsAndShortTermInvestments"


def test_companyfacts_rejects_primary_zero_when_same_filing_reports_current_borrowing() -> None:
    facts = _primary_debt_reconciliation_facts()
    facts["facts"]["us-gaap"]["DebtCurrent"] = {
        "units": {
            "USD": [
                {
                    "val": 1,
                    "end": "2024-12-31",
                    "filed": "2025-02-28",
                    "form": "10-K",
                    "fp": "FY",
                    "accn": "0001410578-25-000248",
                    "concept": "DebtCurrent",
                }
            ]
        }
    }

    metrics = normalize_companyfacts(
        facts,
        datetime(2025, 3, 1, tzinfo=UTC),
        primary_documents=(_primary_debt_reconciliation_document(),),
    )

    assert metrics["debt_total"]["concept"] == "TotalDebt"
    assert "primary_reconciliation" not in metrics["debt_total"]


def test_primary_current_debt_zero_uses_the_selected_period_column() -> None:
    from bs4 import BeautifulSoup

    table = BeautifulSoup(
        """
        <table>
          <tr><td></td><td colspan="2">December 31,</td><td colspan="2">December 31,</td></tr>
          <tr><td></td><td colspan="2">2024</td><td colspan="2">2023</td></tr>
          <tr><td>Term loan</td><td>$</td><td>375,000</td><td>$</td><td>375,000</td></tr>
          <tr><td>Less: current portion of long-term debt</td><td>$</td><td>100,000</td>
              <td>$</td><td>—</td></tr>
        </table>
        """,
        "html.parser",
    ).table
    assert table is not None

    assert not _selected_current_debt_is_zero(table, period_label="December 31, 2024")


@pytest.mark.parametrize(
    ("facts", "document"),
    [
        (
            _primary_debt_reconciliation_facts(),
            _primary_debt_reconciliation_document(table_principal="375,001"),
        ),
        (
            _primary_debt_reconciliation_facts(),
            _primary_debt_reconciliation_document(table_total_debt="475,000"),
        ),
        (
            _primary_debt_reconciliation_facts(),
            _primary_debt_reconciliation_document(table_total_net_debt="473,951"),
        ),
        (
            _primary_debt_reconciliation_facts(),
            _primary_debt_reconciliation_document(current_debt_value="100,000"),
        ),
        (
            _primary_debt_reconciliation_facts(),
            _primary_debt_reconciliation_document(lease_current="9,211", lease_total="9,249"),
        ),
        (
            _primary_debt_reconciliation_facts(end="2024-09-30"),
            _primary_debt_reconciliation_document(),
        ),
        (
            _primary_debt_reconciliation_facts(),
            _primary_debt_reconciliation_document(published_at=datetime(2025, 3, 2, tzinfo=UTC)),
        ),
        (
            _primary_debt_reconciliation_facts(),
            _primary_debt_reconciliation_document(include_other_line=False),
        ),
        (
            _primary_debt_reconciliation_facts(),
            _primary_debt_reconciliation_document(context_cik="0000000001"),
        ),
        (
            _primary_debt_reconciliation_facts(),
            _primary_debt_reconciliation_document(unit_measure="iso4217:EUR"),
        ),
        (
            _primary_debt_reconciliation_facts(),
            _primary_debt_reconciliation_document(dimensioned_context=True),
        ),
        (
            _primary_debt_reconciliation_facts(),
            _primary_debt_reconciliation_document().model_copy(
                update={
                    "canonical_url": "https://example.com/not-sec.htm",
                    "provider_metadata": {
                        "accession": "0001410578-25-000248",
                        "issuer_cik": "0000000001",
                        "form": "10-K",
                        "authenticated_origin": "https://www.sec.gov",
                        "primary_document_resolved": True,
                        "primary_document": "not-sec.htm",
                    },
                }
            ),
        ),
    ],
)
def test_companyfacts_rejects_incomplete_or_tampered_primary_debt_reconciliation(
    facts: dict[str, Any], document: RawDocument
) -> None:
    metrics = normalize_companyfacts(
        facts,
        datetime(2025, 3, 1, tzinfo=UTC),
        primary_documents=(document,),
    )
    assert "debt_total" not in metrics


def test_companyfacts_does_not_promote_unreconciled_debt_components_to_total() -> None:
    def fact(value: int) -> dict:
        return {
            "val": value,
            "end": "2025-09-30",
            "filed": "2025-11-06",
            "form": "10-Q",
            "fp": "Q3",
            "accn": "quarterly",
        }

    metrics = normalize_companyfacts(
        {
            "facts": {
                "us-gaap": {
                    "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [fact(50)]}},
                    "LongTermDebtNoncurrent": {"units": {"USD": [fact(12_446_300_000)]}},
                    "LongTermDebtCurrent": {"units": {"USD": [fact(616_600_000)]}},
                    "CommercialPaper": {"units": {"USD": [fact(1_230_700_000)]}},
                    "TransfersAccountedForAsSecuredBorrowingsAssociatedLiabilitiesCarryingAmount": {
                        "units": {"USD": [fact(425_000_000)]}
                    },
                }
            }
        },
        datetime(2025, 11, 7, tzinfo=UTC),
    )

    assert "debt_total" not in metrics
    assert metrics["debt_component_subtotal"]["value"] == "14718600000"
    assert set(metrics["debt_component_subtotal"]["components"]) == {
        "debt_noncurrent",
        "debt_long_term_current",
        "debt_commercial_paper",
        "debt_secured_borrowings",
    }
    assert metrics["debt_component_coverage"]["status"] == "primary_reconciliation_required"


def test_companyfacts_flags_known_borrowing_outside_unreconciled_component_subtotal() -> None:
    def fact(value: int) -> dict:
        return {
            "val": value,
            "end": "2025-09-30",
            "filed": "2025-11-06",
            "form": "10-Q",
            "fp": "Q3",
            "accn": "quarterly",
        }

    metrics = normalize_companyfacts(
        {
            "facts": {
                "us-gaap": {
                    "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [fact(50)]}},
                    "LongTermDebtNoncurrent": {"units": {"USD": [fact(100)]}},
                    "LongTermDebtCurrent": {"units": {"USD": [fact(20)]}},
                    "CommercialPaper": {"units": {"USD": [fact(30)]}},
                    "TransfersAccountedForAsSecuredBorrowingsAssociatedLiabilitiesCarryingAmount": {
                        "units": {"USD": [fact(40)]}
                    },
                    "ShortTermBorrowings": {"units": {"USD": [fact(50)]}},
                }
            }
        },
        datetime(2025, 11, 7, tzinfo=UTC),
    )

    assert "debt_total" not in metrics
    assert metrics["debt_component_subtotal"]["value"] == "190"
    assert metrics["debt_component_coverage"]["known_omitted_components"] == ["debt_short_term"]


def _lagging_cash_and_ownership_facts() -> dict[str, Any]:
    facts = _primary_cash_reconciliation_facts(
        accession="0000080661-24-000020", end="2024-06-30", value=100
    )
    older = facts["facts"]["us-gaap"]["Cash"]["units"]["USD"][0]
    older["filed"] = "2024-08-01"
    facts["facts"]["us-gaap"]["MinorityInterest"] = {"units": {"USD": [older | {"val": 15}]}}
    return facts


def _newer_broad_cash_document(*, ownership: str = "20", **kwargs: Any) -> RawDocument:
    document = _primary_cash_reconciliation_document(
        concept="CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", **kwargs
    )
    rows = "".join(
        "<tr><td>Noncontrolling interests</td><td>"
        '<ix:nonfraction name="us-gaap:MinorityInterest" contextRef="current" unitRef="usd">'
        f"{value}</ix:nonfraction></td></tr>"
        for value in ownership.split(",")
        if value
    )
    return document.model_copy(
        update={"raw_bytes": document.raw_bytes.replace(b"</table>", rows.encode() + b"</table>")}
    )


def test_newer_primary_cash_and_ownership_do_not_wait_for_companyfacts() -> None:
    from copy import deepcopy

    facts = _lagging_cash_and_ownership_facts()
    original = deepcopy(facts)
    document = _newer_broad_cash_document()
    metrics = normalize_companyfacts(
        facts, datetime(2024, 11, 5, tzinfo=UTC), primary_documents=(document, document)
    )
    cash = metrics["cash"]
    assert cash["value"] == "136100000"
    assert cash["end"] == "2024-09-30"
    assert cash["primary_reconciliation"]["raw_sha256"] == sha256(document.raw_bytes).hexdigest()
    assert cash["primary_reconciliation"]["concept"] == cash["concept"]
    ownership = metrics["noncontrolling_ownership"]
    assert ownership["status"] == "reported_interests"
    assert ownership["period_end"] == cash["end"]
    assert ownership["observations"]["noncontrolling_interest_book_equity"]["value"] == "20"
    assert "debt_total" not in metrics
    assert facts == original


@pytest.mark.parametrize("ownership", ["", "20,21"])
def test_newer_cash_cannot_erase_unreconciled_historical_ownership(ownership: str) -> None:
    metrics = normalize_companyfacts(
        _lagging_cash_and_ownership_facts(),
        datetime(2024, 11, 5, tzinfo=UTC),
        primary_documents=(_newer_broad_cash_document(ownership=ownership),),
    )
    assert metrics["cash"]["end"] == "2024-09-30"
    ownership_review = metrics["noncontrolling_ownership"]
    assert ownership_review["status"] == "reported_interests"
    assert ownership_review["current_period_reconciled"] is False
    assert (
        ownership_review["observations"]["noncontrolling_interest_book_equity"]["end"]
        == "2024-06-30"
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"label": "Cash, cash equivalents and restricted cash"},
        {"context_cik": "0000000001"},
        {"unit_measure": "iso4217:EUR"},
        {"dimensioned_context": True},
        {"value": -1},
        {"end": "2025-09-30"},
        {"published_at": datetime(2024, 11, 6, tzinfo=UTC)},
    ],
)
def test_newer_primary_cash_still_requires_exact_source_presentation(
    kwargs: dict[str, Any],
) -> None:
    facts = _lagging_cash_and_ownership_facts()
    assert "cash" not in normalize_companyfacts(
        facts,
        datetime(2024, 11, 5, tzinfo=UTC),
        primary_documents=(_newer_broad_cash_document(**kwargs),),
    )


def test_primary_cash_does_not_replace_same_period_companyfacts_conflict() -> None:
    facts = _primary_cash_reconciliation_facts(value=42)
    facts["facts"]["us-gaap"]["CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"] = (
        facts["facts"]["us-gaap"].pop("Cash")
    )
    assert "cash" not in normalize_companyfacts(
        facts,
        datetime(2024, 11, 5, tzinfo=UTC),
        primary_documents=(_newer_broad_cash_document(),),
    )


def test_newer_primary_cash_rejects_conflicting_alias_rows_and_untrusted_origin() -> None:
    facts = _lagging_cash_and_ownership_facts()
    document = _newer_broad_cash_document(conflicting_value=42)
    assert "cash" not in normalize_companyfacts(
        facts, datetime(2024, 11, 5, tzinfo=UTC), primary_documents=(document,)
    )
    valid = _newer_broad_cash_document()
    untrusted = valid.model_copy(
        update={
            "provider_metadata": valid.provider_metadata
            | {"authenticated_origin": "https://example.com"}
        }
    )
    assert "cash" not in normalize_companyfacts(
        facts, datetime(2024, 11, 5, tzinfo=UTC), primary_documents=(untrusted,)
    )


def test_current_redeemable_zero_does_not_erase_unreconciled_nonredeemable_interests() -> None:
    document = _newer_broad_cash_document(ownership="")
    extra = (
        b'<ix:nonfraction name="us-gaap:RedeemableNoncontrollingInterestEquityFairValue" '
        b'contextRef="current" unitRef="usd">0</ix:nonfraction>'
    )
    document = document.model_copy(
        update={"raw_bytes": document.raw_bytes.replace(b"</body>", extra + b"</body>")}
    )
    metrics = normalize_companyfacts(
        _lagging_cash_and_ownership_facts(),
        datetime(2024, 11, 5, tzinfo=UTC),
        primary_documents=(document,),
    )
    assert metrics["noncontrolling_ownership"]["status"] == "reported_interests"
    assert metrics["noncontrolling_ownership"]["current_period_reconciled"] is False
    assert (
        metrics["noncontrolling_ownership"]["observations"][
            "redeemable_noncontrolling_interest_fair_value"
        ]["value"]
        == "0"
    )


def test_newer_cash_flows_through_existing_debt_reconciliation_and_append_only_persistence(
    session: Session,
) -> None:
    from copy import deepcopy
    from datetime import timedelta

    document = _newer_broad_cash_document(value=136)

    def row(label: str, concept: str, value: int) -> bytes:
        return (
            f'<tr><td>{label}</td><td><ix:nonfraction name="us-gaap:{concept}" '
            f'contextRef="current" unitRef="usd">{value}</ix:nonfraction></td></tr>'
        ).encode()

    body = document.raw_bytes.replace(b"<table>", b"<table>" + row("Assets", "Assets", 1000))
    body = body.replace(
        b"</table>",
        b"<tr><td>Liabilities</td></tr>"
        + row("Debt", "DebtCurrent", 250)
        + row("Accounts payable", "AccountsPayableCurrent", 150)
        + row("Total liabilities", "Liabilities", 400)
        + row(
            "Total equity",
            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            600,
        )
        + b"</table>",
    )
    document = document.model_copy(
        update={
            "raw_bytes": body,
            "provider_metadata": document.provider_metadata
            | {
                "header_accepted_at": document.published_at.isoformat(),
                "public_available_at": document.published_at.isoformat(),
            },
        }
    )
    facts = _lagging_cash_and_ownership_facts()
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    as_of = datetime(2024, 11, 5, tzinfo=UTC)
    original = persist_fundamentals(session, security, facts, as_of - timedelta(days=1))
    original_metrics = deepcopy(original.metrics)
    current = persist_fundamentals(
        session, security, facts, as_of, primary_filing_documents=(document,)
    )
    assert current.id != original.id
    assert original.metrics == original_metrics
    assert current.metrics["cash"]["value"] == "136"
    assert current.metrics["debt_total"]["value"] == "250"
    assert current.metrics["debt_total"]["end"] == "2024-09-30"
    assert current.metrics["noncontrolling_ownership"]["status"] == "reported_interests"
    assert (
        persist_fundamentals(
            session,
            security,
            facts,
            as_of + timedelta(minutes=1),
            primary_filing_documents=(document,),
        ).id
        == current.id
    )
