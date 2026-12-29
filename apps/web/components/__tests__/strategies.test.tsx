import { render, screen, within } from "@testing-library/react";
import { beforeEach, expect, test, vi } from "vitest";

import { StrategiesContent } from "@/components/strategies/strategy-sections";
import { regimeHistorySentences } from "@/lib/strategy";

import { executions, layerScorecard, overlay, regimeHistory, scorecard, strategyLayers, strategyPosition } from "./fixtures";

const api = vi.hoisted(() => ({
  getPaperStrategyScorecard: vi.fn(),
  getStrategyLayers: vi.fn(),
  getPerformance: vi.fn(),
  getPaperExecutions: vi.fn(),
  getHealth: vi.fn(),
}));
vi.mock("@/lib/api", () => api);
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));

const loaded = <T,>(data: T) => ({ state: "loaded" as const, data, observedAt: "2026-08-12T02:00:00Z" });
const history = (values: string[]) => values.map((equity, index) => ({ session: `2026-08-0${index + 3}`, equity }));

beforeEach(() => {
  api.getPerformance.mockResolvedValue(loaded({
    generated_at: "2026-08-12T02:00:00Z",
    benchmark: "SPY",
    accounts: [
      { account: "research", latest: { session: "2026-08-07", equity: "99000.00", cash: "1000.00", captured_at: "2026-08-07T20:00:00Z" }, previous_equity: "98000.00", history: history(["100000.00", "102000.00", "96900.00", "98000.00", "99000.00"]) },
      { account: "strategy", latest: { session: "2026-08-07", equity: "100500.00", cash: "50000.00", captured_at: "2026-08-07T20:00:00Z" }, previous_equity: "100000.00", history: history(["100000.00", "100000.00", "100000.00", "100000.00", "100500.00"]) },
    ],
    benchmark_closes: [{ session: "2026-08-03", close: 600 }, { session: "2026-08-06", close: 606 }, { session: "2026-08-07", close: 612 }],
  }));
  api.getPaperExecutions.mockResolvedValue(loaded(executions));
  api.getHealth.mockResolvedValue({ state: "unavailable", kind: "timed_out" });
});

/** The cell for one account in a row of the accounts table. */
function accountCell(row: string, account: "Research account" | "Strategy account"): HTMLElement {
  const table = screen.getByRole("table", { name: "Both accounts on the same rows" });
  const cells = within(table).getByRole("rowheader", { name: row }).closest("tr")!.children;
  return cells[account === "Research account" ? 1 : 2] as HTMLElement;
}

/** The cell in a fact row for one column of the comparison table. */
function compareCell(table: HTMLElement, fact: string, column: string): HTMLElement {
  const headers = within(table).getAllByRole("columnheader").map((header) => header.querySelector(".compareName")?.textContent);
  const row = within(table).getByRole("rowheader", { name: new RegExp(`^${fact}`) }).closest("tr") as HTMLElement;
  // The first header cell is the empty corner above the fact names, so header n is cell n.
  return row.children[headers.indexOf(column) + 1] as HTMLElement;
}

