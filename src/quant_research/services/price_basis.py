"""Map frozen per-share approval terms onto a current, sourced split basis."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.clock import utc_datetime
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    FundamentalSnapshot,
    PaperExecutionRecord,
    ResearchApproval,
    ResearchSnapshot,
)
from quant_research.processing.share_basis import reconcile_share_basis
from quant_research.services.dividend_currency import resolved_dividend_currency
from quant_research.services.market_calendar import NEW_YORK, us_equity_session_open


@dataclass(frozen=True, slots=True)
class FrozenPriceBasis:
    """A read-only conversion from an approval's price units to current price units."""

    factor: Decimal | None
    price_timestamp: datetime
    price_as_of: datetime
    source_cutoff: datetime
    reason: str | None
    applied_actions: tuple[dict[str, Any], ...] = ()
    cash_offset: Decimal | None = Decimal("0")
    valuation_reason: str | None = None
    valuation_actions: tuple[dict[str, Any], ...] = ()

    @property
    def available(self) -> bool:
        return self.factor is not None and self.factor > 0

    @property
    def valuation_available(self) -> bool:
        return (
            self.available
            and self.valuation_reason is None
            and self.cash_offset is not None
            and self.cash_offset.is_finite()
            and self.cash_offset >= 0
        )

    def price(self, frozen_price: Decimal | None) -> Decimal | None:
        factor = self.factor
        if frozen_price is None or factor is None or factor <= 0:
            return None
        return frozen_price / factor

    def quantity(self, frozen_quantity: Decimal | None) -> Decimal | None:
        factor = self.factor
        if frozen_quantity is None or factor is None or factor <= 0:
            return None
        return frozen_quantity * factor

    def valuation_price(self, frozen_price: Decimal | None) -> Decimal | None:
        """Return a cash-distribution-adjusted current price for valuation only."""

        split_price = self.price(frozen_price)
        return (
            valuation_price_from_current_unit(split_price, self.cash_offset)
            if self.valuation_available
            else None
        )

    def metadata(self) -> dict[str, Any]:
        return {
            "contract": "frozen-price-basis.v2",
            "status": "ok" if self.available else "unavailable",
            "factor": str(self.factor) if self.factor is not None else None,
            "frozen_price_timestamp": self.price_timestamp.isoformat(),
            "price_as_of": self.price_as_of.isoformat(),
            "source_cutoff": self.source_cutoff.isoformat(),
            "reason": self.reason,
            "applied_actions": list(self.applied_actions),
            "valuation_status": "ok" if self.valuation_available else "unavailable",
            "cash_offset": str(self.cash_offset) if self.cash_offset is not None else None,
            "valuation_reason": self.valuation_reason,
            "valuation_actions": list(self.valuation_actions),
        }


def valuation_price_from_current_unit(
    value: Decimal | None, cash_offset: Decimal | None
) -> Decimal | None:
    """Apply the same sourced cash offset to a value already in current share units."""

    if (
        value is None
        or cash_offset is None
        or not value.is_finite()
        or not cash_offset.is_finite()
        or cash_offset < 0
    ):
        return None
    adjusted = value - cash_offset
    return adjusted if adjusted.is_finite() and adjusted > 0 else None


def cash_action_currency(
    action: Mapping[str, Any], *, cutoff: datetime | date | None = None
) -> str | None:
    """Return the one source-declared currency compatible with USD valuation.

    Raw provider actions use ``currency``; archived normalized action rows use
    ``provider_currency``. A representation may carry only one of those fields,
    but when both exist they must agree. Missing currency is not evidence of USD.
    """

    declared = {
        str(value).strip().upper()
        for value in (action.get("currency"), action.get("provider_currency"))
        if value is not None and str(value).strip()
    }
    if action.get("currency_resolution"):
        resolved = resolved_dividend_currency(action, cutoff=cutoff)
        return "USD" if resolved == "USD" and not (declared - {"USD"}) else None
    return "USD" if declared == {"USD"} else None


