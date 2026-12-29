from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import DateTime, Integer, Uuid, case, column, select, values
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.sql.selectable import CTE

from quant_research.clock import aware_datetime
from quant_research.db.models import (
    CapitalStructureSnapshot,
    Document,
    FundamentalSnapshot,
    PriceBar,
    Security,
)
from quant_research.domain.enums import DetectorMaturity, DetectorType
from quant_research.services.daily_bars import available_price_bar_predicate
from quant_research.services.evaluation_gates import detector_maturity
from quant_research.services.market_calendar import (
    daily_observation_available_at,
    latest_completed_us_equity_session,
)
from quant_research.services.sec_filing_evidence import filing_source_document_ids


@dataclass(frozen=True)
class ReverseExpectationsInputs:
    fundamentals: FundamentalSnapshot | None
    capital: CapitalStructureSnapshot | None
    price: tuple[Decimal, datetime, str | None] | None
    maturity: DetectorMaturity
    filing_documents_by_id: dict[str, Document]


def _manifest_document_ids(fundamentals: FundamentalSnapshot | None) -> set[UUID]:
    return filing_source_document_ids(fundamentals.metrics) if fundamentals else set()


def _fundamentals_by_target(session: Session, targets: CTE) -> dict[int, FundamentalSnapshot]:
    latest = (
        select(FundamentalSnapshot.id)
        .where(
            FundamentalSnapshot.security_id == targets.c.security_id,
            FundamentalSnapshot.as_of <= targets.c.cutoff,
        )
        .order_by(FundamentalSnapshot.as_of.desc())
        .limit(1)
        .correlate(targets)
        .scalar_subquery()
    )
    return dict(
        session.execute(
            select(targets.c.ordinal, FundamentalSnapshot).join_from(
                targets, FundamentalSnapshot, FundamentalSnapshot.id == latest
            )
        )
        .tuples()
        .all()
    )


def _capital_by_target(session: Session, targets: CTE) -> dict[int, CapitalStructureSnapshot]:
    latest = (
        select(CapitalStructureSnapshot.id)
        .where(
            CapitalStructureSnapshot.security_id == targets.c.security_id,
            CapitalStructureSnapshot.as_of <= targets.c.cutoff,
        )
        .order_by(CapitalStructureSnapshot.as_of.desc())
        .limit(1)
        .correlate(targets)
        .scalar_subquery()
    )
    return dict(
        session.execute(
            select(targets.c.ordinal, CapitalStructureSnapshot).join_from(
                targets, CapitalStructureSnapshot, CapitalStructureSnapshot.id == latest
            )
        )
        .tuples()
        .all()
    )


def _prices_by_target(
    session: Session, targets: CTE
) -> dict[int, tuple[Decimal, datetime, str | None]]:
    latest = (
        select(PriceBar.close)
        .where(
            PriceBar.security_id == targets.c.security_id,
            PriceBar.timestamp <= targets.c.cutoff,
            PriceBar.timestamp < targets.c.completed_end,
            available_price_bar_predicate(session, targets.c.cutoff),
            PriceBar.feed.in_(("databento_equs_summary_1d", "sip")),
        )
        .order_by(
            PriceBar.timestamp.desc(),
            case(
                (PriceBar.feed == "sip", 2),
                (PriceBar.feed == "databento_equs_summary_1d", 1),
                else_=0,
            ).desc(),
        )
        .limit(1)
        .correlate(targets)
    )
    # Project the composite-key observation directly rather than rejoining partitioned bars.
    rows = session.execute(
        select(
            targets.c.ordinal,
            latest.scalar_subquery(),
            latest.with_only_columns(PriceBar.timestamp).scalar_subquery(),
            latest.with_only_columns(PriceBar.id).scalar_subquery(),
            latest.with_only_columns(PriceBar.created_at).scalar_subquery(),
            latest.with_only_columns(PriceBar.delay_seconds).scalar_subquery(),
        )
    )
    return {
        ordinal: (close, timestamp, str(identifier))
        for ordinal, close, timestamp, identifier, captured, delay in rows
        if identifier is not None
        and daily_observation_available_at(timestamp, delay_seconds=delay)
        <= aware_datetime(captured)
    }


def preload_reverse_expectations_inputs(
    session: Session,
    targets: list[tuple[Security, datetime]],
    *,
    maturity: DetectorMaturity | None = None,
) -> list[ReverseExpectationsInputs]:
    """Load exact point-in-time valuation inputs with a constant number of reads."""

    if not targets:
        return []
    # Resolve IDs before loading JSON payloads: retained history must not grow batch memory.
    requested = (
        values(
            column("ordinal", Integer),
            column("security_id", Uuid),
            column("cutoff", DateTime(timezone=True)),
            column("completed_end", DateTime(timezone=True)),
        )
        .data(
            [
                (
                    index,
                    security.id,
                    aware_datetime(cutoff),
                    datetime.combine(
                        latest_completed_us_equity_session(cutoff) + timedelta(days=1),
                        time.min,
                        tzinfo=UTC,
                    ),
                )
                for index, (security, cutoff) in enumerate(targets)
            ]
        )
        .cte("requested_inputs")
    )
    fundamentals_by_target = _fundamentals_by_target(session, requested)
    capital_by_target = _capital_by_target(session, requested)
    prices_by_target = _prices_by_target(session, requested)
    selected_maturity = maturity or detector_maturity(session, DetectorType.REVERSE_EXPECTATIONS)
    selected = [
        (
            fundamentals_by_target.get(index),
            capital_by_target.get(index),
            prices_by_target.get(index),
        )
        for index in range(len(targets))
    ]

    document_ids = set().union(
        *(_manifest_document_ids(fundamentals) for fundamentals, _capital, _bar in selected)
    )
    filing_documents_by_id = (
        {
            str(document.id): document
            for document in session.scalars(
                select(Document)
                .options(joinedload(Document.source))
                .where(Document.id.in_(document_ids))
            )
        }
        if document_ids
        else {}
    )
    return [
        ReverseExpectationsInputs(
            fundamentals=fundamentals,
            capital=capital,
            price=price,
            maturity=selected_maturity,
            filing_documents_by_id=filing_documents_by_id,
        )
        for fundamentals, capital, price in selected
    ]
