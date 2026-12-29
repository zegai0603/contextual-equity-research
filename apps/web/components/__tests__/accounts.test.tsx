import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, test, vi } from "vitest";

import { dailyRows, filterDays, holdingCloses, holdingDays, parseRange, parseSession } from "@/lib/daily";
import type { AccountPerformance } from "@/lib/types";

import { AccountLead, PerformanceSection, VerdictSection } from "@/components/accounts/account-sections";
import { HoldingChart } from "@/components/accounts/holding-list";
import { PnlCharts } from "@/components/accounts/pnl-charts";
import { StopControl } from "@/components/accounts/stop-control";

import { autonomousControl, layerScorecard, strategyLayers, strategyPosition } from "./fixtures";

const api = vi.hoisted(() => ({ getPerformance: vi.fn(), getPaperExecutionControl: vi.fn(), getStrategyLayers: vi.fn(), getPaperStrategyScorecard: vi.fn(), getHealth: vi.fn() }));
vi.mock("@/lib/api", () => api);
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));
vi.mock("@/app/positions/actions", () => ({ setControl: vi.fn() }));

const loaded = <T,>(data: T) => ({ state: "loaded" as const, data, observedAt: "2026-08-14T02:00:00Z" });
const point = (session: string, equity: string) => ({ session, equity });
const account: AccountPerformance = {
  account: "strategy",
  latest: { session: "2026-08-13", equity: "100700.00", cash: "5000.00", captured_at: "2026-08-13T21:00:00Z" },
  previous_equity: "101000.00",
  history: [point("2026-08-10", "100000.00"), point("2026-08-11", "100000.00"), point("2026-08-12", "101000.00"), point("2026-08-13", "100700.00")],
};
const closes = [{ session: "2026-08-11", close: 600 }, { session: "2026-08-12", close: 606 }, { session: "2026-08-13", close: 600 }];
const held = strategyPosition({
  entry_date: "2026-08-12",
  entry_price: 20,
  quantity: 100,
  closes: [{ session: "2026-08-11", close: 19 }, { session: "2026-08-12", close: 22 }, { session: "2026-08-13", close: 21 }],
});

test("a holding is valued from its entry fill, then close to close, and a closed one ends at its exit price", () => {
  expect(holdingDays(held)).toEqual([
    { session: "2026-08-12", close: 22, pnl: 200, total: 200 },
    { session: "2026-08-13", close: 21, pnl: -100, total: 100 },
  ]);
  const sold = { ...held, status: "closed" as const, exit_date: "2026-08-13", exit_price: 23 };
  expect(holdingDays(sold).at(-1)).toEqual({ session: "2026-08-13", close: 23, pnl: 100, total: 300 });
  expect(holdingDays({ ...held, quantity: null })).toEqual([]);
});

test("each day's account change sits beside SPY's, with the holdings that moved it largest first", () => {
  const other = strategyPosition({ id: "b", ticker: "BETA", entry_date: "2026-08-13", entry_price: 10, quantity: 10, closes: [{ session: "2026-08-13", close: 9 }] });
  const rows = dailyRows(account, closes, [held, other]);
  // The chart starts the session before equity first moved.
  expect(rows.map((row) => row.session)).toEqual(["2026-08-12", "2026-08-13"]);
  expect(rows[0]).toMatchObject({ pnl: 1000, movers: [{ ticker: "ACME", pnl: 200 }] });
  expect(rows[0].ratio).toBeCloseTo(0.01);
  expect(rows[0].benchmark).toBeCloseTo(0.01);
  expect(rows[1].movers).toEqual([{ ticker: "ACME", pnl: -100 }, { ticker: "BETA", pnl: -10 }]);
});

test("dates win over the quick range, and bad parameters fall back to everything", () => {
  const rows = ["2026-08-10", "2026-08-11", "2026-08-12"].map((session) => ({ session }));
  expect(filterDays(rows, { range: "today", from: null, to: null })).toEqual([{ session: "2026-08-12" }]);
  expect(filterDays(rows, { range: "today", from: "2026-08-10", to: "2026-08-11" })).toHaveLength(2);
  expect(filterDays(rows, { range: "all", from: null, to: null })).toHaveLength(3);
  expect([parseRange("1w"), parseRange("forever"), parseSession("2026-08-10"), parseSession("10/08/2026")]).toEqual(["1w", "all", "2026-08-10", null]);
});

