import http from "node:http";

const now = "2026-08-06T09:15:00+00:00";
const candidateId = "11111111-1111-4111-8111-111111111111";
const executionId = "44444444-4444-4444-8444-444444444444";
let readFailureMode = "healthy";

const paperExecution = {
  id: executionId, environment: "paper", trade_intent_id: "intent-paper", candidate_id: candidateId,
  client_order_id: "contextual-intent-paper-buy-1", broker_order_id: "paper-order-existing", symbol: "TEST", side: "buy",
  submission_mode: "autonomous_policy", policy_reason: "entry_policy_passed", quantity: "535", limit_price: "9.33",
  worst_case_notional: "4991.55", filled_quantity: "535", filled_avg_price: "8.75", status: "filled",
  submitted_at: now, last_reconciled_at: now, created_at: now, reconciliation_error: null,
  position_diagnostics: { symbol: "TEST", qty: "535", avg_entry_price: "8.75", current_price: "9.10", cost_basis: "4681.25", unrealized_pl: "187.25", unrealized_plpc: "0.0400" },
  event_count: 1, events: [{ id: "event-1", event_type: "fill", broker_status: "filled", event_at: now, payload: {} }],
};
const caseCheck = () => {
  if (readFailureMode === "case-check-unknown") return undefined;
  const closed = readFailureMode === "case-check-closed";
  const overdue = readFailureMode === "case-check-overdue";
  const unavailable = readFailureMode === "case-check-error";
  return {
    schema_version: "paper-case-check.v1",
    status: closed ? "closed" : unavailable ? "unassessable" : "current",
    unavailable_reason: unavailable ? "research case read failed" : null,
    review_required: unavailable,
    reasons: closed ? ["reconciled_broker_fills"] : unavailable ? ["missing_approval_lineage"] : [],
    case_resolution_decision: "keep",
    recommended_monitoring_decision: "keep",
    case_id: "case-test",
    case_status: "untested",
    case_readiness: ["diligence_required"],
    paper_mark_price: closed ? null : "9.10",
    paper_mark_source: "Alpaca Paper portfolio snapshot",
    paper_mark_as_of: closed ? null : now,
    paper_portfolio_snapshot_id: "portfolio-1",
    current_review_price: closed ? null : "8.50",
    current_review_as_of: closed ? null : now,
    entry_price: closed ? null : "8.75",
    entered_at: closed ? null : "2026-08-01T09:15:00+00:00",
    downside_value_per_share: closed ? null : "7.00",
    base_value_per_share: closed ? null : "14.00",
    valuation_horizon: "252 trading days",
    maximum_holding_days: 252,
    server_now: now,
    next_evidence_window: `Re-underwrite on new primary evidence or by ${overdue ? "2026-08-05" : "2026-08-12"}`,
    evidence_deadline_at: closed ? null : overdue ? "2026-08-05T00:00:00Z" : "2026-08-12T00:00:00Z",
    evidence_overdue: overdue,
    falsifiers: closed ? [] : [
      { statement: "Owner cash flow falls below 80", status: "not_evaluated", evaluated_at: null },
      { statement: "Refinancing requires equity issuance", status: "not_evaluated", evaluated_at: null },
    ],
    lineage: {
      status: unavailable ? "missing" : "legacy_reconstructed",
      frozen_at_approval: false,
      research_snapshot_id: "snapshot-2",
      research_snapshot_version: 2,
      research_evidence_hash: "evidencehash123",
      valuation_run_id: "valuation-1",
      approval_id: "approval-1",
      approval_input_hash: "1234567890abcdef",
      case_hash: null,
    },
    same_security_research: null,
    data_quality: { missing_fields: unavailable ? ["approval_lineage"] : [] },
    outcome: { unrealized_pnl: "187.25", base_distance_per_share: "4.90", downside_distance_per_share: "2.10" },
  };
};
const restingPaperExecution = {
  ...paperExecution,
  id: "55555555-5555-4555-8555-555555555555",
  client_order_id: "contextual-intent-paper-sell-1",
  broker_order_id: "paper-order-resting",
  side: "sell",
  filled_quantity: "0",
  filled_avg_price: undefined,
  status: "new",
  last_reconciled_at: "2026-08-07T09:15:00+00:00",
};
const paperEntryQueue = {
  publication_id: "queue-publication-1", payload_sha256: "c".repeat(64),
  strategy_version: "realization_velocity.v2", priority_mode: "realization_velocity", generated_at: now,
  settings: { volatility_lookback: 20, minimum_net_target_return: .02, round_trip_cost_bps: 20, quote_max_age_seconds: 120 },
  items: [{ intent_id: "intent-paper", candidate_id: candidateId, security_id: "security-1", ticker: "TEST", rank: 1, fifo_rank: 2, velocity_rank: 1, candidate_final_score: 88, execution_quality_score: 88, base_target: "10.50", downside_value: "7.00", entry_ceiling: "9.33", maximum_holding_days: 252, observed_quote: "9.00", quote_timestamp: now, usable_return_count: 20, target_window: .1667, target_return: .1667, net_target_return: .1647, daily_volatility: .021, move_sessions: 54.2, quality_weight: .88, realization_velocity_bps: 26.75, state: "accelerated", blocker: null, fallback_reason: null }],
};
const paperScorecard = { realized_pnl_coverage_status: "complete", price_basis_excluded_entry_lots: 0, price_basis_excluded_exit_lots: 0, price_basis_exclusions: [], strategy_version: "realization_velocity.v2", round_trip_cost_bps: 20, realized_exit_lots: 3, gross_realized_pnl: "325", modeled_net_realized_pnl: "310", capital_days: "8200", net_pnl_per_1000_capital_days: "37.80", median_holding_days: 18, win_rate: .667, downside_exit_rate: .333, cumulative_realized_pnl_drawdown: "85", research_maturity: "experimental", outcome_maturity: "developing", sample_sufficient: false, observed_entry_lots: 4, open_entry_lots: 1, oldest_entry_days: 18, evidence_windows: [{ days: 20, eligible_entry_lots: 0 }, { days: 60, eligible_entry_lots: 0 }, { days: 120, eligible_entry_lots: 0 }], benchmark_relative_status: "unavailable", mae_mfe_status: "unavailable", fifo_counterfactual: { comparison_count: 2, comparisons: [] }, paths: [
  { path: "realization_velocity", realized_exit_lots: 3, benchmarked_exit_lots: 3, modeled_net_realized_pnl: "310", net_excess_pnl: "120.50", mean_net_excess_return: 0.008, net_excess_return_lower_bound: -0.004, capital_base: "15000", net_excess_to_capital: "0.008", drawdown_to_capital: "0.0057", profit_gate: { status: "insufficient_sample", minimum_lots: 40, maximum_drawdown_to_capital: 0.25 }, kill_rule: { status: "clear", minimum_lots: 20, maximum_drawdown_to_capital: 0.3, net_excess_floor: -0.05, reason: null, tripped_at: null } },
] };
const layerPath = (path, overrides = {}) => ({ path, realized_exit_lots: 0, benchmarked_exit_lots: 0, modeled_net_realized_pnl: "0", net_excess_pnl: "0", mean_net_excess_return: null, net_excess_return_lower_bound: null, capital_base: "0", net_excess_to_capital: null, drawdown_to_capital: null, profit_gate: { status: "insufficient_sample", minimum_lots: 40, maximum_drawdown_to_capital: 0.25 }, kill_rule: { status: "clear", minimum_lots: 20, maximum_drawdown_to_capital: 0.4, net_excess_floor: null, reason: null, tripped_at: null }, ...overrides });
const layerPosition = (overrides) => ({ id: "55555555-5555-4555-8555-555555555555", layer: "drift_long", ticker: "ACME", sector_ticker: "XLK", accession: "0000000001-26-000001", status: "open", signal_date: "2026-08-04", entry_date: "2026-08-05", scheduled_exit_date: "2026-09-30", exit_date: null, exit_reason: null, weight: 0.05, rank: 0.96, volume_z: 4.2, day_one_excess: 0.061, regime: "risk_on", old_account: false, entry_open: null, entry_price: 18.2, quantity: 412, stop_price: 16.05, mark_close: 19.11, mark_date: "2026-08-05", closes: [{ session: "2026-08-05", close: 19.11 }], open_return: 0.05, exit_price: null, net_return: null, benchmark_return: null, skip_reason: null, cancel_reason: null, error: null, ...overrides });
// A year of weekday sessions to 2026-08-05: risk-on, a spring correction, a false start, then risk-on again.
const regimeHistory = (() => {
  const runs = [["risk_on", 150], ["risk_off", 21], ["risk_on", 3], ["risk_off", 6], ["risk_on", 72]];
  const total = runs.reduce((sum, [, count]) => sum + count, 0);
  const days = [];
  for (const day = new Date("2026-08-05T00:00:00Z"); days.length < total; day.setUTCDate(day.getUTCDate() - 1)) {
    if (day.getUTCDay() % 6) days.unshift(day.toISOString().slice(0, 10));
  }
  const regimes = runs.flatMap(([regime, count]) => Array(count).fill(regime));
  return days.map((session, index) => ({ session, regime: regimes[index], close: 600, average: 580 }));
})();
const strategyLayers = {
  mode: "shadow",
  regime_history: regimeHistory,
  benchmark_sessions: 460,
  ribbon_sessions: 252,
  regime: "risk_on",
  regime_as_of: "2026-08-05",
  hold_sessions: 40,
  stop_atr: 3,
  slots: 15,
  last_run: { status: "succeeded", started_at: now, finished_at: now, error: null, position_errors: {} },
  // The overlay half at 2x: 221 UPRO bought at $90.00, at a $95.00 last trade after a $94.00 close.
  overlay: { targets: { UPRO: 2 / 3, IEF: 1 / 6, GLDM: 1 / 6 }, signal_day: "2026-08-05", close: 748, average: 690.1, volatility: 0.11, held: { UPRO: 221 }, entry_prices: { UPRO: 90 }, prices: { UPRO: 95 }, previous_closes: { UPRO: 94 }, status: null },
  entry_fills: { count: 12, mean_above_open: 0.0045 },
  layers: [
    { layer: "drift_long", trades_in: ["risk_on", "risk_off"], scorecard: layerPath("drift_long", { realized_exit_lots: 14, benchmarked_exit_lots: 14, modeled_net_realized_pnl: "0.031", net_excess_pnl: "0.012", net_excess_return_lower_bound: 0.004, capital_base: "0.4", net_excess_to_capital: "0.03", drawdown_to_capital: "0.06", mean_net_excess_return: 0.002 }), exit_reasons: { stop: 4, time: 10 } },
  ],
  active_positions: [
    layerPosition({}),
    // Still running off on the old strategy account.
    layerPosition({ id: "99999999-9999-4999-8999-999999999999", ticker: "OLDY", old_account: true, signal_date: "2026-07-30", entry_date: "2026-07-31" }),
    layerPosition({ id: "66666666-6666-4666-8666-666666666666", ticker: "NEXT", status: "pending", signal_date: "2026-08-05", entry_date: "2026-08-06", entry_price: null, quantity: null, stop_price: null, mark_close: null, mark_date: null, open_return: null }),
  ],
  latest_signals: [
    layerPosition({ id: "66666666-6666-4666-8666-666666666666", ticker: "NEXT", status: "pending", signal_date: "2026-08-05", entry_date: "2026-08-06" }),
    layerPosition({ id: "77777777-7777-4777-8777-777777777777", ticker: "SKIP", status: "skipped", rank: 0.81, signal_date: "2026-08-05", entry_date: "2026-08-06", skip_reason: "no_free_slot" }),
  ],
  recent_closed: [
    layerPosition({ id: "88888888-8888-4888-8888-888888888888", ticker: "DONE", status: "closed", entry_date: "2026-06-01", exit_date: "2026-07-28", exit_reason: "time", exit_price: 19.0, net_return: 0.042, benchmark_return: 0.01 }),
  ],
};

