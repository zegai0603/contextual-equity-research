"""Current issuer regressions: cash/claims retain exact source and period semantics."""

import json
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from quant_research.clock import utc_now
from quant_research.db.models import FundamentalSnapshot
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.normalization import (
    normalize_companyfacts,
    primary_financial_reconciliation_accessions,
)
from quant_research.services.event_underwriting import _event_flow_inputs
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.sec_evidence_resolution import resolve_issuer_reported_total_capex
from tests.trade_ready_support import _fixture_store

FIXTURES = Path(__file__).parent / "fixtures"
CUTOFF = datetime(2026, 9, 26, tzinfo=UTC)


def _source(ticker):
    payload = json.loads((FIXTURES / "pipeline-financial-presentations.json").read_text())[ticker]
    docs = []
    for data in payload["docs"]:
        data.pop("fixture_source_sha256")
        data["raw_bytes"] = data.pop("raw_text").encode()
        docs.append(RawDocument.model_validate(data))
    return payload["facts"], tuple(docs)


def test_current_jbi_lease_debt_locations_prove_inclusion_exactly_once():
    facts, docs = _source("JBI")
    result = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    assert Decimal(result["debt_total"]["value"]) == Decimal("545000000")
    coverage = result["finance_lease_claim_coverage"]
    assert coverage["status"] == "included_in_debt"
    assert (
        coverage["primary_reconciliation"]["rows"]["noncurrent"]["balance_sheet_location"]
        == "Long-term debt, net"
    )
    damaged = tuple(
        d.model_copy(
            update={
                "raw_bytes": d.raw_bytes.replace(
                    b"Long-term debt</", b"Other long-term liabilities</"
                )
            }
        )
        for d in docs
    )
    failed = normalize_companyfacts(facts, CUTOFF, primary_documents=damaged)
    assert failed["finance_lease_claim_coverage"]["status"] != "included_in_debt"


def test_dxc_cash_software_alias_requires_both_equivalent_primary_presentations():
    facts, docs = _source("DXC")
    required = primary_financial_reconciliation_accessions(facts, CUTOFF)
    assert {"0001688568-26-000022", "0001688568-26-000069"} <= required
    result = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    assert result["capital_expenditure_software_ltm"]["value"] == "223000000"
    assert result["capital_expenditure_ltm"]["value"] == "550000000"
    assert (
        result["capital_expenditure_software_ltm"]["components"]["annual"][
            "primary_reconciliation"
        ]["source_concept"]
        == "PaymentsToAcquireSoftware"
    )
    for document_set in [
        tuple(d for d in docs if d.provider_metadata["form"] == "10-Q"),
        tuple(
            d.model_copy(
                update={
                    "raw_bytes": d.raw_bytes.replace(
                        b"Software purchased and developed", b"Software acquired only"
                    )
                }
            )
            for d in docs
        ),
    ]:
        failed = normalize_companyfacts(facts, CUTOFF, primary_documents=document_set)
        assert "capital_expenditure_software_ltm" not in failed


@pytest.mark.parametrize("damage", [None, "equity", "currency", "issuer"])
def test_dci_historical_nci_requires_exact_current_parent_equity_identity(damage):
    facts, docs = _source("DCI")
    if damage:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(docs[0].raw_bytes, "html.parser")
        if damage == "equity":
            for tag in soup.find_all(
                "ix:nonfraction", attrs={"name": "us-gaap:StockholdersEquity"}
            ):
                tag.string = "1"
            content = str(soup).encode()
        else:
            old, new = {
                "currency": (b"iso4217:USD", b"iso4217:EUR"),
                "issuer": (b"0000029644", b"0000000001"),
            }[damage]
            content = docs[0].raw_bytes.replace(old, new)
        docs = (docs[0].model_copy(update={"raw_bytes": content}),)
    ownership = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)[
        "noncontrolling_ownership"
    ]
    assert ownership["status"] == (
        "reported_interests" if damage else "current_parent_equity_reconciled"
    )
    assert ownership["observations"]["noncontrolling_interest_book_equity"]["end"] == "2020-07-31"