test("tapping a day on the calendar shows that day and what moved it", () => {
  render(<PnlCharts rows={dailyRows(account, closes, [held])} benchmark="SPY" />);
  const picked = screen.getByRole("region", { name: "Picked day" });
  expect(picked).toHaveTextContent("13 Aug 2026−$300");
  expect(within(picked).getByText("ACME").nextSibling).toHaveTextContent("−$100");

  fireEvent.click(screen.getByRole("button", { name: "12 Aug 2026: +$1,000, +1.00%" }));
  expect(picked).toHaveTextContent("12 Aug 2026+$1,000");
  // The running total at that day is the chart's to show, so the panel stops at the two returns.
  expect(within(picked).getByText(/^Account /)).toHaveTextContent(/^Account \+1\.00% · SPY \+1\.00%$/);
  expect(screen.getByRole("button", { name: "12 Aug 2026: +$1,000, +1.00%" })).toHaveAttribute("aria-pressed", "true");
});

test("a holding opens to its chart, key figures and each day", () => {
  render(<HoldingChart holding={{ ticker: "ACME", facts: [{ label: "Stop", value: "$16.05" }], entry: held.entry_price, quantity: held.quantity, closes: holdingCloses(held) }} />);
  expect(screen.getByText("Stop").nextSibling).toHaveTextContent("$16.05");
  fireEvent.click(screen.getByText("Each day"));
  expect(screen.getByRole("button", { name: /13 Aug 2026.*\$21\.00.*−\$100.*\+\$100/ })).toHaveAttribute("aria-pressed", "true");
});

test("a live mark after the last stored close becomes the holding's latest day", () => {
  const live = { ...held, mark_close: 22, mark_date: "2026-08-14", mark_at: "2026-08-14T15:00:00Z" };
  expect(holdingDays(live).at(-1)).toMatchObject({ session: "2026-08-14", close: 22 });
  expect(holdingDays({ ...live, mark_at: null }).at(-1)?.session).toBe("2026-08-13");
});

test("the day table marks a weekday since the last session closed, by New York's date when the figures were read", async () => {
  const section = async (generated_at: string) => {
    api.getPerformance.mockResolvedValue(loaded({ generated_at, benchmark: "SPY", accounts: [account], benchmark_closes: closes }));
    api.getStrategyLayers.mockResolvedValue(loaded(strategyLayers));
    const { unmount } = render(await PerformanceSection({ account: "strategy", options: { range: "all", from: null, to: null, period: "day", unit: "usd" } }));
    const dates = [...screen.getByRole("table", { name: /^Account performance by day/ }).querySelectorAll("tbody tr")].map((row) => row.textContent);
    unmount();
    return dates.slice(0, 2);
  };
  // Monday 17 Aug, half past midnight in New York: Friday passed without a session, and Monday is today.
  expect(await section("2026-08-17T04:30:00Z")).toEqual(["14 Aug 2026Market closed", expect.stringMatching(/^13 Aug 2026/)]);
  // 11pm on Friday in New York is already Saturday in UTC; Friday is still today there.
  expect((await section("2026-08-15T03:00:00Z"))[0]).toMatch(/^13 Aug 2026/);
});

