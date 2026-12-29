from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import ConfigDict, Field

from quant_research.domain.falsifiers import ExecutableFalsifier
from quant_research.domain.schema_base import (
    ImmutableModel,
    StructuredObject,
    StructuredScalar,
    StructuredValue,
)


class PaperPositionReviewInput(ImmutableModel):
    outcome: Literal["keep", "watch", "break"]
    rationale: str = Field(min_length=8, max_length=1000)
    typed_ticker: str = Field(min_length=1, max_length=20)
    expected_review_input_hash: str = Field(min_length=64, max_length=64)
    next_evidence_deadline_at: datetime | None = None
    expected_monitoring_controls_hash: str | None = Field(
        default=None, min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$"
    )


class PaperExecutionControlEventResponse(ImmutableModel):
    id: UUID
    action: Literal["enable", "disable"]
    reason: str
    reviewer: str
    created_at: datetime


class PaperExecutionControlResponse(ImmutableModel):
    environment: Literal["paper"]
    feature_enabled: bool
    autonomous_enabled: bool
    kill_switch: Literal["enabled", "locked"]
    transmission_ready: bool
    blocking_failures: list[str]
    last_control_event: PaperExecutionControlEventResponse | None


class PaperExecutionControlRequest(ImmutableModel):
    """A stop or resume from the console. Resuming needs the typed confirmation."""

    action: Literal["disable", "enable"]
    reason: str = Field(min_length=3, max_length=500)
    confirmation: str = Field(default="", max_length=100)
    # The control event the console showed; a resume must name it, so a newer stop survives.
    expected_latest_id: UUID | None = None


class PaperEntryQueueSettingsResponse(ImmutableModel):
    volatility_lookback: int = Field(ge=1)
    minimum_net_target_return: float
    round_trip_cost_bps: float = Field(ge=0)
    quote_max_age_seconds: int = Field(ge=1)
    # Absent from publications made before the stale-trade quote fallback existed.
    quote_max_spread_fraction: float | None = Field(default=None, gt=0)
    # Absent from publications made before the pre-report entry block existed.
    earnings_block_sessions: int | None = Field(default=None, ge=0)


class PaperEntryQueueItemResponse(ImmutableModel):
    exit_policy: StructuredObject = Field(default_factory=dict)
    price_basis_factor: str | None = None
    price_basis_cash_offset: str | None = None
    intent_id: UUID
    approval_id: UUID
    candidate_id: UUID
    security_id: UUID
    ticker: str
    rank: int = Field(ge=1)
    fifo_rank: int = Field(ge=1)
    velocity_rank: int = Field(ge=1)
    intent_created_at: datetime
    intent_expires_at: datetime
    candidate_final_score: float
    execution_quality_score: float | None = None
    base_target: str | None
    downside_value: str | None
    entry_ceiling: str | None
    maximum_holding_days: int = Field(ge=1)
    observed_quote: str | None
    quote_timestamp: datetime | None
    # Trade or quote source behind observed_quote; absent from older publications.
    market_price: StructuredObject | None = None
    quote_fallback_rejection: str | None = None
    usable_return_count: int = Field(ge=0)
    target_window: float | None
    target_return: float | None
    net_target_return: float | None
    daily_volatility: float | None
    move_sessions: float | None
    quality_weight: float | None
    realization_velocity_bps: float | None
    state: Literal["accelerated", "fifo_fallback", "blocked"]
    blocker: str | None
    fallback_reason: str | None


class PaperEntryQueueResponse(ImmutableModel):
    publication_id: UUID | None = None
    payload_sha256: str | None = None
    strategy_version: str
    priority_mode: Literal["realization_velocity", "fifo"]
    generated_at: datetime | None = None
    settings: PaperEntryQueueSettingsResponse | None = None
    earnings_calendar_snapshot_id: UUID | None = None
    items: list[PaperEntryQueueItemResponse]


class PaperStrategyReplayItemResponse(ImmutableModel):
    intent_id: UUID
    ticker: str
    fifo_rank: int = Field(ge=1)
    velocity_rank: int = Field(ge=1)
    status: Literal["open", "realized", "unavailable"]
    observed_sessions: int | None = Field(default=None, ge=0)
    reason: str | None = None
    holding_sessions: int | None = Field(default=None, ge=0)
    gross_pnl_per_share: str | None = None
    modeled_net_pnl_per_share: str | None = None
    capital_days_per_share: str | None = None