def approved_market_price_timestamp(research: ResearchSnapshot | None) -> datetime | None:
    """Return the immutable source-price marker used by the approved valuation.

    Daily-bar providers label the session at New York midnight.  That label is
    an end-of-session price, so normalize it to the same session's regular open
    for conservative action-basis selection; an unknown/non-session label has
    no usable marker.
    """

    payload = (
        research.payload if research is not None and isinstance(research.payload, dict) else {}
    )
    lineage = payload.get("input_lineage")
    capital = payload.get("capital_structure_snapshot")
    raw_timestamp = (
        lineage.get("market_data_as_of")
        if isinstance(lineage, dict) and lineage.get("market_data_as_of")
        else capital.get("as_of")
        if isinstance(capital, dict)
        else None
    )
    if not raw_timestamp:
        return None
    try:
        timestamp = utc_datetime(datetime.fromisoformat(str(raw_timestamp).replace("Z", "+00:00")))
    except ValueError:
        return None
    local = timestamp.astimezone(NEW_YORK)
    if (local.hour, local.minute, local.second, local.microsecond) == (0, 0, 0, 0):
        return us_equity_session_open(local.date())
    return timestamp


def unavailable_price_basis(
    intent: ApprovedTradeIntentRecord,
    *,
    price_as_of: datetime,
    source_cutoff: datetime,
    reason: str,
    frozen_price_timestamp: datetime | None = None,
) -> FrozenPriceBasis:
    return FrozenPriceBasis(
        factor=None,
        price_timestamp=utc_datetime(frozen_price_timestamp or intent.price_timestamp),
        price_as_of=utc_datetime(price_as_of),
        source_cutoff=utc_datetime(source_cutoff),
        reason=reason,
    )


def frozen_price_basis(
    intent: ApprovedTradeIntentRecord,
    coverage: dict[str, Any] | None,
    *,
    price_as_of: datetime,
    source_cutoff: datetime,
    frozen_price_timestamp: datetime | None = None,
) -> FrozenPriceBasis:
    """Reconcile a synthetic unit share from approval time to a current price.

    The unit is only a basis marker: all split factors come from the supplied,
    point-in-time corporate-action ledger.  It never changes the immutable intent.
    """

    frozen_at = utc_datetime(frozen_price_timestamp or intent.price_timestamp)
    price_at = utc_datetime(price_as_of)
    cutoff = utc_datetime(source_cutoff)
    if frozen_at > cutoff:
        return unavailable_price_basis(
            intent,
            price_as_of=price_at,
            source_cutoff=cutoff,
            reason="frozen_price_timestamp_after_source_cutoff",
            frozen_price_timestamp=frozen_at,
        )
    if price_at > cutoff:
        return unavailable_price_basis(
            intent,
            price_as_of=price_at,
            source_cutoff=cutoff,
            reason="price_after_source_cutoff",
            frozen_price_timestamp=frozen_at,
        )
    reconcile_price_at = price_at
    if price_at < frozen_at:
        if price_at.date() != frozen_at.date():
            return unavailable_price_basis(
                intent,
                price_as_of=price_at,
                source_cutoff=cutoff,
                reason="price_before_frozen_basis",
                frozen_price_timestamp=frozen_at,
            )
        # A same-session market-data timestamp can precede approval creation by
        # seconds. Both values use the same raw share basis; the ledger remains
        # required and will reject an ambiguous same-day action.
        reconcile_price_at = frozen_at
    market_coverage = _market_price_coverage(coverage, frozen_at=frozen_at)
    if coverage is not None and market_coverage is None:
        return unavailable_price_basis(
            intent,
            price_as_of=price_at,
            source_cutoff=cutoff,
            reason="share_basis:same_day_action_basis_ambiguous",
            frozen_price_timestamp=frozen_at,
        )
    synthetic_share = {
        "value": "1",
        "unit": "shares",
        "end": frozen_at.date().isoformat(),
        "filed": frozen_at.isoformat(),
        "source_published_at": frozen_at.isoformat(),
        "accession": f"approved-intent:{intent.id}",
    }
    reconciled = reconcile_share_basis(
        synthetic_share,
        market_coverage,
        price_as_of=reconcile_price_at,
        as_of=cutoff,
    )
    if reconciled.get("status") != "ok":
        return unavailable_price_basis(
            intent,
            price_as_of=price_at,
            source_cutoff=cutoff,
            reason=f"share_basis:{reconciled.get('reason') or 'unavailable'}",
            frozen_price_timestamp=frozen_at,
        )
    try:
        factor = Decimal(str(reconciled["factor"]))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return unavailable_price_basis(
            intent,
            price_as_of=price_at,
            source_cutoff=cutoff,
            reason="share_basis:invalid_factor",
            frozen_price_timestamp=frozen_at,
        )
    if not factor.is_finite() or factor <= 0:
        return unavailable_price_basis(
            intent,
            price_as_of=price_at,
            source_cutoff=cutoff,
            reason="share_basis:invalid_factor",
            frozen_price_timestamp=frozen_at,
        )
    applied = reconciled.get("applied_actions")
    cash_offset, valuation_reason, valuation_actions = _cash_valuation_terms(
        market_coverage,
        price_at=price_at,
        cutoff=cutoff,
    )
    return FrozenPriceBasis(
        factor=factor,
        price_timestamp=frozen_at,
        price_as_of=price_at,
        source_cutoff=cutoff,
        reason=None,
        applied_actions=tuple(item for item in applied if isinstance(item, dict))
        if isinstance(applied, list)
        else (),
        cash_offset=cash_offset,
        valuation_reason=valuation_reason,
        valuation_actions=valuation_actions,
    )


