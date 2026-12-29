"""Tagged senior-claim amounts come from the issuer's own inline XBRL at the balance-sheet date.

WGO's 10-Q 0001628280-26-045496 tags zero preferred outstanding and carries its 2030 convertible
notes only per instrument (DebtInstrumentAxis), which companyfacts drops. The synthetic bodies
below are adverse and positive controls, not issuer disclosures.
"""

import gzip
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.tagged_claims import statement_class_values, tagged_senior_claims
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.sec_obligation_resolution import resolve_cash_obligations
from quant_research.services.tagged_claim_resolution import (
    current_tagged_claims,
    tagged_dismissal_reason,
)
from tests.test_cash_capex_preparation_category import originals, scope  # noqa: F401

WGO_10Q = Path(__file__).parent / "fixtures/wgo_capex_category/0001628280-26-045496.gz"
_HEAD = (
    '<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" '
    'xmlns:xbrli="http://www.xbrl.org/2003/instance" '
    'xmlns:xbrldi="http://xbrl.org/2006/xbrldi" '
    'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
    'xmlns:us-gaap="http://fasb.org/us-gaap/2025" xmlns:abc="http://abc.example/2026"><body>'
    '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
)


def _context(context_id, instant, member=None, cik="0000000123"):
    segment = (
        "<xbrli:segment><xbrldi:explicitMember "
        f'dimension="us-gaap:{member[0]}">{member[1]}</xbrldi:explicitMember></xbrli:segment>'
        if member
        else ""
    )
    return (
        f'<xbrli:context id="{context_id}"><xbrli:entity><xbrli:identifier '
        f'scheme="http://www.sec.gov/CIK">{cik}</xbrli:identifier>{segment}</xbrli:entity>'
        f"<xbrli:period><xbrli:instant>{instant}</xbrli:instant></xbrli:period></xbrli:context>"
    )


def _fact(name, context_id, value, scale="6"):
    return (
        f'<ix:nonFraction name="{name}" contextRef="{context_id}" unitRef="usd" '
        f'decimals="-5" scale="{scale}">{value}</ix:nonFraction>'
    )


def _soup(*parts):
    return BeautifulSoup(_HEAD + "".join(parts) + "</body></html>", "lxml")


def test_wgo_tags_zero_preferred_and_its_convertible_notes_per_instrument():
    soup = BeautifulSoup(gzip.decompress(WGO_10Q.read_bytes()), "lxml")
    result = tagged_senior_claims(soup, "107687", "2026-05-30")
    families = result["families"]
    assert families["preferred"]["status"] == "tagged_zero"
    assert families["preferred"]["facts"] == [
        {
            "concept": "us-gaap:PreferredStockValueOutstanding",
            "values": ["0"],
            "aggregate": True,
        }
    ]
    assert families["convertible_debt"]["status"] == "tagged_amount"
    assert families["convertible_debt"]["amount"] == "350000000.0"
    assert families["convertible_debt"]["instruments"] == [
        {
            "member": "wgo:ConvertibleSeniorNotesDue2030Member",
            "values": {"DebtInstrumentCarryingAmount": ["350000000.0"]},
        }
    ]
    for family in (
        "temporary_equity",
        "contingent_consideration_liability",
        "contingent_consideration_asset",
        "noncontrolling",
        "tra_liability",
    ):
        assert families[family]["status"] == "untagged"


def test_only_issuer_facts_at_the_balance_sheet_date_count():
    soup = _soup(
        _context("now", "2026-06-30"),
        _context("prior", "2025-12-31"),
        _context("other", "2026-06-30", cik="0000000999"),
        _fact("us-gaap:PreferredStockValue", "now", "0"),
        _fact("us-gaap:PreferredStockValue", "prior", "75.0"),
        _fact("us-gaap:PreferredStockValue", "other", "40.0"),
    )
    families = tagged_senior_claims(soup, "123", "2026-06-30")["families"]
    assert families["preferred"] == {
        "status": "tagged_zero",
        "amount": "0",
        "facts": [{"concept": "us-gaap:PreferredStockValue", "values": ["0"], "aggregate": True}],
    }


def test_parts_add_up_and_the_larger_total_wins():
    soup = _soup(
        _context("now", "2026-06-30"),
        _fact("us-gaap:BusinessCombinationContingentConsiderationLiabilityCurrent", "now", "4.0"),
        _fact(
            "us-gaap:BusinessCombinationContingentConsiderationLiabilityNoncurrent", "now", "7.5"
        ),
        _fact("us-gaap:BusinessCombinationContingentConsiderationAsset", "now", "32.0"),
    )
    families = tagged_senior_claims(soup, "123", "2026-06-30")["families"]
    assert families["contingent_consideration_liability"]["status"] == "tagged_amount"
    assert families["contingent_consideration_liability"]["amount"] == "11500000.0"
    # A receivable owed to the issuer is its own family, never a claim on it.
    assert families["contingent_consideration_asset"]["amount"] == "32000000.0"


