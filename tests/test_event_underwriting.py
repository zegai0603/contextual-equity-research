from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import Select, func, select
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.orm import ORMExecuteState, Session

from quant_research.clock import utc_now
from quant_research.db.models import (
    Candidate,
    CapitalStructureSnapshot,
    Document,
    EvidenceItem,
    FundamentalSnapshot,
    MarketEvent,
    ModelRun,
    Security,
)
from quant_research.domain.enums import (
    DetectorMaturity,
    DetectorType,
    EvidenceRole,
    EvidenceTier,
    SourceType,
)
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.event_underwriting import _model_run_terms, _require_term_evidence
from quant_research.services.fundamentals import build_capital_structure, persist_fundamentals
from quant_research.services.pipeline import ResearchPipeline
from quant_research.services.pipeline_documents import DocumentIngestor
from quant_research.services.research_errors import ResearchReadinessError
from tests.event_candidate_support import event_candidate
from tests.share_basis_support import share_basis_metrics
from tests.trade_ready_support import _fixture_store, _workflow


def _flow(annual: int, current_ytd: int, prior_ytd: int) -> list[dict[str, object]]:
    return [
        {
            "val": annual,
            "start": "2025-01-01",
            "end": "2025-12-31",
            "filed": "2026-02-15",
            "form": "10-K",
            "fp": "FY",
            "accn": "annual-2025",
        },
        {
            "val": prior_ytd,
            "start": "2025-01-01",
            "end": "2025-06-30",
            "filed": "2026-07-30",
            "form": "10-Q",
            "fp": "Q2",
            "accn": "quarter-2026",
        },
        {
            "val": current_ytd,
            "start": "2026-01-01",
            "end": "2026-06-30",
            "filed": "2026-07-30",
            "form": "10-Q",
            "fp": "Q2",
            "accn": "quarter-2026",
        },
    ]


def _companyfacts() -> dict[str, object]:
    flows = {
        "RevenueFromContractWithCustomerExcludingAssessedTax": (
            1_000_000_000,
            600_000_000,
            400_000_000,
        ),
        "NetCashProvidedByUsedInOperatingActivities": (300_000_000, 180_000_000, 120_000_000),
        "PaymentsToAcquirePropertyPlantAndEquipment": (30_000_000, 18_000_000, 12_000_000),
        "PaymentsForSoftware": (20_000_000, 12_000_000, 8_000_000),
        "PaymentsToAcquireIntangibleAssets": (0, 0, 0),
        "ShareBasedCompensation": (20_000_000, 12_000_000, 8_000_000),
        "InterestPaid": (10_000_000, 6_000_000, 4_000_000),
        "CostsAndExpenses": (650_000_000, 390_000_000, 260_000_000),
        "OperatingIncomeLoss": (350_000_000, 210_000_000, 140_000_000),
        (
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxes"
            "ExtraordinaryItemsNoncontrollingInterest"
        ): (350_000_000, 210_000_000, 140_000_000),
        "IncomeTaxExpenseBenefit": (70_000_000, 42_000_000, 28_000_000),
        "NetIncomeLoss": (280_000_000, 168_000_000, 112_000_000),
    }
    return {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": 100_000_000,
                                "end": "2026-07-15",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarter-2026",
                            }
                        ]
                    }
                }
            },
            "us-gaap": {
                **{
                    concept: {"units": {"USD": _flow(*values)}} for concept, values in flows.items()
                },
                "CashAndCashEquivalentsAtCarryingValue": {
                    "units": {
                        "USD": [
                            {
                                "val": 100_000_000,
                                "end": "2026-06-30",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarter-2026",
                            }
                        ]
                    }
                },
                "DebtAndCapitalLeaseObligations": {
                    "units": {
                        "USD": [
                            {
                                "val": 200_000_000,
                                "end": "2026-06-30",
                                "filed": "2026-07-30",
                                "form": "10-Q",
                                "fp": "Q2",
                                "accn": "quarter-2026",
                            }
                        ]
                    }
                },
            },
        }
    }