def _cash_valuation_terms(
    coverage: dict[str, Any] | None,
    *,
    price_at: datetime,
    cutoff: datetime,
) -> tuple[Decimal | None, str | None, tuple[dict[str, Any], ...]]:
    """Convert authenticated cash distributions into the current split share unit."""

    if coverage is None or not isinstance(coverage.get("actions"), list):
        return None, "cash_action:missing_share_action_ledger", ()
    availability_basis = coverage.get("availability_basis")
    offset = Decimal("0")
    seen: set[str] = set()
    audit: list[dict[str, Any]] = []
    try:
        dated: list[tuple[date, int, str, dict[str, Any]]] = []
        for action in coverage["actions"]:
            if not isinstance(action, dict):
                raise ValueError("invalid_cash_action")
            effective = date.fromisoformat(str(action["effective_date"]))
            if effective > price_at.date():
                continue
            kind = str(action.get("type") or "").casefold()
            order = 0 if "split" in kind else 1 if "dividend" in kind and "stock" not in kind else 2
            dated.append((effective, order, str(action.get("id") or ""), action))
        for effective, _, _, action in sorted(dated):
            kind = str(action.get("type") or "").casefold()
            if kind == "name_changes":
                continue
            if "split" in kind:
                split_factor = _split_factor(action)
                offset /= split_factor
                for item in audit:
                    item["cash_offset_current_units"] = str(
                        Decimal(str(item["cash_offset_current_units"])) / split_factor
                    )
                continue
            if "dividend" not in kind or "stock" in kind:
                continue
            action_id = str(action.get("id") or "")
            if not action_id or action_id in seen or not action.get("source_reference"):
                raise ValueError("unproven_or_duplicate_cash_action")
            seen.add(action_id)
            process = date.fromisoformat(str(action["process_date"]))
            retrieved = utc_datetime(
                datetime.fromisoformat(str(action["retrieved_at"]).replace("Z", "+00:00"))
            )
            cash = Decimal(str(action["cash"]))
            currency = cash_action_currency(action, cutoff=cutoff)
            if (
                availability_basis == "observed"
                and retrieved > cutoff
                or currency is None
                or not cash.is_finite()
                or cash <= 0
            ):
                raise ValueError("invalid_or_unavailable_cash_action")
            offset += cash
            audit.append(
                {
                    "id": action_id,
                    "type": action["type"],
                    "effective_date": effective.isoformat(),
                    "process_date": process.isoformat(),
                    "retrieved_at": retrieved.isoformat(),
                    "currency": currency,
                    "cash": str(cash),
                    "cash_offset_current_units": str(cash),
                    "source_reference": action["source_reference"],
                    **(
                        {"currency_resolution": action["currency_resolution"]}
                        if action.get("currency_resolution")
                        else {}
                    ),
                }
            )
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return None, "cash_action:unproven_or_invalid", tuple(audit)
    return offset, None, tuple(audit)