// Weekday sessions to 2026-08-05: each account idles at $100,000, then trades; SPY drifts up.
// The market was closed on Friday 3 July 2026, so that weekday has no equity and no SPY close.
const performance = (() => {
  const days = [];
  for (const day = new Date("2026-08-05T00:00:00Z"); days.length < 60; day.setUTCDate(day.getUTCDate() - 1)) {
    if (day.getUTCDay() % 6) days.unshift(day.toISOString().slice(0, 10));
  }
  const open = (point) => point.session !== "2026-07-03";
  const equity = (start, drift) => days.map((session, index) => ({
    session,
    equity: (index < start ? 100000 : 100000 + (index - start) * drift + Math.sin(index / 3) * 220).toFixed(2),
  })).filter(open);
  const account = (name, start, drift) => {
    const history = equity(start, drift);
    return {
      account: name,
      latest: { session: history.at(-1).session, equity: history.at(-1).equity, cash: name === "research" ? "95318.75" : "61200.00", captured_at: now },
      previous_equity: history.at(-2).equity,
      history,
    };
  };
  return {
    generated_at: now,
    benchmark: "SPY",
    accounts: [account("research", 20, 31.5), account("strategy", 34, -12.25)],
    benchmark_closes: days.map((session, index) => ({ session, close: Number((600 + index * 0.35 + Math.cos(index / 4) * 2).toFixed(2)) })).filter(open),
  };
})();

