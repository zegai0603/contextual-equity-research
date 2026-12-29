"""Unchanged retained 10-Q originals whose own balance sheets prove total debt.

Synthetic byte mutations test the fail-closed boundaries only; see the fixture README.
"""

import gzip
import json
from datetime import datetime
from decimal import Decimal
from functools import cache
from hashlib import sha256
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.liabilities import _is_primary_borrowing_row
from quant_research.processing.companyfacts.normalization import normalize_companyfacts

FIXTURES = Path(__file__).parent / "fixtures/balance_sheet_debt"


@cache
def _originals(ticker: str) -> tuple[bytes, tuple[RawDocument, ...], datetime]:
    root = FIXTURES / ticker
    packet = json.loads((root / "packet.json").read_text())
    facts = gzip.decompress((root / "companyfacts.json.gz").read_bytes())
    assert sha256(facts).hexdigest() == packet["companyfacts_sha256"]
    raws = []
    for doc in packet["documents"]:
        body = gzip.decompress((root / f"{doc['provider_id']}.raw.gz").read_bytes())
        assert sha256(body).hexdigest() == doc["sha256"]
        raws.append(
            RawDocument(
                provider_id=doc["provider_id"],
                source_name="sec_edgar",
                source_type="sec",
                evidence_tier="tier_1_primary",
                canonical_url=doc["canonical_url"],
                title=doc["title"],
                content_type=doc["content_type"],
                raw_bytes=body,
                provider_metadata=doc["provider_metadata"],
                **{
                    key: datetime.fromisoformat(doc[key])
                    for key in ("published_at", "first_seen_at", "retrieved_at", "effective_at")
                },
            )
        )
    return facts, tuple(raws), datetime.fromisoformat(packet["cutoff"])


def _normalize(ticker: str, mutation: tuple[bytes, bytes] | None = None) -> dict:
    facts, raws, cutoff = _originals(ticker)
    if mutation is not None:
        assert all(raw.raw_bytes.count(mutation[0]) == 1 for raw in raws)
        raws = tuple(
            raw.model_copy(
                update={
                    "raw_bytes": raw.raw_bytes.replace(*mutation),
                    # A mutated body no longer carries its retained normalization proof.
                    "provider_metadata": {
                        key: value
                        for key, value in raw.provider_metadata.items()
                        if key != "_contextual_normalization_proof"
                    },
                }
            )
            for raw in raws
        )
    return normalize_companyfacts(json.loads(facts), cutoff, primary_documents=raws)


def _rows(debt: dict) -> dict[str, Decimal]:
    return {part["source_label"]: Decimal(part["value"]) for part in debt["components"].values()}


def test_apd_party_member_debt_rows_reproduce_the_note_carrying_total() -> None:
    metrics = _normalize("APD")
    debt = metrics["debt_total"]
    assert debt["debt_basis"] == "carrying"
    assert _rows(debt) == {
        "Short-term borrowings": Decimal("126.7E6"),
        "Current portion of long-term debt": Decimal("769.5E6"),
        "Long-term debt": Decimal("16585.1E6"),
        "Long-term debt – related party": Decimal("186.2E6"),
    }
    assert Decimal(debt["value"]) == Decimal("17667.5E6")
    # Independent: the debt note's carrying amount plus separate short-term borrowings.
    _, (raw,), _ = _originals("APD")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    note = next(
        fact
        for fact in soup.find_all("ix:nonfraction", attrs={"name": "us-gaap:LongTermDebt"})
        if fact.get_text(strip=True) == "17,540.8"
    )
    context = soup.find("xbrli:context", id=note["contextref"])
    assert context.find("xbrli:instant").get_text() == "2026-06-30"
    assert "CarryingReportedAmountFairValueDisclosureMember" in context.get_text()
    assert Decimal(debt["value"]) == Decimal("17540.8E6") + Decimal("126.7E6")
    receipt = metrics["primary_liability_statement_interpretation"]["subtotals"]
    assert [item["contract"] for item in receipt] == ["sec-liability-statement-member-rows.v1"]
    assert [row["label"] for row in receipt[0]["member_context_rows"]] == [
        "Long-term debt",
        "Long-term debt – related party",
    ]
    assert Decimal(debt["primary_reconciliation"]["total_liabilities"]) == Decimal("23849.2E6")
    ledger = metrics["current_capital_reconciliation"]
    assert ledger["component_status"]["debt_total"] == "supported"
    assert ledger["anchors"]["debt_total"]["value"] == debt["value"]


def test_tgt_shareholders_investment_heading_closes_the_liability_rows() -> None:
    debt = _normalize("TGT")["debt_total"]
    assert _rows(debt) == {
        "Current portion of long-term debt and other borrowings": Decimal("1136E6"),
        "Long-term debt and other borrowings": Decimal("14221E6"),
    }
    assert Decimal(debt["value"]) == Decimal("15357E6")
    rows = debt["primary_reconciliation"]["liability_rows"]
    assert not any("Stock" in row["concept"] or "Earnings" in row["concept"] for row in rows)
    assert sum(Decimal(row["value"]) for row in rows) == Decimal("43392E6")  # 21,180 + 22,212