def _split_factor(action: dict[str, Any]) -> Decimal:
    if action.get("new_rate") is not None and action.get("old_rate") is not None:
        new_rate, old_rate = Decimal(str(action["new_rate"])), Decimal(str(action["old_rate"]))
    elif action.get("rate") is not None:
        new_rate, old_rate = Decimal(str(action["rate"])), Decimal(1)
    else:
        raise ValueError("missing_explicit_split_ratio")
    if not new_rate.is_finite() or not old_rate.is_finite() or min(new_rate, old_rate) <= 0:
        raise ValueError("invalid_split_factor")
    return new_rate / old_rate


def _market_price_coverage(
    coverage: dict[str, Any] | None,
    *,
    frozen_at: datetime,
) -> dict[str, Any] | None:
    """Select actions relative to an exact market price, not an SEC share fact.

    A split ledger has calendar effective dates, not intraday application clocks.
    A frozen US-equity quote or actual fill during that day's regular session
    is in the session's post-split basis. Pre-session timestamps stay
    unavailable instead of guessing whether the action reached that quote/fill.
    """

    if coverage is None or not isinstance(coverage.get("actions"), list):
        return coverage
    actions: list[dict[str, Any]] = []
    for action in coverage["actions"]:
        if not isinstance(action, dict):
            return coverage
        try:
            effective = datetime.fromisoformat(str(action["effective_date"])).date()
        except (KeyError, TypeError, ValueError):
            return coverage
        marker_session = frozen_at.astimezone(NEW_YORK).date()
        if effective < marker_session:
            continue
        if effective == marker_session:
            session_open = us_equity_session_open(effective)
            if session_open is None or frozen_at < session_open:
                return None
            continue
        actions.append(action)
    return {**coverage, "actions": actions}


def current_frozen_price_basis(
    session: Session,
    intent: ApprovedTradeIntentRecord,
    *,
    price_as_of: datetime,
    source_cutoff: datetime,
    frozen_price_timestamp: datetime | None = None,
) -> FrozenPriceBasis:
    """Load only coverage known by the decision cutoff, then reconcile it."""

    cutoff = utc_datetime(source_cutoff)
    approved_marker = frozen_price_timestamp
    if approved_marker is None:
        approval = session.get(ResearchApproval, intent.approval_id)
        research = (
            session.get(ResearchSnapshot, approval.research_snapshot_id) if approval else None
        )
        approved_marker = approved_market_price_timestamp(research)
        if approved_marker is None:
            return unavailable_price_basis(
                intent,
                price_as_of=price_as_of,
                source_cutoff=cutoff,
                reason="missing_approved_market_price_marker",
            )
    coverage = _share_actions_coverage_at_cutoff(session, intent, cutoff)
    return frozen_price_basis(
        intent,
        coverage,
        price_as_of=price_as_of,
        source_cutoff=cutoff,
        frozen_price_timestamp=approved_marker,
    )


def _share_actions_coverage_at_cutoff(
    session: Session, intent: ApprovedTradeIntentRecord, cutoff: datetime
) -> dict[str, Any] | None:
    return latest_share_actions_coverage(session, intent.security_id, cutoff)


# Nearly every snapshot carries coverage, so the latest few almost always hold the answer.
_COVERAGE_LOOKBACK = 20


def latest_share_actions_coverage(
    session: Session, security_id: UUID, cutoff: datetime
) -> dict[str, Any] | None:
    """Return the newest share-actions coverage object known at the cutoff.

    Testing the coverage type parses each snapshot's whole metrics document, so the newest
    snapshots are picked from the index first and only those are parsed; the full history is
    read only when none of them carries coverage.
    """

    coverage = FundamentalSnapshot.metrics["share_actions_coverage"]
    coverage_type = (
        func.json_type(FundamentalSnapshot.metrics, "$.share_actions_coverage")
        if session.get_bind().dialect.name == "sqlite"
        else func.json_typeof(coverage)
    )
    known = (
        FundamentalSnapshot.security_id == security_id,
        FundamentalSnapshot.as_of <= cutoff,
    )
    recent = (
        select(FundamentalSnapshot.id, FundamentalSnapshot.as_of)
        .where(*known)
        .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
        .limit(_COVERAGE_LOOKBACK)
        .subquery()
    )
    found: dict[str, Any] | None = session.scalar(
        select(coverage)
        .join(recent, recent.c.id == FundamentalSnapshot.id)
        .where(coverage_type == "object")
        .order_by(recent.c.as_of.desc(), recent.c.id.desc())
        .limit(1)
    )
    if found is None:
        found = session.scalar(
            select(coverage)
            .where(*known, coverage_type == "object")
            .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
            .limit(1)
        )
    return found


