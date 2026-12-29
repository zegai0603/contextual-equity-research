from datetime import date, datetime, timedelta
from typing import Any

from quant_research.processing.share_basis import reconcile_share_basis


def market_ledger(
    start: date, end: date, observed_at: datetime, *, digest: str = "b" * 64
) -> dict[str, Any]:
    """A complete market-wide ledger receipt as one refresh pass stores it, without rows."""

    return {
        "contract": "share-actions.v1",
        "complete": True,
        "query_date_basis": "provider_process_date",
        "coverage_scope": "complete_provider_pagination_snapshot",
        "source": "alpaca_corporate_actions",
        "source_reference": f"alpaca_corporate_actions/{digest[:2]}/{digest}-{start}:{end}",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "observed_at": observed_at.isoformat(),
        "availability_basis": "observed",
    }


def ledger_action(
    ledger: dict[str, Any], identity: str, kind: str, *, process: date, **fields: Any
) -> dict[str, Any]:
    """One stored provider action row, shaped like the refresh writer's rows."""

    return {
        "id": identity,
        "type": kind,
        "initiating_symbol": fields.pop("symbol", "TEST"),
        "target_symbol": None,
        "currency": None,
        "effective_date": fields.pop("effective", process).isoformat(),
        "process_date": process.isoformat(),
        "cash": fields.pop("cash", "0"),
        "payable_date": None,
        "new_rate": None,
        "old_rate": None,
        "rate": None,
        "retrieved_at": ledger["observed_at"],
        "source_reference": f"{ledger['source_reference']}#{identity}",
        **fields,
    }


def share_basis_metrics(
    as_of: datetime, *, shares: str = "100000000", price_as_of: datetime | None = None
) -> dict[str, Any]:
    """Explicit source-valid empty corporate-action ledger for isolated test issuers."""

    fact = {
        "value": shares,
        "unit": "shares",
        "end": (as_of.date() - timedelta(days=60)).isoformat(),
        "filed": (as_of.date() - timedelta(days=30)).isoformat(),
        "accession": "0000123456-26-000001",
    }
    coverage = {
        "contract": "share-actions.v1",
        "complete": True,
        "start": (as_of.date() - timedelta(days=90)).isoformat(),
        "end": as_of.date().isoformat(),
        "source": "alpaca_corporate_actions",
        "source_reference": "fixture:complete-action-ledger",
        "observed_at": as_of.isoformat(),
        "availability_basis": "observed",
        "actions": [],
    }
    return {
        "current_shares": fact,
        "share_actions_coverage": coverage,
        "share_basis": reconcile_share_basis(
            fact,
            coverage,
            price_as_of=price_as_of or as_of,
            as_of=as_of,
        ),
    }
