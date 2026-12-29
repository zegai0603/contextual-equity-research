from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID, uuid4

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from quant_research.clock import utc_datetime, utc_now
from quant_research.db.models import PriceBar, Security
from quant_research.domain.source_schemas import MarketBar
from quant_research.services.daily_bars import available_price_bar_predicate
from quant_research.services.market_calendar import (
    daily_observation_available_at,
    latest_completed_us_equity_session,
)

PRICE_RECONCILIATION_MAX_TARGETS = 15_000
PRICE_RECONCILIATION_BATCH_SIZE = 2_000
CANONICAL_FEED_PRIORITY = {
    "sip": 300,
    "databento_equs_summary_1d": 200,
    "iex": 100,
}


@dataclass(frozen=True)
class CanonicalPriceReconciliation:
    targeted: int
    current: int
    updated: int
    initialized: int
    regressions_repaired: int
    equal_timestamp_corrected: int
    preserved_newer: int
    unavailable_tickers: tuple[str, ...]

    def as_metrics(self) -> dict[str, object]:
        return {
            "targeted": self.targeted,
            "current": self.current,
            "updated": self.updated,
            "initialized": self.initialized,
            "regressions_repaired": self.regressions_repaired,
            "equal_timestamp_corrected": self.equal_timestamp_corrected,
            "preserved_newer": self.preserved_newer,
            "unavailable_count": len(self.unavailable_tickers),
            "unavailable_ticker_samples": list(self.unavailable_tickers[:25]),
        }


@dataclass(frozen=True)
class _CanonicalPrice:
    security_id: UUID
    timestamp: datetime
    close: Decimal
    feed: str


def _chunks[T](values: list[T], size: int) -> Iterable[list[T]]:
    for offset in range(0, len(values), size):
        yield values[offset : offset + size]


def persist_price_bars(
    session: Session,
    bars: list[MarketBar],
    securities_by_ticker: dict[str, Security],
    *,
    observed_at: datetime | None = None,
) -> int:
    """Persist the latest captured daily observations, preserving identical generations."""

    now = utc_now()
    observed = utc_datetime(observed_at or now)
    if observed > utc_datetime(now):
        raise ValueError("market acquisition clock is in the future")
    completed = latest_completed_us_equity_session(observed)
    available = {
        (utc_datetime(bar.timestamp), bar.delay_seconds): daily_observation_available_at(
            bar.timestamp, delay_seconds=bar.delay_seconds
        )
        for bar in bars
    }
    rows = [
        {
            "id": uuid4(),
            "security_id": securities_by_ticker[bar.ticker].id,
            "timestamp": bar.timestamp,
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
            "feed": bar.feed,
            "delay_seconds": bar.delay_seconds,
            "created_at": now,
        }
        for bar in bars
        if bar.ticker in securities_by_ticker
        and utc_datetime(bar.timestamp).date() <= completed
        and available[(utc_datetime(bar.timestamp), bar.delay_seconds)] <= observed
    ]
    inserted = 0
    dialect = session.get_bind().dialect.name
    for chunk in _chunks(rows, 2_000):
        if dialect not in {"postgresql", "sqlite"}:
            raise RuntimeError(f"unsupported database dialect for idempotent bars: {dialect}")
        statement = (postgresql_insert if dialect == "postgresql" else sqlite_insert)(
            PriceBar
        ).values(chunk)
        source = statement.excluded
        clocks = {
            (cast(datetime, row["timestamp"]), cast(int, row["delay_seconds"])) for row in chunk
        }
        completion = case(
            *(
                (
                    and_(source.timestamp == timestamp, source.delay_seconds == delay),
                    available[(utc_datetime(timestamp), delay)],
                )
                for timestamp, delay in sorted(clocks)
            )
        )
        result = session.execute(
            statement.on_conflict_do_update(
                index_elements=["security_id", "timestamp", "feed"],
                set_={
                    key: getattr(source, key)
                    for key in (
                        "open",
                        "high",
                        "low",
                        "close",
                        "volume",
                        "delay_seconds",
                        "created_at",
                    )
                },
                # A usable session can still gain extended volume or a corrected close.
                where=and_(
                    PriceBar.delay_seconds == source.delay_seconds,
                    PriceBar.created_at < observed,
                    or_(
                        PriceBar.created_at < completion,
                        *(
                            getattr(PriceBar, key) != getattr(source, key)
                            for key in ("open", "high", "low", "close", "volume")
                        ),
                    ),
                ),
            )
            .returning(PriceBar)
            .execution_options(populate_existing=True)
        )
        incoming_ids = {row["id"] for row in chunk}
        inserted += sum(bar.id in incoming_ids for bar in result.scalars())

    latest: dict[str, MarketBar] = {}
    for bar in bars:
        current = latest.get(bar.ticker)
        if bar.ticker in securities_by_ticker and (
            current is None or _preferred_market_bar(bar, current)
        ):
            latest[bar.ticker] = bar
    for ticker, bar in latest.items():
        security = securities_by_ticker[ticker]
        existing_at = (
            utc_datetime(security.market_data_as_of)
            if security.market_data_as_of is not None
            else None
        )
        observed_at = utc_datetime(bar.timestamp)
        # Security does not store feed provenance. A same-time observation therefore cannot
        # safely displace the existing price in this hot path. The one-pass persisted-bar
        # reconciliation below resolves equal timestamps with explicit feed priority.
        if existing_at is not None and existing_at >= observed_at:
            continue
        security.last_price = bar.close
        security.market_data_as_of = observed_at
    return inserted