@pytest.mark.parametrize("extra", [False, True])
def test_cars_developed_technology_cash_rows_reproduce_capex_without_assumed_zero(extra):
    payload = json.loads((FIXTURES / "cars-capex-proof.json").read_text())
    text = payload["text"]
    if extra:
        text = text.replace(
            "Net cash used", "Purchases of intangible assets | 1 | 1\nNet cash used"
        )
    proof = resolve_issuer_reported_total_capex(
        text=text,
        document_id="current-cars-primary",
        accession="0001193125-26-337949",
        form="10-Q",
        issuer_cik="0001683606",
        expected_issuer_cik="0001683606",
        cutoff=CUTOFF.date(),
        capex_payload=payload["capex_payload"],
    )
    if extra:
        assert proof is None
    else:
        assert proof["selected_ltm_value"] == "24192000"
        assert len(proof["component_rows"]) == 2


def test_event_accepts_full_annual_period_and_rejects_short_or_mixed_period():
    from tests.test_event_underwriting import _companyfacts

    metrics = normalize_companyfacts(_companyfacts(), CUTOFF)
    metrics = {k: v for k, v in metrics.items() if not k.endswith("_ltm")}
    metrics["cash"]["end"] = metrics["operating_cash_flow"]["end"]
    result = _event_flow_inputs(FundamentalSnapshot(metrics=metrics), CUTOFF)
    assert result[0] == Decimal("300000000")
    assert result[6] == date(2025, 12, 31)
    assert "operating_cash_flow" in result[7]
    bad = deepcopy(metrics)
    bad["revenue"]["start"] = "2025-02-01"
    with pytest.raises(ResearchReadinessError, match="mixed_period"):
        _event_flow_inputs(FundamentalSnapshot(metrics=bad), CUTOFF)
    bad = deepcopy(metrics)
    for item in bad.values():
        if isinstance(item, dict) and item.get("start"):
            item["start"] = "2025-10-01"
    with pytest.raises(ResearchReadinessError, match="requires_full_year"):
        _event_flow_inputs(FundamentalSnapshot(metrics=bad), CUTOFF)


def test_annual_capex_proof_requires_full_year_and_exact_source_amount():
    payload = {
        "value": "67400000",
        "unit": "USD",
        "start": "2025-08-01",
        "end": "2026-07-31",
        "accession": "0000029644-26-000085",
        "components": {
            "capital_expenditure_ppe": {
                "value": "67400000",
                "unit": "USD",
                "start": "2025-08-01",
                "end": "2026-07-31",
                "accession": "0000029644-26-000085",
                "form": "10-K",
            }
        },
    }

    def resolve(p):
        return resolve_issuer_reported_total_capex(
            text="Capital expenditures | 67.4 | 65.0",
            document_id="annual-primary",
            accession="0000029644-26-000085",
            form="10-K",
            issuer_cik="0000029644",
            expected_issuer_cik="0000029644",
            cutoff=CUTOFF.date(),
            capex_payload=p,
        )

    assert resolve(payload)["calculation"] == "reported_full_fiscal_year"
    payload["start"] = "2026-01-01"
    assert resolve(payload) is None


