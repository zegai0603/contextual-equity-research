from __future__ import annotations

from datetime import date, datetime
from typing import Protocol

from quant_research.domain.source_schemas import (
    ExtractedEvent,
    MarketBar,
    NormalizedDocument,
    RawDocument,
    SecurityInput,
)


class DocumentSource(Protocol):
    name: str

    async def poll(self, cursor: datetime | None = None) -> list[RawDocument]: ...


class MarketDataSource(Protocol):
    name: str

    async def get_bars(
        self, symbols: list[str], start: datetime, end: datetime, timeframe: str = "1Day"
    ) -> list[MarketBar]: ...


class ReferenceDataSource(Protocol):
    name: str

    async def get_universe(self, as_of: date) -> list[SecurityInput]: ...


class ModelProvider(Protocol):
    name: str

    async def extract(
        self, document: NormalizedDocument, securities: list[SecurityInput]
    ) -> ExtractedEvent: ...