def current_execution_quantity(
    session: Session,
    intent: ApprovedTradeIntentRecord,
    execution: PaperExecutionRecord,
    *,
    basis_cutoff: datetime,
) -> Decimal | None:
    """Map one filled order into current share units from the action ledger."""

    if execution.filled_quantity <= 0:
        return Decimal("0")
    if execution.first_filled_at is None:
        return None
    basis = current_frozen_price_basis(
        session,
        intent,
        price_as_of=basis_cutoff,
        source_cutoff=basis_cutoff,
        frozen_price_timestamp=execution.first_filled_at,
    )
    return basis.quantity(execution.filled_quantity)


def current_open_position_quantity(
    session: Session,
    intent: ApprovedTradeIntentRecord,
    entry: PaperExecutionRecord,
    sells: list[PaperExecutionRecord],
    *,
    basis_cutoff: datetime,
) -> Decimal | None:
    """Map an entry and every prior fill into one current share basis."""

    if is_reconciled_position_closed(session, intent, entry, sells, basis_cutoff=basis_cutoff):
        return Decimal("0")
    return _open_position_quantity_at(session, intent, entry, sells, basis_cutoff=basis_cutoff)


def is_reconciled_position_closed(
    session: Session,
    intent: ApprovedTradeIntentRecord,
    entry: PaperExecutionRecord,
    sells: list[PaperExecutionRecord],
    *,
    basis_cutoff: datetime,
) -> bool:
    """Prove an exact zero at terminal broker fills in their sourced share units."""

    from quant_research.services.paper_execution import TERMINAL_STATUSES

    executions = [entry, *sells]
    filled = [execution for execution in executions if execution.filled_quantity > 0]
    if (
        sells
        and filled
        and all(
            execution.status in TERMINAL_STATUSES
            and execution.broker_order_id is not None
            and execution.last_reconciled_at is not None
            and execution.reconciliation_error is None
            for execution in executions
        )
        and all(
            execution.first_filled_at is not None
            and execution.last_broker_event_at is not None
            and execution.last_reconciled_at is not None
            and utc_datetime(execution.last_broker_event_at)
            <= utc_datetime(execution.last_reconciled_at)
            for execution in filled
        )
    ):
        closed_at = max(
            utc_datetime(execution.last_broker_event_at)
            for execution in filled
            if execution.last_broker_event_at is not None
        )
        if (
            closed_at <= utc_datetime(basis_cutoff)
            and all(
                execution.first_filled_at is not None
                and utc_datetime(execution.first_filled_at) <= closed_at
                for execution in filled
            )
            and all(
                execution.filled_quantity > 0
                or (
                    execution.filled_quantity == 0
                    and execution.first_filled_at is None
                    and execution.last_broker_event_at is not None
                    and utc_datetime(execution.last_broker_event_at) <= closed_at
                    and execution.last_reconciled_at is not None
                    and utc_datetime(execution.last_reconciled_at) <= closed_at
                )
                for execution in executions
            )
        ):
            # A sourced zero at the terminal fill clock stays zero when later
            # coverage expires. Zero-fill terminal receipts need both clocks by
            # that close; broker/local clock ordering matters only for actual fills.
            # Pending orders and ambiguous action units never qualify.
            return (
                _open_position_quantity_at(session, intent, entry, sells, basis_cutoff=closed_at)
                == 0
            )
    return False


def _open_position_quantity_at(
    session: Session,
    intent: ApprovedTradeIntentRecord,
    entry: PaperExecutionRecord,
    sells: list[PaperExecutionRecord],
    *,
    basis_cutoff: datetime,
) -> Decimal | None:
    entry_quantity = current_execution_quantity(session, intent, entry, basis_cutoff=basis_cutoff)
    if entry_quantity is None:
        return None
    sold_quantity = Decimal("0")
    for sell in sells:
        quantity = current_execution_quantity(session, intent, sell, basis_cutoff=basis_cutoff)
        if quantity is None:
            return None
        sold_quantity += quantity
    return entry_quantity - sold_quantity