@pytest.mark.parametrize("damage", [None, "currency", "period"])
def test_annual_claim_resolution_uses_cash_flow_currency_and_period(session, damage):
    from sqlalchemy import select

    from quant_research.services.sec_obligation_resolution import candidate_claims_resolution
    from tests.test_paper_underwriting_resolution import _candidate

    candidate, _ = _candidate(session)
    expected = candidate_claims_resolution(session, candidate)
    fundamental = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == candidate.security_id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    # Same sourced financial observations, represented as their annual sibling keys.
    fundamental.metrics = {
        k.removesuffix("_ltm"): deepcopy(v) for k, v in fundamental.metrics.items()
    }
    operating = fundamental.metrics["operating_cash_flow"]
    if damage == "currency":
        operating["unit"] = "currency"
        operating["currency"] = "EUR"
    elif damage == "period":
        operating["end"] = "unavailable"
    if damage:
        with pytest.raises(ValueError, match="does not reproduce"):
            candidate_claims_resolution(session, candidate)
    else:
        actual = candidate_claims_resolution(session, candidate)
        assert actual == expected
        assert actual["period_end"] == "2026-06-30"
        assert fundamental.period_end == date(2026, 7, 23)
        assert actual["upper_bound"] == "15000000"


@pytest.mark.parametrize("damage", [None, "selected_scalar", "scalar_and_copied_proof"])
async def test_annual_event_reaches_underwritten_writer_with_actual_metric_lineage(session, damage):
    from sqlalchemy import select

    from quant_research.db.models import Security
    from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
    from tests.test_event_underwriting import _candidate, _event_text, _fundamentals

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    _fundamentals(session, security, annual=True)
    f = session.scalar(
        select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
    )
    successor = FundamentalSnapshot(
        security_id=security.id,
        as_of=utc_now(),
        period_end=f.period_end,
        fiscal_period=f.fiscal_period,
        calculation_version=f.calculation_version,
        source_document_ids=f.source_document_ids,
        metrics={k: deepcopy(v) for k, v in f.metrics.items() if not k.endswith("_ltm")},
    )
    if damage:
        successor.metrics["operating_cash_flow"]["value"] = "390000000"
        if damage == "scalar_and_copied_proof":
            period = successor.metrics["capital_expenditure"]["coverage"]["periods"]["annual"]
            period["value"] = "390000000"
            period["operating_cash_row"]["value"] = "390000000"
            period["operating_cash_row"]["cash_value"] = "390000000"
    session.add(successor)
    session.flush()
    day = security.market_data_as_of.strftime("%B %-d, %Y")
    candidate = await _candidate(
        session, "annual-event", _event_text("capital_allocation", day, day)
    )
    if damage:
        with pytest.raises(
            ResearchReadinessError, match="economic_capex_original_source_unreconciled"
        ):
            lineage_aware_research_assumptions(
                session, candidate, security, object_store=_fixture_store(session)
            )
        return
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["valuation_role"] == "underwritten_target"
    scenario = assumptions["valuation_contract"]["scenario"]
    bridges = json.loads(scenario["source_assumption_snapshot"]["cash_flow_bridges"])
    assert assumptions["sensitivities"]["cash_flow_keys"] == [
        "operating_cash_flow",
        "capital_expenditure",
        "interest_paid",
        "stock_based_compensation",
    ]
    assert bridges[0]["starting_metric"]["value"] == "300000000"
    assert Decimal(scenario["selected_cash_flow"]["value"]) == Decimal("238000000")
    assert assumptions["sensitivities"]["base_after_tax_interest_addback"] == "8000000.00"
    source = json.loads(scenario["source_assumption_snapshot"]["economic_capex_source"])
    capex = json.loads(source["selected_metric"]["source"]["location"])
    assert (capex["value"], capex["start"], capex["end"]) == (
        "50000000",
        "2025-07-01",
        "2026-06-30",
    )
    period = capex["coverage"]["periods"]["annual"]
    assert set(capex["coverage"]["periods"]) == {"annual"}
    assert (period["value"], period["start"], period["end"], period["accession"]) == (
        "300000000",
        capex["start"],
        capex["end"],
        capex["accession"],
    )
    assert period["operating_cash_row"]["value"] == "300000000"
    assert period["operating_cash_row"]["context_id"] == "annual"
    assert period["primary_reconciliation"]["raw_sha256"]
    assert {part["form"] for part in capex["components"].values()} == {"10-K"}
    assert all(
        (part["start"], part["end"], part["accession"])
        == (capex["start"], capex["end"], capex["accession"])
        for part in capex["components"].values()
    )
    assert len(source["source_metrics"]) == 3
    assert all(
        metric["period_type"] == "annual" and metric["source"]["document"] == capex["accession"]
        for metric in source["source_metrics"]
    )