def _fundamentals(
    session: Session,
    security: Security,
    *,
    offering: bool = False,
    annual: bool = False,
    treasury_income: bool | str = False,
) -> None:
    assert security.market_data_as_of is not None
    market_as_of = security.market_data_as_of
    source_as_of = utc_now()
    coverage = share_basis_metrics(market_as_of)["share_actions_coverage"]
    facts = deepcopy(_companyfacts())
    # The fixed filing share date must remain inside this synthetic action inventory
    # when the real test date advances beyond the helper's rolling 90-day window.
    coverage["start"] = min(
        coverage["start"],
        facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"][0]["end"],
    )
    gross_income = treasury_income == "gross"
    if gross_income:
        concepts = facts["facts"]["us-gaap"]
        for concept, amounts in {
            "InvestmentIncomeInterest": (1_420_000, 738_000, 647_000),
            "InterestExpenseNonoperating": (1_000_000, 600_000, 400_000),
            "OtherNonoperatingIncomeExpense": (100_000, 70_000, 50_000),
            "NonoperatingIncomeExpense": (520_000, 208_000, 297_000),
        }.items():
            concepts[concept] = {"units": {"USD": _flow(*amounts)}}
        for index, income in enumerate(concepts["NonoperatingIncomeExpense"]["units"]["USD"]):
            concepts["OperatingIncomeLoss"]["units"]["USD"][index]["val"] -= income["val"]
            concepts["CostsAndExpenses"]["units"]["USD"][index]["val"] += income["val"]
        # Three source-disclosed annual columns are required by the forecast policy.
        for concept in concepts.values():
            values = concept["units"]["USD"]
            if "start" in values[0]:
                for year in (2024, 2023):
                    values.append(values[0] | {"start": f"{year}-01-01", "end": f"{year}-12-31"})
    elif treasury_income:
        concepts = facts["facts"]["us-gaap"]
        concepts["InterestIncomeExpenseNonoperatingNet"] = {
            "units": {"USD": _flow(1_420_000, 738_000, 647_000)}
        }
        for index, income in enumerate(
            concepts["InterestIncomeExpenseNonoperatingNet"]["units"]["USD"]
        ):
            concepts["OperatingIncomeLoss"]["units"]["USD"][index]["val"] -= income["val"]
            concepts["CostsAndExpenses"]["units"]["USD"][index]["val"] += income["val"]
            concepts["InterestPaid"]["units"]["USD"][index]["val"] = 0
        concepts["DebtAndCapitalLeaseObligations"]["units"]["USD"][0]["val"] = 0
    facts["cik"] = security.cik
    issuer_cik = str(security.cik).zfill(10)
    accessions = {
        "annual-2025": f"{issuer_cik}-26-000001",
        "quarter-2026": f"{issuer_cik}-26-000002",
    }
    for taxonomy in facts["facts"].values():
        for concept in taxonomy.values():
            for values in concept["units"].values():
                for value in values:
                    value["accn"] = accessions[value["accn"]]
                if annual:
                    value = deepcopy(values[0])
                    value.update(accn=accessions["quarter-2026"], form="10-K", fp="FY")
                    if "start" in value:
                        value.update(start="2025-07-01", end="2026-06-30", filed="2026-07-30")
                    values[:] = [value]
    originals, entries = [], []
    store = _fixture_store(session)
    presentations = (
        (
            accessions["annual-2025"],
            [("annual", "2025-01-01", "2025-12-31", 0)]
            + (
                [
                    ("annual_2024", "2024-01-01", "2024-12-31", 3),
                    ("annual_2023", "2023-01-01", "2023-12-31", 4),
                ]
                if gross_income
                else []
            ),
            "10-K",
            datetime(2026, 2, 15, 12, tzinfo=UTC),
        ),
        (
            accessions["quarter-2026"],
            [("current", "2026-01-01", "2026-06-30", 2), ("prior", "2025-01-01", "2025-06-30", 1)],
            "10-Q",
            datetime(2026, 7, 30, 12, tzinfo=UTC),
        ),
    )
    if annual:
        presentations = (
            (
                accessions["quarter-2026"],
                [("annual", "2025-07-01", "2026-06-30", 0)],
                "10-K",
                datetime(2026, 7, 30, 12, tzinfo=UTC),
            ),
        )
    for accession, periods, form, accepted in presentations:
        contexts = "".join(
            f'<xbrli:context id="{name}"><xbrli:entity><xbrli:identifier '
            f'scheme="http://www.sec.gov/CIK">{security.cik}</xbrli:identifier>'
            f"</xbrli:entity><xbrli:period><xbrli:startDate>{start}</xbrli:startDate>"
            f"<xbrli:endDate>{end}</xbrli:endDate></xbrli:period></xbrli:context>"
            for name, start, end, _ in periods
        )
        anchors = []
        for taxonomy, concept, name, unit in (
            ("us-gaap", "CashAndCashEquivalentsAtCarryingValue", "cash", "usd"),
            ("dei", "EntityCommonStockSharesOutstanding", "shares", "shares"),
        ):
            source = facts["facts"][taxonomy][concept]["units"][
                "shares" if unit == "shares" else "USD"
            ][0]
            if source["accn"] != accession:
                continue
            contexts += (
                f'<xbrli:context id="{name}"><xbrli:entity><xbrli:identifier '
                f'scheme="http://www.sec.gov/CIK">{security.cik}</xbrli:identifier>'
                f"</xbrli:entity><xbrli:period><xbrli:instant>{source['end']}"
                f"</xbrli:instant></xbrli:period></xbrli:context>"
            )
            anchors.append(
                f'<p>{concept}: <ix:nonFraction name="{taxonomy}:{concept}" '
                f'contextRef="{name}" unitRef="{unit}" decimals="0">'
                f"{source['val']}</ix:nonFraction></p>"
            )
        rows = []
        for label, concept, negative in (
            ("Net income", "NetIncomeLoss", False),
            ("Share-based compensation", "ShareBasedCompensation", False),
            (
                "Net cash provided by operating activities",
                "NetCashProvidedByUsedInOperatingActivities",
                False,
            ),
            ("Cash flows from investing activities", None, False),
            (
                "Purchases of property, plant and equipment",
                "PaymentsToAcquirePropertyPlantAndEquipment",
                True,
            ),
            ("Capitalized costs included in intangible assets", "PaymentsForSoftware", True),
            ("Cash paid for other intangibles", "PaymentsToAcquireIntangibleAssets", True),
            ("Net cash used in investing activities", "investing_total", True),
            ("Cash paid for interest", "InterestPaid", False),
        ):
            cells = []
            for name, _, _, index in periods:
                if concept is None:
                    cells.append("<td></td>")
                    continue
                if concept == "investing_total":
                    value = sum(
                        facts["facts"]["us-gaap"][key]["units"]["USD"][index]["val"]
                        for key in (
                            "PaymentsToAcquirePropertyPlantAndEquipment",
                            "PaymentsForSoftware",
                            "PaymentsToAcquireIntangibleAssets",
                        )
                    )
                    tag = "NetCashProvidedByUsedInInvestingActivities"
                else:
                    value = facts["facts"]["us-gaap"][concept]["units"]["USD"][index]["val"]
                    tag = concept
                sign = "-" if concept == "investing_total" else "+"
                fact = (
                    f'<ix:nonFraction name="us-gaap:{tag}" contextRef="{name}" '
                    f'unitRef="usd" decimals="0" sign="{sign}">'
                    f"{value}</ix:nonFraction>"
                )
                cells.append(f"<td>({fact})</td>" if negative and value else f"<td>{fact}</td>")
            rows.append(f"<tr><td>{label}</td>{''.join(cells)}</tr>")
        income_rows = []
        for label, concept in (
            ("Revenue", "RevenueFromContractWithCustomerExcludingAssessedTax"),
            ("Costs and expenses", "CostsAndExpenses"),
            ("Operating income", "OperatingIncomeLoss"),
            *(
                [
                    ("Interest income", "InvestmentIncomeInterest"),
                    ("Interest expense", "InterestExpenseNonoperating"),
                    ("Miscellaneous income (expense)", "OtherNonoperatingIncomeExpense"),
                    ("Total other income", "NonoperatingIncomeExpense"),
                ]
                if gross_income
                else [("Interest income", "InterestIncomeExpenseNonoperatingNet")]
                if treasury_income
                else []
            ),
            (
                "Income before income taxes",
                "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
            ),
            ("Income tax expense", "IncomeTaxExpenseBenefit"),
            ("Net income", "NetIncomeLoss"),
        ):
            cells = "".join(
                ("<td>(" if concept == "InterestExpenseNonoperating" else "<td>")
                + f'<ix:nonFraction name="us-gaap:{concept}" contextRef="{name}" '
                f'unitRef="usd" decimals="0">'
                f"{facts['facts']['us-gaap'][concept]['units']['USD'][index]['val']}"
                "</ix:nonFraction>"
                + (")</td>" if concept == "InterestExpenseNonoperating" else "</td>")
                for name, _, _, index in periods
            )
            income_rows.append(f"<tr><td>{label}</td>{cells}</tr>")
        if gross_income:
            # Synthetic disclosed debt-security assets establish investment-income scope;
            # they are not assigned any extra cash credit in this fixture's model.
            for name, _, end, _ in periods[:1]:
                contexts += (
                    f'<xbrli:context id="assets_{name}"><xbrli:entity><xbrli:identifier '
                    f'scheme="http://www.sec.gov/CIK">{security.cik}</xbrli:identifier>'
                    f"</xbrli:entity><xbrli:period><xbrli:instant>{end}</xbrli:instant>"
                    f"</xbrli:period></xbrli:context>"
                )
                anchors.append(
                    "<table><tr><td>Short-term debt securities</td><td>"
                    "<ix:nonFraction "
                    'name="us-gaap:AvailableForSaleSecuritiesDebtSecuritiesCurrent" '
                    f'contextRef="assets_{name}" unitRef="usd" decimals="0">'
                    "10000000</ix:nonFraction></td></tr></table>"
                )
        treasury_text = (
            "<p>Interest income was primarily attributable to yields on "
            "money market fund investments.</p>"
            if treasury_income
            else ""
        )
        body = (
            f'<html xmlns:xbrli="http://www.xbrl.org/2003/instance" '
            f'xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" '
            f'xmlns:us-gaap="http://fasb.org/us-gaap/2026" '
            f'xmlns:dei="http://xbrl.sec.gov/dei/2026" '
            f'xmlns:iso4217="http://www.xbrl.org/2003/iso4217">{contexts}'
            f'<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure>'
            f'</xbrli:unit><xbrli:unit id="shares"><xbrli:measure>xbrli:shares'
            f"</xbrli:measure></xbrli:unit>{''.join(anchors)}"
            f"<table>{''.join(income_rows)}</table><table>{''.join(rows)}</table>{treasury_text}</html>"
        ).encode()
        if offering and form == "10-Q":
            offering_contexts = "".join(
                f'<xbrli:context id="{name}"><xbrli:entity><xbrli:identifier '
                f'scheme="http://www.sec.gov/CIK">{security.cik}</xbrli:identifier>'
                f"</xbrli:entity><xbrli:period><xbrli:instant>{end}</xbrli:instant>"
                f"</xbrli:period></xbrli:context>"
                for name, end in (("issued", "2026-07-08"), ("settled", "2026-07-10"))
            )
            disclosure = (
                "<p>On July 8, 2026, the Company agreed to the issuance and sale of "
                '<ix:nonFraction name="us-gaap:SaleOfStockNumberOfSharesIssuedInTransaction" '
                'contextRef="issued" unitRef="shares" decimals="0">5000000</ix:nonFraction> '
                "shares of its common stock.</p>"
                "<p>On July 10, 2026, the Company completed the offering. Net proceeds to the "
                "Company after underwriting fees were $"
                '<ix:nonFraction name="us-gaap:ProceedsFromIssuanceOfCommonStock" '
                'contextRef="settled" unitRef="usd" decimals="0">50000000</ix:nonFraction>.</p>'
            )
            body = body.replace(b"</html>", (offering_contexts + disclosure + "</html>").encode())
        raw = RawDocument(
            provider_id=accession,
            source_name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=f"https://www.sec.gov/Archives/edgar/data/{int(issuer_cik)}/"
            f"{accession.replace('-', '')}/filing.htm",
            title="Synthetic cash statement mechanism fixture",
            raw_bytes=body,
            content_type="text/html",
            published_at=accepted,
            effective_at=accepted,
            first_seen_at=accepted + timedelta(minutes=1),
            retrieved_at=accepted + timedelta(minutes=1),
            provider_metadata={
                "form": form,
                "accession": accession,
                "issuer_cik": security.cik,
                "primary_document": "filing.htm",
                "primary_document_resolved": True,
                "authenticated_origin": "https://www.sec.gov",
                "acceptance_source": "submission_header",
                "header_accepted_at": accepted.isoformat(),
                "public_available_at": accepted.isoformat(),
            },
        )
        stored = DocumentIngestor(session, store).ingest(raw)
        originals.append(raw)
        doc = (
            stored.record
            if stored is not None
            else session.scalar(
                select(Document).where(
                    Document.provider_id == accession,
                    Document.sha256 == sha256(raw.raw_bytes).hexdigest(),
                )
            )
        )
        assert doc is not None
        entries.append(
            {
                "document_id": str(doc.id),
                "accession": accession,
                "form": form,
                "primary_document": "filing.htm",
                "accepted_at": accepted.isoformat(),
                "status": "persisted",
                "sha256": doc.sha256,
                "object_key": doc.object_key,
            }
        )
    from quant_research.adapters.sec import SecIssuerFiling, SecIssuerFilingManifest
    from quant_research.services.sec_filing_evidence import persist_issuer_filing_manifest
    from tests.test_sec_filing_evidence import _clock_headers

    filings = tuple(
        SecIssuerFiling(
            accession=raw.provider_id,
            form=str(raw.provider_metadata["form"]),
            accepted_at=raw.effective_at,
            primary_document="filing.htm",
            api_accepted_at=raw.effective_at.isoformat(),
        )
        for raw in reversed(originals)
    )
    manifest = SecIssuerFilingManifest(
        cik=issuer_cik,
        cutoff=source_as_of,
        window_start=filings[0].accepted_at,
        latest_periodic_accession=filings[0].accession,
        filings=filings,
        metadata_complete=True,
    )
    manifest_receipt = persist_issuer_filing_manifest(
        session,
        store,
        security,
        manifest,
        {raw.provider_id: raw for raw in originals},
        clock_headers=_clock_headers(security, manifest, source_as_of),
    )
    assert manifest_receipt["complete"] is True, manifest_receipt
    fundamentals = persist_fundamentals(
        session,
        security,
        facts,
        source_as_of,
        raw_object_key="sec_companyfacts/aa/" + "a" * 64 + "-" + issuer_cik,
        share_actions_coverage=coverage,
        primary_filing_documents=originals,
        filing_evidence_manifest=manifest_receipt,
    )
    capital = build_capital_structure(session, security, fundamentals, source_as_of)
    assert capital is not None
    session.commit()