test("the lead states profit since the start and shows a human stop, but not a research-only lock", async () => {
  api.getPerformance.mockResolvedValue(loaded({ generated_at: "2026-08-14T02:00:00Z", benchmark: "SPY", accounts: [account], benchmark_closes: closes }));
  const stop = { ...autonomousControl, kill_switch: "locked" as const, last_control_event: { id: "e", action: "disable" as const, reason: "checking fills", reviewer: "console", created_at: "2026-08-13T14:00:00Z" } };
  api.getPaperExecutionControl.mockResolvedValue(loaded(stop));
  // The Mac: the research cycle has run there.
  api.getHealth.mockResolvedValue(loaded({ workflows: { paper_lifecycle: { status: "succeeded" } } }));
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, active_positions: [held] }));
  const { unmount } = render(await AccountLead({ account: "strategy" }));
  const figures = within(screen.getByLabelText("Account figures"));
  // One word, as the other three labels: the close it counts from is the note under the figure.
  expect(figures.getByText("Profit").closest("div")).toHaveTextContent(/^Profit\+\$700\+0\.70% since the 11 Aug 2026 close$/);
  // Four tiles, all the account's own numbers: the benchmark tile leads with the gap, toned, and SPY's return is its note.
  expect(screen.getByLabelText("Account figures").querySelectorAll("dt")).toHaveLength(4);
  expect(figures.getByText("Against SPY").closest("div")).toHaveTextContent(/^Against SPY\+0\.70 ptsSPY 0\.00% over the same days$/);
  expect(figures.getByText("+0.70")).toHaveClass("is-gain");
  // The server's cost is in the top bar on every page, not here.
  expect(screen.getByLabelText("Account figures")).not.toHaveTextContent(/Server|after costs/);
  // Idle cash and the slots taken sit under the value.
  expect(figures.getByText("Value").closest("div")).toHaveTextContent("$100,700$5,000 cash · 5% idle, 1 of 15 slots");
  expect(screen.getByText(/^Since the 11 Aug 2026 close, through the 13 Aug 2026 close\./)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Resume" })).toBeInTheDocument();
  unmount();

  api.getPaperExecutionControl.mockResolvedValue(loaded({ ...stop, last_control_event: { ...stop.last_control_event, reviewer: "system", reason: "broker unreachable" } }));
  render(await AccountLead({ account: "strategy" }));
  expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
  expect(screen.getByText(/Research orders are paused automatically \(broker unreachable\)/)).toBeInTheDocument();
});

test("the lead's benchmark tile is red when the account trails, and says so when a close is missing", async () => {
  api.getPaperExecutionControl.mockResolvedValue(loaded(autonomousControl));
  api.getHealth.mockResolvedValue(loaded({ workflows: {} }));
  api.getStrategyLayers.mockResolvedValue(loaded(strategyLayers));
  // SPY made 2% over the days the account made 0.70%.
  api.getPerformance.mockResolvedValue(loaded({ generated_at: "2026-08-14T02:00:00Z", benchmark: "SPY", accounts: [account], benchmark_closes: [{ session: "2026-08-11", close: 600 }, { session: "2026-08-13", close: 612 }] }));
  const { unmount } = render(await AccountLead({ account: "strategy" }));
  expect(screen.getByText("Against SPY").closest("div")).toHaveTextContent(/^Against SPY−1\.30 ptsSPY \+2\.00% over the same days$/);
  expect(screen.getByText("−1.30")).toHaveClass("is-loss");
  unmount();

  // SPY has no close for the last session: both returns stop at the one before, where the account had also made 1%.
  api.getPerformance.mockResolvedValue(loaded({ generated_at: "2026-08-14T02:00:00Z", benchmark: "SPY", accounts: [account], benchmark_closes: closes.slice(0, 2) }));
  const early = render(await AccountLead({ account: "strategy" }));
  expect(screen.getByText("Against SPY").closest("div")).toHaveTextContent(/^Against SPY0\.00 ptsSPY \+1\.00%, both to 12 Aug 2026$/);
  early.unmount();

  api.getPerformance.mockResolvedValue(loaded({ generated_at: "2026-08-14T02:00:00Z", benchmark: "SPY", accounts: [account], benchmark_closes: [] }));
  render(await AccountLead({ account: "strategy" }));
  expect(screen.getByText("Against SPY").closest("div")).toHaveTextContent(/^Against SPY—a close is missing$/);
});