class PaperStrategyComparisonResponse(ImmutableModel):
    publication_id: UUID
    selected: PaperStrategyReplayItemResponse
    fifo_first: PaperStrategyReplayItemResponse


class PaperStrategyCounterfactualResponse(ImmutableModel):
    comparison_count: int = Field(ge=0)
    comparisons: list[PaperStrategyComparisonResponse]


class PaperStrategyEvidenceWindowResponse(ImmutableModel):
    days: Literal[20, 60, 120]
    eligible_entry_lots: int = Field(ge=0)


class PaperStrategyPriceBasisExclusionResponse(ImmutableModel):
    entry_execution_id: UUID
    reason: str


class PaperStrategyProfitGateResponse(ImmutableModel):
    status: Literal["insufficient_sample", "benchmark_incomplete", "failing", "passing"]
    minimum_lots: int = Field(ge=1)
    maximum_drawdown_to_capital: float = Field(gt=0)


class PaperStrategyKillRuleResponse(ImmutableModel):
    status: Literal["clear", "tripped"]
    minimum_lots: int = Field(ge=1)
    maximum_drawdown_to_capital: float = Field(gt=0)
    # None on a path killed on drawdown alone (the strategy layers).
    net_excess_floor: float | None = Field(lt=0)
    reason: Literal["cumulative_net_excess_below_floor", "drawdown_above_limit"] | None = None
    tripped_at: datetime | None = None


class PaperStrategyPathResponse(ImmutableModel):
    path: str
    realized_exit_lots: int = Field(ge=0)
    benchmarked_exit_lots: int = Field(ge=0)
    modeled_net_realized_pnl: str
    net_excess_pnl: str
    mean_net_excess_return: float | None
    net_excess_return_lower_bound: float | None
    capital_base: str
    net_excess_to_capital: str | None
    drawdown_to_capital: str | None
    profit_gate: PaperStrategyProfitGateResponse
    kill_rule: PaperStrategyKillRuleResponse


class PaperStrategyScorecardResponse(ImmutableModel):
    strategy_version: str
    round_trip_cost_bps: float = Field(ge=0)
    realized_exit_lots: int = Field(ge=0)
    gross_realized_pnl: str | None
    modeled_net_realized_pnl: str | None
    capital_days: str | None
    net_pnl_per_1000_capital_days: str | None
    median_holding_days: float | None
    win_rate: float | None
    downside_exit_rate: float | None
    cumulative_realized_pnl_drawdown: str | None
    realized_pnl_coverage_status: Literal["complete", "partial", "unavailable"]
    price_basis_excluded_entry_lots: int = Field(ge=0)
    price_basis_excluded_exit_lots: int = Field(ge=0)
    price_basis_exclusions: list[PaperStrategyPriceBasisExclusionResponse]
    research_maturity: Literal["experimental"]
    outcome_maturity: Literal["not_mature", "developing", "mature"]
    sample_sufficient: bool
    observed_entry_lots: int = Field(ge=0)
    open_entry_lots: int = Field(ge=0)
    oldest_entry_days: float | None = Field(default=None, ge=0)
    evidence_windows: list[PaperStrategyEvidenceWindowResponse]
    paths: list[PaperStrategyPathResponse]
    mae_mfe_status: Literal["unavailable"]
    fifo_counterfactual: PaperStrategyCounterfactualResponse


class PaperPositionDiagnosticsResponse(ImmutableModel):
    symbol: str
    qty: str | None = None
    avg_entry_price: str | None = None
    current_price: str | None = None
    cost_basis: str | None = None
    unrealized_pl: str | None = None
    unrealized_plpc: str | None = None


class PaperExecutionEventResponse(ImmutableModel):
    id: UUID
    event_type: str
    broker_status: str | None
    event_at: datetime
    payload: StructuredObject


class PaperCaseCheckMarkResponse(ImmutableModel):
    price: str | None
    as_of: datetime | None
    portfolio_snapshot_id: UUID | None
    source: str
    market_value: str | None = None
    quantity: str | None = None


class PaperCaseCheckCurrentReviewResponse(ImmutableModel):
    price: str | None
    as_of: datetime | None
    source: str