def test_annual_receipt_still_requires_exact_cashflow_period():
    from quant_research.processing.reverse_cash_flows import nonrecurring_operating_receipt_metric
    from tests.test_nonrecurring_operating_receipts import receipt_metrics

    metrics = receipt_metrics()
    metrics["operating_cash_flow"] = metrics.pop("operating_cash_flow_ltm")
    assert nonrecurring_operating_receipt_metric(metrics, CUTOFF).value == Decimal("328000000")
    metrics["operating_cash_flow"]["start"] = "2025-01-01"
    with pytest.raises(ValueError, match="same-period"):
        nonrecurring_operating_receipt_metric(metrics, CUTOFF)


@pytest.mark.parametrize("damage", [None, "label", "row", "currency", "issuer"])
def test_hsic_positioned_statements_require_caption_row_and_xbrl_context(damage):
    facts, docs = _source("HSIC")
    if damage:
        before, after = {
            "label": (b"Cash and cash equivalents", b"Cash and restricted balances"),
            "row": (b"top:240.8px", b"top:260.8px"),
            "currency": (b"iso4217:USD", b"iso4217:EUR"),
            "issuer": (b"0001000228", b"0000000001"),
        }[damage]
        docs = tuple(
            d.model_copy(update={"raw_bytes": d.raw_bytes.replace(before, after)}) for d in docs
        )
    result = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    if damage:
        assert result.get("cash", {}).get("end") != "2026-06-27"
    else:
        assert result["cash"]["value"] == "157000000"
        assert result["cash"]["end"] == "2026-06-27"
        assert result["capital_expenditure_ltm"]["value"] == "187000000"
        assert result["capital_expenditure_ppe_ltm"]["value"] == "131000000"
        assert result["capital_expenditure_software_development_ltm"]["value"] == "56000000"
        assert (
            result["capital_expenditure_ppe_ltm"]["components"]["annual"]["primary_reconciliation"][
                "source_concept"
            ]
            == "PaymentsToAcquireProductiveAssets"
        )


@pytest.mark.parametrize("damage", [None, "issuer", "currency", "future"])
def test_ifrs_current_primary_facts_preserve_cash_sign_and_accounting_scope(damage):
    facts, docs = _source("CRML")
    if damage in {"issuer", "currency"}:
        before, after = (
            (b"0001951089", b"0000000001")
            if damage == "issuer"
            else (b"iso4217:USD", b"iso4217:EUR")
        )
        docs = tuple(
            d.model_copy(update={"raw_bytes": d.raw_bytes.replace(before, after)}) for d in docs
        )
    if damage == "future":
        # The native-parent route refuses an original unknown at the cutoff instead of skipping it.
        with pytest.raises(
            ValueError, match="native statement original clock or accession differs"
        ):
            normalize_companyfacts(facts, datetime(2026, 9, 25, tzinfo=UTC), primary_documents=docs)
        return
    result = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    if damage:
        assert result["cash"]["end"] != "2026-06-30"
        return
    assert result["cash"]["value"] == "102476578"
    assert result["operating_cash_flow"]["value"] == "-29670388"
    assert result["capital_expenditure"]["value"] == "12950935"
    assert result["capital_expenditure_exploration"]["value"] == "3162601"
    assert (
        result["noncontrolling_ownership"]["observations"]["noncontrolling_interest_book_equity"][
            "value"
        ]
        == "24069140"
    )
    assert result["operating_cash_flow"]["treatments"]["interest"]["disposition"] == "unknown"
    assert "interest_paid" not in result and "interest_paid_operating" not in result
    assert "debt_total" not in result
    assert result["financial_reporting_coverage"]["reported_operating_cashflow_positive"] is False