def reconcile_security_prices_from_bars(
    session: Session,
    securities_by_ticker: dict[str, Security],
    *,
    minimum_timestamp: datetime | None = None,
) -> CanonicalPriceReconciliation:
    """Repair canonical prices monotonically from bounded persisted observations.

    The caller owns the transaction. Bars older than ``minimum_timestamp`` are reported as
    unavailable and never promoted merely to make the universe appear current.
    """

    if len(securities_by_ticker) > PRICE_RECONCILIATION_MAX_TARGETS:
        raise ValueError(
            f"price reconciliation is limited to {PRICE_RECONCILIATION_MAX_TARGETS} securities"
        )
    if not securities_by_ticker:
        return CanonicalPriceReconciliation(0, 0, 0, 0, 0, 0, 0, ())
    security_ids = [security.id for security in securities_by_ticker.values()]
    floor = utc_datetime(minimum_timestamp) if minimum_timestamp is not None else None
    canonical: dict[UUID, _CanonicalPrice] = {}
    for chunk in _chunks(security_ids, PRICE_RECONCILIATION_BATCH_SIZE):
        canonical.update(_canonical_prices_for_ids(session, chunk, minimum_timestamp=floor))
    current = 0
    updated = 0
    initialized = 0
    regressions_repaired = 0
    equal_timestamp_corrected = 0
    preserved_newer = 0
    unavailable: list[str] = []
    for ticker, security in sorted(securities_by_ticker.items()):
        observation = canonical.get(security.id)
        existing_at = (
            utc_datetime(security.market_data_as_of)
            if security.market_data_as_of is not None
            else None
        )
        if observation is None or floor is not None and observation.timestamp < floor:
            if (
                floor is not None
                and existing_at is not None
                and floor <= existing_at <= utc_now()
                and security.last_price is not None
                and security.last_price > 0
            ):
                preserved_newer += 1
            else:
                unavailable.append(ticker)
            continue
        if existing_at is not None and existing_at > observation.timestamp:
            preserved_newer += 1
            continue
        if existing_at == observation.timestamp and security.last_price == observation.close:
            current += 1
            continue
        if existing_at is None:
            initialized += 1
        elif existing_at < observation.timestamp:
            regressions_repaired += 1
        else:
            equal_timestamp_corrected += 1
        security.last_price = observation.close
        security.market_data_as_of = observation.timestamp
        updated += 1
    return CanonicalPriceReconciliation(
        targeted=len(securities_by_ticker),
        current=current,
        updated=updated,
        initialized=initialized,
        regressions_repaired=regressions_repaired,
        equal_timestamp_corrected=equal_timestamp_corrected,
        preserved_newer=preserved_newer,
        unavailable_tickers=tuple(unavailable),
    )


def _canonical_prices_for_ids(
    session: Session,
    security_ids: list[UUID],
    *,
    minimum_timestamp: datetime | None,
) -> dict[UUID, _CanonicalPrice]:
    known_by = utc_now()
    completed = latest_completed_us_equity_session(known_by)
    priority = case(
        *((PriceBar.feed == feed, rank) for feed, rank in CANONICAL_FEED_PRIORITY.items()),
        else_=0,
    )
    statement = select(
        PriceBar.security_id,
        PriceBar.timestamp,
        PriceBar.close,
        PriceBar.feed,
        PriceBar.created_at,
        PriceBar.delay_seconds,
        func.row_number()
        .over(
            partition_by=PriceBar.security_id,
            order_by=(
                PriceBar.timestamp.desc(),
                priority.desc(),
                PriceBar.feed.asc(),
            ),
        )
        .label("position"),
    ).where(
        PriceBar.security_id.in_(security_ids),
        PriceBar.timestamp < datetime.combine(completed + timedelta(days=1), time.min, tzinfo=UTC),
        available_price_bar_predicate(session, known_by),
    )
    if minimum_timestamp is not None:
        statement = statement.where(PriceBar.timestamp >= minimum_timestamp)
    ranked = statement.subquery()
    return {
        security_id: _CanonicalPrice(
            security_id=security_id,
            timestamp=utc_datetime(timestamp),
            close=close,
            feed=feed,
        )
        for security_id, timestamp, close, feed, captured, delay in session.execute(
            select(
                ranked.c.security_id,
                ranked.c.timestamp,
                ranked.c.close,
                ranked.c.feed,
                ranked.c.created_at,
                ranked.c.delay_seconds,
            ).where(ranked.c.position == 1)
        )
        if daily_observation_available_at(timestamp, delay_seconds=delay) <= utc_datetime(captured)
    }


def _preferred_market_bar(candidate: MarketBar, current: MarketBar) -> bool:
    candidate_at = utc_datetime(candidate.timestamp)
    current_at = utc_datetime(current.timestamp)
    if candidate_at != current_at:
        return candidate_at > current_at
    candidate_priority = CANONICAL_FEED_PRIORITY.get(candidate.feed, 0)
    current_priority = CANONICAL_FEED_PRIORITY.get(current.feed, 0)
    if candidate_priority != current_priority:
        return candidate_priority > current_priority
    return candidate.feed < current.feed
