"""Identical SEC sources normalize identically at a later cutoff within the reuse age.

The cross-session inventory renewal carries a full normalization's facts to a later
``as_of`` instead of normalizing again. These real filing packets show the output does not
move with the cutoff over the reuse age, and that the one input which does move with it here
(the 370-day current share count limit) is refused by the renewal's source-date guard first.
"""

import gzip
import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.services.filing_inventory_renewal import _companyfacts_date_crossing
from quant_research.services.fundamentals import (
    SEC_INVENTORY_RENEWAL_MAX_AGE,
    fundamental_decision_metrics,
)

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
FIXTURES = Path(__file__).parent / "fixtures"


def _wgo():
    folder = FIXTURES / "wgo_capex_category"
    packet = json.loads(gzip.decompress((folder / "packet.json.gz").read_bytes()))
    facts = json.loads(gzip.decompress((folder / "companyfacts-parsed.json.gz").read_bytes()))
    metadata = json.loads(gzip.decompress((folder / "original-metadata.json.gz").read_bytes()))
    raws = [
        RawDocument.model_validate(
            item
            | {"raw_bytes": gzip.decompress((folder / (item["provider_id"] + ".gz")).read_bytes())}
        )
        for item in metadata
    ]
    return facts, raws, datetime.fromisoformat(packet["fundamental"]["as_of"])


def _amn():
    from tests.test_amn_investing_capex import packet

    native, facts, raws = packet()
    return facts, raws, datetime.fromisoformat(native["fundamental"]["as_of"])


def _prg():
    from tests.test_prg_gross_principal import _packet

    facts, raws, cutoff, _ = _packet()
    return facts, raws, cutoff


def _prgs():
    from tests.test_prgs_investing_capex import _packet

    facts, raws, cutoff, _ = _packet()
    return facts, raws, cutoff


LOADERS = {"WGO": _wgo, "AMN": _amn, "PRG": _prg, "PRGS": _prgs}


@pytest.mark.parametrize("issuer", sorted(LOADERS))
def test_real_filings_normalize_identically_across_the_reuse_age(issuer):
    facts, raws, at = LOADERS[issuer]()
    base = normalize_companyfacts(facts, at, primary_documents=raws)
    assert base["financial_reporting_framework"]["framework"] == "us-gaap"
    expected = fundamental_decision_metrics(base)
    for days in (1, SEC_INVENTORY_RENEWAL_MAX_AGE.days):
        later = at + timedelta(days=days)
        # The renewal's XBRL guard accepts the window, and normalization agrees.
        assert _companyfacts_date_crossing(facts, at.date(), later.date()) is None
        moved = normalize_companyfacts(facts, later, primary_documents=raws)
        assert fundamental_decision_metrics(moved) == expected, (issuer, days)


def test_the_share_count_age_limit_is_refused_before_it_moves():
    facts, raws, at = _wgo()
    base = normalize_companyfacts(facts, at, primary_documents=raws)
    end = date.fromisoformat(base["current_shares"]["end"])
    last = datetime.combine(end + timedelta(days=370), time(12), tzinfo=UTC)
    after = last + timedelta(days=1)
    assert "current_shares" in normalize_companyfacts(facts, last, primary_documents=raws)
    assert "current_shares" not in normalize_companyfacts(facts, after, primary_documents=raws)
    assert _companyfacts_date_crossing(facts, last.date(), after.date()) == (
        "current_share_count_ages_out"
    )
    # Conservatively refused from the window that ends on the last valid day as well.
    assert _companyfacts_date_crossing(facts, (last - timedelta(days=1)).date(), last.date()) == (
        "current_share_count_ages_out"
    )
    quiet = last - timedelta(days=2)
    assert (
        _companyfacts_date_crossing(facts, (quiet - timedelta(days=4)).date(), quiet.date()) is None
    )