test("every path and layer sits in its own anchored column, read across one row per gate fact", async () => {
  api.getPaperStrategyScorecard.mockResolvedValue({ state: "loaded", data: scorecard, observedAt: "2026-08-12T02:00:00Z" });
  api.getStrategyLayers.mockResolvedValue({ state: "loaded", data: strategyLayers, observedAt: "2026-08-12T02:00:00Z" });
  const { container } = render(await StrategiesContent());

  const table = screen.getByRole("table", { name: "Each research path and strategy layer against its profit gate and kill rule" });
  expect(container.querySelector("#path-reverse_expectations")).toHaveTextContent("Reverse expectations");
  expect(container.querySelector("#layer-drift_long")).toHaveTextContent("Drift long");
  // The column count sets the table's minimum width, so many strategies scroll instead of squeezing.
  expect(table.style.getPropertyValue("--columns")).toBe(String(scorecard.paths.length + strategyLayers.layers.length));
  expect(compareCell(table, "Closed trades", "Reverse expectations")).toHaveTextContent("2 of 40 closed38 to go before its verdict");
  expect(compareCell(table, "Drawdown", "Reverse expectations")).toHaveTextContent("1.25% of peak invested capitallost on closed trades; passes up to 10.00%, stopped at 30.00%");
  expect(compareCell(table, "Kill rule", "Reverse expectations")).toHaveTextContent("ClearCan trip from lot 20, on drawdown above 30.00% or net excess below −5.00%");
  // A layer is stopped on drawdown alone.
  expect(compareCell(table, "Kill rule", "Drift long")).toHaveTextContent(/^ClearCan trip from lot 20, on drawdown above 40\.00%$/);

  const detail = screen.getByText(/^Research scorecard: strategy/).closest("details")!;
  expect(detail).not.toHaveAttribute("open");
  expect(within(detail).getByText("+$125.00")).toBeInTheDocument();
  expect(within(detail).getByText("1 ranked entry compared with arrival order")).toBeInTheDocument();
});

test("both accounts sit on the same rows, measured from the same sources", async () => {
  const closed = strategyPosition({ id: "done", ticker: "DONE", status: "closed", entry_date: "2026-08-05", exit_date: "2026-08-14", entry_price: 20, exit_price: 21, quantity: 100, net_return: 0.031, exit_reason: "time" });
  api.getPaperStrategyScorecard.mockResolvedValue(loaded(scorecard));
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, recent_closed: [closed], last_run: { ...strategyLayers.last_run!, position_errors: { STUK: "exit unfilled" } } }));
  render(await StrategiesContent());

  expect(accountCell("Value", "Research account")).toHaveTextContent("$99,000.00");
  expect(accountCell("Value", "Strategy account")).toHaveTextContent("$100,500.00");
  // The research chart starts the session before equity first moved; the strategy one too.
  expect(accountCell("Since it started", "Research account")).toHaveTextContent("−1.00%SPY +2.00%, since the 3 Aug 2026 close");
  expect(accountCell("Since it started", "Strategy account")).toHaveTextContent("+0.50%");
  expect(accountCell("Largest drop", "Research account")).toHaveTextContent("5.00%from a peak");
  expect(accountCell("Largest drop", "Strategy account")).toHaveTextContent("0.00%");
  expect(accountCell("Open", "Research account")).toHaveTextContent("1 position · $85 at cost · +$8 open");
  expect(accountCell("Closed trades", "Research account")).toHaveTextContent("None closed yet");
  expect(accountCell("Closed trades", "Strategy account")).toHaveTextContent("1 trade, 1 won · +$62.00net of modelled costs, latest 20 per layer");
  expect(accountCell("Strategies", "Strategy account")).toHaveTextContent("1 layerThe S&P 500 closed above its 200-session average on 10 Aug 2026, so Drift long takes new signals.");
  expect(accountCell("Last run", "Research account")).toHaveTextContent("Could not be read");
  expect(accountCell("Needs review", "Strategy account")).toHaveTextContent("1 position in error: STUK");
  expect(accountCell("Needs review", "Strategy account")).toHaveClass("is-alertText");
  expect(screen.getByRole("link", { name: "Every closed trade from both accounts" })).toHaveAttribute("href", "/positions#trades");
});