const health = {
  status: "degraded",
  attention: ["workflow_failed:daily_reference_refresh"],
  source_revision: "mock-revision",
  generated_at: now,
  orchestrator: { status: "ok", scheduler_heartbeat_at: now, scheduler_heartbeat_age_seconds: 12, scheduler_heartbeat_max_age_seconds: 180 },
  workflows: {
    hourly_primary_ingestion: { status: "succeeded", started_at: now, finished_at: now, error: null },
    daily_reference_refresh: { status: "failed", started_at: now, finished_at: now, error: "Alpaca tradable-asset refresh failed" },
    publish_daily_queue: { status: "succeeded", started_at: now, finished_at: now, error: null },
    paper_lifecycle: { status: "succeeded", started_at: now, finished_at: now, error: null },
    strategy_layers: { status: "succeeded", started_at: now, finished_at: now, error: null },
    weekly_backtest: null,
  },
  paper_control: { environment: "paper", feature_enabled: true, autonomous_enabled: true, kill_switch: "locked", transmission_ready: false, blocking_failures: ["kill_switch_locked"], last_control_event: { id: "control-1", action: "disable", reason: "Paper test", reviewer: "cli:owner", created_at: now } },
  unresolved_dead_letters: 2,
  data_counts: { active_securities: 1200, candidates: 2, paper_executions: 2, active_paper_orders: 1 },
};

