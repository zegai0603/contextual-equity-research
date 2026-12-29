import { render, screen, within } from "@testing-library/react";
import { expect, test, vi } from "vitest";

import { OverviewLead } from "@/components/overview/overview-lead";
import { AccountsSection, ActivitySection } from "@/components/overview/overview-sections";
import { activityLine, activityWindow, eventWhen } from "@/lib/activity";
import { headlinePaths, regimeSentence, signalOutcome } from "@/lib/strategy";

import { activity, activityEvent, executions, layerScorecard, overlay, queue, scorecard, strategyLayers, strategyPosition } from "./fixtures";

const api = vi.hoisted(() => ({
  getActivity: vi.fn(),
  getPaperExecutions: vi.fn(),
  getPaperStrategyScorecard: vi.fn(),
  getPaperEntryQueue: vi.fn(),
  getPaperExecutionControl: vi.fn(),
  getStrategyLayers: vi.fn(),
  getPerformance: vi.fn(),
  getHealth: vi.fn(),
}));
vi.mock("@/lib/api", () => api);
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));

const loaded = <T,>(data: T) => ({ state: "loaded" as const, data, observedAt: "2026-08-12T02:00:00Z" });

test("the accounts strip gives both accounts their value, return beside SPY, holdings and next entries", async () => {
  const history = [{ session: "2026-08-10", equity: "100000.00" }, { session: "2026-08-11", equity: "101000.00" }];
  api.getPerformance.mockResolvedValue(loaded({
    generated_at: "2026-08-12T02:00:00Z",
    benchmark: "SPY",
    accounts: [
      { account: "research", latest: { session: "2026-08-11", equity: "101000.00", cash: "1000.00", captured_at: "2026-08-12T02:00:00Z" }, previous_equity: "100000.00", history },
      { account: "strategy", latest: null, previous_equity: null, history: [] },
    ],
    benchmark_closes: [{ session: "2026-08-10", close: 600 }, { session: "2026-08-11", close: 606 }],
  }));
  api.getPaperExecutions.mockResolvedValue(loaded(executions));
  api.getPaperEntryQueue.mockResolvedValue(loaded(queue));
  // OLDY is on the old account: listed on the account page, but not counted beside this account's value.
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, overlay, active_positions: [...strategyLayers.active_positions, strategyPosition({ id: "stuck", ticker: "STUK", status: "error" }), strategyPosition({ id: "old", ticker: "OLDY", old_account: true })] }));
  render(await AccountsSection());

  const research = screen.getByRole("region", { name: "Research account" });
  expect(within(research).getByRole("link", { name: "Research account" })).toHaveAttribute("href", "/positions?account=research");
  expect(within(research).getByText("$101,000.00")).toBeInTheDocument();
  expect(within(research).getByText("SPY +1.00%")).toBeInTheDocument();
  expect(within(research).getByText(/1 position · \$85 at cost/)).toBeInTheDocument();
  expect(within(research).getByText("1 entry queued")).toBeInTheDocument();

  const strategy = screen.getByRole("region", { name: "Strategy account" });
  expect(strategy).toHaveTextContent("No equity recorded yet.");
  expect(within(strategy).getByText(/2 positions ·/)).toBeInTheDocument();
  expect(within(strategy).getByText("221 UPRO, worth $20,995")).toBeInTheDocument();
  expect(within(strategy).getByText("1 position in error: STUK").closest("div")).toHaveClass("is-alert");
  expect(within(strategy).getByText("1 entry at the next open")).toBeInTheDocument();
});

test("regime and signal outcomes read in the strategy's own terms", () => {
  expect(regimeSentence({ ...strategyLayers, regime: "risk_off" })).toBe(
    "The S&P 500 closed below its 200-session average on 10 Aug 2026, so Drift long takes new signals.",
  );
  expect(regimeSentence({ ...strategyLayers, regime: null })).toBe("No run has recorded the market regime yet.");
  expect(signalOutcome(strategyPosition({ status: "skipped", skip_reason: "no_free_slot" }))).toEqual({ word: "Skipped", text: "No free slot", taken: false });
  expect(signalOutcome(strategyPosition({ status: "cancelled", cancel_reason: "below_one_share" }))).toEqual({ word: "Cancelled", text: "Too small for one share", taken: false });
  expect(signalOutcome(strategyPosition({ status: "skipped", skip_reason: "something_new" })).text).toBe("Something new");
});

test("the headline weighs a layer only once it has a lot or a kill, and names a stopped layer even without research data", () => {
  const [long] = strategyLayers.layers;
  const empty = { layer: "drift_risk_off", trades_in: ["risk_off" as const], scorecard: layerScorecard("drift_risk_off"), exit_reasons: {} };
  expect(headlinePaths([], strategyLayers.layers)?.map((path) => path.path)).toEqual(["drift_long"]);
  expect(headlinePaths(null, strategyLayers.layers)).toBeNull();
  const tripped = { ...empty, scorecard: { ...empty.scorecard, kill_rule: { ...empty.scorecard.kill_rule, status: "tripped" as const, reason: "drawdown_above_limit" as const } } };
  expect(headlinePaths(null, [long, tripped])?.map((path) => path.path)).toEqual(["drift_risk_off"]);
});