def test_sphr_restricted_cash_caption_statement_is_located_by_its_identity() -> None:
    metrics = _normalize("SPHR")
    debt = metrics["debt_total"]
    assert _rows(debt) == {
        "Current portion of long-term debt, net": Decimal("58263000"),
        "Long-term debt, net": Decimal("722142000"),
    }
    assert debt["debt_basis"] == "carrying"  # MSGN carrying includes TDR future interest.
    rows = {row["label"]: row for row in debt["primary_reconciliation"]["liability_rows"]}
    assert rows["Related party payables, current"]["value"] == "4234000"
    assert sum(Decimal(row["value"]) for row in rows.values()) == Decimal("1808110000")
    # The maturity table's principal stays a separate observation, never the total.
    assert metrics["debt_long_term_total"]["value"] == "649382000"


def test_fun_unlabeled_long_term_debt_subtotal_classifies_its_instruments() -> None:
    metrics = _normalize("FUN")
    debt = metrics["debt_total"]
    assert _rows(debt) == {
        "Current maturities of long-term debt": Decimal("15038000"),
        "Long-term debt": Decimal("4971934000"),
    }
    assert Decimal(debt["value"]) == Decimal("4986972000")
    (receipt,) = metrics["primary_liability_statement_interpretation"]["subtotals"]
    (subtotal,) = receipt["unlabeled_subtotals"]
    assert subtotal["concept"] == "LongTermDebtNoncurrent" and subtotal["replaces_rows"]
    assert {row["concept"]: row["value"] for row in subtotal["rows"]} == {
        "LongTermLineOfCredit": "78428000",
        "OtherLongTermDebtNoncurrent": "1443727000",
        "LongTermNotesPayable": "3449779000",
    }


def _note_fact(ticker: str, concept: str) -> set[Decimal]:
    """Aggregate same-period note facts, read independently of the normalizer."""
    _, (raw,), _ = _originals(ticker)
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    end = (
        soup.find(
            "xbrli:context",
            id=soup.find("ix:nonfraction", attrs={"name": "us-gaap:Assets"})["contextref"],
        )
        .find("xbrli:instant")
        .get_text()
    )
    values = set()
    for fact in soup.find_all("ix:nonfraction", attrs={"name": f"us-gaap:{concept}"}):
        context = soup.find("xbrli:context", id=fact["contextref"])
        if (
            context.find("xbrli:segment") is None
            and context.find("xbrli:instant").get_text() == end
        ):
            scale = Decimal(10) ** int(fact.get("scale", "0"))
            values.add(Decimal(fact.get_text(strip=True).replace(",", "")) * scale)
    return values


def test_oxy_paginated_statement_without_total_liabilities_derives_its_total() -> None:
    debt = _normalize("OXY")["debt_total"]
    assert _rows(debt) == {
        "Current maturities of long-term debt": Decimal("203E6"),
        "Long-term debt, net": Decimal("13540E6"),
    }
    # Total assets 80,358 less total equity 42,381 (no liabilities line is presented).
    assert Decimal(debt["primary_reconciliation"]["total_liabilities"]) == Decimal("37977E6")
    assert _note_fact(
        "OXY", "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"
    ) == {Decimal(debt["value"])}


def test_mmsi_page_footer_table_does_not_break_the_statement_continuation() -> None:
    debt = _normalize("MMSI")["debt_total"]
    assert _rows(debt) == {"Long-term debt": Decimal("736258000")}
    assert _note_fact("MMSI", "LongTermDebt") == {Decimal(debt["value"])}


def test_dxcm_convertible_notes_tag_is_a_borrowing_row() -> None:
    # Before sec-companyfacts.v25 only the 52.3m finance lease row was counted.
    debt = _normalize("DXCM")["debt_total"]
    assert _rows(debt) == {
        "Long-term senior convertible notes": Decimal("1242.8E6"),
        "Finance lease obligations": Decimal("52.3E6"),
    }
    assert Decimal(debt["value"]) == Decimal("1295.1E6")


def test_sfl_note_current_principal_is_not_added_beside_the_issuer_current_caption() -> None:
    metrics = _normalize("SFL")
    # Rows: 575.539m short-term and current debt + 1,808.877m long-term; the note's
    # 575.539m current principal is the same claim and is never counted twice.
    assert metrics["debt_total"]["value"] == "2399403000"
    assert metrics["debt_total"]["concept"] == "DebtLongtermAndShorttermCombinedAmount"


def test_fdx_commercial_paper_inside_short_term_borrowings_is_held_not_doubled() -> None:
    metrics = _normalize("FDX")
    # 750m commercial paper (face) sits inside the 745m short-term borrowings row.
    assert metrics["debt_total"]["value"] == "24969000000"  # unchanged reported tag
    coverage = metrics["debt_balance_sheet_coverage"]
    assert coverage["status"] == "current_borrowing_reconciliation_required"
    assert [item["concept"] for item in coverage["observations"]] == ["CommercialPaper"]
    assert metrics["finance_lease_claim_coverage"]["status"] == "primary_reconciliation_required"


