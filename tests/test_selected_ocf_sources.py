"""Selected cash-flow operands must have originals even before the claims window."""

import gzip
import json
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.adapters.sec import issuer_filing_manifest
from quant_research.processing.companyfacts.facts import XBRL_METRICS, _latest_ltm_fact
from quant_research.processing.companyfacts.normalization import (
    primary_financial_reconciliation_accessions,
)

FIXTURE = Path(__file__).parent / "fixtures" / "selected_ocf_sources"
ANNUAL = "0000077360-26-000007"
CURRENT = "0000077360-26-000027"


def _source():
    metadata = json.loads((FIXTURE / "PNR-source.json").read_text())
    raw = gzip.decompress((FIXTURE / "PNR-companyfacts.json.gz").read_bytes())
    assert sha256(raw).hexdigest() == metadata["sha256"]
    return json.loads(raw), datetime.fromisoformat(metadata["cutoff"]), metadata


def _submissions():
    # A controlled metadata envelope uses the original selected accession/filing dates.
    return {
        "cik": 77360,
        "filings": {
            "recent": {
                "accessionNumber": [CURRENT, ANNUAL],
                "form": ["10-Q", "10-K"],
                "acceptanceDateTime": ["2026-04-28T12:00:00Z", "2026-02-24T12:00:00Z"],
                "primaryDocument": ["quarter.htm", "annual.htm"],
            }
        },
    }


def test_authentic_debt_complete_issuer_requires_all_selected_ltm_operands():
    facts, cutoff, metadata = _source()
    selected = _latest_ltm_fact(facts, XBRL_METRICS["operating_cash_flow"], cutoff)
    assert selected["value"] == metadata["selected_operating"]["value"] == "786300000"
    assert {row["accession"] for row in selected["components"].values()} == {ANNUAL, CURRENT}
    assert ANNUAL not in metadata["before_listed_accessions"]
    required = primary_financial_reconciliation_accessions(facts, cutoff)
    assert {ANNUAL, CURRENT} <= required
    manifest = issuer_filing_manifest(_submissions(), "77360", cutoff, required_accessions=required)
    assert manifest.metadata_complete
    assert {filing.accession for filing in manifest.filings} == {ANNUAL, CURRENT}
    assert manifest.latest_periodic_accession == CURRENT


def test_annual_only_source_and_future_filing_cutoff_are_preserved():
    facts, _, _ = _source()
    required = primary_financial_reconciliation_accessions(facts, datetime(2026, 3, 1, tzinfo=UTC))
    assert ANNUAL in required
    assert CURRENT not in required


def test_mismatched_comparative_source_keeps_annual_fallback():
    facts, cutoff, _ = _source()
    rows = [
        row
        for concept in XBRL_METRICS["operating_cash_flow"]
        for row in facts["facts"]["us-gaap"].get(concept, {}).get("units", {}).get("USD", [])
    ]
    prior = "0000077360-25-000027"
    # Controlled provenance revision: preserve values/periods, split the comparative's source.
    for row in rows:
        if row.get("start") == "2025-01-01" and row.get("end") == "2025-03-31":
            row["accn"] = prior
    selected = _latest_ltm_fact(facts, XBRL_METRICS["operating_cash_flow"], cutoff)
    assert selected is None  # Do not manufacture a same-filing comparative series.
    required = primary_financial_reconciliation_accessions(facts, cutoff)
    assert ANNUAL in required
    assert prior not in required


@pytest.mark.parametrize("condition", ["absent", "future", "private"])
def test_required_original_unavailable_cannot_claim_complete_manifest(condition):
    submissions = deepcopy(_submissions())
    cutoff = datetime(2026, 10, 12, tzinfo=UTC)
    kwargs = {}
    if condition == "absent":
        for rows in submissions["filings"]["recent"].values():
            rows.pop()
    elif condition == "future":
        submissions["filings"]["recent"]["acceptanceDateTime"][1] = "2026-10-13T12:00:00Z"
    else:
        kwargs["public_availability_overrides"] = {ANNUAL: datetime(2026, 10, 13, tzinfo=UTC)}
    manifest = issuer_filing_manifest(
        submissions, "77360", cutoff, required_accessions=frozenset({ANNUAL}), **kwargs
    )
    assert not manifest.metadata_complete
    assert "required_financial_filing_unavailable" in manifest.incomplete_reason
    assert ANNUAL in manifest.incomplete_reason