test("the research account counts its return, drop and closed trades from its metrics start", async () => {
  const fill = (id: string, side: "buy" | "sell", price: string, at: string) => ({ ...executions[0], id, symbol: "OLD", side, filled_avg_price: price, first_filled_at: at, submitted_at: at, created_at: at });
  api.getPerformance.mockResolvedValue(loaded({
    generated_at: "2026-08-12T02:00:00Z",
    benchmark: "SPY",
    accounts: [
      // The API keeps the close before the start as the base.
      { account: "research", latest: { session: "2026-08-07", equity: "99000.00", cash: "1000.00", captured_at: "2026-08-07T20:00:00Z" }, previous_equity: "98000.00", history: history(["96900.00", "98000.00", "99000.00"]).map((point, index) => ({ ...point, session: `2026-08-0${index + 5}` })), metrics_start: "2026-08-06" },
      { account: "strategy", latest: null, previous_equity: null, history: [], metrics_start: null },
    ],
    benchmark_closes: [{ session: "2026-08-05", close: 600 }, { session: "2026-08-07", close: 606 }],
  }));
  api.getPaperExecutions.mockResolvedValue(loaded([...executions, fill("old-buy", "buy", "10", "2026-08-04T14:00:00Z"), fill("old-sell", "sell", "11", "2026-08-05T14:00:00Z")]));
  api.getPaperStrategyScorecard.mockResolvedValue(loaded(scorecard));
  api.getStrategyLayers.mockResolvedValue(loaded(strategyLayers));
  render(await StrategiesContent());

  expect(accountCell("Since it started", "Research account")).toHaveTextContent("+2.17%SPY +1.00%, since the 5 Aug 2026 close");
  expect(accountCell("Largest drop", "Research account")).toHaveTextContent("0.00%from a peak, since the 5 Aug 2026 close");
  // OLD was bought and sold before the start, so it is not counted.
  expect(accountCell("Closed trades", "Research account")).toHaveTextContent("None closed yet");
});

test("the strategy account shows how entries filled and counts only the mix account's positions", async () => {
  const old = (overrides: Parameters<typeof strategyPosition>[0]) => strategyPosition({ old_account: true, ...overrides });
  api.getPaperStrategyScorecard.mockResolvedValue(loaded(scorecard));
  api.getStrategyLayers.mockResolvedValue(loaded({
    ...strategyLayers,
    overlay,
    entry_fills: { count: 12, mean_above_open: 0.0045, cost_above_open: 41.2 },
    active_positions: [strategyPosition(), old({ id: "old-open", ticker: "OLDY" })],
    recent_closed: [old({ id: "old-closed", ticker: "GONE", status: "closed", exit_date: "2026-08-07", exit_price: 19, net_return: 0.04 })],
  }));
  const { unmount } = render(await StrategiesContent());

  expect(screen.getByText("Entries have filled 0.45% above the open on average over 12 fills. Priced at the open, the account would hold $41 more. The tests assumed 0.3% to 0.7%.")).toBeInTheDocument();
  expect(accountCell("Open", "Strategy account")).toHaveTextContent("1 position · $7,498 at cost · +$375 open");
  expect(accountCell("Closed trades", "Strategy account")).toHaveTextContent("None closed yet");
  expect(accountCell("Strategies", "Strategy account")).toHaveTextContent(/^1 layer and the overlay/);
  expect(accountCell("How it trades", "Strategy account")).toHaveTextContent(/held through the next report; the overlay half aims for two thirds UPRO, one sixth IEF, one sixth GLDM$/);

  // No broker fill yet: the line is left out.
  unmount();
  api.getStrategyLayers.mockResolvedValue(loaded(strategyLayers));
  render(await StrategiesContent());
  expect(screen.queryByText(/Entries have filled/)).not.toBeInTheDocument();
});

test("an unreadable scorecard says so instead of showing zeros, and the layers still show", async () => {
  api.getPaperStrategyScorecard.mockResolvedValue({ state: "unavailable", kind: "invalid_response" });
  api.getStrategyLayers.mockResolvedValue({ state: "loaded", data: strategyLayers, observedAt: "2026-08-12T02:00:00Z" });
  const { container } = render(await StrategiesContent());
  expect(screen.getByText(/The research scorecard could not be read\./)).toBeInTheDocument();
  expect(screen.getByRole("alert")).toHaveTextContent("Invalid service response: research scorecard.");
  expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
  expect(container.querySelector("#layer-drift_long")).toHaveTextContent("Drift long");
  expect(screen.queryByText(/^Research scorecard/)).not.toBeInTheDocument();
  expect(accountCell("Strategies", "Research account")).toHaveTextContent("Could not be read");
});

