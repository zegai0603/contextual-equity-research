from __future__ import annotations

import csv
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from quant_research.domain.source_schemas import SecurityInput


def _decimal(value: str | None) -> Decimal | None:
    return Decimal(value) if value else None


class CsvReferenceDataSource:
    """Point-in-time reference adapter for licensed or manually assembled universe files."""

    name = "reference_csv"

    def __init__(self, path: Path) -> None:
        self.path = path

    async def get_universe(self, as_of: date) -> list[SecurityInput]:
        with self.path.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        return [
            SecurityInput(
                ticker=row["ticker"].strip().upper(),
                name=row["name"].strip(),
                cik=row.get("cik") or None,
                exchange=row["exchange"].strip().upper(),
                sector=row.get("sector") or None,
                security_type=row.get("security_type") or "common_stock",
                adr_ratio=_decimal(row.get("adr_ratio")),
                adr_ratio_as_of=datetime.fromisoformat(row["adr_ratio_as_of"])
                if row.get("adr_ratio_as_of")
                else None,
                adr_ratio_source=row.get("adr_ratio_source") or None,
                active_from=date.fromisoformat(row["active_from"])
                if row.get("active_from")
                else as_of,
                active_to=date.fromisoformat(row["active_to"]) if row.get("active_to") else None,
                market_cap=_decimal(row.get("market_cap")),
                market_cap_as_of=datetime.fromisoformat(row["market_cap_as_of"])
                if row.get("market_cap_as_of")
                else None,
                market_cap_source=row.get("market_cap_source") or None,
                avg_daily_dollar_volume=_decimal(row.get("avg_daily_dollar_volume")),
                liquidity_as_of=datetime.fromisoformat(row["liquidity_as_of"])
                if row.get("liquidity_as_of")
                else None,
                liquidity_feed=row.get("liquidity_feed") or None,
                liquidity_observation_count=(
                    int(row["liquidity_observation_count"])
                    if row.get("liquidity_observation_count")
                    else None
                ),
                eligibility_price=_decimal(row.get("eligibility_price")),
                eligibility_price_as_of=datetime.fromisoformat(row["eligibility_price_as_of"])
                if row.get("eligibility_price_as_of")
                else None,
                last_price=_decimal(row.get("last_price")),
                market_data_as_of=datetime.fromisoformat(row["market_data_as_of"])
                if row.get("market_data_as_of")
                else None,
            )
            for row in rows
        ]