@pytest.mark.parametrize("extra", [None, "Other", "Purchase of intangible assets"])
def test_dci_complete_investing_statement_proves_ppe_only_without_unknown_cash_uses(extra):
    facts, docs = _source("DCI")
    metrics = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    text = json.loads((FIXTURES / "pipeline-financial-presentations.json").read_text())["DCI"][
        "investing_text"
    ]
    if extra:
        text = text.replace("Net cash used", f"{extra} | (1.0) | (1.0) | (1.0)\nNet cash used")
    proof = resolve_issuer_reported_total_capex(
        text=text,
        document_id="dci-current-authenticated-primary",
        accession="0000029644-26-000085",
        form="10-K",
        issuer_cik="0000029644",
        expected_issuer_cik="0000029644",
        cutoff=CUTOFF.date(),
        capex_payload=metrics["capital_expenditure"],
    )
    if extra:
        assert proof is None
    else:
        assert proof["selected_ltm_value"] == "67400000"
        assert proof["calculation"] == "reported_full_fiscal_year"
        assert len(proof["component_rows"]) == 1


def test_ifrs_conflicting_inline_sibling_cannot_hide_behind_unchanged_duplicate():
    from bs4 import BeautifulSoup

    facts, docs = _source("CRML")
    soup = BeautifulSoup(docs[0].raw_bytes, "html.parser")
    for tag in soup.find_all("ix:nonfraction", attrs={"name": "ifrs-full:CashAndCashEquivalents"}):
        if tag.get_text().replace(",", "") == "102476578":
            conflicting = deepcopy(tag)
            conflicting.string = "102476579"
            tag.insert_after(conflicting)
            break
    else:
        pytest.fail("authenticated current cash fixture missing")
    result = normalize_companyfacts(
        facts,
        CUTOFF,
        primary_documents=(docs[0].model_copy(update={"raw_bytes": str(soup).encode()}),),
    )
    assert result.get("cash", {}).get("end") != "2026-06-30"
    assert any(
        row["concept"] == "CashAndCashEquivalents"
        for row in result["financial_reporting_coverage"]["source_conflicts"]
    )


def test_dci_tax_inclusive_revenue_retains_source_scope_and_exact_annual_period():
    facts, docs = _source("DCI")
    metrics = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    revenue = metrics["revenue"]
    assert revenue["value"] == "3885600000"
    assert revenue["concept"] == "RevenueFromContractWithCustomerIncludingAssessedTax"
    assert revenue["accession"] == "0000029644-26-000085"
    assert (revenue["start"], revenue["end"]) == ("2025-08-01", "2026-07-31")
    assert revenue["source"]["location"] == revenue["concept"]


@pytest.mark.parametrize("damage", [None, "short", "cash_period", "future", "stale"])
def test_current_dci_full_annual_cash_is_a_reverse_twelve_month_bridge(damage):
    from quant_research.db.models import CapitalStructureSnapshot
    from quant_research.processing.reverse_cash_flows import select_cash_flows
    from quant_research.services.reverse_expectations_scan import _assess_reverse_quality

    facts, docs = _source("DCI")
    metrics = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    as_of = CUTOFF
    if damage == "short":
        for item in metrics.values():
            if isinstance(item, dict) and item.get("start"):
                item["start"] = "2026-05-01"
    elif damage == "cash_period":
        metrics["cash"]["end"] = "2026-04-30"
    elif damage == "future":
        as_of = datetime(2026, 7, 30, tzinfo=UTC)
    elif damage == "stale":
        as_of = datetime(2028, 3, 1, tzinfo=UTC)
    flows = select_cash_flows(metrics)
    assert flows is not None
    quality = _assess_reverse_quality(
        FundamentalSnapshot(as_of=as_of, metrics=metrics),
        CapitalStructureSnapshot(debt=Decimal("1000000000")),
        flows,
        has_source_bounded_sbc_treatment=True,
        common_equity_claims_review_required=False,
    )
    assert ("Current LTM owner-cash-flow bridge" in quality.missing_core) == bool(damage)
    assert flows.operating_cash == Decimal("493700000")
    assert flows.capex == Decimal("67400000")