test("each layer is scored in shares of its own capital and says when the regime switches it on", async () => {
  api.getPaperStrategyScorecard.mockResolvedValue({ state: "loaded", data: { ...scorecard, paths: [] }, observedAt: "2026-08-12T02:00:00Z" });
  api.getStrategyLayers.mockResolvedValue({ state: "loaded", data: strategyLayers, observedAt: "2026-08-12T02:00:00Z" });
  const { container } = render(await StrategiesContent());

  expect(screen.getByText("1 strategy layer, judged on its own against a 40-lot profit gate. No research path has closed a trade yet.")).toBeInTheDocument();
  expect(accountCell("How it trades", "Strategy account")).toHaveTextContent("Opening-auction buys, a resting stophold 40 sessions, stop 3 ATR below entry, held through the next report");

  const table = screen.getByRole("table", { name: "Each research path and strategy layer against its profit gate and kill rule" });
  expect(container.querySelector("#layer-drift_long")).toHaveTextContent(/taking new signals/);
  // Layer P&L is a share of layer capital, never dollars.
  expect(compareCell(table, "Net P&L", "Drift long")).toHaveTextContent("+3.10%of layer capital");
  expect(table).not.toHaveTextContent(/\$/);
  expect(compareCell(table, "Exits", "Drift long")).toHaveTextContent("4 stop · 10 hold ended");
  expect(screen.getByText(/^Trades post-earnings drift as plain longs whether the S&P 500 is above or below its 200-session average\./)).toBeInTheDocument();
});

test("the regime ribbon draws a cell per session and says in words what it shows", async () => {
  api.getPaperStrategyScorecard.mockResolvedValue({ state: "loaded", data: { ...scorecard, paths: [] }, observedAt: "2026-08-12T02:00:00Z" });
  api.getStrategyLayers.mockResolvedValue({ state: "loaded", data: strategyLayers, observedAt: "2026-08-12T02:00:00Z" });
  render(await StrategiesContent());

  const regime = screen.getByRole("region", { name: "Market regime" });
  // The ribbon carries the history on screen, so the sentence is its summary for screen readers.
  expect(within(regime).getByText(
    "Over the 8 sessions to 10 Aug 2026 the S&P 500 closed above its 200-session average on 5 and below it on 3. The last 5 sessions were risk-on, from 4 Aug 2026. Consecutive stored SPY closes reach back 207 sessions, so this starts 30 Jul 2026 rather than a year back.",
  )).toHaveClass("srOnly");
  const ribbon = within(regime).getByRole("img", { name: /from 30 Jul 2026 to 10 Aug 2026, in 2 runs/ });
  expect(ribbon.style.gridTemplateColumns).toBe("repeat(8, minmax(0, 1fr))");
  expect(within(regime).getByText(/Risk-on, Drift long trades/)).toHaveTextContent("Risk-on, Drift long trades 5 sessions");
  expect(within(regime).getByText(/Risk-off, Drift long trades/)).toHaveTextContent("Risk-off, Drift long trades 3 sessions");
  const rows = within(within(regime).getByRole("table", { name: "Market regime runs, newest first" })).getAllByRole("row").slice(1);
  expect(rows.map((row) => row.textContent)).toEqual([
    "Risk-on4 Aug 2026 to 10 Aug 20265Drift long",
    "Risk-off30 Jul 2026 to 3 Aug 20263Drift long",
  ]);
});

