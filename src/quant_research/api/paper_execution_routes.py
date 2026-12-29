from __future__ import annotations

from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from quant_research.adapters.alpaca import AlpacaMarketDataSource
from quant_research.adapters.market_data_validation import MarketDataValidationError
from quant_research.api.approved_intent_views import load_approved_intent_views
from quant_research.config import get_settings
from quant_research.db.models import PaperExecutionRecord
from quant_research.db.session import get_session
from quant_research.domain.execution_schemas import (
    ActivityResponse,
    PaperEntryQueueResponse,
    PaperExecutionControlRequest,
    PaperExecutionControlResponse,
    PaperExecutionResponse,
    PaperStrategyScorecardResponse,
    PerformanceResponse,
    StrategyHalvesResponse,
    StrategyLayersResponse,
)
from quant_research.domain.research_schemas import ApprovedTradeIntentResponse
from quant_research.services.account_equity import account_performance_view, with_live_benchmark
from quant_research.services.account_halves import halves_view, stored_activities, strategy_halves
from quant_research.services.activity import activity_feed
from quant_research.services.entry_priority import (
    REALIZATION_VELOCITY_VERSION,
    PaperEntryQueueService,
)
from quant_research.services.paper_execution import PaperExecutionError, PaperExecutionService
from quant_research.services.paper_strategy import PaperStrategyScorecardService
from quant_research.services.strategy_layers import strategy_layers_view, with_live_marks

router = APIRouter()


def read_service(session: Session) -> PaperExecutionService:
    """Paper reads never contact the broker, so no clients are needed."""
    return PaperExecutionService(session, get_settings(), None, None)  # type: ignore[arg-type]


@router.get("/paper-execution/control", response_model_exclude_unset=True)
def get_paper_execution_control(
    session: Session = Depends(get_session),
) -> PaperExecutionControlResponse:
    return PaperExecutionControlResponse.model_validate(read_service(session).control_state())


@router.post("/paper-execution/control", response_model_exclude_unset=True)
def set_paper_execution_control(
    request: PaperExecutionControlRequest, session: Session = Depends(get_session)
) -> PaperExecutionControlResponse:
    """The console's Stop and Resume: the same append-only event as `make paper-stop`.

    A stop halts new entries in both accounts; exits keep running. The "console" reviewer is
    never "system", so an automatic release cannot undo it.
    """
    if request.action == "enable" and request.expected_latest_id is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "reload the page: a resume must name the stop it releases"
        )
    try:
        state = read_service(session).set_control(
            action=request.action,
            reason=request.reason,
            reviewer="console",
            typed_confirmation="DISABLE PAPER EXECUTION"
            if request.action == "disable"
            else request.confirmation,
            # A stop always applies; only a resume is conditional on what the console showed.
            expected_latest_id=request.expected_latest_id if request.action == "enable" else None,
        )
    except PaperExecutionError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    return PaperExecutionControlResponse.model_validate(state)


@router.get(
    "/paper-execution/entry-queue",
    response_model=PaperEntryQueueResponse,
    response_model_exclude_unset=True,
)
def get_paper_entry_queue(
    session: Session = Depends(get_session),
) -> PaperEntryQueueResponse:
    queue = PaperEntryQueueService(session, get_settings(), client=None).latest()
    return PaperEntryQueueResponse.model_validate(
        queue
        or {
            "strategy_version": REALIZATION_VELOCITY_VERSION,
            "priority_mode": get_settings().autonomous_paper_entry_priority_mode,
            "items": [],
        }
    )


@router.get("/paper-execution/strategy-scorecard")
def get_paper_strategy_scorecard(
    session: Session = Depends(get_session),
) -> PaperStrategyScorecardResponse:
    return PaperStrategyScorecardResponse.model_validate(
        PaperStrategyScorecardService(session, get_settings()).scorecard()
    )