const json = (response, status, body) => {
  response.writeHead(status, { "content-type": "application/json", "access-control-allow-origin": "*" });
  response.end(JSON.stringify(body));
};

const activityEvent = (overrides) => ({ kind: "bought", account: "strategy", session: "2026-08-05", at: null, path: "drift_long", ticker: null, quantity: null, price: null, lot_return: null, reason: null, actor: null, ...overrides });
// Thursday 6 Aug 2026 before the open in New York, so the feed starts with Wednesday's session.
const activity = {
  since: "2026-08-05",
  generated_at: now,
  omitted: 0,
  events: [
    activityEvent({ kind: "stopped", account: null, path: null, session: "2026-08-05", at: now, reason: "Paper test", actor: "owner" }),
    activityEvent({ kind: "sold", ticker: "DONE", quantity: 100, price: 20.7, lot_return: 0.031, reason: "time" }),
    activityEvent({ kind: "bought", account: "research", path: "realization_velocity", ticker: "FAST", at: "2026-08-05T13:31:00+00:00", quantity: 535, price: 8.75 }),
    activityEvent({ kind: "skipped", ticker: "FOO", at: "2026-08-05T12:45:00+00:00", reason: "no_free_slot" }),
  ],
};

// The strategy account by half, from the broker's fills: Drift's ACME and a closed DONE, the overlay's UPRO
// (the 221 shares the layers read holds) and a spell in SSO it has left.
const halfLine = (overrides) => ({ closed: null, sold_shares: 0, sold: 0, dividends: 0, cost: 0, value: 0, ...overrides });
const strategyHalves = {
  benchmark: "SPY",
  start_session: "2026-07-17",
  start_equity: "100000.00",
  marked_at: null,
  marked_on: "2026-08-05",
  halves: [
    {
      half: "drift", share: 0.5, base: 50000, first_fill: "2026-07-21", profit: 584.92, bought: 12498.4, benchmark_profit: 150.25,
      daily: [["2026-07-21", -20], ["2026-07-28", 210], ["2026-08-04", 150], ["2026-08-05", 584.92]].map(([session, profit]) => ({ session, profit })),
      lines: [
        halfLine({ symbol: "ACME", opened: "2026-08-05", bought_shares: 412, bought: 7498.4, cost: 7498.4, value: 7873.32, profit: 374.92, benchmark_profit: 30.25 }),
        halfLine({ symbol: "DONE", opened: "2026-07-21", closed: "2026-07-28", bought_shares: 250, sold_shares: 250, bought: 5000, sold: 5210, profit: 210, benchmark_profit: 120 }),
      ],
    },
    {
      half: "overlay", share: 0.5, base: 50000, first_fill: "2026-07-20", profit: 805, bought: 27890, benchmark_profit: 410.5,
      daily: [["2026-07-20", 40], ["2026-07-21", -120], ["2026-07-28", -300], ["2026-08-04", 584], ["2026-08-05", 805]].map(([session, profit]) => ({ session, profit })),
      lines: [
        halfLine({ symbol: "UPRO", opened: "2026-07-28", bought_shares: 221, bought: 19890, cost: 19890, value: 20995, profit: 1105, benchmark_profit: 380.5 }),
        halfLine({ symbol: "SSO", opened: "2026-07-20", closed: "2026-07-28", bought_shares: 100, sold_shares: 100, bought: 8000, sold: 7700, profit: -300, benchmark_profit: 30 }),
      ],
    },
  ],
};