class PaperCaseCheckLineageResponse(ImmutableModel):
    model_config = ConfigDict(frozen=True, extra="allow")
    __pydantic_extra__: dict[str, StructuredValue] = Field(init=False)

    schema_version: str | None = None
    status: str = "missing"
    frozen_at_approval: bool = False
    candidate_id: UUID | None = None
    security_id: UUID | None = None
    research_snapshot_id: UUID | None = None
    research_snapshot_version: int | None = None
    research_as_of: datetime | None = None
    research_evidence_hash: str | None = None
    valuation_run_id: UUID | None = None
    valuation_role: str | None = None
    risk_proposal_id: UUID | None = None
    risk_portfolio_snapshot_id: UUID | None = None
    approval_id: UUID | None = None
    approval_input_hash: str | None = None
    case_id: UUID | None = None
    case_status: str | None = None
    case_hash: str | None = None


class PaperCaseCheckFalsifierResponse(ImmutableModel):
    id: str | None = None
    statement: str | None = None
    source: str | None = None
    metric: str | None = None
    operator: str | None = None
    threshold: str | None = None
    frozen_threshold: str | None = None
    price_basis_factor: str | None = None
    action: Literal["review", "break"] | None = None
    observed_value: str | None = None
    status: str
    evaluated_at: datetime | None


class PaperCaseCheckMonitoringObservationResponse(ImmutableModel):
    event_id: UUID
    event_at: datetime | None
    trigger: str | None
    decision: str | None
    observed: StructuredObject


class PaperPositionReviewResponse(ImmutableModel):
    event_id: UUID
    event_at: datetime | None
    outcome: Literal["keep", "watch", "break"]
    reviewer: str | None
    rationale: str | None
    next_evidence_deadline_at: datetime | None
    review_input_hash: str | None
    current: bool
    superseded: bool


class PaperCaseCheckEntryExpectationsResponse(ImmutableModel):
    entry_price: str | None
    filled_quantity: str | None
    frozen_entry_price: str | None = None
    frozen_filled_quantity: str | None = None
    filled_at: datetime | None
    base_value_per_share: str | None
    downside_value_per_share: str | None
    frozen_base_value_per_share: str | None = None
    frozen_downside_value_per_share: str | None = None
    valuation_horizon: StructuredScalar
    maximum_holding_days: int | None
    evidence_window: str | None
    evidence_deadline_at: datetime | None
    evidence_deadline_source: str
    falsifiers: list[PaperCaseCheckFalsifierResponse]


class PaperCaseCheckOutcomeResponse(ImmutableModel):
    unrealized_pnl: str | None
    base_distance_per_share: str | None
    downside_distance_per_share: str | None


class PaperCaseCheckEvidenceWindowResponse(ImmutableModel):
    deadline_at: datetime | None
    overdue: bool | None
    checked_at: datetime | None = None


class PaperCaseCheckSameSecurityResearchResponse(ImmutableModel):
    newer_than_approved: bool
    candidate_id: UUID
    research_snapshot_id: UUID
    research_snapshot_version: int
    research_as_of: datetime
    research_evidence_hash: str
    valuation_run_id: UUID | None
    readiness_failures: list[str] = Field(default_factory=list)
    input_lineage: StructuredObject = Field(default_factory=dict)


class PaperCaseCheckDataQualityResponse(ImmutableModel):
    missing_fields: list[str]
    executable_falsifiers: int = Field(default=0, ge=0)
    unevaluated_falsifiers: int = Field(default=0, ge=0)


class PaperMonitoringControlsResponse(ImmutableModel):
    source: Literal["approved_exit_terms"]
    trade_intent_id: UUID
    approval_id: UUID
    security_id: UUID
    approved_exit_policy_hash: str
    price_basis: Literal["approved_research_market_price"]
    frozen_downside_price: str
    falsifiers: list[ExecutableFalsifier]
    hash: str


class ApprovedReviewWaiverResponse(ImmutableModel):
    gate: str
    rationale: str
    approval_id: UUID