def _raw_document(
    provider_id: str, text: str, tier: EvidenceTier = EvidenceTier.PRIMARY
) -> RawDocument:
    now = datetime.now(UTC)
    return RawDocument(
        provider_id=provider_id,
        source_name="issuer_ir" if tier == EvidenceTier.PRIMARY else "newswire",
        source_type=SourceType.ISSUER_IR if tier == EvidenceTier.PRIMARY else SourceType.NEWS,
        evidence_tier=tier,
        canonical_url=f"https://example.com/{provider_id}",
        title="Test Systems event update",
        raw_bytes=text.encode(),
        content_type="text/plain",
        published_at=now,
        first_seen_at=now,
        retrieved_at=now,
        effective_at=now,
    )


def _event_text(family: str, effective: str, close: str) -> str:
    prefix = "Test Systems (NASDAQ: TEST) "
    close_date = (
        datetime.strptime(close, "%B %d, %Y").replace(tzinfo=UTC)
        if close
        else datetime.strptime(effective, "%B %d, %Y").replace(tzinfo=UTC)
    )
    forecast_end = (close_date + timedelta(days=365)).strftime("%B %-d, %Y")
    return {
        "earnings_guidance": (
            prefix
            + "raised revenue guidance from $1,100 million to $1,200 million for fiscal year "
            + f"ending {close} effective {effective}."
        ),
        "restructuring": (
            prefix
            + f"announced a cash restructuring charge of $20 million payable {effective}. "
            + "Test Systems expects annual cash savings of $50 million "
            + f"effective {close} through {forecast_end}."
        ),
        "capital_allocation": (
            prefix
            + "completed a share repurchase of $50 million for 5 million shares "
            + f"effective {effective}."
        ),
        "financing": (
            prefix
            + "issued new debt principal of $210 million. "
            + "Test Systems received cash proceeds of $205 million. "
            + "Test Systems retired debt principal of $200 million. "
            + "Test Systems made cash repayment of $200 million. "
            + "Test Systems paid financing fees of $5 million. "
            + "Test Systems confirmed the stated interest rate changes "
            + "annual cash interest from $20 million to $10 million. Test Systems confirmed the "
            + "refinancing has a stated maturity, no new financial covenant, is non-convertible, "
            + "has no warrants, and has no equity issuance. "
            + f"Test Systems completed the refinancing effective {effective}."
        ),
        "corporate_action": (
            prefix
            + "announced a merger agreement under which Test Systems stockholders will receive "
            + "$50 per share in cash. "
            + f"Test Systems announced the transaction is expected to close {close}, subject to "
            + "shareholder approval. Test Systems announced a termination fee of $10 million is "
            + "payable by Test Systems."
        ),
    }[family]


async def _candidate(
    session: Session, family: str, text: str, *, tier: EvidenceTier = EvidenceTier.PRIMARY
) -> Candidate:
    result = await event_candidate(
        session, _fixture_store(session), _raw_document(f"event-{family}", text, tier)
    )
    assert result is not None
    return result