def test_extension_and_series_facts_are_classified_but_per_share_terms_are_not():
    soup = _soup(
        _context("now", "2026-06-30"),
        _context("seriesb", "2026-06-30", ("StatementClassOfStockAxis", "abc:SeriesBMember")),
        _fact("abc:RedeemableConvertiblePreferredStockCarryingAmount", "now", "102.0"),
        _fact("us-gaap:PreferredStockValue", "seriesb", "100.0"),
        _fact("abc:DeferredConsiderationPayable", "now", "37.5"),
        _fact("abc:EarnoutReceivable", "now", "32.0"),
        _fact("abc:TaxReceivableAgreementLiability", "now", "61.0"),
        _fact("abc:PreferredStockLiquidationPreferencePerShare", "now", "1000", scale="0"),
    )
    families = tagged_senior_claims(soup, "123", "2026-06-30")["families"]
    assert families["temporary_equity"]["amount"] == "102000000.0"
    assert families["preferred"]["status"] == "tagged_amount"
    assert families["preferred"]["amount"] == "100000000.0"
    assert families["preferred"]["facts"] == [
        {"concept": "us-gaap:PreferredStockValue", "values": ["100000000.0"], "aggregate": False}
    ]
    assert families["contingent_consideration_liability"]["amount"] == "37500000.0"
    assert families["contingent_consideration_asset"]["amount"] == "32000000.0"
    assert families["tra_liability"]["amount"] == "61000000.0"


def test_a_debt_member_without_convertible_in_its_name_is_not_a_convertible():
    soup = _soup(
        _context("term", "2026-06-30", ("DebtInstrumentAxis", "abc:TermLoanMember")),
        _context("conv", "2026-06-30", ("DebtInstrumentAxis", "abc:ConvertibleNotesDue2029Member")),
        _fact("us-gaap:DebtInstrumentCarryingAmount", "term", "450.0"),
        _fact("us-gaap:DebtInstrumentFaceAmount", "conv", "300.0"),
        _fact("us-gaap:DebtInstrumentCarryingAmount", "conv", "295.0"),
    )
    convertible = tagged_senior_claims(soup, "123", "2026-06-30")["families"]["convertible_debt"]
    assert convertible["amount"] == "300000000.0"
    assert [item["member"] for item in convertible["instruments"]] == [
        "abc:ConvertibleNotesDue2029Member"
    ]


def test_the_normalizer_records_tags_from_the_balance_sheet_filing(originals):  # noqa: F811
    _, raw, fresh = originals
    tags = fresh["tagged_senior_claims"]
    periodic = next(item for item in raw if item.provider_id == fresh["cash"]["accession"])
    assert tags["accession"] == periodic.provider_id == "0001628280-26-045496"
    assert tags["period_end"] == fresh["cash"]["end"] == "2026-05-30"
    assert tags["primary_reconciliation"]["raw_sha256"] == sha256(periodic.raw_bytes).hexdigest()
    assert tags["families"]["preferred"]["status"] == "tagged_zero"


def test_wgo_screen_reads_its_own_tags_and_adds_no_deduction(originals):  # noqa: F811
    security, fundamental, documents, cutoff, _ = scope(originals)
    screen, required = claims_coverage_screen(security, fundamental, cutoff, documents)
    assert required is False
    assert screen["tagged_senior_claims"]["accession"] == screen["latest_periodic_accession"]
    # Convertible notes are debt already; no tagged family adds a senior claim.
    assert screen["obligation_resolution"]["status"] == "clear"
    assert screen["obligation_resolution"]["obligations"] == []


def _tags(**statuses):
    families = {
        family: {"status": "untagged", "amount": "0", "facts": []}
        for family in (
            "preferred",
            "temporary_equity",
            "contingent_consideration_liability",
            "contingent_consideration_asset",
            "convertible_debt",
            "noncontrolling",
            "tra_liability",
        )
    }
    for family, (status, amount) in statuses.items():
        families[family] = {"status": status, "amount": amount, "facts": [{"concept": family}]}
    return {
        "contract": "sec-tagged-senior-claims.v1",
        "issuer_cik": "0000000123",
        "period_end": "2026-06-30",
        "currency": "USD",
        "accession": "0000000123-26-000001",
        "families": families,
    }


