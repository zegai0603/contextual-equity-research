from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from quant_research.adapters.alpaca import AlpacaAssetReference
from quant_research.config import Settings
from quant_research.db.models import Security, SecurityEligibilitySnapshot
from quant_research.domain.source_schemas import SecurityInput
from quant_research.orchestration import market_refresh_assets as assets
from quant_research.services.universe import assess_security_eligibility, infer_security_type

NAMES = {
    "FNGD": "MicroSectors FANG+ Index -3X Inverse Leveraged ETNs due January 8, 2038",
    "FNGU": "MicroSectors FANG+ 3x Leveraged ETNs due February 17, 2045",
}


@pytest.mark.parametrize(
    "name",
    [
        *NAMES.values(),
        "Issuer ETN",
        "Issuer ETNs, Series A",
        "Issuer (ETN)",
        "Issuer exchange traded note",
        "Issuer exchange-traded notes",
    ],
)
def test_explicit_note_labels_are_excluded(name):
    assert infer_security_type(name) == "etf"


@pytest.mark.parametrize(
    "name",
    [
        "BANK OF MONTREAL /CAN/",
        "ETNetwork Common Stock",
        "Etna Corporation",
        "Notes Software Common Stock",
        "Unit Corporation Common Stock",
    ],
)
def test_ordinary_company_names_do_not_become_notes(name):
    assert infer_security_type(name) == "common_stock"


def test_ordinary_reference_refresh_corrects_persisted_note_type(session, monkeypatch):
    today = datetime.now(UTC).date()
    names = NAMES | {"BMO": "Bank of Montreal Common Stock"}
    prior_ids = {}
    for ticker in names:
        row = Security(
            ticker=ticker,
            name="BANK OF MONTREAL /CAN/",
            cik="0000927971",
            exchange="NYSE",
            security_type="common_stock",
            active_from=today,
        )
        session.add(row)
        session.flush()
        prior_ids[ticker] = row.id
    session.commit()
    # Keep the real provider-coverage floors and ordinary persistence path.
    names |= {f"REF{i}": f"Reference Company {i}" for i in range(1000)}
    identities = [
        SecurityInput(
            ticker=ticker,
            name="BANK OF MONTREAL /CAN/",
            cik="0000927971",
            exchange="NYSE",
            active_from=today,
        )
        for ticker in names
    ]
    references = {
        ticker: AlpacaAssetReference(ticker, name, "ARCA", "us_equity")
        for ticker, name in names.items()
    }

    class Reference:
        def __init__(self, *args, **kwargs):
            self.client = self

        async def close(self):
            pass

        async def get_universe(self, as_of):
            return identities

        async def get_tradable_asset_references(self):
            return references

        async def get_directory(self):
            raise TimeoutError("optional directory unavailable in ETN-only fixture")

    monkeypatch.setattr(assets, "SecTickerReferenceSource", Reference)
    monkeypatch.setattr(assets, "AlpacaMarketDataSource", Reference)
    monkeypatch.setattr(assets, "NasdaqDirectorySource", Reference)
    monkeypatch.setattr(assets, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(
        assets,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            sec_user_agent="fixture",
            alpaca_api_key="fixture",
            alpaca_api_secret="fixture",
        ),
    )
    context = SimpleNamespace(add_output_metadata=lambda result: None)
    refresh = assets.daily_reference_refresh.op.compute_fn.decorated_fn.__wrapped__
    result = refresh(context)
    assert result["reference_mode"] == "fresh_sec"
    for ticker, security_id in prior_ids.items():
        row = session.get(Security, security_id)
        assert row.active_to is None
        assert row.security_type == ("common_stock" if ticker == "BMO" else "etf")
        snapshot = session.scalar(
            select(SecurityEligibilitySnapshot)
            .where(SecurityEligibilitySnapshot.security_id == security_id)
            .order_by(SecurityEligibilitySnapshot.captured_at.desc())
            .limit(1)
        )
        assert snapshot.security_type == row.security_type
        assert (
            "unsupported_security_type" in assess_security_eligibility(row).policy_failures
        ) == (ticker != "BMO")
    assert refresh(context)["identity_changes"] == 0
