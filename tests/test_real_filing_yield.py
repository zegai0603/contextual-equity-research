"""How much of a random sample of eligible issuers' real cash-flow statements the readers resolve.

Fixtures built from issuers that already broke prove a fix; they cannot show that a reader
holds most of the universe. This sample was drawn without regard to past failures
(fixtures/real_filing_yield/README.md), so its counts are a yield measure. The test fails when a
change resolves fewer periods than the recorded baseline; raise the baseline when a change
resolves more.
"""

import gzip
import json
from decimal import Decimal
from pathlib import Path

from quant_research.processing.companyfacts.investing import (
    IMMATERIAL_UNCLASSIFIED_INVESTING_SHARE,
    _non_capital_investing_classification,
    _primary_investing_section,
)
from quant_research.processing.inline_xbrl import parse_primary, primary_duration_rows

FIXTURE = Path(__file__).parent / "fixtures" / "real_filing_yield" / "cash_flow_sample.json.gz"
SAMPLE = json.loads(gzip.decompress(FIXTURE.read_bytes()))
# sec-companyfacts.v27 on 2026-10-22: 31 of 166 periods, every period for 7 of 60 issuers.
# v28 reads standard non-capital elements by element and carries other unknown rows under 5% of
# recognized capex instead of holding: 76 and 22.
# v29 reads PP&E and intangible purchases captioned "acquisition of" or "acquire" the asset
# (FORM, XPEL): 82 and 24.
BASELINE_PERIODS = 82
BASELINE_COMPLETE_ISSUERS = 24


def _resolved_periods() -> dict[str, list[bool]]:
    resolved: dict[str, list[bool]] = {}
    for ticker, item in SAMPLE.items():
        outcomes = resolved.setdefault(ticker, [])
        for filing in item["filings"]:
            soup = parse_primary(filing["excerpt"].encode()) if filing["excerpt"] else None
            for period in filing["periods"]:
                if soup is None:
                    outcomes.append(False)
                    continue
                contexts, units = primary_duration_rows(soup, period, item["cik"])
                tables = [
                    table
                    for table in soup.find_all("table")
                    if table.find(
                        "ix:nonfraction",
                        attrs={"name": f"us-gaap:{period['concept']}", "contextref": set(contexts)},
                    )
                ]
                outcomes.append(
                    len(tables) == 1
                    and _primary_investing_section(
                        tables[0], soup, period, item["cik"], contexts, units
                    )
                    is not None
                )
    return resolved


def test_sample_is_the_recorded_random_draw():
    assert len(SAMPLE) == 60
    assert sum(len(f["periods"]) for item in SAMPLE.values() for f in item["filings"]) == 166


def test_investing_reader_resolves_no_fewer_real_statements_than_its_baseline():
    resolved = _resolved_periods()
    periods = sum(sum(outcomes) for outcomes in resolved.values())
    complete = sum(all(outcomes) for outcomes in resolved.values())
    held = sorted(ticker for ticker, outcomes in resolved.items() if not all(outcomes))

    assert periods >= BASELINE_PERIODS, (
        f"the investing-section reader now resolves {periods} of 166 sampled periods, fewer "
        f"than the {BASELINE_PERIODS} baseline; issuers not fully resolved: {held}"
    )
    assert complete >= BASELINE_COMPLETE_ISSUERS, (
        f"only {complete} of 60 sampled issuers resolve every period "
        f"(baseline {BASELINE_COMPLETE_ISSUERS})"
    )
    # A gain must be recorded, so the next regression is measured from the new level.
    assert (periods, complete) == (BASELINE_PERIODS, BASELINE_COMPLETE_ISSUERS), (
        f"yield improved to {periods} periods and {complete} complete issuers: raise "
        "BASELINE_PERIODS and BASELINE_COMPLETE_ISSUERS in tests/test_real_filing_yield.py"
    )


