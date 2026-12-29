from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from quant_research.domain.enums import EventArchetype, EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument, SecurityInput
from quant_research.processing.classify import classify_archetype
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.processing.normalize import normalize_document

MOS_DEBT_TENDER = (
    "THE MOSAIC COMPANY\n"
    "On August 17, 2026, The Mosaic Company issued a press release announcing the "
    "expiration and results of the previously announced cash tender offers for certain "
    "of its debt securities."
)
HLN_OWN_SHARES = (
    "HALEON PLC\n"
    "17 August 2026 - Transactions in own shares\n"
    "Date of purchase: 11 August 2026\n"
    "Number of Shares purchased: | 1,548,206 | 1,012,416 | 945,190 | 494,188\n"
    "Highest price paid per Share (p): | 367.0000 | 367.0000 | 367.0000 | 367.0000\n"
    "Lowest price paid per Share (p): | 363.6000 | 363.6000 | 363.6000 | 363.6000"
)
TTMI_ACQUISITION_FINANCING = (
    "TTM TECHNOLOGIES, INC.\n"
    "On August 17, 2026, the Company issued a press release announcing that it has signed "
    "the Purchase Agreement under which the Buyer will acquire Epiq Solutions from the Seller. "
    "Debt Commitment Letter. The Commitment Parties have committed to provide and arrange "
    "an $800 million term loan facility to finance the acquisition."
)
EMAT_GENERIC_10Q = (
    "FORM 10-Q QUARTERLY REPORT PURSUANT TO SECTION 13 OR 15(d) OF THE SECURITIES "
    "EXCHANGE ACT OF 1934. Evolution Metals & Technologies Corp. "
    "Expectations regarding future business plans, expansion and acquisition plans or "
    "objectives, prospective performance and opportunities. Risks relating to the integration "
    "of operations following our business combination."
)
MEDS_GENERIC_10Q = (
    "FORM 10-Q QUARTERLY REPORT PURSUANT TO SECTION 13 OR 15(d) OF THE SECURITIES "
    "EXCHANGE ACT OF 1934. DataMeds AI, Inc. In June 2024, the Company closed on the "
    "acquisition of Wood Sage. Goodwill represents the excess of the cost over the fair market "
    "value of net assets acquired in business combinations."
)
SAFX_GENERIC_10Q = (
    "FORM 10-Q QUARTERLY REPORT PURSUANT TO SECTION 13 OR 15(d) OF THE SECURITIES "
    "EXCHANGE ACT OF 1934. XCF Global, Inc. Forward-looking statements include anticipated "
    "financial impacts of the recently completed Business Combination we completed in 2025, "
    "as well as the future performance of the proposed tri-party merger."
)


def _document(text: str, title: str, *, cik: str = "0001285785"):
    timestamp = datetime(2026, 8, 17, 12, tzinfo=UTC)
    return normalize_document(
        RawDocument(
            provider_id=title,
            source_name="sec",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=f"https://www.sec.gov/Archives/edgar/data/{cik}/filing.htm",
            title=title,
            raw_bytes=text.encode(),
            content_type="text/plain",
            published_at=timestamp,
            first_seen_at=timestamp,
            retrieved_at=timestamp,
            effective_at=timestamp,
        )
    )


def _security(ticker: str, name: str, cik: str) -> SecurityInput:
    return SecurityInput(
        ticker=ticker,
        name=name,
        cik=cik,
        exchange="NYSE",
        active_from=date(2020, 1, 1),
        market_cap=Decimal("1000000000"),
        avg_daily_dollar_volume=Decimal("10000000"),
        last_price=Decimal("10"),
        market_data_as_of=datetime(2026, 8, 17, 12, tzinfo=UTC),
    )


def test_validated_event_examples_use_specific_current_event_semantics() -> None:
    assert classify_archetype(MOS_DEBT_TENDER) == (
        EventArchetype.FINANCING,
        "debt_tender",
        0.93,
    )
    assert classify_archetype(HLN_OWN_SHARES) == (
        EventArchetype.CAPITAL_ALLOCATION,
        "share_repurchase",
        0.93,
    )
    assert classify_archetype(TTMI_ACQUISITION_FINANCING) == (
        EventArchetype.CORPORATE_ACTION,
        "acquisition_financing",
        0.94,
    )


def test_generic_periodic_filings_do_not_become_merger_events() -> None:
    for text in (EMAT_GENERIC_10Q, MEDS_GENERIC_10Q, SAFX_GENERIC_10Q):
        archetype, subtype, confidence = classify_archetype(text)
        assert archetype != EventArchetype.CORPORATE_ACTION
        assert subtype == "periodic_filing_no_current_event"
        assert confidence == 0.30


async def test_exact_spans_and_units_are_preserved() -> None:
    provider = DeterministicModelProvider()
    cases = (
        (
            MOS_DEBT_TENDER,
            "8-K - MOSAIC CO (0001285785) (Filer)",
            _security("MOS", "The Mosaic Company", "0001285785"),
            EventArchetype.FINANCING,
        ),
        (
            HLN_OWN_SHARES,
            "6-K - Haleon plc (0001900304) (Filer)",
            _security("HLN", "Haleon plc", "0001900304"),
            EventArchetype.CAPITAL_ALLOCATION,
        ),
        (
            TTMI_ACQUISITION_FINANCING,
            "8-K - TTM TECHNOLOGIES INC (0001116942) (Filer)",
            _security("TTMI", "TTM Technologies, Inc.", "0001116942"),
            EventArchetype.CORPORATE_ACTION,
        ),
    )
    for text, title, security, expected in cases:
        document = _document(text, title, cik=security.cik or "")
        event = await provider.extract(document, [security])
        assert event.archetype == expected
        assert event.claims
        assert all(
            document.text[claim.evidence.start : claim.evidence.end] == claim.evidence.text
            for claim in event.claims
        )
    mos_document = _document(MOS_DEBT_TENDER, "8-K - MOSAIC CO (Filer)")
    mos_event = await provider.extract(
        mos_document, [_security("MOS", "The Mosaic Company", "0001285785")]
    )
    debt_claim = next(claim for claim in mos_event.claims if claim.metric == "debt")
    assert debt_claim.value is None  # publication year is not debt principal
    hln_document = _document(HLN_OWN_SHARES, "6-K - Haleon plc (Filer)", cik="0001900304")
    hln_event = await provider.extract(hln_document, [_security("HLN", "Haleon plc", "0001900304")])
    shares = next(
        claim
        for claim in hln_event.claims
        if claim.metric == "share_count" and claim.value is not None
    )
    assert shares.value == Decimal("1548206")
    assert shares.unit == "shares"


def test_positive_current_event_controls_remain_classified() -> None:
    assert (
        classify_archetype(
            "The company reported quarterly financial results and raised "
            "full-year revenue guidance."
        )[0]
        == EventArchetype.EARNINGS_GUIDANCE
    )
    assert (
        classify_archetype(
            "The company announced it entered into a merger agreement to acquire Target Corp."
        )[0]
        == EventArchetype.CORPORATE_ACTION
    )
    assert (
        classify_archetype(
            "The company announced a refinancing of its existing senior notes and credit facility."
        )[0]
        == EventArchetype.FINANCING
    )
    assert classify_archetype(
        "The company announced the resignation of its chief financial officer."
    ) == (EventArchetype.CORPORATE_ACTION, "resignation", 0.88)
