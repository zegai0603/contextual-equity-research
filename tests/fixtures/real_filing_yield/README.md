# Real-filing yield sample

`cash_flow_sample.json.gz` (gzip `mtime=0`) holds cash-flow statement excerpts for 60 issuers
picked at random, not because they broke: the first 60 of the 1,405 issuers eligible on
2026-10-22 ordered by sha256 of their zero-padded CIK, skipping 6 with no single cash-flow
table to cut (EXK, CYD, ARIS, HAFN, PHIN) or no operating-cash period (BOBS). Each issuer keeps
the SEC primary documents behind the operating-cash periods of its latest snapshot, cut the same
way as `../investing_section_captions/` (html root attributes, the contexts and units the table
cites, and the table). 166 periods in all.

`tests/test_real_filing_yield.py` counts how many of those periods the investing-section reader
resolves and fails when the count drops below its recorded baseline. Fixtures built from issuers
that already failed prove a fix; this sample measures how much of the real universe gets
through, which is what the funnel depends on.

Measured on 2026-10-22: `sec-companyfacts.v26` resolved 7 of 166 periods (no issuer complete);
v27 resolves 31 (7 issuers complete). 112 of the 135 held periods stop at a single row the
classifier does not know, spread over about 40 distinct concept/caption pairs.
v28 reads standard non-capital elements (investments, notes, derivatives, trusts) by element and
carries other unknown rows worth under 5% of recognized capex: 76 periods, 22 issuers complete.

Rebuild (read-only, inside `dagster-code`): the builder script is kept in the project files at
`reliability/build_yield_sample.py`; run `python - 60 < build_yield_sample.py > sample.json.gz`.
A rebuilt sample needs a new baseline.