// Read mode "server" answers as the strategy server does: one account, no research cycle, scheduler or stored
// SPY bars. It carries enough closed trades and skipped signals to fill a phone's width.
const ran = { status: "succeeded", started_at: now, finished_at: "2026-08-06T09:15:03+00:00", error: null };
const server = {
  "/health": {
    ...health,
    status: "ok",
    attention: [],
    orchestrator: { status: "missing", scheduler_heartbeat_at: null, scheduler_heartbeat_age_seconds: null, scheduler_heartbeat_max_age_seconds: 180 },
    workflows: { hourly_primary_ingestion: null, publish_daily_queue: null, paper_lifecycle: null, strategy_layers: ran, account_equity: ran, earnings_calendar_capture: ran, nightly_housekeeping: ran },
    unresolved_dead_letters: 0,
    data_counts: { active_securities: 0, candidates: 0, paper_executions: 0, active_paper_orders: 0 },
  },
  "/performance": { ...performance, accounts: performance.accounts.filter((item) => item.account === "strategy") },
  "/paper-executions": [],
  "/paper-execution/strategy-scorecard": { ...paperScorecard, paths: [] },
  "/strategy-layers": {
    ...strategyLayers,
    regime_history: [],
    benchmark_sessions: 0,
    recent_closed: [["DONE", "2026-07-28", 0.042], ["SEPT", "2026-07-21", -0.031], ["WIDE", "2026-07-14", 0.018], ["LONG", "2026-07-07", -0.052], ["BRK.B", "2026-06-30", 0.027]].map(([ticker, exit_date, net_return], index) => layerPosition({
      id: `88888888-8888-4888-8888-88888888888${index}`, ticker, status: "closed", entry_date: "2026-06-01", exit_date, exit_reason: net_return < 0 ? "stop" : "time", exit_price: 19.0, net_return, benchmark_return: 0.01,
    })),
  },
  "/activity": {
    ...activity,
    events: [
      ...activity.events.filter((event) => event.account !== "research"),
      ...["ALPHA", "BRK.B", "CHARLIE", "DELTA", "ECHO", "FOXTROT", "GOLF", "HOTEL", "INDIA", "JULIET", "KILO", "LIMA"].map((ticker) => activityEvent({ kind: "skipped", ticker, at: "2026-08-05T12:45:00+00:00", reason: "no_free_slot" })),
    ],
  },
};