def test_pep_commercial_paper_is_not_added_again_and_held_without_exact_containment() -> None:
    metrics = _normalize("PEP")
    # sec-companyfacts.v24 added the 4,800m commercial paper beside the 9,223m short-term row.
    # Containment in that row is not proven exactly, so the total is held, never doubled.
    assert "debt_total" not in metrics
    coverage = metrics["debt_balance_sheet_coverage"]
    assert coverage["status"] == "current_borrowing_reconciliation_required"
    assert [(item["concept"], item["value"]) for item in coverage["observations"]] == [
        ("CommercialPaper", "4800000000")
    ]


def test_hri_note_current_principal_is_not_added_beside_the_current_debt_caption() -> None:
    metrics = _normalize("HRI")
    # v24 reported 7,944m: the 32m current caption row plus the note's 27m current principal.
    # Whether the 32m caption holds the 27m needs an explicit note proof, so it is held.
    assert "debt_total" not in metrics
    coverage = metrics["debt_balance_sheet_coverage"]
    assert coverage["status"] == "current_borrowing_reconciliation_required"
    assert [(item["concept"], item["value"]) for item in coverage["observations"]] == [
        ("LongTermDebtAndCapitalLeaseObligationsCurrent", "27000000")
    ]


@pytest.mark.parametrize(
    ("ticker", "reason", "observed"),
    [
        # Current + noncurrent subtotals omit 15,612.6m long-term debt under "Capitalization".
        ("NI", "liability_rows_do_not_crossfoot_to_source_total", []),
        # Long-term obligations are tagged; 165m securitization obligations are not.
        (
            "AVAH",
            "borrowing_rows_not_proven_complete",
            [("Securitization obligations", "165000000")],
        ),
        # Convertible notes are tagged; 4,056m of extension-tagged credit lines are not, and the
        # smaller reported combined total (4,056m) is contradicted, so it is dropped too.
        (
            "SMCI",
            "borrowing_rows_not_proven_complete",
            [
                ("Lines of credit and term loans, current", "2039774000"),
                ("Lines of credit and term loans, non-current", "2016374000"),
            ],
        ),
        # A negative borrowing component (-70.758m) cannot be part of a proven total.
        (
            "ESLT",
            "borrowing_rows_not_proven_complete",
            [("Less – Current maturities", "-70758000")],
        ),
    ],
)
def test_borrowing_rows_must_be_complete_before_a_total_is_written(
    ticker: str, reason: str, observed: list[tuple[str, str]]
) -> None:
    metrics = _normalize(ticker)
    assert "debt_total" not in metrics
    coverage = metrics["debt_balance_sheet_coverage"]
    assert (coverage["status"], coverage["reason"]) == ("primary_reconciliation_required", reason)
    rows = [
        (item["label"], item["value"])
        for item in coverage.get("observations", [])
        if "label" in item
    ]
    assert rows[: len(observed)] == observed


def test_agnc_zero_dash_borrowing_row_is_bounded_never_zero_debt() -> None:
    metrics = _normalize("AGNC")
    assert "debt_total" not in metrics
    assert metrics["debt_balance_sheet_coverage"]["status"] == "no_separately_presented_borrowings"
    # Repurchase agreements stay inside the worst-case liability bound.
    assert Decimal(metrics["debt_upper_bound"]["upper_bound"]) > Decimal("89E9")


@pytest.mark.parametrize(
    ("ticker", "mutation"),
    [
        # A party-member row that no longer crossfoots to total liabilities.
        ("APD", (b'id="f-280">186.2', b'id="f-280">186.3')),
        # Instruments that no longer sum to their unlabeled subtotal.
        ("FUN", (b'id="f-135">3,449,779', b'id="f-135">3,449,780')),
    ],
)
def test_unreconciled_statement_records_why_and_never_implies_zero_debt(
    ticker: str, mutation: tuple[bytes, bytes]
) -> None:
    metrics = _normalize(ticker, mutation)
    assert "debt_total" not in metrics
    assert "debt_upper_bound" not in metrics
    coverage = metrics["debt_balance_sheet_coverage"]
    assert coverage["status"] == "primary_reconciliation_required"
    assert coverage["reason"] == "liability_rows_do_not_crossfoot_to_source_total"


def test_standard_borrowing_tags_classify_rows_whatever_their_caption() -> None:
    assert _is_primary_borrowing_row("Notes", "LongTermNotesPayable")
    assert _is_primary_borrowing_row("Convertible notes, net", "ConvertibleLongTermNotesPayable")
    assert _is_primary_borrowing_row("Term debt", "OtherLongTermDebtNoncurrent")
    # A caption alone still never makes an issuer-defined amount a borrowing.
    assert not _is_primary_borrowing_row("Convertible notes, net", "issuer:ConvertibleNotes")
