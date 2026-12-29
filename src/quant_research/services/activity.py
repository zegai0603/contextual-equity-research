"""What both paper accounts did since the previous session, newest first."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.config import Settings
from quant_research.db.models import (
    PaperExecutionControlEvent,
    PaperExecutionRecord,
    PaperPathKillEvent,
    StrategyPosition,
)
from quant_research.services.market_calendar import (
    NEW_YORK,
    previous_us_equity_session,
    us_equity_session_open,
)
from quant_research.services.paper_strategy import (
    PaperStrategyScorecardService,
    RealizedLot,
    paths_by_intent,
)
from quant_research.services.strategy_layers import LAYERS

ACTIVITY_LIMIT = 50
# The reviewer on automatic connectivity locks and their releases.
SYSTEM_REVIEWER = "system"
_LAYER_NAMES = frozenset(layer.name for layer in LAYERS)
# Strategy exits carry a session but no time; they sort as if booked at the close.
_SESSION_CLOSE = time(16, 0)


def _local(moment: datetime) -> datetime:
    return aware_datetime(moment).astimezone(NEW_YORK)


def _event(
    kind: str, account: str | None, session: date, at: datetime | None, **fields: Any
) -> dict[str, Any]:
    return {
        "kind": kind,
        "account": account,
        "session": session,
        "at": aware_datetime(at) if at else None,
        "path": None,
        "ticker": None,
        "quantity": None,
        "price": None,
        "lot_return": None,
        "reason": None,
        "actor": None,
    } | fields


def _research_events(session: Session, settings: Settings, start: datetime) -> list[dict[str, Any]]:
    fills = list(
        session.scalars(
            select(PaperExecutionRecord).where(
                PaperExecutionRecord.first_filled_at >= start,
                PaperExecutionRecord.filled_quantity > 0,
            )
        )
    )
    # A rejection is dated by the broker event that reported it, not by the order's creation.
    rejected_at = func.coalesce(
        PaperExecutionRecord.last_broker_event_at,
        PaperExecutionRecord.last_reconciled_at,
        PaperExecutionRecord.created_at,
    )
    rejected = list(
        session.execute(
            select(PaperExecutionRecord, rejected_at).where(
                PaperExecutionRecord.status == "rejected", rejected_at >= start
            )
        ).tuples()
    )
    intents = {record.trade_intent_id for record in fills} | {
        record.trade_intent_id for record, _ in rejected
    }
    paths = paths_by_intent(session, intents) if intents else {}
    # A sale's return comes from the scorecard's own lots, on its adjusted price basis; a sale
    # the scorecard excludes shows no return.
    lots: dict[UUID, list[RealizedLot]] = defaultdict(list)
    if any(record.side == "sell" for record in fills):
        for lot in PaperStrategyScorecardService(session, settings).realized_lots():
            if lot.exit_execution_id is not None:
                lots[lot.exit_execution_id].append(lot)
    events = []
    for record in fills:
        assert record.first_filled_at is not None
        at = aware_datetime(record.first_filled_at)
        closed = lots.get(record.id, [])
        invested = sum((lot.invested for lot in closed), Decimal(0))
        events.append(
            _event(
                "bought" if record.side == "buy" else "sold",
                "research",
                _local(at).date(),
                at,
                path=paths.get(record.trade_intent_id),
                ticker=record.symbol,
                quantity=float(record.filled_quantity),
                price=float(record.filled_avg_price) if record.filled_avg_price else None,
                lot_return=(
                    float(sum((lot.net for lot in closed), Decimal(0)) / invested)
                    if invested
                    else None
                ),
                reason=record.policy_reason if record.side == "sell" else None,
            )
        )
    for record, when in rejected:
        at = aware_datetime(when)
        events.append(
            _event(
                "rejected",
                "research",
                _local(at).date(),
                at,
                path=paths.get(record.trade_intent_id),
                ticker=record.symbol,
                quantity=float(record.quantity),
                price=float(record.limit_price),
                reason=record.side,
            )
        )
    return events


def _strategy_events(session: Session, since: date, today: date) -> list[dict[str, Any]]:
    positions = session.scalars(
        select(StrategyPosition).where(
            (StrategyPosition.entry_date >= since) | (StrategyPosition.exit_date >= since)
        )
    )
    events = []
    for position in positions:
        details = position.details
        common = {"path": position.layer, "ticker": position.ticker}
        entered = position.entry_date
        if since <= entered <= today:
            if position.status == "pending":
                events.append(_event("queued", "strategy", entered, position.created_at, **common))
            elif position.status == "skipped":
                events.append(
                    _event(
                        "skipped",
                        "strategy",
                        entered,
                        position.created_at,
                        reason=details.get("skip_reason"),
                        **common,
                    )
                )
            elif position.status == "cancelled":
                events.append(
                    _event(
                        "cancelled",
                        "strategy",
                        entered,
                        None,
                        reason=details.get("cancel_reason"),
                        **common,
                    )
                )
            elif details.get("entry_price"):
                # Entries fill at the open, in paper and in shadow.
                events.append(
                    _event(
                        "bought",
                        "strategy",
                        entered,
                        us_equity_session_open(entered),
                        quantity=details.get("quantity"),
                        price=details["entry_price"],
                        **common,
                    )
                )
        if position.status == "closed" and position.exit_date and position.exit_date >= since:
            events.append(
                _event(
                    "sold",
                    "strategy",
                    position.exit_date,
                    None,
                    quantity=details.get("quantity"),
                    price=details.get("exit_price"),
                    lot_return=position.net_return,
                    reason=position.exit_reason,
                    **common,
                )
            )
    return events


def _sort_key(event: dict[str, Any]) -> datetime:
    at: datetime | None = event["at"]
    if at is not None:
        return at
    clock = _SESSION_CLOSE if event["kind"] == "sold" else time(9, 30)
    return datetime.combine(event["session"], clock, tzinfo=NEW_YORK).astimezone(UTC)


def activity_feed(
    session: Session, settings: Settings, now: datetime | None = None
) -> dict[str, Any]:
    """Fills, exits, skips, kill trips and paper stops since the previous session began.

    On a Monday that reaches back to Friday, so a weekend never empties the feed.
    """

    generated_at = aware_datetime(now) if now else utc_now()
    today = _local(generated_at).date()
    since = previous_us_equity_session(today)
    start = datetime.combine(since, time(0), tzinfo=NEW_YORK).astimezone(UTC)
    events = _research_events(session, settings, start) + _strategy_events(session, since, today)
    # A trip is recorded after the exit that caused it, so the recording is what is new.
    for kill in session.scalars(
        select(PaperPathKillEvent).where(PaperPathKillEvent.created_at >= start)
    ):
        at = aware_datetime(kill.created_at)
        events.append(
            _event(
                "killed",
                "strategy" if kill.path in _LAYER_NAMES else "research",
                _local(at).date(),
                at,
                path=kill.path,
                reason=kill.reason,
            )
        )
    for control in session.scalars(
        select(PaperExecutionControlEvent).where(PaperExecutionControlEvent.created_at >= start)
    ):
        at = aware_datetime(control.created_at)
        # A person's stop halts new entries on both accounts; an automatic lock only on research.
        events.append(
            _event(
                "stopped" if control.action == "disable" else "resumed",
                "research" if control.reviewer == SYSTEM_REVIEWER else None,
                _local(at).date(),
                at,
                reason=control.reason,
                actor=control.reviewer,
            )
        )
    events.sort(key=_sort_key, reverse=True)
    return {
        "since": since,
        "generated_at": generated_at,
        "events": events[:ACTIVITY_LIMIT],
        "omitted": max(len(events) - ACTIVITY_LIMIT, 0),
    }
