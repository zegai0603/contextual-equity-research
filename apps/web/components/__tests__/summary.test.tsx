import { describe, expect, test } from "vitest";

import { formatClose, formatDate, formatPercent, formatTime, formatUsd, sentenceCase } from "@/lib/format";
import type { AccountSummary } from "@/lib/performance";
import { idleText } from "@/lib/strategy";
import { accountSentence, overviewHeadline, pathSentence, pathState, researchRuns, statusItems, stopState } from "@/lib/summary";
import { attentionText, groupJobs } from "@/lib/system";
import type { Health, PaperStrategyPath } from "@/lib/types";

import { autonomousControl, scorecard, strategyLayers, strategyPosition } from "./fixtures";

const path = scorecard.paths[0];
const withPath = (overrides: Partial<PaperStrategyPath>): PaperStrategyPath => ({ ...path, ...overrides });

describe("formatting", () => {
  test("signs money with a true minus and never shows negative zero", () => {
    expect(formatUsd("497.25", { signed: true })).toBe("+$497.25");
    expect(formatUsd("-41.5", { signed: true })).toBe("−$41.50");
    expect(formatUsd("-0.004", { signed: true })).toBe("$0.00");
    expect(formatUsd("1499.5", { whole: true })).toBe("$1,500");
    expect(formatUsd(null)).toBe("—");
    expect(formatPercent(-0.004, { signed: true })).toBe("−0.40%");
    expect(sentenceCase("realization_velocity")).toBe("Realization velocity");
  });
});

describe("overview headline", () => {
  const summary = (overrides: Partial<AccountSummary>): AccountSummary => ({
    account: "research",
    name: "Research account",
    equity: "93415.20",
    cash: "50000.00",
    session: "2026-10-22",
    capturedAt: "2026-10-22T14:00:00Z",
    change: null,
    changeRatio: null,
    metricsStart: null,
    points: [{ session: "2026-01-30", account: 0, benchmark: 0 }, { session: "2026-10-22", account: -0.0662, benchmark: 0.124 }],
    sinceStart: -0.0662,
    benchmarkSinceStart: 0.124,
    benchmarkThrough: "2026-10-22",
    ...overrides,
  });

  test("gives each account's value and return beside SPY, then the path closest to its gate", () => {
    const strategy = summary({ account: "strategy", name: "Strategy account", equity: "100486", sinceStart: 0.00004, benchmarkSinceStart: 0.004, points: [{ session: "2026-10-21", account: 0, benchmark: 0 }] });
    expect(overviewHeadline({ accounts: [summary({}), strategy], benchmark: "SPY", paths: scorecard.paths })).toEqual([
      "The research account is worth $93,415, down 6.62% since the 30 Jan 2026 close, against SPY up 12.40%.",
      "The strategy account is worth $100,486, level since the 21 Oct 2026 close, against SPY up 0.40%.",
      "No path has reached its 40-lot gate yet; Reverse expectations is closest with 2.",
    ]);
  });

  test("says when account values are missing, and gives only the value before a return exists", () => {
    expect(overviewHeadline({ accounts: null, benchmark: "SPY", paths: [] })).toEqual([
      "Account values could not be read.",
      "No entry path has closed a trade yet.",
    ]);
    expect(overviewHeadline({ accounts: [], benchmark: "SPY", paths: null })).toEqual(["No account value has been recorded yet."]);
    expect(accountSentence(summary({ sinceStart: null, points: [] }), "SPY")).toBe("The research account is worth $93,415.");
    expect(accountSentence(summary({ benchmarkSinceStart: null }), "SPY")).toBe("The research account is worth $93,415, down 6.62% since the 30 Jan 2026 close.");
  });

  test("puts a stopped path ahead of a passing one, and names a failing path instead of claiming none reached its gate", () => {
    const stopped = withPath({ path: "fast_exit", kill_rule: { status: "tripped", minimum_lots: 20, maximum_drawdown_to_capital: 0.3, net_excess_floor: -0.05, reason: "drawdown_above_limit", tripped_at: null } });
    const passing = withPath({ path: "slow_exit", profit_gate: { ...path.profit_gate, status: "passing" } });
    expect(overviewHeadline({ accounts: [], benchmark: "SPY", paths: [passing, stopped] })[1]).toBe("Fast exit was stopped by the kill rule.");
    const failing = withPath({ realized_exit_lots: 45, profit_gate: { ...path.profit_gate, status: "failing" } });
    expect(overviewHeadline({ accounts: [], benchmark: "SPY", paths: [failing, path] })[1]).toBe("Reverse expectations has enough lots but misses the profit gate.");
  });
});

