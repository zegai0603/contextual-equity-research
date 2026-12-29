from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from quant_research.db.models import SecurityEligibilitySnapshot
from quant_research.processing.ifrs_parent_earnings import annual_ifrs_parent
from quant_research.services.fundamentals import _apply_depositary_receipt, listed_share_count
from tests.test_eligibility_contract import _security
from tests.test_ifrs_parent_earnings import CUTOFF, ISSUER, annual

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


def setup(session):
    raw = annual()
    receipt = annual_ifrs_parent(raw, ISSUER, CUTOFF)["depositary_receipt"]
    security = _security("NOK")
    security.cik = ISSUER
    security.exchange = "NYSE"
    session.add(security)
    session.flush()
    return security, raw, receipt


def test_primary_listing_entitlement_updates_ordinary_security_and_history(session):
    security, raw, receipt = setup(session)
    _apply_depositary_receipt(session, security, receipt, [raw], CUTOFF)
    assert security.security_type == "adr" and security.adr_ratio == 1
    assert security.adr_ratio_source.startswith("sec-ads:")
    assert security.market_cap is None
    assert listed_share_count(security, Decimal("5598644598")) == Decimal("5598644598")
    session.flush()
    snapshots = list(
        session.scalars(
            select(SecurityEligibilitySnapshot).where(
                SecurityEligibilitySnapshot.security_id == security.id
            )
        )
    )
    assert len(snapshots) == 1 and snapshots[0].adr_ratio == 1
    _apply_depositary_receipt(session, security, receipt, [raw], CUTOFF)
    session.flush()
    assert (
        len(
            list(
                session.scalars(
                    select(SecurityEligibilitySnapshot).where(
                        SecurityEligibilitySnapshot.security_id == security.id
                    )
                )
            )
        )
        == 1
    )


@pytest.mark.parametrize("damage", ["ratio", "ticker", "issuer", "future", "hash", "source_rows"])
def test_unreproduced_listing_receipt_cannot_change_security(session, damage):
    security, raw, receipt = setup(session)
    receipt = deepcopy(receipt)
    if damage == "ratio":
        receipt["ordinary_per_ads"] = "2"
    elif damage == "ticker":
        receipt["ticker"] = "OTHER"
    elif damage == "issuer":
        receipt["issuer_cik"] = "0000000001"
    elif damage == "future":
        receipt["observed_at"] = "2036-01-01T00:00:00+00:00"
    elif damage == "hash":
        receipt["source_proof"]["raw_sha256"] = "0" * 64
    else:
        receipt["source_rows"] = {}
    with pytest.raises(ValueError):
        _apply_depositary_receipt(session, security, receipt, [raw], CUTOFF)
    assert security.security_type == "common_stock" and security.adr_ratio is None


@pytest.mark.parametrize("ratio", [Decimal(1), Decimal(2)])
def test_old_annual_receipt_never_overwrites_later_entitlement(session, ratio):
    security, raw, receipt = setup(session)
    security.security_type = "adr"
    security.adr_ratio = ratio
    security.adr_ratio_source = "later-authenticated-source"
    later = datetime.fromisoformat(receipt["observed_at"]) + timedelta(minutes=1)
    assert later <= CUTOFF
    security.adr_ratio_as_of = later
    if ratio == 2:
        with pytest.raises(ValueError, match="conflicts"):
            _apply_depositary_receipt(session, security, receipt, [raw], CUTOFF)
    else:
        _apply_depositary_receipt(session, security, receipt, [raw], CUTOFF)
    assert security.adr_ratio == ratio
    assert security.adr_ratio_source == "later-authenticated-source"
    assert security.adr_ratio_as_of == later