def _sections(ticker: str, *, forecast: bool = False) -> dict[tuple[str, str], dict | None]:
    item = SAMPLE[ticker]
    sections = {}
    for filing in item["filings"]:
        soup = parse_primary(filing["excerpt"].encode())
        for period in filing["periods"]:
            contexts, units = primary_duration_rows(soup, period, item["cik"])
            (table,) = [
                table
                for table in soup.find_all("table")
                if table.find(
                    "ix:nonfraction",
                    attrs={"name": f"us-gaap:{period['concept']}", "contextref": set(contexts)},
                )
            ]
            sections[(period["start"], period["end"])] = _primary_investing_section(
                table, soup, period, item["cik"], contexts, units, forecast=forecast
            )
    return sections


def _unknown(section: dict) -> list[tuple[str, str]]:
    return [
        (row["source_text"], row["cash_value"])
        for row in section["investing_rows"]
        if row["classification"] == "immaterial_unclassified"
    ]


def test_an_unknown_row_far_below_capex_is_carried_with_its_bound():
    (section,) = _sections("COST").values()

    assert section is not None
    assert _unknown(section) == [("other investing activities, net", "34000000")]
    bound = section["immaterial_unclassified_bound"]
    assert bound["unclassified_cash"] == "34000000"
    assert Decimal(bound["unclassified_cash"]) <= IMMATERIAL_UNCLASSIFIED_INVESTING_SHARE * Decimal(
        bound["recognized_capital_expenditure"]
    )
    assert any(
        row["classification"].startswith("capital_expenditure_")
        for row in section["investing_rows"]
    )


def test_a_reported_zero_unknown_row_is_immaterial():
    sections = _sections("FBIN")

    assert all(section is not None for section in sections.values())
    assert _unknown(sections[("2024-12-29", "2025-12-27")]) == [
        ("other investing activities, net", "0")
    ]


def test_a_material_unknown_row_still_holds():
    # Sale-leaseback proceeds of about 38% of recognized capex: too large to carry as noise.
    assert all(section is None for section in _sections("LTH").values())


def test_a_standard_non_capital_element_is_read_whatever_its_size():
    # Purchases of investments 57 times recognized capex, captioned in the filer's own words.
    for section in _sections("ACLS").values():
        assert section is not None
        assert (
            "non_capital_investing",
            "purchases of short-term and long-term investments",
        ) in [(row["classification"], row["source_text"]) for row in section["investing_rows"]]


def _row(concept: str, caption: str, cash: str, tagged: str, **overrides) -> dict:
    return {
        "concept": concept,
        "qname": f"us-gaap:{concept}",
        "namespace_uri": "http://fasb.org/us-gaap/2025",
        "source_text": caption,
        "cash_value": cash,
        "value": tagged,
    } | overrides


def test_non_capital_elements_need_their_direction_and_a_non_productive_caption():
    read = _non_capital_investing_classification
    assert read(_row("PaymentsToAcquireInvestments", "purchases", "-5", "5")) == (
        "non_capital_investing"
    )
    assert read(_row("ProceedsFromCollectionOfNotesReceivable", "repayment", "5", "5"))
    assert read(_row("PaymentsForProceedsFromHedgeInvestingActivities", "hedges", "7", "-7"))
    # A payment shown as a receipt, a caption naming productive assets, an issuer element, an
    # unlisted element and a lookalike namespace all stay unknown.
    assert read(_row("PaymentsToAcquireInvestments", "purchases", "5", "5")) is None
    assert read(_row("PaymentsToAcquireInvestments", "investments in software", "-5", "5")) is None
    assert (
        read(_row("PaymentsToAcquireInvestments", "purchases", "-5", "5", qname="x:Payments"))
        is None
    )
    assert read(_row("PaymentsForProceedsFromOtherInvestingActivities", "other", "1", "-1")) is None
    assert (
        read(
            _row(
                "PaymentsToAcquireInvestments",
                "purchases",
                "-5",
                "5",
                namespace_uri="urn:lookalike",
            )
        )
        is None
    )


def test_an_unknown_row_with_no_recognized_capex_still_holds():
    # The PP&E purchase caption itself is unknown, so there is no capex to measure it against.
    assert all(section is None for section in _sections("BJ").values())


def test_forecast_sections_do_not_carry_unknown_rows():
    assert all(section is None for section in _sections("COST", forecast=True).values())
