from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    FeatureSnapshot,
    MarketEvent,
    PriceBar,
    ResearchApproval,
    Security,
    TradeIntentInvalidation,
)
from quant_research.domain.enums import CandidateStatus, DetectorType
from quant_research.domain.source_schemas import FeatureInput
from quant_research.services.market_calendar import (
    daily_observation_available_at,
    latest_completed_us_equity_session,
)
from quant_research.services.review import ReviewService

if TYPE_CHECKING:
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs

SECTOR_BENCHMARKS = {
    "Communication Services": "XLC",
    "Consumer Discretionary": "XLY",
    "Consumer Staples": "XLP",
    "Energy": "XLE",
    "Financials": "XLF",
    "Health Care": "XLV",
    "Industrials": "XLI",
    "Materials": "XLB",
    "Real Estate": "XLRE",
    "Technology": "XLK",
    "Utilities": "XLU",
}
BENCHMARK_TICKERS = frozenset({"SPY", *SECTOR_BENCHMARKS.values()})


def benchmark_ticker(sector: str | None) -> str:
    """The sector ETF a security is measured against; SPY when the sector is unmapped."""

    return SECTOR_BENCHMARKS.get(sector or "", "SPY")


def active_benchmarks_by_ticker(session: Session, tickers: Iterable[str]) -> dict[str, Security]:
    """The newest active security for each benchmark ticker."""

    benchmarks: dict[str, Security] = {}
    for benchmark in session.scalars(
        select(Security)
        .where(Security.ticker.in_(set(tickers)), Security.active_to.is_(None))
        .order_by(Security.ticker, Security.active_from.desc())
    ):
        benchmarks.setdefault(benchmark.ticker, benchmark)
    return benchmarks


MARKET_FEATURE_REFRESH_BATCH_SIZE = 100
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _CandidateMarketContext:
    event: MarketEvent | None
    security: Security | None
    old_snapshot: FeatureSnapshot | None
    bars: tuple[PriceBar, ...]
    benchmark_ticker: str | None
    benchmark_bars: tuple[PriceBar, ...]
    reverse_inputs: ReverseExpectationsInputs | None
    observed_at: datetime


@dataclass
class _PriceInvalidationBatch:
    intents_by_candidate: dict[UUID, tuple[ApprovedTradeIntentRecord, ...]]
    invalidated_intent_ids: set[UUID]

    def invalidate(
        self,
        session: Session,
        *,
        candidate_id: UUID,
        observed_hash: str,
        details: dict[str, str],
    ) -> None:
        for intent in self.intents_by_candidate.get(candidate_id, ()):
            if intent.id in self.invalidated_intent_ids:
                continue
            session.add(
                TradeIntentInvalidation(
                    trade_intent_id=intent.id,
                    reason="price_snapshot_changed",
                    observed_hash=observed_hash,
                    details=details,
                )
            )
            self.invalidated_intent_ids.add(intent.id)


def _load_price_invalidation_batch(
    session: Session, candidates: list[Candidate]
) -> _PriceInvalidationBatch:
    candidate_ids = [candidate.id for candidate in candidates]
    intents_by_candidate: dict[UUID, list[ApprovedTradeIntentRecord]] = {}
    if not candidate_ids:
        return _PriceInvalidationBatch({}, set())
    intents = list(
        session.execute(
            select(ApprovedTradeIntentRecord, ResearchApproval.candidate_id)
            .join(ResearchApproval, ResearchApproval.id == ApprovedTradeIntentRecord.approval_id)
            .where(
                ResearchApproval.candidate_id.in_(candidate_ids),
                ApprovedTradeIntentRecord.expires_at > utc_now(),
            )
            .order_by(ApprovedTradeIntentRecord.id)
            .with_for_update()
        )
    )
    for intent, candidate_id in intents:
        intents_by_candidate.setdefault(candidate_id, []).append(intent)
    intent_ids = [intent.id for intent, _candidate_id in intents]
    invalidated_intent_ids = (
        set(
            session.scalars(
                select(TradeIntentInvalidation.trade_intent_id).where(
                    TradeIntentInvalidation.trade_intent_id.in_(intent_ids),
                    TradeIntentInvalidation.reason == "price_snapshot_changed",
                )
            )
        )
        if intent_ids
        else set()
    )
    return _PriceInvalidationBatch(
        {
            candidate_id: tuple(candidate_intents)
            for candidate_id, candidate_intents in intents_by_candidate.items()
        },
        invalidated_intent_ids,
    )