describe("path state", () => {
  test("describes each gate state in the gate's own terms", () => {
    expect(pathState(path)).toMatchObject({ word: "Gathering evidence", tone: "neutral" });
    expect(pathSentence(path)).toBe("Reverse expectations has 2 of 40 lots. Its lower bound is −4.00%; the gate is judged after 38 more lots.");

    const incomplete = withPath({ realized_exit_lots: 41, benchmarked_exit_lots: 40, profit_gate: { ...path.profit_gate, status: "benchmark_incomplete" } });
    expect(pathSentence(incomplete)).toBe("Reverse expectations has 41 closed lots, but 1 exit lacks sector-ETF prices, so the gate cannot be judged yet.");

    const tripped = withPath({ kill_rule: { status: "tripped", minimum_lots: 20, maximum_drawdown_to_capital: 0.3, net_excess_floor: -0.05, reason: "cumulative_net_excess_below_floor", tripped_at: "2026-08-12T02:00:00Z" } });
    expect(pathState(tripped)).toMatchObject({ word: "Stopped", tone: "alert" });
    expect(pathSentence(tripped)).toMatch(/^Reverse expectations was stopped by the kill rule on 12 Aug 2026.*: its net excess over the sector benchmark fell below the floor\.$/);
  });
});

describe("status line", () => {
  const health = {
    orchestrator: { status: "ok" },
    workflows: {
      paper_lifecycle: { status: "failed", started_at: "2026-08-12T02:00:00Z", finished_at: null, error: "boom" },
      strategy_layers: null,
    },
  } as unknown as Health;

  test("reports entries, resting orders and the two trading jobs", () => {
    expect(statusItems(autonomousControl, health, 2)).toEqual([
      { label: "Entries", value: "On", alert: false },
      { label: "Resting orders", value: "2", alert: false },
      { label: "Paper cycle", value: expect.stringMatching(/^failed 12 Aug 2026/), alert: true },
      { label: "Strategy layers", value: "Never run", alert: false },
    ]);
  });

  test("fails closed when control is unknown and does not repeat the kill switch as a reason", () => {
    expect(statusItems(null, null, null)).toEqual([
      { label: "Entries", value: "State unknown", alert: true },
      { label: "Resting orders", value: "Unknown", alert: true },
    ]);
    const locked = { ...autonomousControl, kill_switch: "locked" as const, transmission_ready: false, blocking_failures: ["kill_switch_locked", "portfolio_stale"] };
    expect(statusItems(locked, null, 1)).toEqual([
      { label: "Entries", value: "Stopped: portfolio stale", alert: true },
      { label: "Resting orders", value: "1, still live at the broker", alert: true },
    ]);
  });
});

test("without the research account, entries follow the strategy's own stop and research tiles are left out", () => {
  const health = { orchestrator: { status: "missing" }, workflows: { paper_lifecycle: null, strategy_layers: { status: "succeeded", started_at: "2026-11-06T14:45:00Z", finished_at: "2026-11-06T14:48:00Z", error: null } } } as unknown as Health;
  const featureOff = { ...autonomousControl, feature_enabled: false, transmission_ready: false, blocking_failures: ["paper_execution_feature_disabled"] };
  expect(statusItems(featureOff, health, 0, false)).toEqual([
    { label: "Entries", value: "On", alert: false },
    { label: "Strategy layers", value: expect.stringMatching(/^Last ran 6 Nov 2026/), alert: false },
  ]);
  const personStop = { ...featureOff, kill_switch: "locked" as const, last_control_event: { id: "e", action: "disable" as const, reason: "checking", reviewer: "console", created_at: "2026-11-06T15:00:00Z" } };
  expect(statusItems(personStop, health, 0, false)[0]).toEqual({ label: "Entries", value: "Stopped", alert: true });
  const autoLock = { ...personStop, last_control_event: { ...personStop.last_control_event, reviewer: "system" } };
  expect(statusItems(autoLock, health, 0, false)[0].value).toBe("On");
  // The feature flag keeps the switch "locked" there, so only the last event says a stop was released.
  const resumed = { ...personStop, last_control_event: { ...personStop.last_control_event, action: "enable" as const } };
  expect(statusItems(resumed, health, 0, false)[0]).toEqual({ label: "Entries", value: "On", alert: false });
});

test("system health speaks in sentences and keeps trading jobs apart", () => {
  expect(attentionText("workflow_failed:daily_reference_refresh")).toBe("The last daily reference refresh run failed.");
  expect(attentionText("workflow_blocked:publish_daily_queue")).toBe("The last publish daily queue run was blocked.");
  expect(attentionText("funnel_stalled:universe_scan_candidates")).toBe(
    "No universe scan candidates since the last close, though the previous ten sessions usually had some. A check is likely holding everything.",
  );
  expect(attentionText("something_new")).toBe("something new");
  const groups = groupJobs({ strategy_layers: null, hourly_primary_ingestion: null });
  expect(groups.trading.map((job) => [job.title, job.known])).toEqual([["Paper cycle", false], ["Strategy layers", true]]);
  expect(groups.feeding.map((job) => job.title)).toEqual(["Hourly primary ingestion"]);
});