class PaperCaseCheckResponse(ImmutableModel):
    schema_version: Literal["paper-case-check.v1"]
    status: str
    unavailable_reason: str | None
    review_required: bool
    reasons: list[str]
    monitoring_decision: str | None = None
    case_resolution_decision: str | None = None
    recommended_monitoring_decision: str | None = None
    review_input_hash: str | None = None
    review_evidence_hash: str | None = None
    review_eligibility_failures: list[str] = Field(default_factory=list)
    approved_review_waivers: list[ApprovedReviewWaiverResponse] = Field(default_factory=list)
    monitoring_controls: PaperMonitoringControlsResponse | None = None
    monitoring_controls_proposal: PaperMonitoringControlsResponse | None = None
    monitoring_controls_proposal_failures: list[str] = Field(default_factory=list)
    latest_position_review: PaperPositionReviewResponse | None = None
    triggered_falsifiers: list[str] = Field(default_factory=list)
    monitoring_observation: PaperCaseCheckMonitoringObservationResponse | None = None
    case_id: UUID | None
    case_status: str
    case_readiness: list[str]
    paper_mark_price: str | None
    paper_mark_source: str
    paper_mark_as_of: datetime | None
    paper_portfolio_snapshot_id: UUID | None
    current_review_price: str | None
    current_review_as_of: datetime | None
    entry_price: str | None
    entered_at: datetime | None
    base_value_per_share: str | None
    downside_value_per_share: str | None
    frozen_base_value_per_share: str | None = None
    frozen_downside_value_per_share: str | None = None
    price_basis: StructuredObject | None = None
    valuation_horizon: StructuredScalar
    maximum_holding_days: int | None
    server_now: datetime
    next_evidence_window: str | None
    evidence_deadline_at: datetime | None
    evidence_deadline_source: str
    evidence_overdue: bool | None
    falsifiers: list[PaperCaseCheckFalsifierResponse]
    paper_mark: PaperCaseCheckMarkResponse
    current_review: PaperCaseCheckCurrentReviewResponse
    lineage: PaperCaseCheckLineageResponse
    entry_expectations: PaperCaseCheckEntryExpectationsResponse | None
    outcome: PaperCaseCheckOutcomeResponse | None = None
    evidence_window: PaperCaseCheckEvidenceWindowResponse
    same_security_research: PaperCaseCheckSameSecurityResearchResponse | None
    data_quality: PaperCaseCheckDataQualityResponse


class PaperExecutionResponse(ImmutableModel):
    id: UUID
    environment: Literal["paper"]
    trade_intent_id: UUID
    candidate_id: UUID | None
    client_order_id: str
    broker_order_id: str | None
    symbol: str
    side: Literal["buy", "sell"]
    submission_mode: Literal["manual", "autonomous_policy"]
    policy_reason: str | None
    attempt_number: int
    quantity: str
    limit_price: str
    worst_case_notional: str
    filled_quantity: str
    filled_avg_price: str | None
    first_filled_at: datetime | None
    status: str
    submitted_at: datetime | None
    last_reconciled_at: datetime | None
    reconciliation_error: str | None
    position_diagnostics: PaperPositionDiagnosticsResponse | None
    case_check: PaperCaseCheckResponse | None = None
    created_at: datetime
    event_count: int
    events: list[PaperExecutionEventResponse]


class PositionCloseResponse(ImmutableModel):
    session: date
    close: float


class StrategyPositionResponse(ImmutableModel):
    """One strategy-layer signal and its position. Prices are per share; returns are fractions."""

    id: UUID
    layer: str
    ticker: str
    sector_ticker: str
    accession: str
    status: Literal["pending", "open", "closing", "closed", "skipped", "cancelled", "error"]
    signal_date: date
    entry_date: date
    scheduled_exit_date: date
    exit_date: date | None
    exit_reason: str | None
    weight: float
    rank: float | None
    volume_z: float | None
    day_one_excess: float | None
    regime: Literal["risk_on", "risk_off"] | None
    # True for a position opened on the old strategy account, which takes no new ones; its
    # money is not in the account the console charts.
    old_account: bool
    # The entry session's opening price, which the fill is judged against.
    entry_open: float | None
    entry_price: float | None
    quantity: float | None
    stop_price: float | None
    mark_close: float | None
    mark_date: date | None
    # The stock's close on each session from entry to the mark, oldest first; empty until the
    # runner first marks the position.
    closes: list[PositionCloseResponse] = []
    # The stock's return since entry at the mark.
    open_return: float | None
    # Set when the mark is the latest trade (IEX, real time) rather than a stored close.
    mark_at: datetime | None = None
    # The sector ETF's return from its open on the entry session to its latest trade.
    sector_return: float | None = None
    exit_price: float | None
    net_return: float | None
    benchmark_return: float | None
    # Why the signal was not taken, or why the position ended early or stopped.
    skip_reason: str | None
    cancel_reason: str | None
    error: str | None