def _load_candidate_market_contexts(
    session: Session, candidates: list[Candidate]
) -> tuple[dict[UUID, _CandidateMarketContext], _PriceInvalidationBatch]:
    observed_at = utc_now()
    event_ids = {
        candidate.market_event_id
        for candidate in candidates
        if candidate.market_event_id is not None
    }
    events = {
        event.id: event
        for event in session.scalars(select(MarketEvent).where(MarketEvent.id.in_(event_ids)))
    }
    security_ids = {
        security_id
        for candidate in candidates
        for security_id in (candidate.security_id,)
        if security_id is not None
    } | {event.security_id for event in events.values()}
    securities = {
        security.id: security
        for security in session.scalars(select(Security).where(Security.id.in_(security_ids)))
    }
    snapshot_ids = {candidate.feature_snapshot_id for candidate in candidates}
    snapshots = {
        snapshot.id: snapshot
        for snapshot in session.scalars(
            select(FeatureSnapshot).where(FeatureSnapshot.id.in_(snapshot_ids))
        )
    }

    benchmarks_by_ticker = active_benchmarks_by_ticker(
        session,
        (
            benchmark_ticker(security.sector)
            for event in events.values()
            if (security := securities.get(event.security_id)) is not None
        ),
    )

    event_security_ids = {event.security_id for event in events.values()}
    bar_security_ids = event_security_ids | {
        benchmark.id for benchmark in benchmarks_by_ticker.values()
    }
    bars_by_security: dict[UUID, list[PriceBar]] = {}
    for bar in session.scalars(
        select(PriceBar)
        .where(PriceBar.security_id.in_(bar_security_ids), PriceBar.created_at <= observed_at)
        .order_by(PriceBar.security_id, PriceBar.timestamp)
    ):
        if bar.timestamp.date() <= latest_completed_us_equity_session(
            observed_at
        ) and daily_observation_available_at(
            bar.timestamp, delay_seconds=bar.delay_seconds
        ) <= aware_datetime(bar.created_at):
            bars_by_security.setdefault(bar.security_id, []).append(bar)

    reverse_targets: list[tuple[Candidate, Security, datetime]] = []
    for candidate in candidates:
        if (
            candidate.market_event_id is not None
            or candidate.detector_type != DetectorType.REVERSE_EXPECTATIONS
        ):
            continue
        security = securities.get(candidate.security_id) if candidate.security_id else None
        valuation_as_of = observed_at
        if security is not None and valuation_as_of is not None:
            reverse_targets.append((candidate, security, valuation_as_of))
    reverse_inputs_by_candidate: dict[UUID, ReverseExpectationsInputs] = {}
    if reverse_targets:
        from quant_research.services.reverse_expectations_inputs import (
            preload_reverse_expectations_inputs,
        )

        loaded_inputs = preload_reverse_expectations_inputs(
            session,
            [
                (security, valuation_as_of)
                for _candidate, security, valuation_as_of in reverse_targets
            ],
        )
        reverse_inputs_by_candidate = {
            candidate.id: inputs
            for (candidate, _security, _valuation_as_of), inputs in zip(
                reverse_targets, loaded_inputs, strict=True
            )
        }

    contexts: dict[UUID, _CandidateMarketContext] = {}
    for candidate in candidates:
        event = events.get(candidate.market_event_id) if candidate.market_event_id else None
        security_id = event.security_id if event is not None else candidate.security_id
        security = securities.get(security_id) if security_id is not None else None
        benchmark_bars: tuple[PriceBar, ...] = ()
        sector_ticker: str | None = None
        if event is not None and security is not None:
            sector_ticker = benchmark_ticker(security.sector)
            selected_benchmark = benchmarks_by_ticker.get(sector_ticker)
            if selected_benchmark is not None:
                benchmark_bars = tuple(bars_by_security.get(selected_benchmark.id, ()))
        contexts[candidate.id] = _CandidateMarketContext(
            event=event,
            security=security,
            old_snapshot=snapshots.get(candidate.feature_snapshot_id),
            bars=tuple(bars_by_security.get(security.id, ())) if security is not None else (),
            benchmark_ticker=sector_ticker,
            benchmark_bars=benchmark_bars,
            reverse_inputs=reverse_inputs_by_candidate.get(candidate.id),
            observed_at=observed_at,
        )
    return contexts, _load_price_invalidation_batch(session, candidates)


def _return(start: Decimal, end: Decimal) -> float:
    return float(end / start - 1) if start else 0.0