http.createServer((request, response) => {
  const url = new URL(request.url, "http://127.0.0.1:8200");
  const path = url.pathname;
  if (request.method === "GET" && path === "/__test/read-mode") {
    readFailureMode = url.searchParams.get("value") ?? "healthy";
    return json(response, 200, { mode: readFailureMode });
  }
  if (request.method === "GET" && readFailureMode === "timeout") return setTimeout(() => json(response, 200, []), 2_000);
  if (request.method === "GET" && readFailureMode === "invalid") {
    response.writeHead(200, { "content-type": "application/json" });
    return response.end("not-json");
  }
  if (request.method === "GET" && ["403", "500"].includes(readFailureMode)) return json(response, Number(readFailureMode), { detail: "test failure" });
  if (request.method === "GET" && readFailureMode === "server" && path in server) return json(response, 200, server[path]);
  if (request.method === "GET" && path === "/health") return json(response, 200, health);
  if (request.method === "GET" && path === "/paper-execution/control") return json(response, 200, readFailureMode === "null-control" ? null : { environment: "paper", feature_enabled: true, autonomous_enabled: true, kill_switch: "locked", transmission_ready: false, blocking_failures: [], last_control_event: { id: "control-1", action: "disable", reason: "Paper test", reviewer: "owner", created_at: now } });
  if (request.method === "GET" && path === "/paper-execution/entry-queue") return json(response, 200, paperEntryQueue);
  if (request.method === "GET" && path === "/paper-execution/strategy-scorecard") return json(response, 200, paperScorecard);
  if (request.method === "GET" && path === "/strategy-layers") return json(response, 200, strategyLayers);
  if (request.method === "GET" && path === "/strategy-halves") return json(response, 200, strategyHalves);
  if (request.method === "GET" && path === "/activity") return json(response, 200, activity);
  if (request.method === "GET" && path === "/performance") return json(response, 200, performance);
  if (request.method === "GET" && path === "/paper-executions") {
    const currentCaseCheck = caseCheck();
    const withCaseCheck = currentCaseCheck ? { ...paperExecution, case_check: currentCaseCheck } : paperExecution;
    return json(response, 200, readFailureMode === "case-check-closed"
      ? [{ ...withCaseCheck, position_diagnostics: null }, { ...restingPaperExecution, status: "filled", filled_quantity: "535", filled_avg_price: "9.10", position_diagnostics: null }]
      : [withCaseCheck, restingPaperExecution]);
  }
  if (request.method === "GET" && path === `/paper-executions/${executionId}`) {
    if (request.headers.authorization) return json(response, 500, { detail: "browser authorization leaked upstream" });
    return json(response, 200, paperExecution);
  }
  return json(response, 404, { detail: `No mock route for ${request.method} ${path}` });
}).listen(8200, "127.0.0.1");