@pytest.mark.parametrize("mixed_tax_basis", [False, True])
def test_tax_inclusive_revenue_ltm_requires_same_concept_for_all_periods(mixed_tax_basis):
    facts, _ = _source("DCI")
    concepts = facts["facts"]["us-gaap"]
    included = "RevenueFromContractWithCustomerIncludingAssessedTax"
    excluded = "RevenueFromContractWithCustomerExcludingAssessedTax"
    if mixed_tax_basis:
        rows = concepts[included]["units"]["USD"]
        concepts[excluded] = {"units": {"USD": [r for r in rows if r["form"] == "10-Q"]}}
        concepts[included]["units"]["USD"] = [r for r in rows if r["form"] != "10-Q"]
    result = normalize_companyfacts(facts, datetime(2026, 9, 24, tzinfo=UTC))
    if mixed_tax_basis:
        assert "revenue_ltm" not in result
    else:
        ltm = result["revenue_ltm"]
        assert ltm["end"] == "2026-04-30"
        assert {r["concept"] for r in ltm["components"].values()} == {included}
        parts = ltm["components"]
        assert Decimal(ltm["value"]) == Decimal(parts["annual"]["value"]) + Decimal(
            parts["current_ytd"]["value"]
        ) - Decimal(parts["prior_ytd"]["value"])


@pytest.mark.parametrize("extra", [False, True])
def test_jbi_complete_investing_statement_recognizes_ppe_punctuation_and_acquisition(extra):
    facts, docs = _source("JBI")
    metrics = normalize_companyfacts(facts, CUTOFF, primary_documents=docs)
    text = json.loads((FIXTURES / "pipeline-financial-presentations.json").read_text())["JBI"][
        "investing_text"
    ]
    if extra:
        text = text.replace("Net cash used", "Other investing cash | (1.0) | (1.0)\nNet cash used")
    proof = resolve_issuer_reported_total_capex(
        text=text,
        document_id="jbi-current-authenticated-primary",
        accession="0001839839-26-000018",
        form="10-Q",
        issuer_cik="0001839839",
        expected_issuer_cik="0001839839",
        cutoff=CUTOFF.date(),
        capex_payload=metrics["capital_expenditure_ltm"],
    )
    if extra:
        assert proof is None
    else:
        assert proof["selected_ltm_value"] == "17900000"
        assert proof["source_current_ytd_value"] == "5600000"
        assert proof["source_prior_ytd_value"] == "13200000"
        assert "Cash paid for acquisition" in proof["evidence_text"]


@pytest.mark.parametrize("damage", [None, "mixed_concept", "tax_variants_only"])
def test_cdw_allocated_compensation_uses_pre_tax_same_concept_cashflow_adjustment(damage):
    payload = json.loads((FIXTURES / "cdw-sbc-proof.json").read_text())
    facts = payload["facts"]
    namespace = facts["facts"]["us-gaap"]
    concept = "AllocatedShareBasedCompensationExpense"
    if damage == "tax_variants_only":
        namespace.pop(concept)
    elif damage == "mixed_concept":
        rows = namespace[concept]["units"]["USD"]
        namespace["ShareBasedCompensation"] = {
            "units": {"USD": [r for r in rows if r["form"] == "10-Q"]}
        }
        namespace[concept]["units"]["USD"] = [r for r in rows if r["form"] != "10-Q"]
    result = normalize_companyfacts(facts, CUTOFF)
    if damage:
        assert "stock_based_compensation_ltm" not in result
        if damage == "tax_variants_only":
            assert "stock_based_compensation" not in result
        return
    assert result["stock_based_compensation"]["value"] == "83600000"
    metric = result["stock_based_compensation_ltm"]
    assert metric["value"] == "89800000"
    assert (metric["start"], metric["end"]) == ("2025-07-01", "2026-06-30")
    assert {r["concept"] for r in metric["components"].values()} == {concept}
    assert metric["components"]["current_ytd"]["accession"] == payload["current_primary_accession"]
    assert metric["components"]["current_ytd"]["value"] == payload["current_value"]
    assert metric["components"]["prior_ytd"]["value"] == payload["prior_value"]