test("the benchmark line puts the account's own money in the benchmark, runs through a flat day and stops at a missing close", async () => {
  const { benchmarkTotals } = await import("@/components/accounts/pnl-charts");
  const day = (pnl: number, ratio: number | null, benchmark: number | null, equity: number) => ({ session: "2026-11-03", pnl, ratio, benchmark, movers: [], equity, total: 0 });
  // 1,000 on 100,000 equity is +1%; SPY's +0.5% on the same 100,000 is 500. A flat day still puts 101,000 in SPY.
  expect(benchmarkTotals([day(1000, 0.01, 0.005, 101000), day(0, 0, -0.01, 101000), day(200, 0.002, null, 101200)])).toEqual([0, 500, -510]);
});

test("before the oldest listed exit the unexplained part of a day is only Other", async () => {
  const { restLabel } = await import("@/lib/daily");
  expect(restLabel("2026-10-01", "Overlay and cash", "2026-10-15")).toBe("Other");
  expect(restLabel("2026-10-15", "Overlay and cash", "2026-10-15")).toBe("Overlay and cash");
  expect(restLabel("2026-10-01", "Overlay and cash", null)).toBe("Overlay and cash");
  expect(restLabel("2026-10-01", undefined, "2026-10-15")).toBeUndefined();
});

test("gridlines land on round values and a pointer position maps to its session slot", async () => {
  const { ticks, slotAt } = await import("@/components/ui/time-chart");
  expect(ticks(-4720, 5200)).toEqual([-2500, 0, 2500, 5000]);
  expect(ticks(0, 0.05, 2)).toEqual([0, 0.025, 0.05]);
  expect([slotAt(0, 100, 4), slotAt(49, 100, 4), slotAt(100, 100, 4), slotAt(-5, 100, 4)]).toEqual([0, 1, 3, 0]);
});

test("returns compound until a missing close, and drawdown is the fall from the running high", async () => {
  const { compounded, drawdowns } = await import("@/components/accounts/pnl-charts");
  const day = (ratio: number) => ({ session: "2026-11-03", pnl: 0, ratio, benchmark: null, movers: [], equity: 0, total: 0 });
  const grown = compounded([0.1, -0.1, null, 0.05]);
  expect(grown[0]).toBeCloseTo(0.1);
  expect(grown[1]).toBeCloseTo(-0.01);
  expect(grown.slice(2)).toEqual([null, null]);
  const drop = drawdowns([day(0.1), day(-0.1), day(0.05), day(0.2)]);
  expect(drop[0]).toBe(0);
  expect(drop[1]).toBeCloseTo(-0.1);
  expect(drop[2]).toBeCloseTo(-0.055);
  expect(drop[3]).toBe(0);
});

test("the crosshair steps by keyboard, moves the picked day, and reads in dollars or percent", () => {
  const rows = dailyRows(account, closes, [held]);
  render(<PnlCharts rows={rows} benchmark="SPY" trades={[{ session: "2026-08-12", ticker: "ACME", kind: "entry" }]} />);
  const chart = screen.getByRole("slider", { name: "Total profit by day" });
  expect(chart).toHaveAttribute("aria-valuetext", "13 Aug 2026");
  fireEvent.keyDown(chart, { key: "ArrowLeft" });
  expect(chart).toHaveAttribute("aria-valuetext", "12 Aug 2026");
  expect(screen.getByRole("region", { name: "Picked day" })).toHaveTextContent("12 Aug 2026+$1,000");
  expect(screen.getByRole("slider", { name: "Drawdown by day" })).toHaveAttribute("aria-valuenow", "0");
  expect(chart.querySelectorAll(".chartMarker.is-entry")).toHaveLength(1);
  const tip = () => chart.querySelector(".chartTip")!;
  expect(tip()).toHaveTextContent("Bought ACME");
  expect(tip()).toHaveTextContent("+$1,000");
  fireEvent.click(screen.getByRole("button", { name: "Percent" }));
  expect(screen.getByRole("slider", { name: "Return by day" }).querySelector(".chartTip")).toHaveTextContent("+1.00%");
});

test("a line with an origin starts from the left edge, so a single day still draws from $0", () => {
  render(<PnlCharts rows={dailyRows(account, closes, []).slice(-1)} benchmark="SPY" />);
  const line = screen.getByRole("slider", { name: "Total profit by day" }).querySelector(".chartLine.is-account")!;
  expect(line.getAttribute("d")).toMatch(/^M0,[\d.]+L500\.0,/);
});