@pytest.mark.parametrize(
    ("term", "tags", "reason"),
    [
        (
            "preferred stock",
            _tags(preferred=("tagged_zero", "0")),
            "tagged_zero_preferred_outstanding",
        ),
        (
            "preferred shares",
            _tags(preferred=("tagged_zero", "0"), temporary_equity=("tagged_amount", "74")),
            "tagged_preferred_deducted",
        ),
        ("preferred stock", _tags(), None),
        (
            "earnout",
            _tags(contingent_consideration_liability=("tagged_zero", "0")),
            "tagged_contingent_consideration_deducted",
        ),
        # A tagged receivable with no tagged payable is an earnout owed to the issuer.
        (
            "earn-out",
            _tags(contingent_consideration_asset=("tagged_amount", "32")),
            "tagged_contingent_consideration_receivable",
        ),
        (
            "earnout",
            _tags(
                contingent_consideration_asset=("tagged_amount", "32"),
                contingent_consideration_liability=("tagged_amount", "4"),
            ),
            "tagged_contingent_consideration_deducted",
        ),
        ("earnout", _tags(contingent_consideration_asset=("tagged_zero", "0")), None),
        # Deferred consideration is a fixed payable, not contingent consideration.
        (
            "deferred consideration",
            _tags(contingent_consideration_liability=("tagged_amount", "5")),
            None,
        ),
        (
            "tax receivable agreement",
            _tags(tra_liability=("tagged_amount", "61")),
            "tagged_tra_liability_deducted",
        ),
        ("convertible", _tags(convertible_debt=("tagged_amount", "350")), None),
        ("merger agreement", _tags(preferred=("tagged_zero", "0")), None),
    ],
)
def test_tags_dismiss_only_the_family_they_answer(term, tags, reason):
    assert tagged_dismissal_reason(term, tags) == reason


def test_tagged_amounts_are_deducted_even_without_a_text_hit():
    periodic = SimpleNamespace(
        id="periodic", sha256="body", canonical_url="https://www.sec.gov/Archives/x.htm"
    )
    tags = _tags(
        preferred=("tagged_amount", "100000000"),
        temporary_equity=("tagged_amount", "74000000"),
        contingent_consideration_liability=("tagged_amount", "11500000"),
        contingent_consideration_asset=("tagged_amount", "32000000"),
        noncontrolling=("tagged_amount", "271000000"),
    )
    result = resolve_cash_obligations(
        {
            "coverage_status": "complete",
            "issuer_cik": "0000000123",
            "matching_claim_documents": [],
            "periodic_document_id": "periodic",
            "tagged_senior_claims": tags,
        },
        {"periodic": periodic},
        date(2026, 6, 30),
        currency="USD",
    )
    assert result["status"] == "bounded"
    # Preferred and mezzanine equity count once; receivables and NCI never become claims here.
    assert [(item["kind"], item["upper_bound"]) for item in result["obligations"]] == [
        ("tagged_preferred", "100000000"),
        ("tagged_contingent_consideration", "11500000"),
    ]
    assert Decimal(result["upper_bound"]) == 111_500_000
    assert "untagged_claim_haircut" not in result
    assert current_tagged_claims({"tagged_senior_claims": tags}, tags["accession"], "123") == tags
    assert current_tagged_claims({"tagged_senior_claims": tags}, "other-accession", "123") is None


def test_a_class_tagged_mezzanine_row_is_read_only_when_it_is_the_one_displayed_value():
    name = "us-gaap:TemporaryEquityCarryingAmountAttributableToParent"
    member = ("StatementClassOfStockAxis", "us-gaap:RedeemablePreferredStockMember")
    contexts = (
        _context("pref", "2026-06-30", member),
        _context("prior", "2025-12-31", member),
        _context("segment", "2026-06-30", ("StatementBusinessSegmentsAxis", "abc:RetailMember")),
    )
    row = _fact(name, "pref", "74") + _fact(name, "prior", "99")
    soup = _soup(*contexts, f"<table>{row}</table>")
    assert statement_class_values(soup.find("table"), name, "2026-06-30", "123") == {
        Decimal("74000000")
    }
    other_axis = _soup(*contexts, f"<table>{_fact(name, 'segment', '74')}</table>")
    assert statement_class_values(other_axis.find("table"), name, "2026-06-30", "123") == set()
    two_values = _soup(
        *contexts,
        _context("series", "2026-06-30", ("StatementClassOfStockAxis", "abc:SeriesCMember")),
        f"<table>{row}{_fact(name, 'series', '10')}</table>",
    )
    assert statement_class_values(two_values.find("table"), name, "2026-06-30", "123") == set()