def _refresh_candidate_market_features(
    session: Session,
    candidate: Candidate,
    context: _CandidateMarketContext,
    invalidations: _PriceInvalidationBatch,
    *,
    workflow_run_id: str | None = None,
) -> bool:
    if candidate.market_event_id is None:
        security = context.security
        if security and security.last_price is not None:
            prior_price = candidate.current_review_price
            candidate.current_review_price = security.last_price
            if prior_price is not None and prior_price != security.last_price:
                invalidations.invalidate(
                    session,
                    candidate_id=candidate.id,
                    observed_hash=f"{security.market_data_as_of}:{security.last_price}",
                    details={
                        "prior_price": str(prior_price),
                        "new_price": str(security.last_price),
                    },
                )
            if candidate.detector_type == DetectorType.REVERSE_EXPECTATIONS:
                from quant_research.processing.valuation import (
                    ReverseDCFOutOfBoundsError,
                )
                from quant_research.services.reverse_expectations_scan import (
                    build_reverse_expectations_finding,
                )

                valuation_as_of = context.observed_at
                if valuation_as_of is None:
                    return False
                expiry_reason = "reverse_expectations_inputs_unavailable_after_market_refresh"
                try:
                    finding = build_reverse_expectations_finding(
                        session,
                        security,
                        valuation_as_of,
                        inputs=context.reverse_inputs,
                    )
                except ReverseDCFOutOfBoundsError:
                    finding = None
                    expiry_reason = "reverse_dcf_growth_out_of_bounds"
                if finding is None:
                    ReviewService(session).transition_candidate(
                        candidate,
                        CandidateStatus.EXPIRED,
                        reason=expiry_reason,
                        actor="market-feature-refresh",
                        workflow_name="after_close_market_refresh",
                        workflow_run_id=workflow_run_id,
                        effective_at=valuation_as_of,
                        expiry_cutoff=valuation_as_of,
                    )
                    return True
                snapshot = FeatureSnapshot(
                    market_event_id=None,
                    detector_run_id=candidate.detector_run_id,
                    security_id=security.id,
                    as_of=valuation_as_of,
                    features={"research_priority_score": finding.research_priority_score},
                    source_timestamps={
                        "current_review_price_at": (
                            context.reverse_inputs.price[1].isoformat()
                            if context.reverse_inputs and context.reverse_inputs.price
                            else security.market_data_as_of.isoformat()
                            if security.market_data_as_of
                            else None
                        ),
                    },
                    calculation_version=finding.calculation_version,
                )
                session.add(snapshot)
                session.flush()
                score = finding.research_priority_score
                candidate.feature_snapshot_id = snapshot.id
                candidate.gross_score = score
                candidate.penalty_score = 0
                candidate.final_score = score
                candidate.score_components = {"research_priority": score}
                candidate.bucket = (
                    "A - immediate research candidate"
                    if score >= 75
                    else "B - watchlist / needs trigger"
                    if score >= 65
                    else "C - screen flag only"
                )
                candidate.research_priority = finding.model_dump(mode="json")
                candidate.why_surfaced = finding.variant_wedge
                candidate.first_rejection = finding.downside_mechanism
                candidate.missing_evidence = list(finding.missing_core_evidence) + list(
                    finding.missing_confirmatory_evidence
                )
                if score < 60:
                    ReviewService(session).transition_candidate(
                        candidate,
                        CandidateStatus.EXPIRED,
                        reason="research_priority_below_floor_after_market_refresh",
                        actor="market-feature-refresh",
                        workflow_name="after_close_market_refresh",
                        workflow_run_id=workflow_run_id,
                        effective_at=valuation_as_of,
                        expiry_cutoff=valuation_as_of,
                    )
            return True
        return False
    event = context.event
    assert event is not None
    security = context.security
    old_snapshot = context.old_snapshot
    assert security is not None and old_snapshot is not None
    bars = context.bars
    before = [
        bar for bar in bars if aware_datetime(bar.timestamp) <= aware_datetime(event.published_at)
    ]
    after = [
        bar for bar in bars if aware_datetime(bar.timestamp) > aware_datetime(event.published_at)
    ]
    if not before or not after:
        return False
    benchmark_bars = context.benchmark_bars
    benchmark_before = [
        bar
        for bar in benchmark_bars
        if aware_datetime(bar.timestamp) <= aware_datetime(event.published_at)
    ]
    benchmark_after = [
        bar
        for bar in benchmark_bars
        if aware_datetime(bar.timestamp) > aware_datetime(event.published_at)
    ]
    pre, post, current = before[-1], after[0], bars[-1]
    candidate.pre_event_price = pre.close
    candidate.post_event_price = post.close
    candidate.current_review_price = current.close
    invalidations.invalidate(
        session,
        candidate_id=candidate.id,
        observed_hash=f"{current.timestamp}:{current.close}",
        details={"current_review_price": str(current.close)},
    )
    if not benchmark_before or not benchmark_after:
        logger.warning(
            "market reaction score preserved for candidate %s: benchmark %s lacks an event bracket",
            candidate.id,
            context.benchmark_ticker,
        )
        candidate.research_priority = (candidate.research_priority or {}) | {
            "market_reaction_refresh": {
                "status": "unavailable_benchmark_bracket",
                "benchmark_ticker": context.benchmark_ticker,
                "as_of": current.timestamp.isoformat(),
            }
        }
        return True
    absolute_reaction = _return(pre.close, post.close)
    benchmark_reaction = _return(benchmark_before[-1].close, benchmark_after[0].close)
    abnormal_return = absolute_reaction - benchmark_reaction
    prior_volumes = np.array([bar.volume for bar in before[-21:-1]], dtype=float)
    volume_zscore = 0.0
    if len(prior_volumes) >= 10 and float(prior_volumes.std()) > 0:
        volume_zscore = float((post.volume - prior_volumes.mean()) / prior_volumes.std())
    try:
        features = FeatureInput.model_validate(old_snapshot.features)
    except ValueError:
        return True
    reaction_score = min(abs(abnormal_return) * 100 + max(volume_zscore, 0) * 2, 20)
    features = features.model_copy(update={"expectations_gap": reaction_score})
    new_snapshot = FeatureSnapshot(
        market_event_id=event.id,
        detector_run_id=candidate.detector_run_id,
        security_id=security.id,
        as_of=current.timestamp,
        features=features.model_dump(mode="json"),
        source_timestamps={
            "pre_event_price_at": pre.timestamp.isoformat(),
            "post_event_price_at": post.timestamp.isoformat(),
            "current_review_price_at": current.timestamp.isoformat(),
        },
        calculation_version="screen.v2.market",
    )
    session.add(new_snapshot)
    session.flush()
    old_expectations = candidate.score_components.get("expectations_gap", 0)
    delta = reaction_score - old_expectations
    new_gross_score = round(candidate.gross_score + delta, 2)
    new_final_score = round(max(candidate.final_score + delta, 0), 2)
    candidate.feature_snapshot_id = new_snapshot.id
    candidate.score_components = candidate.score_components | {
        "expectations_gap": reaction_score,
    }
    candidate.research_priority = (candidate.research_priority or {}) | {
        "research_priority_score": new_final_score,
        "market_reaction": {
            "status": "available",
            "benchmark_ticker": context.benchmark_ticker,
            "absolute_return": absolute_reaction,
            "sector_return": benchmark_reaction,
            "sector_adjusted_return": abnormal_return,
            "volume_zscore": volume_zscore,
            "research_salience_score": reaction_score,
        },
        "market_reaction_refresh": {
            "status": "available",
            "benchmark_ticker": context.benchmark_ticker,
            "as_of": current.timestamp.isoformat(),
        },
    }
    candidate.gross_score = new_gross_score
    candidate.final_score = new_final_score
    return True


def refresh_all_candidate_market_features(
    session: Session, *, workflow_run_id: str | None = None
) -> int:
    refreshed = 0
    last_candidate_id: UUID | None = None
    while True:
        statement = (
            select(Candidate)
            .where(
                Candidate.status.not_in(
                    [
                        CandidateStatus.REJECTED,
                        CandidateStatus.EXPIRED,
                        CandidateStatus.APPROVED_TRADE_INTENT,
                    ]
                )
            )
            .order_by(Candidate.id)
            .limit(MARKET_FEATURE_REFRESH_BATCH_SIZE)
        )
        if last_candidate_id is not None:
            statement = statement.where(Candidate.id > last_candidate_id)
        candidates = list(session.scalars(statement))
        if not candidates:
            break
        contexts, invalidations = _load_candidate_market_contexts(session, candidates)
        try:
            refreshed += sum(
                _refresh_candidate_market_features(
                    session,
                    candidate,
                    contexts[candidate.id],
                    invalidations,
                    workflow_run_id=workflow_run_id,
                )
                for candidate in candidates
            )
            session.commit()
        except BaseException:
            session.rollback()
            raise
        last_candidate_id = candidates[-1].id
    return refreshed