test("unread health is unknown, not the research machine: only a person's stop and the unknown are stated", () => {
  expect(researchRuns(null)).toBeNull();
  expect(researchRuns({ workflows: { paper_lifecycle: null } } as unknown as Health)).toBe(false);
  // On the server the research flag keeps the switch locked; with health unread that must not read as a stop.
  const featureOff = { ...autonomousControl, kill_switch: "locked" as const, feature_enabled: false, transmission_ready: false, blocking_failures: ["paper_execution_feature_disabled"] };
  expect(statusItems(featureOff, null, null, null)).toEqual([
    { label: "Entries", value: "State unknown", alert: true },
    { label: "Health", value: "Unknown", alert: true },
  ]);
  expect(statusItems(null, null, null, null)[0]).toEqual({ label: "Entries", value: "State unknown", alert: true });
  expect(statusItems(autonomousControl, null, null, null)[0]).toEqual({ label: "Entries", value: "On", alert: false });
  const personStop = { ...featureOff, last_control_event: { id: "e", action: "disable" as const, reason: "checking", reviewer: "console", created_at: "2026-11-06T15:00:00Z" } };
  expect(statusItems(personStop, null, null, null)).toEqual([
    { label: "Entries", value: "Stopped", alert: true },
    { label: "Health", value: "Unknown", alert: true },
  ]);
});

test("the stop band says what is true on each machine, and never quotes a resume as a research pause", () => {
  const event = { id: "e", action: "enable" as const, reason: "fills checked", reviewer: "console", created_at: "2026-11-06T15:00:00Z" };
  const featureOff = { ...autonomousControl, kill_switch: "locked" as const, feature_enabled: false, transmission_ready: false, blocking_failures: ["paper_execution_feature_disabled"], last_control_event: event };
  // The server: the flag keeps the switch locked, the account trades, and research is not mentioned.
  expect(stopState("strategy", featureOff, false)).toEqual({ stopped: false, note: "Looks for signals at 08:45 New York on trading days. Resumed 6 Nov 2026, 11:00 pm SGT." });
  expect(stopState("strategy", { ...featureOff, last_control_event: { ...event, action: "disable", reason: "checking fills" } }, false))
    .toEqual({ stopped: true, note: "Stopped 6 Nov 2026, 11:00 pm SGT: checking fills" });
  // The Mac: an automatic lock is quoted as one; a resume with the switch still locked names what blocks instead.
  expect(stopState("strategy", { ...featureOff, last_control_event: { ...event, action: "disable", reviewer: "system", reason: "broker unreachable" } }, true).note)
    .toBe("Research orders are paused automatically (broker unreachable); this account keeps trading.");
  expect(stopState("strategy", featureOff, true).note).toBe("Research orders are off (paper execution feature disabled); this account keeps trading.");
  // A lock from a failure is not a stop: the switch offers Stop, with the failure as the note.
  expect(stopState("research", featureOff, true)).toEqual({ stopped: false, locked: true, note: "New entries are off: paper execution feature disabled." });
  const systemLock = { ...featureOff, last_control_event: { ...event, action: "disable" as const, reviewer: "system", reason: "broker unreachable" } };
  expect(stopState("research", systemLock, true)).toEqual({ stopped: true, note: "Stopped 6 Nov 2026, 11:00 pm SGT: broker unreachable" });
  expect(stopState("research", { ...featureOff, blocking_failures: [], last_control_event: null }, true).note).toBe("No control event is recorded, so new entries stay off.");
});

test("clock times name Singapore, and a base session reads as its close", () => {
  expect(formatDate("2026-11-06T15:00:00Z")).toBe("6 Nov 2026, 11:00 pm SGT");
  expect(formatTime("2026-11-06T15:00:00Z")).toBe("23:00 SGT");
  expect(formatClose("2026-11-10")).toBe("the 10 Nov 2026 close");
});

test("the cash line gives idle cash and the slots the mix account has taken", () => {
  const view = { ...strategyLayers, active_positions: [strategyPosition({ id: "a" }), strategyPosition({ id: "b", status: "pending" }), strategyPosition({ id: "c", old_account: true }), strategyPosition({ id: "d", status: "closing", exit_reason: "stop" })] };
  expect(idleText("10352.93", "29677.94", view)).toBe("35% idle, 2 of 15 slots");
  expect(idleText("1000", "100000")).toBe("1% idle");
  expect(idleText(null, "100000")).toBeNull();
});