test("the lead shows on screen what could not be read, and why there is no profit yet", async () => {
  api.getPaperExecutionControl.mockResolvedValue(loaded(autonomousControl));
  api.getHealth.mockResolvedValue({ state: "unavailable", kind: "timed_out" });
  api.getStrategyLayers.mockResolvedValue({ state: "unavailable", kind: "timed_out" });
  api.getPerformance.mockResolvedValue({ state: "unavailable", kind: "timed_out" });
  const { unmount } = render(await AccountLead({ account: "strategy" }));
  expect(screen.getByText("Account equity could not be read.")).not.toHaveClass("srOnly");
  unmount();

  api.getPerformance.mockResolvedValue(loaded({ generated_at: "2026-08-14T02:00:00Z", benchmark: "SPY", accounts: [{ ...account, history: [point("2026-08-13", "100700.00")] }], benchmark_closes: closes }));
  render(await AccountLead({ account: "strategy" }));
  expect(screen.getByText("No profit to show yet: the strategy account needs two recorded closes.")).not.toHaveClass("srOnly");
});

test("the stop dialog names the account this machine's stop reaches, and the one it does not", () => {
  const { unmount } = render(<StopControl stopped={false} note="" research={false} />);
  expect(screen.getByText("No new buys at the next open, in the strategy account.")).toBeInTheDocument();
  expect(screen.getByText("The research account on the Mac is not stopped from here: it has its own stop.")).toBeInTheDocument();
  expect(screen.getByText(/The overlay keeps the funds it holds now/)).toBeInTheDocument();
  expect(screen.queryByText(/any paper account/)).not.toBeInTheDocument();
  unmount();

  const mac = render(<StopControl stopped={false} note="" research />);
  expect(screen.getByText("No new buys at the next open, in the research account.")).toBeInTheDocument();
  expect(screen.getByText("The strategy account runs on the server and is not stopped from here: use the Stop on its console.")).toBeInTheDocument();
  expect(screen.queryByText(/The overlay keeps/)).not.toBeInTheDocument();
  mac.unmount();

  const resume = render(<StopControl stopped note="" research={false} />);
  expect(screen.getByText("New buys start again at the next run, in the strategy account.")).toBeInTheDocument();
  resume.unmount();

  // With health unread the machine is not named.
  render(<StopControl stopped={false} note="" research={null} />);
  expect(screen.getByText("No new buys at the next open, in the account this machine trades.")).toBeInTheDocument();
});

test("the day's movers end with the overlay and cash as the rest of the day's change", () => {
  render(<PnlCharts rows={dailyRows(account, closes, [held])} benchmark="SPY" remainder="Overlay and cash" />);
  const picked = screen.getByRole("region", { name: "Picked day" });
  // 13 Aug: the account lost $300, ACME $100 of it.
  expect(within(picked).getAllByRole("listitem").map((item) => item.textContent)).toEqual(["ACME−$100", "Overlay and cash−$200"]);
});

test("the verdict words drawdown as losses on closed trades, and reads sensibly before a lot closes", async () => {
  // The layer scorecard counts the mix account's lots only: none closed, five held.
  const layer = { ...strategyLayers.layers[0], scorecard: layerScorecard("drift_long", { realized_exit_lots: 0, capital_base: "0.3333", drawdown_to_capital: "0" }) };
  api.getPaperStrategyScorecard.mockResolvedValue({ state: "unavailable", kind: "timed_out" });
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, layers: [layer], recent_closed: [strategyPosition({ id: "a", status: "closed", old_account: true })] }));
  render(await VerdictSection({ account: "strategy" }));
  const line = screen.getByText(/^Drift long has closed/);
  expect(line).toHaveTextContent("Drift long has closed 0 of the 40 trades it needs before its verdict. It is stopped automatically if the losses on its closed trades reach 40.00% of its peak invested capital; they are at 0.00% now.");
  expect(line).not.toHaveTextContent(/below|its high/);
});