test("the regime block is left out where no closes are stored, and says why when there are too few", async () => {
  api.getPaperStrategyScorecard.mockResolvedValue(loaded({ ...scorecard, paths: [] }));
  // The strategy server stores no SPY bars, so the block could never draw there.
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, regime_history: [], benchmark_sessions: 0 }));
  const { unmount } = render(await StrategiesContent());
  expect(screen.queryByRole("heading", { name: "Market regime" })).toBeNull();
  expect(screen.queryByText(/SPY daily closes|consecutive SPY close/)).toBeNull();
  unmount();

  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, regime_history: [], benchmark_sessions: 120 }));
  render(await StrategiesContent());
  const regime = screen.getByRole("region", { name: "Market regime" });
  expect(within(regime).getByText("Only 120 consecutive SPY closes are stored, and the first 200-session average needs 200.")).not.toHaveClass("srOnly");
  expect(within(regime).queryByRole("img")).toBeNull();
});

test("the regime history names an idle layer and explains a missing ribbon", () => {
  const year = { ...strategyLayers, regime_history: regimeHistory([["risk_on", 252]], "2026-08-10"), benchmark_sessions: 460 };
  // A layer that trades in either regime is never idle.
  expect(regimeHistorySentences(year)).toEqual([
    "Over the 252 sessions to 10 Aug 2026 the S&P 500 closed above its 200-session average on 252 and below it on 0.",
    "Every one was risk-on.",
  ]);
  const riskOffOnly = { layer: "drift_risk_off", trades_in: ["risk_off" as const], scorecard: layerScorecard("drift_risk_off"), exit_reasons: {} };
  expect(regimeHistorySentences({ ...year, layers: [...year.layers, riskOffOnly] })).toEqual([
    "Over the 252 sessions to 10 Aug 2026 the S&P 500 closed above its 200-session average on 252 and below it on 0.",
    "Drift risk off trades only below the average, so it had no session to take signals in.",
    "Every one was risk-on.",
  ]);
  expect(regimeHistorySentences({ ...year, regime: "risk_off" }).at(-1)).toBe(
    "Stored closes read 10 Aug 2026 as risk-on, but the run's own bars read it as risk-off, and the run's reading is the one that traded.",
  );
  expect(regimeHistorySentences({ ...strategyLayers, regime_history: [], benchmark_sessions: 120 })).toEqual([
    "Only 120 consecutive SPY closes are stored, and the first 200-session average needs 200.",
  ]);
  expect(regimeHistorySentences({ ...strategyLayers, regime_history: [], benchmark_sessions: 0 })).toEqual([
    "No SPY daily closes are stored, so the regime history cannot be drawn.",
  ]);
});

test("where the research cycle never runs (the strategy server), research paths and its account column are left out", async () => {
  api.getPaperStrategyScorecard.mockResolvedValue({ state: "loaded", data: scorecard, observedAt: "2026-08-12T02:00:00Z" });
  api.getStrategyLayers.mockResolvedValue({ state: "loaded", data: strategyLayers, observedAt: "2026-08-12T02:00:00Z" });
  api.getHealth.mockResolvedValue({ state: "loaded", data: { orchestrator: { status: "missing" }, workflows: { paper_lifecycle: null, strategy_layers: null } }, observedAt: "2026-08-12T02:00:00Z" });
  const { container } = render(await StrategiesContent());
  expect(container.querySelector("#path-reverse_expectations")).toBeNull();
  expect(container.querySelector("#layer-drift_long")).toHaveTextContent("Drift long");
  expect(screen.queryByRole("link", { name: "Research account" })).toBeNull();
  expect(screen.queryByText(/^Research scorecard/)).toBeNull();
  api.getHealth.mockResolvedValue({ state: "unavailable", kind: "timed_out" });
});

test("a layer's trades run as a total, and the fall is measured from the running high", async () => {
  const { ladder } = await import("@/components/strategies/trade-ladder");
  const trade = (pnl: number) => ({ ticker: "A", opened: "2026-11-01", closed: "2026-11-02", pnl, ratio: null, reason: "Stop" });
  expect(ladder([trade(100), trade(-150), trade(30), trade(200)])).toEqual({ total: [100, -50, -20, 180], drop: [0, -150, -120, 0] });
});