test("the feed says what each account did since the previous session", async () => {
  api.getActivity.mockResolvedValue(loaded(activity));
  render(await ActivitySection());

  const feed = screen.getByRole("region", { name: "Since Friday" });
  expect(feed).toHaveTextContent("Newest first, from the start of 16 Oct 2026. Times are New York.");
  const items = within(feed).getAllByRole("listitem");
  expect(items.map((item) => item.textContent)).toEqual([
    "19 Oct 09:00TradingNew entries stopped on both accounts by zk: broker outage",
    "19 Oct 08:45FOOSkipped: Reports 21 Oct 2026, within 2 sessionsStrategy · Drift long",
    "16 Oct CloseDONESold 100 sh at $20.70, hold ended, +3.10% netStrategy · Drift long",
    "16 Oct 09:30ACMEBought 412 sh at $18.20 at the openStrategy · Drift long",
  ]);
  expect(items[0]).toHaveClass("is-alert");
});

test("an empty feed says nothing happened, and a failed read says what failed", async () => {
  api.getActivity.mockResolvedValue(loaded({ ...activity, since: "2026-10-18", generated_at: "2026-10-19T14:00:00Z", events: [] }));
  render(await ActivitySection());
  expect(screen.getByRole("region", { name: "Since yesterday" })).toHaveTextContent("No fills, skips, kill trips or stops since yesterday.");

  api.getActivity.mockResolvedValue({ state: "unavailable", kind: "timed_out" });
  render(await ActivitySection());
  expect(screen.getByRole("alert")).toHaveTextContent("Current data timed out: activity.");
});

test("feed lines use fixed words for every kind", () => {
  expect(activityWindow({ ...activity, since: "2026-10-16", generated_at: "2026-10-17T14:00:00Z" })).toBe("yesterday");
  expect(activityLine(activityEvent({ kind: "bought", account: "strategy", ticker: "ACME", quantity: null, price: 18.2 })).text).toBe("Entered at $18.20 at the open, in shadow");
  expect(activityLine(activityEvent({ kind: "sold", account: "research", path: "reverse_expectations", ticker: "TEST", quantity: 10, price: 11, lot_return: 0.098, reason: "base_value_target_resting_limit" }))).toMatchObject({
    text: "Sold 10 sh at $11.00, target reached",
    lotReturn: 0.098,
    source: "Research · Reverse expectations",
  });
  expect(activityLine(activityEvent({ kind: "cancelled", ticker: "ACME", reason: "paper_stop" })).text).toBe("Cancelled: New entries were stopped");
  expect(activityLine(activityEvent({ kind: "rejected", account: "research", ticker: "NOPE", reason: "sell" }))).toMatchObject({ text: "Sell order rejected", alert: true });
  expect(activityLine(activityEvent({ kind: "killed", path: "drift_long", ticker: null, reason: "drawdown_above_limit" }))).toMatchObject({
    subject: "Drift long",
    text: "Kill rule tripped on drawdown above limit. It takes no new entries.",
    alert: true,
  });
  expect(activityLine(activityEvent({ kind: "resumed", account: null, path: null, ticker: null, actor: "zk", reason: "fixed" }))).toMatchObject({ subject: "Trading", text: "New entries resumed by zk: fixed", source: null });
  expect(activityLine(activityEvent({ kind: "stopped", account: "research", path: null, ticker: null, actor: "system", reason: "broker unreachable" }))).toMatchObject({
    text: "Research entries locked automatically: broker unreachable",
    source: "Research",
    alert: true,
  });
  expect(eventWhen(activityEvent({ kind: "sold", reason: "stop" }))).toEqual({ day: "16 Oct", time: "In session" });
});

test("folds skips with the same reason at the same moment into one feed row", async () => {
  const { feedRows } = await import("@/lib/activity");
  const skip = (ticker: string, at = "2026-11-05T13:48:00Z") => ({ kind: "skipped" as const, ticker, session: "2026-11-05", at, account: "strategy" as const, path: "drift_long", reason: "no_free_slot", quantity: null, price: null, lot_return: null });
  const rows = feedRows([skip("ANET"), skip("REYN"), skip("SMG", "2026-11-05T14:48:00Z")] as never);
  expect(rows.map((row) => row.tickers)).toEqual([["ANET", "REYN"], ["SMG"]]);
});

test("with health unread the lead shows a Health unknown tile and claims no research stop", async () => {
  const failed = { state: "unavailable" as const, kind: "timed_out" as const };
  for (const read of [api.getPaperExecutions, api.getPaperStrategyScorecard, api.getHealth, api.getStrategyLayers, api.getPerformance]) read.mockResolvedValue(failed);
  // The server's control: the research flag off keeps the switch locked while the account trades.
  api.getPaperExecutionControl.mockResolvedValue(loaded({ environment: "paper", feature_enabled: false, autonomous_enabled: false, kill_switch: "locked", transmission_ready: false, blocking_failures: ["paper_execution_feature_disabled"], last_control_event: null }));
  render(await OverviewLead());

  const status = screen.getByLabelText("Trading status");
  expect(status).toHaveTextContent("HealthUnknown");
  expect(status).not.toHaveTextContent("Stopped");
  expect(screen.getByText("Account values could not be read.")).not.toHaveClass("srOnly");
});