@pytest.mark.parametrize(
    "family",
    ["earnings_guidance", "restructuring", "capital_allocation", "financing", "corporate_action"],
)
async def test_primary_event_flows_from_normal_persistence_to_underwritten_research(
    session: Session, family: str
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    effective = security.market_data_as_of.date()
    candidate = await _candidate(
        session,
        family,
        _event_text(
            family,
            effective.strftime("%B %-d, %Y"),
            (effective + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    assert candidate.detector_status == DetectorMaturity.EXPERIMENTAL.value

    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )

    assert assumptions["valuation_role"] == "underwritten_target"
    assert assumptions["underwriting_basis"] == "event_source_bounded"
    assert assumptions["sensitivities"]["policy"] == "event-underwriting.v10"
    assert {rule["metric"] for rule in assumptions["falsifiers"]} == {
        "research_case_rejected",
        "fundamental_snapshot_changed",
        "event_source_status_failed",
        "event_source_status_updated",
    }
    if family == "financing":
        assert assumptions["sensitivities"]["cash_delta"] == "0"
        assert assumptions["sensitivities"]["debt_delta"] == "10000000"
    research = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    assert research.valuation_run_id is not None
    assert candidate.detector_status == DetectorMaturity.EXPERIMENTAL.value


@pytest.mark.parametrize(
    ("family", "text"),
    [
        (
            "earnings_guidance",
            "Test Systems (NASDAQ: TEST) raised revenue guidance to $1,200 million "
            "effective September 8, 2026.",
        ),
        (
            "restructuring",
            "Test Systems (NASDAQ: TEST) announced restructuring with annual cash savings "
            "of $50 million effective September 8, 2026.",
        ),
        (
            "capital_allocation",
            "Test Systems (NASDAQ: TEST) completed a share repurchase of $50 million "
            "effective September 8, 2026.",
        ),
        (
            "financing",
            "Test Systems (NASDAQ: TEST) announced refinancing and issued new debt principal "
            "of $210 million effective September 8, 2026.",
        ),
        (
            "corporate_action",
            "Test Systems (NASDAQ: TEST) announced a merger agreement under which Test Systems "
            "stockholders will receive $50 per share in cash. The transaction is expected to "
            "close September 30, 2026, subject to shareholder approval.",
        ),
    ],
)
async def test_each_family_blocks_without_complete_primary_event_evidence(
    session: Session, family: str, text: str
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    _fundamentals(session, security)
    candidate = await _candidate(session, family, text)
    with pytest.raises(ResearchReadinessError, match="event_underwriting_missing"):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


async def test_corporate_acquirer_statement_does_not_value_issuer_as_target(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    _fundamentals(session, security)
    candidate = await _candidate(
        session,
        "corporate-acquirer",
        "Test Systems (NASDAQ: TEST) announced a merger agreement and will acquire Example "
        "for $50 per share in cash. The transaction is expected to close September 30, 2026, "
        "subject to shareholder approval. A termination fee of $10 million is payable by target.",
    )
    with pytest.raises(
        ResearchReadinessError,
        match="event_underwriting_missing_cash_consideration_per_share",
    ):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


@pytest.mark.parametrize("form", ["425", "FWP", "CB/A", "SC TO-I"])
@pytest.mark.parametrize("wrong_party", [None, "recipient", "payer"])
async def test_associated_filing_semantic_terms_reject_explicit_party_contradictions(
    session: Session, form: str, wrong_party: str | None
) -> None:
    from quant_research.domain.source_schemas import EventUnderwritingTerm, EvidenceSpan

    class SemanticProvider(DeterministicModelProvider):
        async def extract(self, document, securities):
            event = await super().extract(document, securities)
            # "Signed" is outside the narrow deterministic payout grammar. A missing
            # deterministic result must not block independently sourced semantic terms.
            assert event.underwriting_terms.cash_consideration_per_share is None
            sentence = document.text.split(". ")[0] + "."
            fee_start = document.text.index("Test Systems announced a termination fee")
            fee_text = document.text[fee_start:]
            terms = event.underwriting_terms.model_copy(
                update={
                    "cash_consideration_per_share": EventUnderwritingTerm(
                        value=Decimal("50"),
                        unit="USD_per_share",
                        recipient="issuer_shareholders",
                        evidence=EvidenceSpan(start=0, end=len(sentence), text=sentence),
                    ),
                    "termination_fee": EventUnderwritingTerm(
                        value=Decimal("10"),
                        unit="USD_million",
                        payer="issuer_target",
                        evidence=EvidenceSpan(
                            start=fee_start, end=len(document.text), text=fee_text
                        ),
                    ),
                }
            )
            return event.model_copy(update={"underwriting_terms": terms})

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    session.add(
        Security(
            ticker="OTHER",
            name="Example Target",
            cik="0000654321",
            exchange="NYSE",
            active_from=security.active_from,
        )
    )
    session.flush()
    _fundamentals(session, security)
    close = (security.market_data_as_of.date() + timedelta(days=20)).strftime("%B %-d, %Y")
    source = _event_text("corporate_action", "", close).replace(
        "announced a merger agreement", "signed a merger agreement"
    )
    if wrong_party == "recipient":
        source = source.replace(
            "under which Test Systems stockholders", "under which Example Target stockholders"
        )
    elif wrong_party == "payer":
        source = source.replace("payable by Test Systems", "payable by Example Target")
    raw = _raw_document("associated-semantic-party", source).model_copy(
        update={
            "source_name": "sec_edgar",
            "source_type": SourceType.SEC,
            "canonical_url": "https://www.sec.gov/Archives/edgar/data/123456/000012345626000001/filing.htm",
            "provider_metadata": {"form": form, "issuer_cik": security.cik},
        }
    )
    candidate = await event_candidate(
        session, _fixture_store(session), raw, provider=SemanticProvider()
    )
    assert candidate is not None
    if wrong_party:
        code = "issuer_target" if wrong_party == "recipient" else "fee_payer"
        with pytest.raises(
            ResearchReadinessError, match="event_underwriting_corporate_action_requires_" + code
        ):
            lineage_aware_research_assumptions(
                session, candidate, security, object_store=_fixture_store(session)
            )
    else:
        result = lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )
        assert result["valuation_role"] == "underwritten_target"


async def test_event_writer_blocks_incompatible_capital_inputs(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    candidate = await _candidate(
        session,
        "capital-incompatible",
        _event_text(
            "capital_allocation",
            (security.market_data_as_of.date() + timedelta(days=2)).strftime("%B %-d, %Y"),
            "",
        ),
    )
    capital = session.scalar(select(CapitalStructureSnapshot))
    assert capital is not None
    capital.cash = Decimal("1")
    with pytest.raises(
        ResearchReadinessError, match="event_underwriting_incompatible_capital_inputs"
    ):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


async def test_event_writer_blocks_mixed_period_cash_flows(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    candidate = await _candidate(
        session,
        "guidance-mixed-period",
        _event_text(
            "earnings_guidance",
            (security.market_data_as_of.date() + timedelta(days=2)).strftime("%B %-d, %Y"),
            "",
        ),
    )
    fundamental = session.scalar(select(FundamentalSnapshot))
    assert fundamental is not None
    fundamental.metrics["stock_based_compensation_ltm"]["end"] = "2026-03-31"
    with pytest.raises(ResearchReadinessError, match="event_underwriting_mixed_period_cash_flows"):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


async def test_event_writer_blocks_stale_source_cash_flow(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    candidate = await _candidate(
        session,
        "guidance-stale-period",
        _event_text(
            "earnings_guidance",
            (security.market_data_as_of.date() + timedelta(days=2)).strftime("%B %-d, %Y"),
            "",
        ),
    )
    fundamental = session.scalar(select(FundamentalSnapshot))
    assert fundamental is not None
    fundamental.metrics["operating_cash_flow_ltm"]["end"] = "2024-01-01"
    with pytest.raises(ResearchReadinessError, match="event_underwriting_stale_source_metric"):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


async def test_event_does_not_double_count_completed_repurchase_in_source_balance_period(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    _fundamentals(session, security)
    candidate = await _candidate(
        session,
        "capital-already-reported",
        _event_text("capital_allocation", "June 30, 2026", ""),
    )
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["sensitivities"]["cash_delta"] == "0"
    assert assumptions["sensitivities"]["share_delta"] == "0"
    assert assumptions["sensitivities"]["event_balance_applied_after_period"] == {
        "cash": False,
        "debt": False,
        "shares": False,
    }


async def test_event_writer_rejects_terms_without_primary_document_provenance(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    candidate = await _candidate(
        session,
        "event-news-repurchase",
        _event_text(
            "capital_allocation",
            (security.market_data_as_of.date() + timedelta(days=2)).strftime("%B %-d, %Y"),
            "",
        ),
        tier=EvidenceTier.REPUTABLE_NEWS,
    )
    with pytest.raises(
        ResearchReadinessError, match="event_underwriting_missing_primary_provenance"
    ):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


async def test_repurchase_uses_the_explicit_share_token_not_the_cash_token(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    candidate = await _candidate(
        session,
        "capital-exact-share-token",
        _event_text(
            "capital_allocation",
            security.market_data_as_of.strftime("%B %-d, %Y"),
            (security.market_data_as_of + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["sensitivities"]["share_delta"] == "-5000000"
    projected = assumptions["valuation_contract"]["scenario"]["share_schedule"]["projected_shares"]
    assert Decimal(projected["value"]) == Decimal("95000000")


@pytest.mark.parametrize(
    ("family", "text", "blocker"),
    [
        (
            "corporate-third-party-eur",
            "Test Systems (NASDAQ: TEST) announced a merger agreement under which Example "
            "shareholders will receive EUR 50 per share in cash. Test Systems announced the "
            "transaction is expected to close September 30, 2026, subject to shareholder approval. "
            "Test Systems announced a termination fee of $10 million is payable by Test Systems.",
            "event_underwriting_missing_cash_consideration_per_share",
        ),
        (
            "corporate-unknown-fee-payer",
            "Test Systems (NASDAQ: TEST) announced a merger agreement under which Test Systems "
            "stockholders will receive $50 per share in cash. Test Systems announced the "
            "transaction is expected to close September 30, 2026, subject to shareholder approval. "
            "Test Systems "
            "announced a termination fee of $10 million applies.",
            "event_underwriting_corporate_action_requires_fee_payer",
        ),
        (
            "capital-authorized-only",
            "Test Systems (NASDAQ: TEST) authorized a share repurchase of $50 million for 5 "
            "million shares effective September 4, 2026.",
            "event_underwriting_missing_repurchase_cash",
        ),
        (
            "restructuring-noncash",
            "Test Systems (NASDAQ: TEST) announced a noncash restructuring charge of $20 million "
            "payable September 4, 2026. Test Systems expects annual cash savings of $50 million "
            "effective September 5, 2026 through September 5, 2027.",
            "event_underwriting_missing_cash_restructuring_charge",
        ),
    ],
)
async def test_ambiguous_or_noncash_event_source_terms_fail_closed(
    session: Session, family: str, text: str, blocker: str
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    _fundamentals(session, security)
    candidate = await _candidate(session, family, text)
    with pytest.raises(ResearchReadinessError, match=blocker):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


async def test_future_completed_or_guidance_effects_are_not_underwritten(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    completed = await _candidate(
        session,
        "capital-future-completed",
        _event_text(
            "capital_allocation",
            (security.market_data_as_of + timedelta(days=2)).strftime("%B %-d, %Y"),
            (security.market_data_as_of + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    guidance = await _candidate(
        session,
        "guidance-future-effect",
        "Test Systems (NASDAQ: TEST) raised revenue guidance from $1,100 million to $1,200 "
        "million for fiscal year ending December 31, 2040 effective September 8, 2040.",
    )
    with pytest.raises(
        ResearchReadinessError, match="event_underwriting_completed_event_not_effective"
    ):
        lineage_aware_research_assumptions(
            session, completed, security, object_store=_fixture_store(session)
        )
    with pytest.raises(
        ResearchReadinessError, match="event_underwriting_event_effect_not_effective"
    ):
        lineage_aware_research_assumptions(
            session, guidance, security, object_store=_fixture_store(session)
        )


async def test_model_run_terms_cannot_be_overridden_by_candidate_priority(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    candidate = await _candidate(
        session,
        "guidance-immutable-model-run",
        _event_text(
            "earnings_guidance",
            security.market_data_as_of.strftime("%B %-d, %Y"),
            (security.market_data_as_of + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    original = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    candidate.research_priority["preliminary_valuation"]["event_underwriting_terms"][
        "guidance_new_revenue"
    ]["value"] = "999999"
    session.flush()
    retried = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert (
        retried["sensitivities"]["finite_event_cash_effect"]
        == original["sensitivities"]["finite_event_cash_effect"]
    )


async def test_later_primary_issuer_termination_flows_to_an_executable_event_break(
    session: Session,
) -> None:
    from quant_research.services.paper_case_check_context import _load_event_source_status
    from quant_research.services.paper_case_checks import evaluate_falsifiers

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    original_time = datetime.now(UTC) - timedelta(days=5)
    raw = _raw_document(
        "corporate-monitor-origin",
        _event_text(
            "corporate_action",
            security.market_data_as_of.strftime("%B %-d, %Y"),
            (security.market_data_as_of + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    ).model_copy(
        update={
            "published_at": original_time,
            "first_seen_at": original_time,
            "retrieved_at": original_time,
            "effective_at": original_time,
        }
    )
    candidate = await event_candidate(session, _fixture_store(session), raw)
    assert candidate is not None
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    update_time = original_time + timedelta(days=3)
    withdrawal = _raw_document(
        "corporate-monitor-termination",
        "Test Systems (NASDAQ: TEST) announced the merger agreement has been terminated and "
        "the transaction will not be completed.",
    ).model_copy(
        update={
            "published_at": update_time,
            "first_seen_at": update_time,
            "retrieved_at": update_time,
            "effective_at": update_time,
        }
    )
    assert await ResearchPipeline(
        session, _fixture_store(session), DeterministicModelProvider()
    ).process_document(withdrawal)
    updated, failed = _load_event_source_status(session, {candidate.id: candidate})[candidate.id]
    assert (updated, failed) == (True, True)
    evaluated = evaluate_falsifiers(
        assumptions["falsifiers"],
        current_review_price=security.last_price,
        paper_mark=security.last_price,
        event_source_status_updated=updated,
        event_source_status_failed=failed,
        evaluated_at=datetime.now(UTC),
    )
    assert (
        next(item for item in evaluated if item["id"] == "event_source_failure_break")["status"]
        == "triggered"
    )


async def test_later_primary_buyback_cancellation_breaks_a_stored_capital_allocation_case(
    session: Session,
) -> None:
    """An open capital-allocation position (YELP) still breaks on a later cancellation.

    The event detectors are retired, so the later filing only becomes a market event; the
    held case reads it through the same-security source status check.
    """
    from quant_research.services.paper_case_check_context import _load_event_source_status
    from quant_research.services.paper_case_checks import evaluate_falsifiers

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    original_time = datetime.now(UTC) - timedelta(days=5)
    original = _raw_document(
        "capital-monitor-origin",
        _event_text(
            "capital_allocation",
            security.market_data_as_of.strftime("%B %-d, %Y"),
            "",
        ),
    ).model_copy(
        update={
            "published_at": original_time,
            "first_seen_at": original_time,
            "retrieved_at": original_time,
            "effective_at": original_time,
        }
    )
    candidate = await event_candidate(session, _fixture_store(session), original)
    assert candidate is not None and candidate.detector_type == DetectorType.CAPITAL_ALLOCATION
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["underwriting_basis"] == "event_source_bounded"
    candidates_before = session.scalar(select(func.count()).select_from(Candidate))
    update_time = original_time + timedelta(days=3)
    cancellation = _raw_document(
        "capital-monitor-cancellation",
        "Test Systems (NASDAQ: TEST) announced the repurchase has been cancelled.",
    ).model_copy(
        update={
            "published_at": update_time,
            "first_seen_at": update_time,
            "retrieved_at": update_time,
            "effective_at": update_time,
        }
    )
    later_event = await ResearchPipeline(
        session, _fixture_store(session), DeterministicModelProvider()
    ).process_document(cancellation)

    assert isinstance(later_event, MarketEvent) and later_event.id != candidate.market_event_id
    assert session.scalar(select(func.count()).select_from(Candidate)) == candidates_before
    updated, failed = _load_event_source_status(session, {candidate.id: candidate})[candidate.id]
    assert (updated, failed) == (True, True)
    evaluated = evaluate_falsifiers(
        assumptions["falsifiers"],
        current_review_price=security.last_price,
        paper_mark=security.last_price,
        event_source_status_updated=updated,
        event_source_status_failed=failed,
        evaluated_at=datetime.now(UTC),
    )
    assert (
        next(item for item in evaluated if item["id"] == "event_source_failure_break")["status"]
        == "triggered"
    )


async def test_fcff_tax_policy_and_financing_principal_bridge_are_numeric(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    candidate = await _candidate(
        session,
        "financing-fcff-policy",
        _event_text(
            "financing",
            security.market_data_as_of.strftime("%B %-d, %Y"),
            (security.market_data_as_of + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    sensitivity = assumptions["sensitivities"]
    assert Decimal(sensitivity["base_fcff"]) == Decimal("285600000")
    assert Decimal(sensitivity["downside_fcff"]) == Decimal("227520000")
    assert sensitivity["base_after_tax_interest_addback"] == "9600000.00"
    assert sensitivity["cash_delta"] == "0"
    assert sensitivity["debt_delta"] == "10000000"
    assert sensitivity["finite_event_cash_effect"] == "0"


async def test_evidence_value_mutation_cannot_satisfy_immutable_model_terms(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    candidate = await _candidate(
        session,
        "capital-mutated-evidence",
        _event_text(
            "capital_allocation",
            security.market_data_as_of.strftime("%B %-d, %Y"),
            (security.market_data_as_of + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    evidence = session.scalar(
        select(EvidenceItem).where(
            EvidenceItem.candidate_id == candidate.id,
            EvidenceItem.evidence_type == "event_underwriting_repurchase_cash",
        )
    )
    assert evidence is not None
    evidence.provenance["value"] = "999"
    session.flush()
    with pytest.raises(
        ResearchReadinessError,
        match="event_underwriting_missing_primary_provenance:repurchase_cash",
    ):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


@pytest.mark.parametrize(
    "negated_completion",
    (
        "has not completed",
        "hasn't completed",
        "never completed",
        "has not yet completed",
    ),
)
async def test_negated_repurchase_completion_never_changes_cash_or_shares(
    session: Session, negated_completion: str
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    _fundamentals(session, security)
    candidate = await _candidate(
        session,
        f"capital-negated-{negated_completion}",
        "Test Systems (NASDAQ: TEST) "
        f"{negated_completion} a share repurchase of $50 million for 5 million shares "
        "effective September 4, 2026.",
    )
    with pytest.raises(ResearchReadinessError, match="event_underwriting_missing_repurchase_cash"):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


@pytest.mark.parametrize(
    ("family", "text", "absent_terms"),
    [
        (
            "earnings_guidance",
            "Test Systems (NASDAQ: TEST) announced it has not raised revenue guidance from "
            "$1,100 million to $1,200 million for fiscal year ending December 31, 2026 "
            "effective September 4, 2026.",
            (
                "guidance_prior_revenue",
                "guidance_new_revenue",
                "effective_date",
                "forecast_period_end",
            ),
        ),
        (
            "earnings_guidance",
            "Test Systems (NASDAQ: TEST) raised revenue guidance from $1,100 million to "
            "$1,200 million for fiscal year ending December 31, 2026 effective September 4, 2026 "
            "if market conditions permit.",
            (
                "guidance_prior_revenue",
                "guidance_new_revenue",
                "effective_date",
                "forecast_period_end",
            ),
        ),
        (
            "restructuring",
            "Test Systems (NASDAQ: TEST) denied that it announced a cash restructuring charge "
            "of $20 million payable September 4, 2026. Test Systems denied it expects annual "
            "cash savings of $50 million effective September 5, 2026 through September 5, 2027.",
            (
                "cash_restructuring_charge",
                "cash_charge_date",
                "annual_cash_savings",
                "effective_date",
                "forecast_period_end",
            ),
        ),
        (
            "restructuring",
            "Test Systems (NASDAQ: TEST) announced a cash restructuring charge of $20 million "
            "payable September 4, 2026 if approved. Test Systems expects annual cash savings of "
            "$50 million effective September 5, 2026 through September 5, 2027 if approved.",
            (
                "cash_restructuring_charge",
                "cash_charge_date",
                "annual_cash_savings",
                "effective_date",
                "forecast_period_end",
            ),
        ),
        (
            "capital_allocation",
            "Test Systems (NASDAQ: TEST) denied reports that it completed a share repurchase of "
            "$50 million for 5 million shares effective September 4, 2026.",
            ("repurchase_cash", "repurchased_shares", "effective_date"),
        ),
        (
            "capital_allocation",
            "Test Systems (NASDAQ: TEST) completed a share repurchase of $50 million for 5 "
            "million shares effective September 4, 2026 if approved.",
            ("repurchase_cash", "repurchased_shares", "effective_date"),
        ),
        (
            "financing",
            "Test Systems (NASDAQ: TEST) denied it issued new debt principal of $210 million. "
            "Test Systems denied it received cash proceeds of $205 million. Test Systems denied "
            "it retired debt principal of $200 million. Test Systems denied it made cash repayment "
            "of $200 million. Test Systems denied it paid financing fees of $5 million. "
            "Test Systems denied it completed the refinancing effective September 4, 2026.",
            (
                "new_debt_principal",
                "cash_proceeds",
                "retired_debt_principal",
                "cash_repayment",
                "financing_fees",
                "effective_date",
            ),
        ),
        (
            "financing",
            "Test Systems (NASDAQ: TEST) issued new debt principal of $210 million if approved. "
            "Test Systems received cash proceeds of $205 million if approved. Test Systems retired "
            "debt principal of $200 million if approved. Test Systems made cash repayment of $200 "
            "million if approved. Test Systems paid financing fees of $5 million if approved. "
            "Test Systems completed the refinancing effective September 4, 2026 if approved.",
            (
                "new_debt_principal",
                "cash_proceeds",
                "retired_debt_principal",
                "cash_repayment",
                "financing_fees",
                "effective_date",
            ),
        ),
        (
            "corporate_action",
            "Test Systems (NASDAQ: TEST) denied reports of a merger agreement under which Test "
            "Systems stockholders will receive $50 per share in cash. Test Systems denied the "
            "transaction is expected to close September 30, 2026, subject to shareholder approval. "
            "Test Systems denied a termination fee of $10 million is payable by Test Systems.",
            ("cash_consideration_per_share", "close_date", "termination_fee"),
        ),
        (
            "corporate_action",
            "Test Systems (NASDAQ: TEST) announced a merger agreement under which Test Systems "
            "stockholders will receive $50 per share in cash if approved. Test Systems announced "
            "the transaction is expected to close September 30, 2026, subject to shareholder "
            "approval if approved. Test Systems announced a termination fee of $10 million is "
            "payable by Test Systems if approved.",
            ("cash_consideration_per_share", "close_date", "termination_fee"),
        ),
    ],
)
async def test_denied_or_conditional_source_clauses_emit_no_event_terms(
    session: Session, family: str, text: str, absent_terms: tuple[str, ...]
) -> None:
    candidate = await _candidate(session, f"affirmative-{family}", text)
    event = session.get(MarketEvent, candidate.market_event_id)
    assert event is not None and event.model_run_id is not None
    run = session.get(ModelRun, event.model_run_id)
    assert run is not None
    terms = run.response_payload["underwriting_terms"]
    for name in absent_terms:
        assert terms[name] is None
    if family == "corporate_action":
        assert terms["conditions"] == []


async def test_corporate_consideration_binds_to_issuer_shareholder_clause(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    close = security.market_data_as_of + timedelta(days=20)
    candidate = await _candidate(
        session,
        "corporate-bound-consideration",
        "Test Systems (NASDAQ: TEST) announced a transaction valued at $100 million. "
        "Test Systems announced a merger agreement under which Test Systems stockholders will "
        "receive $50 per share in cash. Test Systems announced "
        f"the transaction is expected to close {close.strftime('%B %-d, %Y')}, subject to "
        "shareholder approval. Test Systems announced a termination fee of $10 million is "
        "payable by Test Systems.",
    )
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    contract = assumptions["valuation_contract"]
    per_share = Decimal(contract["base_equity_value"]["value"]) / Decimal(
        contract["scenario"]["share_schedule"]["projected_shares"]["value"]
    )
    assert Decimal("45") < per_share < Decimal("55")


async def test_disclosed_quarter_window_clears_timing_without_a_fabricated_close_date(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    year = security.market_data_as_of.year + 1
    candidate = await _candidate(
        session,
        "quarter-window",
        "Test Systems announced a merger agreement under which Test Systems stockholders will "
        "receive $50 per share in cash. Test Systems announced the transaction is expected to "
        f"close in the first quarter of {year}, subject to shareholder approval. "
        "Test Systems announced a termination fee of $10 million is payable by Test Systems.",
    )
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["sensitivities"]["closing_window_basis"] == "disclosed_expected_quarter_end"
    assert assumptions["sensitivities"]["finite_event_effect_end"] == f"{year}-03-31"
    assert (
        "Event underwriting source term: close_date"
        not in candidate.research_priority["missing_core_evidence"]
    )


@pytest.mark.parametrize(
    "later_text",
    (
        "Test Systems (NASDAQ: TEST) confirmed reports that the transaction will not be completed "
        "are false; the merger remains on track.",
        "Test Systems (NASDAQ: TEST) announced a merger update: an unrelated supply agreement "
        "terminated today; the merger remains on track.",
        "Test Systems (NASDAQ: TEST) denied that it announced the merger agreement has been "
        "terminated; the merger remains on track.",
    ),
)
async def test_ambiguous_or_unrelated_later_source_requires_review_without_break(
    session: Session, later_text: str
) -> None:
    from quant_research.services.paper_case_check_context import _load_event_source_status
    from quant_research.services.paper_case_checks import evaluate_falsifiers

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    original_time = datetime.now(UTC) - timedelta(days=5)
    original = _raw_document(
        "corporate-monitor-ambiguous-origin",
        _event_text(
            "corporate_action",
            security.market_data_as_of.strftime("%B %-d, %Y"),
            (security.market_data_as_of + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    ).model_copy(
        update={
            "published_at": original_time,
            "first_seen_at": original_time,
            "retrieved_at": original_time,
            "effective_at": original_time,
        }
    )
    candidate = await event_candidate(session, _fixture_store(session), original)
    assert candidate is not None
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    update_time = original_time + timedelta(days=3)
    later = _raw_document("corporate-monitor-ambiguous-update", later_text).model_copy(
        update={
            "published_at": update_time,
            "first_seen_at": update_time,
            "retrieved_at": update_time,
            "effective_at": update_time,
        }
    )
    assert await ResearchPipeline(
        session, _fixture_store(session), DeterministicModelProvider()
    ).process_document(later)
    updated, failed = _load_event_source_status(session, {candidate.id: candidate})[candidate.id]
    assert (updated, failed) == (True, False)
    evaluated = evaluate_falsifiers(
        assumptions["falsifiers"],
        current_review_price=security.last_price,
        paper_mark=security.last_price,
        event_source_status_updated=updated,
        event_source_status_failed=failed,
        evaluated_at=datetime.now(UTC),
    )
    assert (
        next(item for item in evaluated if item["id"] == "event_source_failure_break")["status"]
        == "not_triggered"
    )
    assert (
        next(item for item in evaluated if item["id"] == "event_source_update_review")["status"]
        == "triggered"
    )


@pytest.mark.parametrize(
    ("family", "text", "blocker"),
    (
        (
            "capital-denied-completion",
            "Test Systems (NASDAQ: TEST) denied reports that it completed a share repurchase of "
            "$50 million for 5 million shares effective September 4, 2026.",
            "event_underwriting_missing_repurchase_cash",
        ),
        (
            "corporate-denied-agreement",
            "Test Systems (NASDAQ: TEST) denied reports of a merger agreement under which Test "
            "Systems stockholders will receive $50 per share in cash.",
            "event_underwriting_missing_cash_consideration_per_share",
        ),
    ),
)
async def test_denied_or_reported_event_clauses_are_not_source_terms(
    session: Session, family: str, text: str, blocker: str
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    _fundamentals(session, security)
    candidate = await _candidate(session, family, text)
    with pytest.raises(ResearchReadinessError, match=blocker):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


async def test_investing_customer_funding_is_deducted_once_from_event_cash_flow(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    day = security.market_data_as_of.strftime("%B %-d, %Y")
    candidate = await _candidate(
        session, "customer-funding", _event_text("capital_allocation", day, day)
    )
    before = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    fundamentals = session.scalar(
        select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
    )
    assert fundamentals is not None
    metrics = fundamentals.metrics | {
        "customer_cash_advance_funding_ltm": fundamentals.metrics["operating_cash_flow_ltm"]
        | {
            "value": "90000000",
            "concept": "NetCustomerCashAdvancesClassifiedInInvesting",
        },
        "customer_cash_advance_funding_coverage": {"status": "supported"},
    }
    successor = FundamentalSnapshot(
        security_id=security.id,
        as_of=utc_now(),
        period_end=fundamentals.period_end,
        fiscal_period=fundamentals.fiscal_period,
        metrics=metrics,
        source_document_ids=fundamentals.source_document_ids,
        calculation_version=fundamentals.calculation_version,
    )
    session.add(successor)
    session.flush()
    assert build_capital_structure(session, security, successor, successor.as_of)
    session.flush()
    after = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert (
        Decimal(before["sensitivities"]["base_fcff"]) - Decimal(after["sensitivities"]["base_fcff"])
    ) == Decimal("90000000")
    assert "customer_cash_advance_funding_ltm" in after["sensitivities"]["cash_flow_keys"]
    partial = FundamentalSnapshot(
        security_id=security.id,
        as_of=utc_now(),
        period_end=successor.period_end,
        fiscal_period=successor.fiscal_period,
        metrics=metrics | {"customer_cash_advance_funding_coverage": {"status": "partial"}},
        source_document_ids=successor.source_document_ids,
        calculation_version=successor.calculation_version,
    )
    session.add(partial)
    session.flush()
    assert build_capital_structure(session, security, partial, partial.as_of)
    session.flush()
    with pytest.raises(ResearchReadinessError, match="incomplete_customer_cash_advance_funding"):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


async def test_event_underwriting_ignores_snapshots_after_decision_clock(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    day = security.market_data_as_of.strftime("%B %-d, %Y")
    candidate = await _candidate(
        session, "future-snapshot", _event_text("capital_allocation", day, day)
    )
    before = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    eligible = session.scalar(
        select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
    )
    assert eligible is not None
    future = FundamentalSnapshot(
        security_id=security.id,
        as_of=utc_now() + timedelta(days=1),
        period_end=eligible.period_end,
        fiscal_period=eligible.fiscal_period,
        metrics=eligible.metrics
        | {
            "customer_cash_advance_funding_ltm": eligible.metrics["operating_cash_flow_ltm"]
            | {"value": "90000000", "concept": "NetCustomerCashAdvancesClassifiedInInvesting"},
            "customer_cash_advance_funding_coverage": {"status": "supported"},
        },
        source_document_ids=eligible.source_document_ids,
        calculation_version=eligible.calculation_version,
    )
    session.add(future)
    session.flush()
    assert build_capital_structure(session, security, future, future.as_of)
    session.flush()
    after = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert after["sensitivities"]["base_fcff"] == before["sensitivities"]["base_fcff"]
    assert "customer_cash_advance_funding_ltm" not in after["sensitivities"]["cash_flow_keys"]
    earliest = eligible.as_of - timedelta(seconds=1)
    monkeypatch.setattr("quant_research.services.event_underwriting.utc_now", lambda: earliest)
    with pytest.raises(
        ResearchReadinessError, match="event_underwriting_missing_current_common_equity_bridge"
    ):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


def _bounded_test_fundamentals(session: Session, security: Security) -> FundamentalSnapshot:
    """Synthetic complete liability presentation, using the real bounded-capital producer."""
    from copy import deepcopy

    _fundamentals(session, security)
    prior = session.scalar(
        select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
    )
    assert prior is not None
    metrics = deepcopy(prior.metrics)
    metrics.pop("debt_total")
    metrics.pop("interest_paid_ltm")
    metrics.pop("interest_paid", None)
    ledger = metrics["current_capital_reconciliation"]
    assert ledger["events"] == []
    ledger["anchors"]["debt_total"] = {}
    accession = metrics["cash"]["accession"]
    proof = {
        "contract": "sec-primary-financial-presentation.v1",
        "accession": accession,
        "raw_sha256": "a" * 64,
        "source_url": f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/"
        f"{accession.replace('-', '')}/filing.htm",
        "accepted_at": "2026-07-30T12:00:00+00:00",
    }
    rows = [
        {
            "label": "Acquisition deferred payments",
            "concept": "AcquisitionLiabilities",
            "value": "7720000",
        },
        {"label": "Other liabilities", "concept": "OtherLiabilities", "value": "1185000"},
    ]
    metrics["debt_upper_bound"] = {
        "status": "bounded_unclassified_liabilities",
        "reason": "includes_all_liabilities_not_proven_nonborrowings;not_reported_debt",
        "currency": "USD",
        "period_end": metrics["cash"]["end"],
        "upper_bound": "8905000",
        "unclassified_liabilities": rows,
        "primary_reconciliation": proof,
    }
    metrics["debt_balance_sheet_coverage"] = {
        "status": "no_separately_presented_borrowings",
        "total_liabilities": "8905000",
        "liability_rows": rows,
        "primary_reconciliation": proof,
    }
    successor = FundamentalSnapshot(
        security_id=security.id,
        as_of=utc_now(),
        period_end=prior.period_end,
        fiscal_period=prior.fiscal_period,
        metrics=metrics,
        source_document_ids=[accession],
        calculation_version=prior.calculation_version,
    )
    session.add(successor)
    session.flush()
    assert build_capital_structure(session, security, successor, successor.as_of)
    session.commit()
    return successor


@pytest.mark.parametrize("current_price", ["20", "49"])
async def test_bounded_cash_merger_uses_worst_endpoint_without_rejecting_research(
    session: Session, current_price: str
) -> None:
    from quant_research.db.models import ValuationRun
    from quant_research.domain.financials import TargetPriceContract
    from quant_research.services.fundamentals import capital_debt_assumption

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    fundamentals = _bounded_test_fundamentals(session, security)
    security.last_price = Decimal(current_price)
    day = security.market_data_as_of
    candidate = await _candidate(
        session,
        "bounded-merger",
        _event_text(
            "corporate_action",
            day.strftime("%B %-d, %Y"),
            (day + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    contract = TargetPriceContract.model_validate(assumptions["valuation_contract"])
    debt = contract.scenario.capital_structure.gross_debt
    assert debt.status.value == "assumed"
    assert debt.value == Decimal("8905000")
    assert debt.source_metric_ids == ("debt_upper_bound",)
    bound = capital_debt_assumption(fundamentals)
    assert bound is not None and debt.source.document == bound["accession"]
    assert "not reported debt" in debt.assumption_label
    assert contract.scenario.capital_structure.other_senior_claims.value == 0
    assert contract.scenario.selected_cash_flow.status.value == "assumed"
    assert "interest_paid_ltm" not in contract.scenario.selected_cash_flow.source_metric_ids
    assert "interest_paid_ltm" not in fundamentals.metrics
    assert "debt_total" not in fundamentals.metrics
    points = assumptions["sensitivities"]["debt_endpoints"]
    lower, upper = points
    assert Decimal(lower["downside_equity_value"]) - Decimal(
        upper["downside_equity_value"]
    ) == Decimal("8905000")
    assert lower["base_equity_value"] == upper["base_equity_value"]
    assert Decimal(upper["downside_equity_value"]) == contract.downside_equity_value.value
    research = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    assert research.valuation_run_id is not None
    valuation = session.get(ValuationRun, research.valuation_run_id)
    assert isinstance(valuation, ValuationRun)
    assert valuation.outputs["entry_ceiling"] == upper["derived_entry_ceiling"]
    assert assumptions["sensitivities"]["bounded_capital_decision_safe"] is (current_price == "20")
    assert upper["crosses_entry_ceiling"] is (current_price == "49")
    assert assumptions["valuation_role"] == "underwritten_target"


@pytest.mark.parametrize("family", ["earnings_guidance", "restructuring", "capital_allocation"])
async def test_bounded_capital_uses_worst_endpoint_for_fixed_stress_events(
    session: Session, family: str
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _bounded_test_fundamentals(session, security)
    day = security.market_data_as_of
    candidate = await _candidate(
        session,
        "bounded-event",
        _event_text(
            family,
            day.strftime("%B %-d, %Y"),
            (day + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    lower, upper = assumptions["sensitivities"]["debt_endpoints"]
    for key in ("base_equity_value", "downside_equity_value"):
        assert Decimal(lower[key]) - Decimal(upper[key]) == Decimal("8905000")
    assert Decimal(upper["derived_entry_ceiling"]) < Decimal(lower["derived_entry_ceiling"])
    snapshot = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    assert snapshot.valuation_run_id is not None


async def test_bounded_merger_rejects_ordering_that_only_holds_at_upper_debt(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _bounded_test_fundamentals(session, security)
    day = security.market_data_as_of
    close = day + timedelta(days=20)
    text = _event_text("corporate_action", day.strftime("%B %-d, %Y"), close.strftime("%B %-d, %Y"))
    # Fixture LTM owner cash is 360m - 60m economic capex - 24m SBC = 276m.
    # Its 20% stress is 220.8m, discounted flat for five years then at 2% terminal growth.
    stressed_cash = Decimal("220800000")
    failure_enterprise = sum(stressed_cash / Decimal("1.1") ** year for year in range(1, 6))
    failure_enterprise += stressed_cash * Decimal("1.02") / Decimal("0.08") / Decimal("1.1") ** 5
    midpoint = (
        failure_enterprise + Decimal("100000000") - Decimal("10000000") - Decimal("8905000") / 2
    ) / Decimal("100000000")
    # Price the cash offer between failure values at the two admissible debt endpoints.
    consideration = midpoint * (Decimal("1.10") ** (Decimal(20) / Decimal(365)))
    conflicting = await _candidate(
        session,
        "bounded-ordering-conflict",
        text.replace("$50 per share", f"${consideration:.8f} per share"),
    )
    with pytest.raises(
        ResearchReadinessError, match="bounded_capital_invalid_base_downside_ordering"
    ):
        lineage_aware_research_assumptions(
            session, conflicting, security, object_store=_fixture_store(session)
        )


@pytest.mark.parametrize("omit_disclosed_software", [False, True])
async def test_event_reconciles_original_capex_components_and_preserves_publication_lineage(
    session: Session, omit_disclosed_software: bool
) -> None:
    import json

    from quant_research.db.models import ValuationRun

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    prior = session.scalar(
        select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
    )
    assert prior is not None
    metrics = deepcopy(prior.metrics)
    capex = metrics["capital_expenditure_ltm"]
    capex["coverage"]["status"] = "ppe_only"
    if omit_disclosed_software:
        # The original statements still disclose software cash. Removing its
        # structured component cannot turn the remaining PPE rows into full capex.
        capex["components"].pop("capital_expenditure_software")
    successor = FundamentalSnapshot(
        security_id=security.id,
        as_of=datetime.now(UTC),
        period_end=prior.period_end,
        fiscal_period=prior.fiscal_period,
        metrics=metrics,
        source_document_ids=prior.source_document_ids,
        calculation_version=prior.calculation_version,
    )
    session.add(successor)
    session.flush()
    assert build_capital_structure(session, security, successor, successor.as_of)
    session.commit()
    day = security.market_data_as_of.strftime("%B %-d, %Y")
    candidate = await _candidate(
        session, "source-capex", _event_text("capital_allocation", day, day)
    )
    if omit_disclosed_software:
        with pytest.raises(ResearchReadinessError, match="incomplete_economic_capex"):
            lineage_aware_research_assumptions(
                session, candidate, security, object_store=_fixture_store(session)
            )
        return
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    coverage = assumptions["sensitivities"]["economic_capex_coverage"]
    assert coverage["status"] == "source_reconciled_components"
    resolution = coverage["primary_components_resolution"]
    assert resolution["reproduced_ltm"] is True
    assert set(resolution["period_resolutions"]) == {"annual", "current_ytd", "prior_ytd"}
    assert capex["value"] == "60000000"
    contract = assumptions["valuation_contract"]["scenario"]
    snapshot = contract["source_assumption_snapshot"]
    assert json.loads(snapshot["economic_capex_coverage"]) == coverage
    source = json.loads(snapshot["economic_capex_source"])
    assert json.loads(source["selected_metric"]["source"]["location"]) == capex
    assert len(source["source_metrics"]) >= 9
    assert successor.metrics["capital_expenditure_ltm"]["coverage"]["status"] == "ppe_only"
    research = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    assert research.valuation_run_id is not None
    valuation = session.get(ValuationRun, research.valuation_run_id)
    published = valuation.inputs["scenario"]
    assert (
        published["source_assumption_snapshot"]["economic_capex_source"]
        == snapshot["economic_capex_source"]
    )


@pytest.mark.parametrize("include_receipt", [False, True])
async def test_event_refresh_reuses_unchanged_decision_and_versions_new_inputs(
    session: Session, monkeypatch: pytest.MonkeyPatch, include_receipt: bool
) -> None:
    from quant_research.db.models import ResearchSnapshot, ValuationRun

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    if include_receipt:
        from tests.test_nonrecurring_operating_receipts import receipt_payload

        original = session.scalar(
            select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
        )
        assert original is not None
        receipt_source = FundamentalSnapshot(
            security_id=security.id,
            as_of=utc_now(),
            period_end=original.period_end,
            fiscal_period=original.fiscal_period,
            metrics=original.metrics
            | {
                "nonrecurring_operating_cash_receipts_ltm": receipt_payload(
                    original.metrics["operating_cash_flow_ltm"], "10000000"
                )
            },
            source_document_ids=original.source_document_ids,
            calculation_version=original.calculation_version,
        )
        session.add(receipt_source)
        session.flush()
        assert build_capital_structure(session, security, receipt_source, receipt_source.as_of)
    day = security.market_data_as_of
    candidate = await _candidate(
        session,
        "idempotent-merger",
        _event_text(
            "corporate_action",
            day.strftime("%B %-d, %Y"),
            (day + timedelta(days=20)).strftime("%B %-d, %Y"),
        ),
    )
    observed = datetime.now(UTC)
    monkeypatch.setattr("quant_research.services.event_underwriting.utc_now", lambda: observed)
    monkeypatch.setattr("quant_research.services.research_snapshots.utc_now", lambda: observed)
    monkeypatch.setattr("quant_research.services.research_valuation.utc_now", lambda: observed)
    workflow = _workflow(session)
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    first = workflow.create_research_snapshot(candidate.id, assumptions)
    observed += timedelta(seconds=30)
    repeated = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert repeated == assumptions
    reused = workflow.create_research_snapshot(candidate.id, repeated)
    assert reused.id == first.id and reused.valuation_run_id == first.valuation_run_id
    assert len(list(session.scalars(select(ResearchSnapshot)))) == 1
    assert len(list(session.scalars(select(ValuationRun)))) == 1

    security.last_price += Decimal("1")
    repriced = workflow.create_research_snapshot(
        candidate.id,
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        ),
    )
    assert repriced.version == first.version + 1
    assert repriced.valuation_run_id != first.valuation_run_id
    prior = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == security.id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    assert prior is not None
    amended = FundamentalSnapshot(
        security_id=security.id,
        as_of=observed,
        period_end=prior.period_end,
        fiscal_period=prior.fiscal_period,
        metrics=prior.metrics
        | {"revenue_ltm": prior.metrics["revenue_ltm"] | {"value": "1201000000"}},
        source_document_ids=[*prior.source_document_ids, "amended-source-filing"],
        calculation_version=prior.calculation_version,
    )
    session.add(amended)
    session.flush()
    assert build_capital_structure(session, security, amended, amended.as_of)
    changed_source = workflow.create_research_snapshot(
        candidate.id,
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        ),
    )
    assert changed_source.version == repriced.version + 1
    assert changed_source.valuation_run_id != repriced.valuation_run_id
    observed += timedelta(seconds=30)
    assert (
        workflow.create_research_snapshot(
            candidate.id,
            lineage_aware_research_assumptions(
                session, candidate, security, object_store=_fixture_store(session)
            ),
        ).id
        == changed_source.id
    )

    # Stable output identity never freezes admissibility at a formerly valid clock.
    observed += timedelta(days=600)
    with pytest.raises(ResearchReadinessError, match="stale_source_metric"):
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )


@pytest.mark.parametrize(
    "identity", ["unknown", "same_cik", "same_cik_unpadded", "ambiguous", "missing_cik", "future"]
)
@pytest.mark.parametrize("term", ["cash_consideration_per_share", "termination_fee"])
def test_associated_term_name_difference_alone_is_not_a_party_contradiction(
    session: Session, identity: str, term: str
) -> None:
    from quant_research.db.models import Document, Source
    from quant_research.services.event_underwriting import _reject_associated_party_contradiction

    issuer = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert issuer is not None
    now = datetime.now(UTC)
    if identity != "unknown":
        session.add(
            Security(
                ticker="ALIAS",
                name="Test Systems Corporation",
                exchange="NYSE",
                cik=str(int(issuer.cik))
                if identity == "same_cik_unpadded"
                else issuer.cik
                if identity == "same_cik"
                else None
                if identity == "missing_cik"
                else "0000654321",
                active_from=(now + timedelta(days=1)).date()
                if identity == "future"
                else issuer.active_from,
            )
        )
    if identity == "ambiguous":
        session.add(
            Security(
                ticker="OTHER",
                name="Test Systems Corporation",
                exchange="NYSE",
                cik="0000789123",
                active_from=issuer.active_from,
            )
        )
    session.flush()
    text = (
        "Test Systems signed a merger agreement under which Test Systems Corporation "
        "stockholders will receive $50 per share in cash."
        if term == "cash_consideration_per_share"
        else "A termination fee of $10 million is payable by Test Systems Corporation."
    )
    document = Document(
        source=Source(source_type=SourceType.SEC),
        provider_metadata={"form": "425"},
        published_at=now,
        normalized_text=text,
    )
    _reject_associated_party_contradiction(session, document, term, text, issuer)


async def _term_authentication_fixture(
    session: Session,
) -> tuple[dict[str, Any], ModelRun, list[EvidenceItem], Document]:
    candidate = await _candidate(
        session,
        "bounded-term-authentication",
        _event_text("capital_allocation", "September 1, 2026", ""),
    )
    terms, stored_run, _ = _model_run_terms(session, candidate)
    evidence = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )
    document = session.get(Document, evidence[0].document_id)
    assert document is not None
    # A transient request permits negative authentication cases without changing persisted lineage.
    run = ModelRun(id=uuid4(), request_payload=dict(stored_run.request_payload))
    return terms, run, evidence, document


async def test_term_authentication_queries_only_required_bound_evidence_documents(
    session: Session,
) -> None:
    terms, run, evidence, document = await _term_authentication_fixture(session)
    unrelated = await _candidate(
        session,
        "unrelated-term-authentication",
        _event_text("financing", "September 2, 2026", ""),
    )
    unrelated_evidence = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == unrelated.id))
    )
    unrelated_id = unrelated_evidence[0].document_id
    assert unrelated_id != document.id
    run.request_payload["term_document_ids"] = {"unused_term": str(unrelated_id)}
    queries: list[str] = []

    def capture(state: ORMExecuteState) -> None:
        if isinstance(state.statement, Select) and (
            state.statement.column_descriptions[0].get("entity") is Document
        ):
            queries.append(str(state.statement.compile(compile_kwargs={"literal_binds": True})))

    sqlalchemy_event.listen(session, "do_orm_execute", capture)
    try:
        assert _require_term_evidence(
            session,
            evidence + unrelated_evidence,
            terms,
            ("repurchase_cash", "repurchased_shares", "effective_date"),
            model_run=run,
        ) == [str(document.id)]
    finally:
        sqlalchemy_event.remove(session, "do_orm_execute", capture)
    assert len(queries) == 1
    assert "documents.id IN (" in queries[0]
    assert document.id.hex in queries[0].replace("-", "")
    assert unrelated_id is not None
    assert unrelated_id.hex not in queries[0].replace("-", "")


@pytest.mark.parametrize(
    "invalid",
    [
        "missing_binding",
        "malformed_binding",
        "unbound",
        "missing_document",
        "secondary",
        "linked_hash",
        "linked_run",
        "span",
        "missing_term",
        "inactive",
        "confidence",
        "non_core",
    ],
)
async def test_bounded_term_authentication_preserves_rejection(
    session: Session,
    invalid: str,
) -> None:
    terms, run, evidence, document = await _term_authentication_fixture(session)
    item = next(
        item for item in evidence if item.provenance.get("underwriting_term") == "repurchase_cash"
    )
    blocker = "event_underwriting_missing_primary_provenance:repurchase_cash"
    if invalid == "missing_binding":
        run.request_payload.pop("document_id")
        blocker = "event_underwriting_missing_event_document_binding"
    elif invalid == "malformed_binding":
        run.request_payload["term_document_ids"] = {"repurchase_cash": "invalid-uuid"}
    elif invalid == "unbound":
        run.request_payload["document_id"] = str(uuid4())
    elif invalid == "missing_document":
        item.document_id = uuid4()
        run.request_payload["document_id"] = str(item.document_id)
    elif invalid == "secondary":
        from quant_research.db.models import Source

        source = session.get(Source, document.source_id)
        assert source is not None
        source.evidence_tier = EvidenceTier.REPUTABLE_NEWS
        session.flush()
    elif invalid in {"linked_hash", "linked_run"}:
        run.request_payload.update(
            document_id=str(uuid4()),
            term_document_ids={"repurchase_cash": str(document.id)},
            source_document_hashes={str(document.id): document.normalized_text_sha256},
        )
        item.provenance = {**item.provenance, "linked_event_model_run_id": str(run.id)}
        if invalid == "linked_hash":
            run.request_payload["source_document_hashes"][str(document.id)] = "wrong-hash"
        else:
            item.provenance["linked_event_model_run_id"] = str(uuid4())
    elif invalid == "span":
        terms["repurchase_cash"]["evidence"]["text"] = "not the original source span"
        item.evidence_text = item.statement = "not the original source span"
    elif invalid == "missing_term":
        terms["repurchase_cash"] = None
        blocker = "event_underwriting_missing_repurchase_cash"
    elif invalid == "inactive":
        item.status = "superseded"
    elif invalid == "confidence":
        item.confidence = 0.69
    elif invalid == "non_core":
        item.role = EvidenceRole.CONFIRMATORY
    with session.no_autoflush, pytest.raises(ResearchReadinessError, match=blocker):
        _require_term_evidence(session, evidence, terms, ("repurchase_cash",), model_run=run)


async def test_bounded_term_authentication_accepts_authenticated_linked_document(
    session: Session,
) -> None:
    terms, run, evidence, document = await _term_authentication_fixture(session)
    run.request_payload.update(
        document_id=str(uuid4()),
        term_document_ids={"repurchase_cash": str(document.id)},
        source_document_hashes={str(document.id): document.normalized_text_sha256},
    )
    item = next(
        item for item in evidence if item.provenance.get("underwriting_term") == "repurchase_cash"
    )
    item.provenance = {**item.provenance, "linked_event_model_run_id": str(run.id)}
    assert _require_term_evidence(
        session, evidence, terms, ("repurchase_cash",), model_run=run
    ) == [str(document.id)]