@router.get("/strategy-layers")
async def get_strategy_layers(session: Session = Depends(get_session)) -> StrategyLayersResponse:
    """The stored view, with held positions marked at the live IEX price when the feed answers."""
    settings = get_settings()
    view = await run_in_threadpool(strategy_layers_view, session, settings)
    if keys := settings.market_data_keys:
        market = AlpacaMarketDataSource(*keys, feed="iex", retry_attempts=1)
        try:
            view = await with_live_marks(view, market)
        finally:
            await market.client.close()
    return StrategyLayersResponse.model_validate(view)


@router.get("/strategy-halves")
async def get_strategy_halves(session: Session = Depends(get_session)) -> StrategyHalvesResponse:
    """Each half of the strategy account from its stored fills, at IEX closes and latest trades."""
    settings = get_settings()
    activities, start = await run_in_threadpool(stored_activities, session)
    if not activities:
        # Nothing to price: the account has no stored fill (the Mac holds no keys for it).
        empty = halves_view([], start=None, closes={}, marks={})
        return StrategyHalvesResponse.model_validate(empty)
    if not (keys := settings.market_data_keys):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "market data is not configured")
    market = AlpacaMarketDataSource(*keys, feed="iex", retry_attempts=1)
    try:
        view = await strategy_halves(activities, start, market)
    except (httpx.HTTPError, MarketDataValidationError, TimeoutError) as error:
        # Lines at stale prices would read as today's, so the console says the read failed.
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "prices for the halves are unavailable"
        ) from error
    finally:
        await market.client.close()
    return StrategyHalvesResponse.model_validate(view)


@router.get("/performance")
async def get_performance(session: Session = Depends(get_session)) -> PerformanceResponse:
    """Daily equity and benchmark closes, with today's benchmark at its live IEX price."""
    settings = get_settings()
    starts = {
        "research": settings.research_account_metrics_start,
        "strategy": settings.strategy_account_metrics_start,
    }
    view = await run_in_threadpool(account_performance_view, session, metrics_starts=starts)
    if keys := settings.market_data_keys:
        market = AlpacaMarketDataSource(*keys, feed="iex", retry_attempts=1)
        try:
            view = await with_live_benchmark(view, market)
        finally:
            await market.client.close()
    return PerformanceResponse.model_validate(view)


@router.get("/activity")
def get_activity(session: Session = Depends(get_session)) -> ActivityResponse:
    return ActivityResponse.model_validate(activity_feed(session, get_settings()))


@router.get("/approved-trade-intents")
def list_approved_trade_intents(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    include_active: bool = Query(
        default=False, description="Include effective approvals in addition to the history page."
    ),
    session: Session = Depends(get_session),
) -> list[ApprovedTradeIntentResponse]:
    return [
        ApprovedTradeIntentResponse.model_validate(item)
        for item in load_approved_intent_views(
            session, limit=limit, offset=offset, include_active=include_active
        )
    ]


@router.get("/paper-executions", response_model_exclude_unset=True)
def list_paper_executions(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    include_active: bool = Query(
        default=False,
        description="Add current exposure and unresolved orders to the bounded history page.",
    ),
    session: Session = Depends(get_session),
) -> list[PaperExecutionResponse]:
    return [
        PaperExecutionResponse.model_validate(item)
        for item in read_service(session).list_executions(
            limit=limit, offset=offset, include_active=include_active
        )
    ]


@router.get("/paper-executions/{execution_id}", response_model_exclude_unset=True)
def get_paper_execution(
    execution_id: UUID,
    event_limit: int = Query(default=100, ge=1, le=250),
    event_offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
) -> PaperExecutionResponse:
    execution = session.get(PaperExecutionRecord, execution_id)
    if execution is None:
        raise HTTPException(status_code=404, detail="paper execution not found")
    return PaperExecutionResponse.model_validate(
        read_service(session).execution_payload(
            execution, event_limit=event_limit, event_offset=event_offset
        )
    )
