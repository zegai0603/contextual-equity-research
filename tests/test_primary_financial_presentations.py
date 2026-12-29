"""Regressions from issuer filings retrieved on 2026-09-09; fixtures retain source hashes."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.normalization import (
    normalize_companyfacts,
    primary_financial_reconciliation_accessions,
)

FIXTURES = Path(__file__).parent / "fixtures" / "primary_financial_presentations"
CUTOFF = datetime(2026, 9, 9, 9, tzinfo=UTC)


def _facts(ticker: str) -> dict:
    return json.loads((FIXTURES / f"{ticker}-companyfacts.json").read_text())


def _documents(ticker: str) -> tuple[RawDocument, ...]:
    docs = []
    for path in sorted(FIXTURES.glob(f"{ticker}-000*.json")):
        data = json.loads(path.read_text())
        data.pop("fixture_source_sha256")
        data["raw_bytes"] = data.pop("raw_text").encode()
        docs.append(RawDocument.model_validate(data))
    return tuple(docs)


def test_bbwi_cash_interest_alias_bridge_requires_equivalent_primary_presentation() -> None:
    facts, docs = _facts("BBWI"), _documents("BBWI")
    assert "interest_paid_ltm" not in normalize_companyfacts(facts, CUTOFF)
    result = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    assert result["debt_total"]["value"] == "3632000000"
    assert result["debt_total"]["debt_basis"] == "principal"
    assert result["debt_total"]["primary_reconciliation"]["principal_less_carrying"] == "18000000"
    interest = result["interest_paid_ltm"]
    assert interest["value"] == "247000000"  # 263 + 127 - 143 million, same cash measure.
    assert (
        interest["components"]["annual"]["primary_reconciliation"]["source_concept"]
        == "InterestPaid"
    )
    assert primary_financial_reconciliation_accessions(facts, CUTOFF) >= {
        "0000701985-26-000008",
        "0000701985-26-000029",
    }


@pytest.mark.parametrize(
    "replacement",
    [
        (b"Cash paid for interest was", b"Cash paid for interest net of capitalized interest was"),
        (b"iso4217:USD", b"iso4217:EUR"),
        (b">0000701985<", b">0000837465<"),
    ],
)
def test_interest_alias_proof_rejects_changed_meaning_unit_or_issuer(
    replacement: tuple[bytes, bytes],
) -> None:
    docs = tuple(
        d.model_copy(update={"raw_bytes": d.raw_bytes.replace(*replacement)})
        for d in _documents("BBWI")
    )
    assert "interest_paid_ltm" not in normalize_companyfacts(
        _facts("BBWI"), CUTOFF, primary_documents=docs
    )


def test_upbd_debt_includes_separate_notes_and_customer_funding_is_not_distributable() -> None:
    result = normalize_companyfacts(_facts("UPBD"), CUTOFF, primary_documents=_documents("UPBD"))
    debt = result["debt_total"]
    assert debt["value"] == "1438438000"  # contractual principal: 988.438 + 450 million.
    assert debt["debt_basis"] == "principal"
    assert debt["primary_reconciliation"]["total_carrying_debt"] == "1423575000"
    assert debt["primary_reconciliation"]["principal_less_carrying"] == "14863000"
    assert debt["primary_reconciliation"]["source_reported_subtotal"]["value"] == "988438000"
    assert result["customer_cash_advance_funding_ltm"]["value"] == "72257000"
    assert result["customer_cash_advance_funding_coverage"]["status"] == "supported"
    assert (
        result["customer_cash_advance_funding_ltm"]["components"]["annual"][
            "primary_reconciliation"
        ]["cash_flow_classification"]
        == "investing"
    )


def test_missing_funding_annual_is_processing_gap_and_cannot_look_complete() -> None:
    docs = tuple(d for d in _documents("UPBD") if d.provider_metadata["form"] == "10-Q")
    result = normalize_companyfacts(_facts("UPBD"), CUTOFF, primary_documents=docs)
    assert "customer_cash_advance_funding_ltm" not in result
    assert result["customer_cash_advance_funding_coverage"]["status"] == "partial"
    assert (
        "customer_cash_advance_funding_period_reconciliation_required"
        in result["cash_flow_quality"]["reasons"]
    )


def test_payo_liability_bound_is_explicit_and_does_not_invent_zero_debt() -> None:
    result = normalize_companyfacts(_facts("PAYO"), CUTOFF, primary_documents=_documents("PAYO"))
    assert "debt_total" not in result
    bound = result["debt_upper_bound"]
    assert bound["upper_bound"] == "8905000"  # 7.720m deferred consideration + 1.185m Other.
    assert len(bound["unclassified_liabilities"]) == 3
    assert bound["primary_reconciliation"]["accession"] == "0001104659-26-091988"


def test_payo_separate_developed_software_is_capex_and_operating_advances_are_not_repeated():
    from bs4 import BeautifulSoup

    docs = _documents("PAYO")
    result = normalize_companyfacts(_facts("PAYO"), CUTOFF, primary_documents=docs)
    software = result["capital_expenditure_software_development_ltm"]
    assert software["value"] == "65604000"  # 60.855 + 34.742 - 29.993 million.
    assert software["components"]["annual"]["concept"] == "PaymentsToDevelopSoftware"
    assert result["capital_expenditure_ltm"]["value"] == "106290000"
    assert set(result["capital_expenditure_ltm"]["components"]) == {
        "capital_expenditure_ppe",
        "capital_expenditure_software_development",
    }
    assert "customer_cash_advance_funding_ltm" not in result
    assert "customer_cash_advance_funding_coverage" not in result
    for doc in docs:
        soup = BeautifulSoup(doc.raw_bytes, "html.parser")
        table = next(
            t for t in soup.find_all("table") if "Capital advance extended" in t.get_text()
        )
        text = " ".join(table.stripped_strings).lower()
        # Both funding legs are within OCF, before the investing subtotal/section.
        assert text.index("capital advance extended") < text.index("cash flows from investing")
        assert text.index("capital advance collected") < text.index("cash flows from investing")


def test_caly_finance_lease_claims_are_added_once_and_operating_leases_are_excluded():
    from decimal import Decimal

    from quant_research.db.models import CapitalStructureSnapshot, FundamentalSnapshot
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.services.fundamentals import (
        CAPITAL_STRUCTURE_CALCULATION_VERSION,
        capital_inputs_are_compatible,
    )

    facts, docs = _facts("CALY"), _documents("CALY")
    incomplete = normalize_companyfacts(facts, CUTOFF)
    assert incomplete["debt_total"]["value"] == "50800000"
    assert incomplete["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"
    assert "0000837465-26-000022" in primary_financial_reconciliation_accessions(facts, CUTOFF)
    capital = CapitalStructureSnapshot(
        debt=Decimal("50800000"),
        cash=Decimal(incomplete["cash"]["value"]),
        calculation_version=CAPITAL_STRUCTURE_CALCULATION_VERSION,
    )
    assert not capital_inputs_are_compatible(
        capital,
        FundamentalSnapshot(
            metrics=incomplete, calculation_version=COMPANYFACTS_CALCULATION_VERSION
        ),
    )
    complete = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    debt = complete["debt_total"]
    assert (
        debt["value"] == "73800000"
    )  # 43.1 ABL + 7.7 other borrowings + 1.7 + 21.3 finance leases.
    assert debt["components"]["finance_lease"]["value"] == "23000000"
    assert complete["finance_lease_claim_coverage"]["status"] == "added_to_debt"
    assert (
        debt["primary_reconciliation"]["rows"]["current"]["balance_sheet_location"]
        == "Other current liabilities"
    )
    # An explicitly lease-inclusive source total is sufficient and must not add leases again.
    facts["facts"]["us-gaap"]["DebtAndCapitalLeaseObligations"] = {
        "units": {
            "USD": [
                {
                    **facts["facts"]["us-gaap"]["FinanceLeaseLiability"]["units"]["USD"][-1],
                    "val": 73800000,
                }
            ]
        }
    }
    inclusive = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    assert inclusive["debt_total"]["value"] == "73800000"
    assert inclusive["finance_lease_claim_coverage"]["status"] == "included_in_debt"


@pytest.mark.parametrize("change", ["issuer", "stale", "location", "partial"])
def test_known_current_finance_leases_need_current_nonoverlap_source_proof(change):
    facts, docs = _facts("CALY"), _documents("CALY")
    if change == "partial":
        del facts["facts"]["us-gaap"]["FinanceLeaseLiabilityNoncurrent"]
    else:
        before, after = {
            "issuer": (b">0000837465<", b">0000701985<"),
            "stale": (b"2026-06-30", b"2026-03-31"),
            "location": (b"Other current liabilities", b"Current debt"),
        }[change]
        docs = tuple(
            doc.model_copy(update={"raw_bytes": doc.raw_bytes.replace(before, after)})
            for doc in docs
        )
    result = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    assert result["debt_total"]["value"] == "50800000"
    assert result["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


def test_operating_leases_and_historical_finance_leases_do_not_add_current_claims():
    facts = _facts("CALY")
    for concept in (
        "FinanceLeaseLiability",
        "FinanceLeaseLiabilityCurrent",
        "FinanceLeaseLiabilityNoncurrent",
    ):
        facts["facts"]["us-gaap"][concept]["units"]["USD"] = [
            fact
            for fact in facts["facts"]["us-gaap"][concept]["units"]["USD"]
            if fact["end"] != "2026-06-30"
        ]
    result = normalize_companyfacts(facts, CUTOFF)
    assert result["debt_total"]["value"] == "50800000"
    assert "finance_lease_claim_coverage" not in result


@pytest.mark.parametrize(
    ("ticker", "debt", "coverage"),
    [
        ("MGM", "6281098000", "added_to_debt"),
        ("DINO", "2952000000", "included_in_debt"),
        ("CPB", "7010000000", "included_in_debt"),
        ("WMT", "57243000000", "included_in_debt"),
        ("WLDN", "69282000", "included_in_debt"),
    ],
)
def test_equivalent_source_liability_presentations_clear_known_lease_coverage(
    ticker, debt, coverage
):
    facts, docs = _facts(ticker), _documents(ticker)
    assert docs[0].provider_id in primary_financial_reconciliation_accessions(facts, CUTOFF)
    result = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    assert result["debt_total"]["value"] == debt
    assert result["finance_lease_claim_coverage"]["status"] == coverage


def test_mgm_interest_is_not_principal_and_dino_other_financing_is_not_omitted():
    mgm = normalize_companyfacts(_facts("MGM"), CUTOFF, primary_documents=_documents("MGM"))
    borrowings = mgm["debt_total"]["components"]["borrowings"]
    assert borrowings["value"] == "6068442000"
    assert borrowings["debt_basis"] == "carrying"
    assert "InterestPayableCurrent" not in borrowings["components"]  # Separate 72.345m accrual.
    assert mgm["debt_total"]["components"]["finance_lease"]["value"] == "212656000"
    dino = normalize_companyfacts(_facts("DINO"), CUTOFF, primary_documents=_documents("DINO"))
    components = dino["debt_total"]["components"]
    assert components["dino:PreciousMetalFinancingCurrent"]["value"] == "95000000"
    assert components["FinanceLeaseLiabilityCurrent"]["value"] == "14000000"
    assert components["FinanceLeaseLiabilityNoncurrent"]["value"] == "71000000"
    proof = dino["debt_total"]["primary_reconciliation"]["reconciled_note_components"]
    financing = next(p for p in proof if p["concept"] == "dino:PreciousMetalFinancingCurrent")
    assert financing["parent_value"] == "1020000000"
    assert "in exchange for cash" in financing["financing_source_text"]


def test_current_noncontrolling_ownership_is_evidence_not_a_book_value_debt_deduction():
    facts, docs = _facts("MGM"), _documents("MGM")
    result = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    ownership = result["noncontrolling_ownership"]
    assert ownership["status"] == "reported_interests"
    assert ownership["issuer_cik"] == "0000789570"
    assert ownership["period_end"] == "2026-06-30"
    observations = ownership["observations"]
    assert observations["noncontrolling_interest_book_equity"]["value"] == "853879000"
    assert observations["redeemable_noncontrolling_interest_book_equity"]["value"] == "8404000"
    assert all(row["accession"] == "0000789570-26-000076" for row in observations.values())
    assert result["debt_total"]["value"] == "6281098000"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("zero", "explicit_zero_observations"),
        ("deficit", "reported_interests"),
        ("stale", "historical_interests"),
        ("future", "historical_interests"),
        ("currency", None),
        ("duration", None),
    ],
)
def test_ownership_uses_only_actual_current_instant_usd_observations(change, expected):
    facts = _facts("MGM")
    for name in ("MinorityInterest", "RedeemableNoncontrollingInterestEquityCarryingAmount"):
        item = facts["facts"]["us-gaap"][name]
        if change == "currency":
            item["units"] = {"EUR": item["units"]["USD"]}
            continue
        for row in item["units"]["USD"]:
            if row["end"] != "2026-06-30":
                continue
            if change in {"zero", "deficit"}:
                row["val"] = 0 if change == "zero" else -10
            elif change == "stale":
                row["end"] = "2025-12-31"
            elif change == "future":
                row["filed"] = "2026-09-10"
            elif change == "duration":
                row["start"] = "2026-01-01"
    ownership = normalize_companyfacts(facts, CUTOFF).get("noncontrolling_ownership")
    if expected == "historical_interests":
        from quant_research.db.models import FundamentalSnapshot
        from quant_research.services.fundamentals import has_reported_noncontrolling_interests

        assert ownership["status"] == "reported_interests"
        assert ownership["current_period_reconciled"] is False
        assert (
            ownership["reason"] == "historical_interests_require_current_ownership_reconciliation"
        )
        assert all(
            row["end"] < ownership["period_end"] and row["filed"] <= CUTOFF.date().isoformat()
            for row in ownership["observations"].values()
        )
        # Missing current proof cannot erase known outside ownership or clear
        # the shared automatic-underwriting guard. Future facts remain excluded.
        assert has_reported_noncontrolling_interests(
            FundamentalSnapshot(metrics={"noncontrolling_ownership": ownership})
        )
    elif expected is None:
        assert ownership is None
    else:
        assert ownership["status"] == expected


def test_future_ownership_observations_cannot_displace_known_current_source():
    facts = _facts("MGM")
    for name in ("MinorityInterest", "RedeemableNoncontrollingInterestEquityCarryingAmount"):
        rows = facts["facts"]["us-gaap"][name]["units"]["USD"]
        rows.append(dict(rows[-1], end="2026-09-30", filed="2026-11-01", val=999999))
    result = normalize_companyfacts(facts, CUTOFF)
    assert (
        result["noncontrolling_ownership"]["observations"]["noncontrolling_interest_book_equity"][
            "value"
        ]
        == "853879000"
    )


def test_financing_children_are_not_added_when_selected_borrowing_parent_includes_them():
    # Alternate presentation: the issuer classifies the whole reconciled current
    # note parent as borrowing. Its 14m lease and 95m financing children are inside it.
    docs = tuple(
        d.model_copy(
            update={"raw_bytes": d.raw_bytes.replace(b"Accrued liabilities", b"Short-term debt")}
        )
        for d in _documents("DINO")
    )
    result = normalize_companyfacts(_facts("DINO"), CUTOFF, primary_documents=docs)
    debt = result["debt_total"]
    assert debt["value"] == "3863000000"  # 2,772 + 1,020 parent + 71 separate leases.
    assert "dino:PreciousMetalFinancingCurrent" not in debt["components"]
    assert result["finance_lease_claim_coverage"]["status"] == "included_in_debt"


@pytest.mark.parametrize("change", ["issuer", "period", "currency", "equity", "note_total"])
def test_equivalent_source_proof_still_requires_exact_context_and_crossfoot(change):
    from bs4 import BeautifulSoup

    ticker = "DINO" if change == "note_total" else "WMT"
    docs = _documents(ticker)
    soup = BeautifulSoup(docs[0].raw_bytes, "html.parser")
    if change in {"equity", "note_total"}:
        concept = (
            "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"
            if change == "equity"
            else "dino:PreciousMetalFinancingCurrent"
        )
        for item in soup.find_all(attrs={"name": concept}):
            item.clear()
            item.append("1")
        raw = str(soup).encode()
    else:
        before, after = {
            "issuer": (b">0000104169<", b">0000000001<"),
            "period": (b"2026-07-31", b"2026-04-30"),
            "currency": (b"iso4217:USD", b"iso4217:EUR"),
        }[change]
        raw = docs[0].raw_bytes.replace(before, after)
    result = normalize_companyfacts(
        _facts(ticker), CUTOFF, primary_documents=(docs[0].model_copy(update={"raw_bytes": raw}),)
    )
    assert result["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


def test_caly_uses_continuing_cash_flow_and_does_not_mix_consolidated_interest() -> None:
    def observations(annual: int, current: int, prior: int) -> list[dict]:
        return [
            {
                "val": annual,
                "start": "2025-01-01",
                "end": "2025-12-31",
                "filed": "2026-02-27",
                "form": "10-K",
                "fp": "FY",
                "accn": "0000837465-26-000010",
            },
            {
                "val": current,
                "start": "2026-01-01",
                "end": "2026-06-30",
                "filed": "2026-08-04",
                "form": "10-Q",
                "fp": "Q2",
                "accn": "0000837465-26-000022",
            },
            {
                "val": prior,
                "start": "2025-01-01",
                "end": "2025-06-30",
                "filed": "2026-08-04",
                "form": "10-Q",
                "fp": "Q2",
                "accn": "0000837465-26-000022",
            },
        ]

    facts = {
        "facts": {
            "us-gaap": {
                concept: {"units": {"USD": observations(*values)}}
                for concept, values in {
                    "NetCashProvidedByUsedInOperatingActivities": (334000000, 80500000, 41700000),
                    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations": (
                        219700000,
                        80500000,
                        -18300000,
                    ),
                    "InterestPaidNet": (200100000, 8900000, 91900000),
                }.items()
            }
        }
    }
    result = normalize_companyfacts(facts, CUTOFF)
    assert result["operating_cash_flow_ltm"]["value"] == "318500000"
    assert "interest_paid_ltm" not in result
    assert result["interest_paid_consolidated_ltm"]["value"] == "117100000"
    assert (
        result["cash_flow_scope"]["interest_status"]
        == "continuing_interest_reconciliation_required"
    )


def test_required_annual_primary_is_reachable_without_changing_coverage_window() -> None:
    from quant_research.adapters.sec import issuer_filing_manifest

    annual, quarter = _documents("BBWI")
    submissions = {
        "cik": "701985",
        "filings": {
            "recent": {
                "accessionNumber": [quarter.provider_id, annual.provider_id],
                "form": ["10-Q", "10-K"],
                "acceptanceDateTime": [
                    quarter.published_at.isoformat(),
                    annual.published_at.isoformat(),
                ],
                "primaryDocument": [
                    str(d.canonical_url).rsplit("/", 1)[-1] for d in (quarter, annual)
                ],
            }
        },
    }
    manifest = issuer_filing_manifest(
        submissions,
        "701985",
        CUTOFF,
        required_accessions=frozenset(
            primary_financial_reconciliation_accessions(_facts("BBWI"), CUTOFF)
        ),
    )
    assert manifest.metadata_complete
    assert {f.accession for f in manifest.filings} == {annual.provider_id, quarter.provider_id}
    assert {f.accession for f in manifest.clock_candidates} == {
        annual.provider_id,
        quarter.provider_id,
    }
    assert manifest.latest_periodic_accession == quarter.provider_id
    assert manifest.window_start == quarter.published_at
    historical = issuer_filing_manifest(
        submissions,
        "701985",
        annual.published_at,
        required_accessions=frozenset({annual.provider_id, quarter.provider_id}),
    )
    assert {f.accession for f in historical.filings} == {annual.provider_id}


def test_balance_reconciliation_cannot_certify_a_mismatched_issuer_or_broken_total() -> None:
    upbd = tuple(
        d.model_copy(
            update={
                "provider_metadata": d.provider_metadata | {"issuer_cik": "0000000001"},
            }
        )
        for d in _documents("UPBD")
    )
    result = normalize_companyfacts(_facts("UPBD"), CUTOFF, primary_documents=upbd)
    assert result["debt_total"]["concept"] == "DebtAndCapitalLeaseObligations"
    assert "customer_cash_advance_funding_ltm" not in result
    payo = tuple(
        d.model_copy(
            update={
                "raw_bytes": d.raw_bytes.replace(b"8,111,416", b"8,111,417"),
            }
        )
        for d in _documents("PAYO")
    )
    result = normalize_companyfacts(_facts("PAYO"), CUTOFF, primary_documents=payo)
    assert "debt_upper_bound" not in result
    assert "debt_total" not in result


def test_primary_financial_reconciliation_never_uses_a_future_filing() -> None:
    future = tuple(
        d.model_copy(update={"published_at": datetime(2026, 10, 1, tzinfo=UTC)})
        for d in _documents("BBWI")
    )
    assert "interest_paid_ltm" not in normalize_companyfacts(
        _facts("BBWI"), CUTOFF, primary_documents=future
    )


def test_explicit_zero_customer_funding_clears_period_coverage() -> None:
    from bs4 import BeautifulSoup

    documents = []
    for raw in _documents("UPBD"):
        soup = BeautifulSoup(raw.raw_bytes, "html.parser")
        for tag in soup.find_all("ix:nonfraction"):
            if tag.get_text(strip=True) == "42,559":
                tag.string = "—"
                tag["format"] = "ixt:fixed-zero"
        documents.append(raw.model_copy(update={"raw_bytes": str(soup).encode()}))
    metrics = normalize_companyfacts(_facts("UPBD"), CUTOFF, primary_documents=tuple(documents))
    assert metrics["customer_cash_advance_funding_ltm"]["value"] == "29698000"
    assert metrics["customer_cash_advance_funding_coverage"]["status"] == "supported"


@pytest.mark.parametrize(
    ("ticker", "expected", "status"),
    [
        ("DCI", "608300000", None),
        ("VRSK", "4475600000", "included_in_debt"),
        ("AMZN", "155315000000", "included_in_debt"),
        ("ORCL", "137242000000", "added_to_debt"),
        ("GOOGL", "102754000000", "added_to_debt"),
        ("PPG", "7143000000", "included_in_debt"),
        ("COTY", "3047800000", "included_in_debt"),
    ],
)
def test_equivalent_current_debt_and_lease_source_presentations_clear(
    ticker: str, expected: str, status: str | None
) -> None:
    from decimal import Decimal

    facts, docs = _facts(ticker), _documents(ticker)
    result = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    assert Decimal(result["debt_total"]["value"]) == Decimal(expected)
    assert result.get("finance_lease_claim_coverage", {}).get("status") == status
    assert docs[0].provider_id in primary_financial_reconciliation_accessions(facts, CUTOFF)
    assert result["debt_total"]["debt_basis"] in {
        "carrying",
        "reported_borrowings_plus_finance_lease_liability",
    }


def test_dci_generic_combined_debt_tag_is_noncurrent_not_whole_debt() -> None:
    from decimal import Decimal

    result = normalize_companyfacts(_facts("DCI"), CUTOFF)
    assert result["debt_noncurrent"]["concept"] == "LongTermDebtAndCapitalLeaseObligations"
    assert Decimal(result["debt_total"]["value"]) == Decimal("608300000")
    assert set(result["debt_total"]["components"]) == {
        "debt_noncurrent",
        "debt_long_term_current",
        "debt_short_term",
    }


@pytest.mark.parametrize("ticker", ["VRSK", "ORCL", "GOOGL", "PPG", "COTY", "AMZN"])
@pytest.mark.parametrize("change", ["issuer", "unit", "period"])
def test_equivalent_note_proof_requires_current_issuer_usd_context(
    ticker: str, change: str
) -> None:
    from bs4 import BeautifulSoup

    facts, doc = _facts(ticker), _documents(ticker)[0]
    soup = BeautifulSoup(doc.raw_bytes, "html.parser")
    for tag in soup.find_all(
        {"issuer": "xbrli:identifier", "unit": "xbrli:measure", "period": "xbrli:instant"}[change]
    ):
        if change == "unit" and tag.get_text() != "iso4217:USD":
            continue
        tag.string = {"issuer": "0000000001", "unit": "iso4217:EUR", "period": "2030-01-01"}[change]
    result = normalize_companyfacts(
        facts, CUTOFF, primary_documents=(doc.model_copy(update={"raw_bytes": str(soup).encode()}),)
    )
    assert result["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


def test_current_note_principal_cannot_disappear_when_leases_are_resolved() -> None:
    from bs4 import BeautifulSoup

    facts, doc = _facts("GOOGL"), _documents("GOOGL")[0]
    soup = BeautifulSoup(doc.raw_bytes, "html.parser")
    for row in soup.find_all("tr"):
        if "Less: current portion of long-term notes" in row.get_text():
            row.decompose()
    result = normalize_companyfacts(
        facts, CUTOFF, primary_documents=(doc.model_copy(update={"raw_bytes": str(soup).encode()}),)
    )
    assert result["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"
    assert (
        result["debt_balance_sheet_coverage"]["status"]
        == "current_borrowing_reconciliation_required"
    )


@pytest.mark.parametrize(
    ("ticker", "old", "new"),
    [
        ("PPG", b"Excludes finance lease obligations", b"Includes finance lease obligations"),
        ("ORCL", b"other non-current liabilities, respectively", b"debt, respectively"),
    ],
)
def test_source_nonoverlap_meaning_cannot_be_replaced_by_matching_amounts(
    ticker: str, old: bytes, new: bytes
) -> None:
    doc = _documents(ticker)[0]
    assert old in doc.raw_bytes
    result = normalize_companyfacts(
        _facts(ticker),
        CUTOFF,
        primary_documents=(doc.model_copy(update={"raw_bytes": doc.raw_bytes.replace(old, new)}),),
    )
    assert result["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


@pytest.mark.parametrize(
    ("ticker", "concept", "old", "new"),
    [
        ("COTY", "us-gaap:DeferredFinanceCostsNet", "40.4", "40.5"),
        ("VRSK", "us-gaap:DeferredFinanceCostsNoncurrentNet", "1.7", "1.6"),
    ],
)
def test_note_inclusion_requires_exact_financing_cost_crossfoot(
    ticker: str, concept: str, old: str, new: str
) -> None:
    from bs4 import BeautifulSoup

    facts, doc = _facts(ticker), _documents(ticker)[0]
    soup = BeautifulSoup(doc.raw_bytes, "html.parser")
    changed = False
    for tag in soup.find_all("ix:nonfraction", attrs={"name": concept}):
        if tag.get_text(strip=True) == old:
            tag.string = new
            changed = True
    assert changed
    result = normalize_companyfacts(
        facts, CUTOFF, primary_documents=(doc.model_copy(update={"raw_bytes": str(soup).encode()}),)
    )
    assert result["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


def test_known_financing_obligations_require_source_nonoverlap() -> None:
    from bs4 import BeautifulSoup

    facts, doc = _facts("AMZN"), _documents("AMZN")[0]
    soup = BeautifulSoup(doc.raw_bytes, "html.parser")
    changed = False
    for paragraph in soup.find_all(["p", "div"]):
        text = paragraph.get_text()
        if len(text) < 1500 and "Excluding interest" in text and "financing obligations" in text:
            for node in list(paragraph.find_all(string=True)):
                if "Accrued expenses and other" in node:
                    node.replace_with(
                        str(node).replace("Accrued expenses and other", "Unclassified obligations")
                    )
                    changed = True
    assert changed
    result = normalize_companyfacts(
        facts, CUTOFF, primary_documents=(doc.model_copy(update={"raw_bytes": str(soup).encode()}),)
    )
    assert result["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


def test_debt_net_of_issuance_costs_is_principal_carrying_row_not_a_cost_claim() -> None:
    from quant_research.processing.companyfacts.liabilities import _is_primary_borrowing_row

    assert _is_primary_borrowing_row(
        "Current maturities of long-term debt - net of debt issuance costs", "LongTermDebtCurrent"
    )
    assert not _is_primary_borrowing_row(
        "Syndicated revolving credit facility debt issuance costs",
        "DeferredFinanceCostsNoncurrentNet",
    )


def test_nonrecurring_receipt_is_counted_once_with_accrual_and_cash_proof() -> None:
    facts, docs = _facts("M"), _documents("M")
    result = normalize_companyfacts(facts, CUTOFF, primary_documents=docs + docs)
    receipt = result["nonrecurring_operating_cash_receipts_ltm"]
    assert receipt["value"] == "328000000"
    assert (receipt["start"], receipt["end"]) == ("2025-05-04", "2026-05-02")
    assert receipt["currency"] == "USD"
    assert receipt["cash_status"] == "cash"
    assert receipt["tax_treatment"] == "reported_cash_taxes_retained_no_assumed_reversal"
    assert result["operating_cash_flow_ltm"]["value"] == "1786000000"
    assert result["cash_flow_quality"]["status"] == "supported"
    assert len(receipt["components"]) == 1
    component = next(iter(receipt["components"].values()))
    assert component["start"] == "2026-02-01"
    assert component["annual_unpaid_receivable_proof"]["unpaid_at"] == "2026-01-31"
    assert component["annual_unpaid_receivable_proof"]["unpaid_value"] == "328000000"
    assert component["primary_reconciliation"]["cash_flow_classification"] == "operating"


@pytest.mark.parametrize("quarter,year", [("first", 2026), ("first", 2027), ("fourth", 2026)])
def test_receipt_cash_timing_wording_keeps_period_and_accrual_proof(
    quarter: str, year: int
) -> None:
    wording = f"cash received in the {quarter} quarter of {year} from the settlement".encode()
    docs = tuple(
        d.model_copy(
            update={
                "raw_bytes": d.raw_bytes.replace(
                    b"cash received from the settlement",
                    wording,
                )
            }
        )
        for d in _documents("M")
    )
    result = normalize_companyfacts(_facts("M"), CUTOFF, primary_documents=docs + docs)
    if year == 2026 and quarter == "first":
        assert result["nonrecurring_operating_cash_receipts_ltm"]["value"] == "328000000"
        assert len(result["nonrecurring_operating_cash_receipts_ltm"]["components"]) == 1
    else:
        assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "partial"
        assert "nonrecurring_operating_cash_receipts_ltm" not in result


@pytest.mark.parametrize("ticker", ["BBWI", "CRI", "GAP", "M"])
def test_current_primary_receipts_cannot_silently_pass_as_recurring(ticker: str) -> None:
    from quant_research.processing.companyfacts.operating_receipts import (
        _primary_nonrecurring_operating_receipts,
    )
    from quant_research.processing.reverse_cash_flows import nonrecurring_operating_receipt_metric

    # Exact paragraphs from retained September25 issuer bodies, with original
    # body hashes. Text alone establishes an observation, not an inferred amount.
    fixtures = json.loads((FIXTURES.parent / "nonrecurring_receipt_disclosures.json").read_text())
    fixture = next(item for item in fixtures if item["ticker"] == ticker)
    payload = fixture["raw"].copy()
    payload["raw_bytes"] = payload.pop("raw_text").encode()
    raw = RawDocument.model_validate(payload)
    metrics = {"operating_cash_flow_ltm": fixture["operating_cash_flow_ltm"]}
    cutoff = datetime(2026, 9, 25, 14, tzinfo=UTC)
    _primary_nonrecurring_operating_receipts({"cik": fixture["cik"]}, metrics, cutoff, (raw, raw))
    coverage = metrics["nonrecurring_operating_cash_receipts_coverage"]
    assert coverage["status"] == "partial"
    assert "nonrecurring_operating_cash_receipts_ltm" not in metrics
    texts = [item["source_text"] for item in coverage["observations"]]
    assert len(texts) == len(set(texts))
    with pytest.raises(ValueError, match="complete source reconciliation"):
        nonrecurring_operating_receipt_metric(metrics, cutoff)

    # An unrelated issuer or future-publication body is not current evidence.
    for changed in (
        raw.model_copy(update={"provider_metadata": raw.provider_metadata | {"issuer_cik": "1"}}),
        raw.model_copy(update={"published_at": datetime(2026, 9, 26, tzinfo=UTC)}),
    ):
        empty = {"operating_cash_flow_ltm": fixture["operating_cash_flow_ltm"]}
        _primary_nonrecurring_operating_receipts({"cik": fixture["cik"]}, empty, cutoff, (changed,))
        assert "nonrecurring_operating_cash_receipts_coverage" not in empty


@pytest.mark.parametrize(
    "disclosure",
    [
        "The Company expects to receive $100 million of tariff refunds next quarter.",
        "The Company submitted $100 million of tariff refund claims, all still receivable.",
        "The Company recognized a $100 million litigation gain, all unpaid at period end.",
        "The Company has not received $100 million in tariff refunds.",
        "$100 million of tariff refunds have not yet been received.",
        "The Company expects $100 million of tariff receipts next quarter.",
        "No tariff refunds of $100 million were received.",
        "The Company expects $100.5 million of tariff refunds to be received next quarter.",
        "We have not received tariff refunds, but received $100 million from customers.",
        "Tariff refunds of $100 million have yet to be received.",
    ],
)
def test_uncashed_claims_do_not_create_receipt_adjustments(disclosure: str) -> None:
    from quant_research.processing.companyfacts.operating_receipts import (
        _primary_nonrecurring_operating_receipts,
    )
    from quant_research.processing.inline_xbrl import authenticated_primary_document

    raw = next(d for d in _documents("M") if d.provider_metadata["form"] == "10-Q")
    metrics = normalize_companyfacts(_facts("M"), CUTOFF)
    raw = raw.model_copy(update={"raw_bytes": f"<html><p>{disclosure}</p></html>".encode()})
    assert authenticated_primary_document(raw, _facts("M"), accession=raw.provider_id, form="10-Q")
    _primary_nonrecurring_operating_receipts(_facts("M"), metrics, CUTOFF, (raw,))
    assert not any(key.startswith("nonrecurring_operating_cash_receipts") for key in metrics)


@pytest.mark.parametrize("separator", [";", "but", "and"])
def test_mixed_negated_and_actual_receipts_preserve_actual_cash_warning(separator: str) -> None:
    from quant_research.processing.companyfacts.operating_receipts import (
        _primary_nonrecurring_operating_receipts,
    )
    from quant_research.processing.inline_xbrl import authenticated_primary_document

    raw = next(d for d in _documents("M") if d.provider_metadata["form"] == "10-Q")
    text = (
        "The Company has not received $100 million of tariff refunds "
        f"{separator} received $20 million of tariff refunds during the current quarter."
    )
    raw = raw.model_copy(update={"raw_bytes": f"<html><p>{text}</p></html>".encode()})
    assert authenticated_primary_document(raw, _facts("M"), accession=raw.provider_id, form="10-Q")
    metrics = normalize_companyfacts(_facts("M"), CUTOFF)
    _primary_nonrecurring_operating_receipts(_facts("M"), metrics, CUTOFF, (raw,))
    assert metrics["nonrecurring_operating_cash_receipts_coverage"]["status"] == "partial"
    assert "nonrecurring_operating_cash_receipts_ltm" not in metrics


def test_completed_cash_receipt_noun_is_an_observation_not_an_assumed_adjustment() -> None:
    from quant_research.processing.companyfacts.operating_receipts import (
        _primary_nonrecurring_operating_receipts,
    )

    raw = next(d for d in _documents("M") if d.provider_metadata["form"] == "10-Q")
    raw = raw.model_copy(
        update={"raw_bytes": b"<p>Cash receipts from tariff refunds totaled $100 million.</p>"}
    )
    metrics = normalize_companyfacts(_facts("M"), CUTOFF)
    _primary_nonrecurring_operating_receipts(_facts("M"), metrics, CUTOFF, (raw,))
    assert metrics["nonrecurring_operating_cash_receipts_coverage"]["status"] == "partial"
    assert "nonrecurring_operating_cash_receipts_ltm" not in metrics


def test_reported_cash_receipt_requires_annual_unpaid_proof() -> None:
    current = tuple(d for d in _documents("M") if d.provider_metadata["form"] == "10-Q")
    result = normalize_companyfacts(_facts("M"), CUTOFF, primary_documents=current)
    assert "nonrecurring_operating_cash_receipts_ltm" not in result
    assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "partial"
    assert result["cash_flow_quality"]["status"] == "normalization_required"


@pytest.mark.parametrize("documents", ["none", "annual_only"])
def test_income_gain_without_reported_cash_is_not_an_invented_receipt_or_gate(
    documents: str,
) -> None:
    docs = tuple(
        d
        for d in _documents("M")
        if documents == "annual_only" and d.provider_metadata["form"] == "10-K"
    )
    result = normalize_companyfacts(_facts("M"), CUTOFF, primary_documents=docs)
    assert not any(key.startswith("nonrecurring_operating_cash_receipts") for key in result)
    assert result["cash_flow_quality"]["status"] == "supported"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"iso4217:USD", b"iso4217:EUR"),
        (b">0000794367<", b">0000000001<"),
        (b"January 31, 2026", b"January 31, 2025"),
        (b"In January 2026", b"In January 2027"),
        (
            b"credit card interchange fee litigation matters",
            b"unrelated employment fee litigation matters",
        ),
    ],
)
def test_receipt_proof_rejects_wrong_annual_unit_issuer_date_or_event(
    old: bytes, new: bytes
) -> None:
    docs = _documents("M")
    annual = next(d for d in docs if d.provider_metadata["form"] == "10-K")
    assert old in annual.raw_bytes
    changed = tuple(
        d.model_copy(update={"raw_bytes": d.raw_bytes.replace(old, new)}) if d is annual else d
        for d in docs
    )
    result = normalize_companyfacts(_facts("M"), CUTOFF, primary_documents=changed)
    assert "nonrecurring_operating_cash_receipts_ltm" not in result
    assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "partial"


def test_all_positive_cash_receipts_need_proof_before_aggregate_is_supported() -> None:
    docs = _documents("M")
    extra = (
        b"<p>The net cash provided by operating activities in the current year was driven by "
        b"$100 million cash received from the settlement agreements to resolve unrelated "
        b"employment litigation matters.</p>"
    )
    changed = tuple(
        d.model_copy(update={"raw_bytes": d.raw_bytes.replace(b"</body>", extra + b"</body>")})
        if d.provider_metadata["form"] == "10-Q"
        else d
        for d in docs
    )
    result = normalize_companyfacts(_facts("M"), CUTOFF, primary_documents=changed)
    assert "nonrecurring_operating_cash_receipts_ltm" not in result
    assert result["nonrecurring_operating_cash_receipts_coverage"]["status"] == "partial"


def test_positive_settlement_gain_makes_receipt_source_acquisition_reachable() -> None:
    facts = _facts("M")
    # Broad debt is otherwise present, so the optional positive gain is what
    # requires the annual accrual and current collection source documents.
    facts["facts"]["us-gaap"]["DebtAndCapitalLeaseObligations"] = facts["facts"]["us-gaap"][
        "LongTermDebtAndCapitalLeaseObligations"
    ]
    assert primary_financial_reconciliation_accessions(facts, CUTOFF) >= {
        "0001628280-26-021721",
        "0001628280-26-040820",
    }


def test_current_mixed_lease_parent_preserves_dated_finance_claim_review() -> None:
    result = normalize_companyfacts(_facts("M"), CUTOFF, primary_documents=_documents("M"))
    review = result["current_financing_claim_review"]
    assert review["status"] == "current_lease_split_unreconciled"
    assert review["period_end"] == "2026-05-02"
    assert review["current_mixed_lease_liabilities"][0]["value"] == "2677000000"
    historical = review["historical_finance_lease_observations"]
    assert historical["total"]["value"] == "13000000"
    assert historical["total"]["end"] == "2026-01-31"
    assert historical["current"]["value"] == "2000000"
    assert historical["noncurrent"]["value"] == "11000000"
    assert review["treatment"] == "historical_finance_lease_amounts_are_not_current_claim_estimates"
    assert result["debt_total"]["value"] == "2432000000"
    assert "finance_lease_claim_coverage" not in result


@pytest.mark.parametrize("missing", ["annual_source", "current_source", "historical_fact"])
def test_historical_lease_absence_alone_creates_no_current_claim_review(missing: str) -> None:
    facts, docs = _facts("M"), _documents("M")
    if missing == "historical_fact":
        del facts["facts"]["us-gaap"]["FinanceLeaseLiabilityNoncurrent"]
    else:
        form = "10-K" if missing == "annual_source" else "10-Q"
        docs = tuple(d for d in docs if d.provider_metadata["form"] != form)
    result = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    assert "current_financing_claim_review" not in result


@pytest.mark.parametrize(
    ("form", "old", "new"),
    [
        ("10-K", b"iso4217:USD", b"iso4217:EUR"),
        ("10-K", b">0000794367<", b">0000000001<"),
        ("10-K", b">2026-01-31<", b">2025-01-31<"),
        ("10-K", b">2,761<", b">2,760<"),
        ("10-Q", b"iso4217:USD", b"iso4217:EUR"),
        ("10-Q", b">0000794367<", b">0000000001<"),
        ("10-Q", b">2026-05-02<", b">2025-05-02<"),
        ("10-Q", b"m:NoncurrentLeaseLiability", b"m:UnrelatedNoncurrentLiability"),
    ],
)
def test_mixed_lease_review_requires_current_parent_and_authenticated_crossfoot(
    form: str, old: bytes, new: bytes
) -> None:
    docs = _documents("M")
    target = next(d for d in docs if d.provider_metadata["form"] == form)
    assert old in target.raw_bytes
    changed = tuple(
        d.model_copy(update={"raw_bytes": d.raw_bytes.replace(old, new)}) if d is target else d
        for d in docs
    )
    result = normalize_companyfacts(_facts("M"), CUTOFF, primary_documents=changed)
    assert "current_financing_claim_review" not in result


def test_current_operating_lease_decomposition_can_clear_historical_mixed_claim_review() -> None:
    proof = (
        b"<table><tr><td>Long-Term Lease Liabilities</td><td>"
        b'<ix:nonfraction contextref="c-4" name="us-gaap:OperatingLeaseLiabilityNoncurrent" '
        b'unitref="usd" scale="6">2,677</ix:nonfraction></td></tr></table>'
    )
    docs = tuple(
        d.model_copy(update={"raw_bytes": d.raw_bytes.replace(b"</body>", proof + b"</body>")})
        if d.provider_metadata["form"] == "10-Q"
        else d
        for d in _documents("M")
    )
    result = normalize_companyfacts(_facts("M"), CUTOFF, primary_documents=docs)
    assert "current_financing_claim_review" not in result
    assert result["debt_total"]["value"] == "2432000000"


def test_positive_annual_finance_observation_makes_both_primary_sources_reachable() -> None:
    facts = _facts("M")
    del facts["facts"]["us-gaap"]["GainLossRelatedToLitigationSettlement"]
    facts["facts"]["us-gaap"]["DebtAndCapitalLeaseObligations"] = facts["facts"]["us-gaap"][
        "LongTermDebtAndCapitalLeaseObligations"
    ]
    assert primary_financial_reconciliation_accessions(facts, CUTOFF) >= {
        "0001628280-26-021721",
        "0001628280-26-040820",
    }
