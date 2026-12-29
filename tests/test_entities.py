from datetime import date

from quant_research.domain.source_schemas import SecurityInput
from quant_research.processing.entities import EntityResolver, sec_archive_cik


def _security(ticker: str, name: str, cik: str) -> SecurityInput:
    return SecurityInput(
        ticker=ticker,
        name=name,
        cik=cik,
        exchange="NYSE",
        active_from=date(2020, 1, 1),
    )


def test_sec_archive_cik_is_authoritative_for_entity_resolution() -> None:
    resolver = EntityResolver(
        [
            _security("RH", "RH", "0001528849"),
            _security("NOTE", "FiscalNote Holdings, Inc.", "0001823466"),
        ]
    )
    url = "https://www.sec.gov/Archives/edgar/data/1823466/filing.htm"

    matches = resolver.resolve(
        "RH appears incidentally in a FiscalNote Holdings filing.",
        date(2026, 8, 11),
        authoritative_cik=sec_archive_cik(url),
    )

    assert [(match.ticker, match.confidence) for match in matches] == [("NOTE", 1.0)]


def test_short_company_name_is_not_an_ordinary_substring_match() -> None:
    resolver = EntityResolver([_security("RH", "RH", "0001528849")])

    assert resolver.resolve("The other holdings were unchanged.", date(2026, 8, 11)) == []
    assert resolver.resolve("RH (NYSE: RH) reported results.", date(2026, 8, 11))[0].ticker == "RH"


def test_informative_company_name_remains_a_valid_match() -> None:
    resolver = EntityResolver([_security("TEST", "Test Systems", "0000123456")])

    match = resolver.resolve("Test Systems reported results.", date(2026, 8, 11))[0]

    assert match.ticker == "TEST"
    assert match.confidence == 0.96