@pytest.mark.parametrize(
    "case", ["identical", "conflicting", "actual_other", "other_second_context"]
)
def test_repeated_capex_presentation_cannot_hide_conflicts_or_unclassified_cash(case):
    payload = json.loads((FIXTURES / "cdw-capex-proof.json").read_text())
    source = payload["text"]
    if case != "actual_other":
        source = source.replace("Other | | ( 4.6 ) | | | ( 2.1 ) |", "Other | | — | | | — |")
    # Synthetic presentation control: the actual hybrid subtotal caption remains
    # unsupported by this text-only reader, independently of its unknown cash use.
    source = source.replace(
        "Net cash (used in) provided by investing activities",
        "Net cash used in investing activities",
    )
    if case == "conflicting":
        source = source.replace("Capital expenditures | (53.9)", "Capital expenditures | (54.9)")
    elif case == "other_second_context":
        source += (
            "\nCash flows from investing activities\n"
            "Capital expenditures | (53.9) | (49.4)\n"
            "Other investing cash | (4.6) | (2.1)\n"
            "Net cash used in investing activities\n"
        )
    proof = resolve_issuer_reported_total_capex(
        text=source,
        document_id="cdw-current-primary",
        accession=payload["accession"],
        form="10-Q",
        issuer_cik="0001402057",
        expected_issuer_cik="0001402057",
        cutoff=CUTOFF.date(),
        capex_payload=payload["capex_payload"],
    )
    if case == "identical":
        assert proof["selected_ltm_value"] == "121600000"
        assert proof["source_current_ytd_value"] == "53900000"
        assert proof["source_prior_ytd_value"] == "49400000"
    else:
        assert proof is None


@pytest.mark.parametrize("extra", [None, "conflict", "other"])
def test_broad_ppe_caption_with_separate_software_retains_complete_component_proof(extra):
    from tests.test_sec_evidence_resolution import _capex_payload

    accession = "0000123456-26-000002"
    payload = _capex_payload(
        accession=accession,
        annual="40000000",
        current="10000000",
        prior="5000000",
        selected="45000000",
    )
    software = _capex_payload(
        accession=accession,
        annual="20000000",
        current="2000000",
        prior="1000000",
        selected="21000000",
    )
    payload["components"]["capital_expenditure_software"] = software["components"][
        "capital_expenditure_ppe"
    ]
    payload["value"] = "66000000"
    source = (
        "Cash flows from investing activities\n"
        "Capital expenditures | 10 | 5\nPurchases of software | 2 | 1\n"
    )
    if extra == "other":
        source += "Other | 1 | 1\n"
    source += "Net cash used in investing activities | 12 | 6\n"
    if extra == "conflict":
        source += "Capital expenditures | 11 | 5\n"
    proof = resolve_issuer_reported_total_capex(
        text=source,
        document_id="component-primary",
        accession=accession,
        form="10-Q",
        issuer_cik="0000123456",
        expected_issuer_cik="0000123456",
        cutoff=CUTOFF.date(),
        capex_payload=payload,
    )
    if extra:
        assert proof is None
    else:
        assert proof["selected_ltm_value"] == "66000000"
        assert len(proof["component_rows"]) == 2