class StrategyLayerResponse(ImmutableModel):
    layer: str
    # The market regimes in which this layer takes new signals.
    trades_in: list[Literal["risk_on", "risk_off"]]
    scorecard: PaperStrategyPathResponse
    exit_reasons: dict[str, int]


class StrategyLayerRunResponse(ImmutableModel):
    status: str
    started_at: datetime
    finished_at: datetime | None
    error: str | None
    position_errors: dict[str, str]


class RegimeSessionResponse(ImmutableModel):
    session: date
    regime: Literal["risk_on", "risk_off"]
    close: float
    # The 200-session average of SPY closes through this session.
    average: float


class OverlayResponse(ImmutableModel):
    """The overlay half of the strategy account at the latest run that read it."""

    # The share of its money each fund is due after that session's close: in a calm uptrend 2/3
    # UPRO (3x), otherwise 1/2 SPY and 1/6 UPRO, both with 1/6 IEF and 1/6 GLDM; all SPY once its
    # stop has tripped. A run stored before the sleeve reads as all of the one fund it named.
    targets: dict[str, float]
    signal_day: date
    # SPY's close, its 200-session average and its annualized 20-session volatility.
    close: float
    average: float
    volatility: float
    # Shares of each fund the account held at that run; empty before a run reached the broker.
    held: dict[str, float]
    # The broker's average cost per share of each held fund; empty until a run records it.
    entry_prices: dict[str, float]
    # Each held fund's latest trade (IEX); empty when the feed did not answer.
    prices: dict[str, float]
    # Each priced fund's close (IEX) on the session before that trade's own, for its day change;
    # a fund the feed gave no earlier close for is left out.
    previous_closes: dict[str, float]
    # Why the run traded nothing, such as a paper stop.
    status: str | None


class EntryFillsResponse(ImmutableModel):
    """How far above the open the strategy account's broker entries have filled."""

    count: int = Field(ge=0)
    # A fraction; the replays assumed 0.003 to 0.007. Null without a fill.
    mean_above_open: float | None
    # Dollars those fills cost over the open; the account would hold this much more, filled there.
    cost_above_open: float


class StrategyLayersResponse(ImmutableModel):
    """The strategy account (the mix account): its layers, overlay, regime and positions."""

    # Paper sends orders to the strategy account; shadow fills from daily bars. Null before a run.
    mode: Literal["paper", "shadow"] | None
    regime: Literal["risk_on", "risk_off"] | None
    # The session whose close set the regime, from the latest run that recorded signals.
    regime_as_of: date | None
    # The regime on each recent session, oldest first, rebuilt from stored daily SPY bars. The
    # recorded regime above is the one that traded.
    regime_history: list[RegimeSessionResponse]
    # Consecutive daily SPY closes stored up to the newest one; the ribbon starts at the 200th.
    benchmark_sessions: int = Field(ge=0)
    # The sessions a full ribbon covers, about a year.
    ribbon_sessions: int = Field(gt=0)
    hold_sessions: int = Field(ge=1)
    stop_atr: float = Field(gt=0)
    # Open positions the strategy account may hold at once.
    slots: int = Field(ge=1)
    last_run: StrategyLayerRunResponse | None
    layers: list[StrategyLayerResponse]
    # Null until a run has recorded the overlay's targets.
    overlay: OverlayResponse | None
    entry_fills: EntryFillsResponse
    active_positions: list[StrategyPositionResponse]
    # Every signal from the most recent signal session, taken or not.
    latest_signals: list[StrategyPositionResponse]
    # The latest closes of each layer, newest first within a layer.
    recent_closed: list[StrategyPositionResponse]


class HalfDayResponse(ImmutableModel):
    session: date
    # The half's profit so far at that session's close; at the latest trades on a live last day.
    profit: float


class HalfLineResponse(ImmutableModel):
    """One stretch in a symbol, from its first buy until the account is flat in it again."""

    symbol: str
    opened: date
    # Null while shares are still held.
    closed: date | None
    bought_shares: float
    sold_shares: float
    # Dollars its buys cost and its sales brought, from the broker's fills.
    bought: float
    sold: float
    dividends: float
    # What the shares still held cost at the broker's average; zero once closed.
    cost: float
    # What is still held, at its newest price; zero once closed.
    value: float
    # Sales less buys, plus value and dividends.
    profit: float
    # SPY bought with each buy's dollars at that minute and sold in the same fractions at each
    # sale's minute, the rest at SPY's newest price. Null while a fill's SPY price is missing.
    benchmark_profit: float | None


class AccountHalfResponse(ImmutableModel):
    # drift: every symbol that is not one of the overlay's funds.
    half: Literal["drift", "overlay"]
    # Its share of the account's starting equity, and that many dollars; null without a
    # recorded close before the first fill.
    share: float
    base: float | None
    first_fill: date
    profit: float
    bought: float
    benchmark_profit: float | None
    # From its first fill's session on, oldest first.
    daily: list[HalfDayResponse]
    # Best profit first.
    lines: list[HalfLineResponse]


class StrategyHalvesResponse(ImmutableModel):
    """The strategy account's two halves, from its stored fills and dividends."""

    benchmark: str
    # The recorded close before the first fill, which the halves' shares are taken of.
    start_session: date | None
    start_equity: str | None
    # The newest latest trade (IEX) among the prices; null when every price is a close.
    marked_at: datetime | None
    # The session of the newest price. Null, with no halves, before a fill is stored.
    marked_on: date | None
    halves: list[AccountHalfResponse]


class ActivityEventResponse(ImmutableModel):
    """One thing a paper account did. Prices are per share; returns are fractions."""

    kind: Literal[
        "queued",
        "bought",
        "skipped",
        "cancelled",
        "sold",
        "rejected",
        "killed",
        "stopped",
        "resumed",
    ]
    # Null for a person's paper stop or resume, which covers both accounts. An automatic lock
    # (actor "system") covers only the research account.
    account: Literal["research", "strategy"] | None
    # The New York session the event belongs to.
    session: date
    # Null when only the session is known, as for strategy exits and cancels.
    at: datetime | None
    # The research entry path or the strategy layer.
    path: str | None
    ticker: str | None
    # Null for a shadow strategy fill, which has no share count.
    quantity: float | None
    price: float | None
    # The closed lot's return net of modelled costs, on a sale.
    lot_return: float | None
    # The exit, skip, cancel or kill reason, the stop's stated reason, or a rejected order's side.
    reason: str | None
    # Who stopped or resumed paper trading.
    actor: str | None


class ActivityResponse(ImmutableModel):
    """Both accounts' activity since the previous session began, newest first."""

    since: date
    generated_at: datetime
    events: list[ActivityEventResponse]
    # Events beyond the feed's limit, left out.
    omitted: int = Field(ge=0)


class AccountEquityPointResponse(ImmutableModel):
    session: date
    # Dollars as an exact decimal string.
    equity: str


class AccountEquityLatestResponse(ImmutableModel):
    # The newest captured session; during a session it is today, with its equity so far.
    session: date
    equity: str
    # Cash at the capture, as an exact decimal string; null when that read recorded none.
    cash: str | None
    captured_at: datetime


class AccountPerformanceResponse(ImmutableModel):
    account: Literal["research", "strategy"]
    latest: AccountEquityLatestResponse | None
    # Equity at the session before the latest, for the latest session's change.
    previous_equity: str | None
    # Daily equity over about the last year, oldest first. Empty before the first capture.
    # With a metrics start, it begins at the close before that session.
    history: list[AccountEquityPointResponse]
    # The first session the account's return and drawdown count from, and the research account's
    # closed trades: earlier research activity predates fixes that make it trustworthy, and the
    # strategy account's earlier equity is the old strategy account's. None counts everything.
    metrics_start: date | None = None


class BenchmarkCloseResponse(ImmutableModel):
    session: date
    close: float
    # Set when the price is the latest trade of a session that has not closed yet.
    at: datetime | None = None


class PerformanceResponse(ImmutableModel):
    """Both paper accounts' daily equity beside the benchmark's closes over the same sessions."""

    generated_at: datetime
    benchmark: str
    accounts: list[AccountPerformanceResponse]
    # Stored daily closes from the first account session on, oldest first.
    benchmark_closes: list[BenchmarkCloseResponse]
