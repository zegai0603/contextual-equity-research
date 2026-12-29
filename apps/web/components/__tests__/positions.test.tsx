import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, expect, test, vi } from "vitest";

import { accountSummary, firstActiveIndex } from "@/lib/performance";
import { dayChange, marketValue, openTotals, overlayPositions, overlayText, researchOpenPositions, strategyOpenPositions } from "@/lib/positions";
import { overlayMix } from "@/lib/strategy";
import { researchTrades, sortTrades, strategyTrades } from "@/lib/trades";
import type { PaperExecution, Performance } from "@/lib/types";

import { CaseCheck, deriveCaseCheckView } from "@/components/positions/case-check";
import { ComingUpSection, OpenPositionsSection, OrderLogSection, TradesSection } from "@/components/positions/position-sections";

import { executions, overlay, queue, recordedCaseCheck, scorecard, strategyLayers, strategyPosition } from "./fixtures";

const api = vi.hoisted(() => ({ getPaperExecutions: vi.fn(), getPaperStrategyScorecard: vi.fn(), getPaperEntryQueue: vi.fn(), getStrategyLayers: vi.fn(), getStrategyHalves: vi.fn(), getPerformance: vi.fn() }));
vi.mock("@/lib/api", () => api);
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));

const loaded = <T,>(data: T) => ({ state: "loaded" as const, data, observedAt: "2026-08-12T02:00:00Z" });
beforeEach(() => {
  api.getPerformance.mockResolvedValue(loaded(performance));
  // No fill stored: the overlay's funds keep the layers read's own figures.
  api.getStrategyHalves.mockResolvedValue(loaded({ benchmark: "SPY", start_session: null, start_equity: null, marked_at: null, marked_on: null, halves: [] }));
});
const fresh: PaperExecution = { ...executions[0], case_check: recordedCaseCheck };
const restingSell: PaperExecution = { ...executions[0], id: "resting", side: "sell", status: "new", limit_price: "9.80", filled_quantity: "0", filled_avg_price: null, position_diagnostics: null, submitted_at: "2026-08-12T03:00:00Z" };

const point = (session: string, equity: string) => ({ session, equity });
const performance: Performance = {
  generated_at: "2026-08-12T02:00:00Z",
  benchmark: "SPY",
  accounts: [
    {
      account: "research",
      latest: { session: "2026-08-12", equity: "101500.00", cash: "90000.00", captured_at: "2026-08-12T02:00:00Z" },
      previous_equity: "101000.00",
      history: [point("2026-08-07", "100000.00"), point("2026-08-10", "100000.00"), point("2026-08-11", "101000.00"), point("2026-08-12", "101500.00")],
    },
    { account: "strategy", latest: null, previous_equity: null, history: [] },
  ],
  benchmark_closes: [
    { session: "2026-08-07", close: 600 },
    { session: "2026-08-10", close: 606 },
    { session: "2026-08-11", close: 612 },
  ],
};

test("keeps fresh, overdue, unknown and unassessable case checks distinct", () => {
  const overdue: PaperExecution = {
    ...fresh,
    case_check: { ...recordedCaseCheck, evidence_deadline_at: "2026-08-11T00:00:00Z", evidence_overdue: true, evidence_window: { ...recordedCaseCheck.evidence_window, deadline_at: "2026-08-11T00:00:00Z", overdue: true } },
  };
  const unavailable: PaperExecution = { ...fresh, case_check: { ...recordedCaseCheck, status: "unassessable", review_required: true, unavailable_reason: "research case read failed" } };

  expect(deriveCaseCheckView(fresh)).toMatchObject({ availability: "available", zone: "inside", evidenceTone: "fresh", evidenceLabel: "Evidence refresh due 20 Aug 2026", falsifierLabel: "Falsifiers not evaluated" });
  expect(deriveCaseCheckView(overdue)).toMatchObject({ evidenceTone: "overdue", evidenceLabel: "Overdue since 11 Aug 2026" });
  expect(deriveCaseCheckView(executions[0])).toMatchObject({ availability: "unknown", zone: "unknown", evidenceTone: "unknown" });
  expect(deriveCaseCheckView(unavailable)).toMatchObject({ availability: "unavailable", availabilityLabel: "Case check unassessable" });
});

test("a case check states its sources and keeps the approval record behind a disclosure", () => {
  render(<CaseCheck execution={fresh} />);
  expect(screen.getByText("Price zone only, not thesis confirmation.")).toBeInTheDocument();
  expect(screen.getByText("Alpaca Paper portfolio snapshot · as of 12 Aug 2026, 10:00 am SGT")).toBeInTheDocument();
  expect(screen.getByText("Separate case context · as of 11 Aug 2026, 8:00 am SGT")).toBeInTheDocument();
  expect(screen.getByText("Approval record").closest("details")).not.toHaveAttribute("open");
  expect(screen.getByText("evidence-hash-1")).toBeInTheDocument();
});

test("a closed position is historical and monitors nothing", () => {
  const closed: PaperExecution = { ...fresh, position_diagnostics: null, case_check: { ...recordedCaseCheck, status: "closed", falsifiers: [] } };
  render(<CaseCheck execution={closed} />);
  expect(screen.getByText("Position closed.")).toBeInTheDocument();
  expect(screen.queryByText(/Holding horizon|Next evidence review|Falsifier/)).not.toBeInTheDocument();
});

test("the chart starts the session before equity first moves and measures SPY from the same day", () => {
  expect(firstActiveIndex([100, 100, 100, 101])).toBe(2);
  expect(firstActiveIndex([100, 101])).toBe(0);
  expect(firstActiveIndex([100, 100])).toBe(0);

  const summary = accountSummary(performance.accounts[0], performance.benchmark_closes)!;
  expect(summary.points.map((day) => day.session)).toEqual(["2026-08-10", "2026-08-11", "2026-08-12"]);
  expect(summary.change).toBe("500.00");
  expect(summary.changeRatio).toBeCloseTo(500 / 101000);
  expect(summary.sinceStart).toBeCloseTo(0.015);
  // Today's SPY bar is not stored yet, so SPY is measured to its last close.
  expect(summary.benchmarkSinceStart).toBeCloseTo(612 / 606 - 1);
  expect(summary.benchmarkThrough).toBe("2026-08-11");
  expect(accountSummary(performance.accounts[1], performance.benchmark_closes)).toBeNull();
});

test("one open-positions table holds both accounts, each with the exit waiting for it", async () => {
  api.getPaperExecutions.mockResolvedValue(loaded([fresh, restingSell]));
  api.getStrategyLayers.mockResolvedValue(loaded(strategyLayers));
  render(await OpenPositionsSection());

  const table = screen.getByRole("table", { name: "Open positions in both accounts" });
  // A pending strategy entry is not held yet; it shows under Coming up instead.
  expect(within(table).queryByRole("button", { name: "NEXT" })).not.toBeInTheDocument();

  const research = within(table).getByRole("button", { name: "FAST" }).closest("tr")!;
  expect(within(research).getByText("Research")).toBeInTheDocument();
  expect(within(research).getByText("10")).toBeInTheDocument();
  expect(within(research).getByText("$8.50")).toBeInTheDocument();
  expect(within(research).getByText("+$8.30")).toBeInTheDocument();
  expect(within(research).getByText("Sell limit $9.80")).toBeInTheDocument();
  expect(within(research).getByText(/5\.0% above the mark/)).toBeInTheDocument();
  // A phone's note under the ticker words the exit as the column does.
  expect(within(research).getByText("sell limit $9.80")).toHaveClass("rowNote");

  const strategy = within(table).getByRole("button", { name: "ACME" }).closest("tr")!;
  expect(within(strategy).getByText("Drift long")).toBeInTheDocument();
  expect(within(strategy).getByText("$18.20")).toBeInTheDocument();
  expect(within(strategy).getByText("$19.11")).toBeInTheDocument();
  expect(within(strategy).getByText("+5.00%")).toBeInTheDocument();
  expect(within(strategy).getByText("Stop $16.05")).toBeInTheDocument();
  expect(within(strategy).getByText(/16\.0% below the mark · Sells by 7 Oct 2026 at the latest/)).toBeInTheDocument();

  const stuck = strategyPosition({ id: "stuck", ticker: "STUK", status: "error", error: "exit_unfilled" });
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, active_positions: [stuck] }));
  render(await OpenPositionsSection());
  // A flagged row keeps its exit and adds why it needs attention beneath it.
  const flagged = screen.getByRole("button", { name: "STUK" }).closest("tr")!;
  expect(within(flagged).getByText("No resting exit")).toBeInTheDocument();
  expect(within(flagged).getByText("Exit unfilled")).toHaveClass("is-alertText");
  // On a phone the exit column is hidden, so the note under the ticker says it in words and the opened row says why.
  expect(within(flagged).getByText("needs attention")).toHaveClass("rowNote");
  fireEvent.click(screen.getByRole("button", { name: "STUK" }));
  expect(within(flagged.nextElementSibling as HTMLElement).getByText(/Exit unfilled/)).toHaveClass("is-alertText");

  fireEvent.click(within(table).getByRole("button", { name: "FAST" }));
  expect(within(table).getByText(/Buy 10 sh, limit \$9\.33, filled 10 at \$8\.50/)).toBeVisible();
  fireEvent.click(within(table).getByRole("button", { name: "ACME" }));
  const detail = strategy.nextElementSibling as HTMLElement;
  // The opened holding shows its key figures beside its chart, not the signal's working.
  expect(within(detail).getByText("Sells by").nextSibling).toHaveTextContent("7 Oct 2026");
  expect(within(detail).getByText("Signal").nextSibling).toHaveTextContent("Top 4%");
  expect(within(detail).queryByText("8-K accession")).not.toBeInTheDocument();
});

test("a research holding's share count is the broker's, not a sum of the fills still on the page", () => {
  // The buy of 10 is on the page; a partial sell that scrolled off left the broker holding 6.
  const held = { ...executions[0], position_diagnostics: { ...executions[0].position_diagnostics!, qty: "6" } };
  expect(researchOpenPositions([held], () => "")[0].shares).toBe(6);
});

test("coming up lists strategy entries at the next open and the research queue in plain words", async () => {
  api.getPaperEntryQueue.mockResolvedValue(loaded(queue));
  api.getStrategyLayers.mockResolvedValue(loaded(strategyLayers));
  render(await ComingUpSection());

  const table = screen.getByRole("table", { name: "Entries coming up in both accounts" });
  const next = within(table).getByRole("rowheader", { name: "NEXT" }).closest("tr")!;
  expect(within(next).getByText("Buy at the open, 12 Aug 2026")).toBeInTheDocument();
  const fast = within(table).getByRole("rowheader", { name: "FAST" }).closest("tr")!;
  expect(within(fast).getByText("Buy at or below $9.33")).toBeInTheDocument();
  expect(within(fast).getByText("1st in line")).toBeInTheDocument();
  expect(within(fast).getByText("Arrival order 3")).toBeInTheDocument();

  expect(screen.getByText("Strategy signals from the 11 Aug 2026 session: 1 taken, 1 not").closest("details")).not.toHaveAttribute("open");
  const signals = screen.getByRole("table", { name: "Latest strategy signals" });
  const skipped = within(signals).getByRole("rowheader", { name: "SKIP" }).closest("tr")!;
  expect(within(skipped).getByText("Reports 13 Aug 2026, within 3 sessions")).toBeInTheDocument();
});

test("every section says why it is empty, and one failed read does not blank the others", async () => {
  api.getPaperExecutions.mockResolvedValue(loaded([]));
  api.getPaperEntryQueue.mockResolvedValue({ state: "unavailable", kind: "timed_out" });
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, active_positions: [], latest_signals: [], recent_closed: [] }));
  render(<>{await OpenPositionsSection()}{await ComingUpSection()}{await TradesSection({ showAll: false })}{await OrderLogSection({ showAll: false })}</>);

  expect(screen.getByRole("alert")).toHaveTextContent("Current data timed out: entry queue.");
  expect(screen.getByText(/No position is open in either account\./)).toBeInTheDocument();
  expect(screen.getByText(/No trade has closed yet\./)).toBeInTheDocument();
  expect(screen.getByText("No research order has been placed yet.")).toBeInTheDocument();
});

test("a failed strategy read still shows research positions", async () => {
  api.getPaperExecutions.mockResolvedValue(loaded([fresh]));
  api.getStrategyLayers.mockResolvedValue({ state: "unavailable", kind: "unavailable" });
  render(await OpenPositionsSection());

  expect(screen.getByRole("alert")).toHaveTextContent("Current data unavailable: strategy positions.");
  expect(screen.getByRole("button", { name: "FAST" })).toBeInTheDocument();
});

test("the order log is collapsed, previews the latest orders and keeps the account filter in its link", async () => {
  const many = Array.from({ length: 30 }, (_, index) => ({ ...executions[0], id: `order-${index}`, submitted_at: `2026-08-${String(index + 1).padStart(2, "0")}T02:00:00Z` }));
  api.getPaperExecutions.mockResolvedValue(loaded(many));
  render(await OrderLogSection({ showAll: false, account: "research" }));

  expect(screen.getByText("30 research orders, 0 orders resting").closest("details")).not.toHaveAttribute("open");
  expect(screen.getAllByRole("button", { name: "FAST" })).toHaveLength(10);
  expect(screen.getByRole("link", { name: "Show all 30" })).toHaveAttribute("href", "/positions?account=research&view=holdings&orders=all");
});

const fill = (id: string, side: "buy" | "sell", quantity: string, price: string, at: string, policy_reason: string | null = null): PaperExecution => ({
  ...executions[0], id, side, quantity, filled_quantity: quantity, filled_avg_price: price, first_filled_at: at, submitted_at: at, created_at: at, policy_reason, status: "filled", position_diagnostics: null,
});

test("research trades pair fills into round trips against average cost, and leave an open position out", () => {
  const trades = researchTrades([
    fill("b1", "buy", "10", "8.00", "2026-08-03T14:00:00Z"),
    fill("b2", "buy", "10", "9.00", "2026-08-04T14:00:00Z"),
    fill("s1", "sell", "5", "10.00", "2026-08-10T14:00:00Z"),
    fill("s2", "sell", "15", "9.50", "2026-08-12T14:00:00Z", "base_value_target_resting_limit"),
    fill("b3", "buy", "4", "9.00", "2026-08-13T14:00:00Z"),
    { ...fill("x", "buy", "3", "9.00", "2026-08-14T14:00:00Z"), symbol: "OPEN" },
    { ...fill("y", "sell", "0", "9.00", "2026-08-15T14:00:00Z"), filled_quantity: "0" },
  ]);
  expect(trades).toHaveLength(1);
  expect(trades[0]).toMatchObject({ ticker: "FAST", account: "research", shares: 20, entry: 8.5, pnl: "22.50", reason: "Target reached", opened: "2026-08-03T14:00:00Z", closed: "2026-08-12T14:00:00Z" });
  expect(trades[0].exit).toBeCloseTo(9.625);
  expect(trades[0].pnlRatio).toBeCloseTo(22.5 / 170);
  expect(trades[0].orders?.map((order) => order.id)).toEqual(["b1", "b2", "s1", "s2"]);
});

test("the trades table puts both accounts' closed trades together, newest first, and opens to the orders", async () => {
  const closed = strategyPosition({ id: "done", ticker: "DONE", status: "closed", entry_date: "2026-08-05", exit_date: "2026-08-14", entry_price: 20, exit_price: 21, quantity: 100, net_return: 0.031, exit_reason: "time" });
  api.getPaperExecutions.mockResolvedValue(loaded([fill("b1", "buy", "10", "8.50", "2026-08-03T14:00:00Z"), fill("s1", "sell", "10", "9.80", "2026-08-12T14:00:00Z", "base_value_target_resting_limit")]));
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, recent_closed: [closed] }));
  expect(sortTrades(strategyTrades({ ...strategyLayers, recent_closed: [closed] })).map((trade) => trade.pnl)).toEqual(["62.00"]);
  render(await TradesSection({ showAll: false }));

  const table = screen.getByRole("table", { name: "Closed trades in both accounts" });
  expect(within(table).getAllByRole("button").map((button) => button.textContent)).toEqual(["DONE", "FAST"]);
  const strategy = within(table).getByRole("button", { name: "DONE" }).closest("tr")!;
  expect(strategy).toHaveTextContent("Drift long");
  expect(strategy).toHaveTextContent("5 Aug 2026 to 14 Aug 2026");
  expect(within(strategy).getByText("$20.00 → $21.00")).toBeInTheDocument();
  expect(within(strategy).getByText("+$62.00")).toBeInTheDocument();
  expect(within(strategy).getByText("Hold ended")).toBeInTheDocument();
  const research = within(table).getByRole("button", { name: "FAST" }).closest("tr")!;
  expect(within(research).getByText("+$13.00")).toBeInTheDocument();
  expect(within(research).getByText("Target reached")).toBeInTheDocument();
  expect(screen.getByText(/2 closed trades, 2 won,/)).toBeInTheDocument();

  // A phone keeps the ticker, the P&L and why it closed; the opened row carries the columns it hides.
  const kept = (row: Element) => [...row.children].filter((cell) => !cell.classList.contains("is-wide")).map((cell) => cell.textContent);
  expect(kept(table.querySelector("thead tr")!)).toEqual(["Ticker", "P&L", "Why it closed"]);
  expect(kept(strategy)).toEqual(["DONE", "+$62.00+3.10%", "Hold ended"]);

  fireEvent.click(within(table).getByRole("button", { name: "FAST" }));
  expect(within(table).getByText(/Sell 10 sh, limit \$9\.33, filled 10 at \$9\.80/)).toBeVisible();
  fireEvent.click(within(table).getByRole("button", { name: "DONE" }));
  expect(within(table).getByText("Drift long, strategy · 5 Aug 2026 to 14 Aug 2026 · 100 sh · $20.00 → $21.00")).toHaveClass("narrowOnly");

  render(await TradesSection({ showAll: false, account: "strategy" }));
  expect(within(screen.getByRole("table", { name: "Closed trades in the strategy account" })).getAllByRole("button").map((button) => button.textContent)).toEqual(["DONE"]);
});

test("picking an account filters open positions and what is coming up", async () => {
  api.getPaperExecutions.mockResolvedValue(loaded([fresh]));
  api.getPaperEntryQueue.mockResolvedValue(loaded(queue));
  api.getStrategyLayers.mockResolvedValue(loaded(strategyLayers));
  render(<>{await OpenPositionsSection({ account: "strategy" })}{await ComingUpSection({ account: "strategy" })}</>);

  const open = screen.getByRole("table", { name: "Open positions in the strategy account" });
  expect(within(open).queryByRole("button", { name: "FAST" })).not.toBeInTheDocument();
  expect(within(open).getByRole("button", { name: "ACME" })).toBeInTheDocument();
  const coming = screen.getByRole("table", { name: "Entries coming up in both accounts" });
  expect(within(coming).queryByRole("rowheader", { name: "FAST" })).not.toBeInTheDocument();
  expect(screen.queryByText("How the research queue is ranked")).not.toBeInTheDocument();
});

test("the overlay's fund is a holding, and old-account positions are tagged and left out of the totals", async () => {
  const old = strategyPosition({ id: "old", ticker: "OLDY", old_account: true });
  api.getPaperExecutions.mockResolvedValue(loaded([]));
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, overlay, active_positions: [strategyPosition(), old] }));
  // The strategy account is worth $104,975, so the fund's $20,995 is a fifth of it.
  api.getPerformance.mockResolvedValue(loaded({ ...performance, accounts: [performance.accounts[0], { ...performance.accounts[1], latest: { session: "2026-08-12", equity: "104975.00", cash: "50000.00", captured_at: "2026-08-12T02:00:00Z" } }] }));
  render(await OpenPositionsSection({ account: "strategy" }));

  const table = screen.getByRole("table", { name: "Open positions in the strategy account" });
  const tickers = () => [...table.querySelectorAll("tbody .expandableRow th button")].map((cell) => cell.textContent);
  // Largest share of the account first: the fund, then the account's own pick; the old account's fold away in a closed disclosure.
  expect(tickers()).toEqual(["UPRO", "ACME"]);
  expect(within(table).getByRole("columnheader", { name: "Weight" })).toHaveAttribute("aria-sort", "descending");
  const fund = within(table).getByRole("button", { name: "UPRO" }).closest("tr")!;
  // No entry price and no P&L: this run recorded no cost for the fund. It has no stored closes, so no day change either.
  expect(fund).toHaveTextContent("UPROno stopOverlayTwo thirds of its money221—$95.00—$20,99520.00%——No stop or exit dateRebalanced when the signal changes and each month");
  // A closed row's detail is not in the page until it is opened.
  expect(fund.nextElementSibling!.firstElementChild).toBeEmptyDOMElement();
  // The totals line counts cost and P&L where a cost is recorded, and value and weight for every row.
  expect(within(table).getByRole("rowheader", { name: "Total" }).closest("tr")).toHaveTextContent("Total2 positions$7,498at cost—$28,86827.50%+$374.92+5.00%");
  // A heading sorts by its column, largest first; the fund has no P&L, so it stays last either way.
  fireEvent.click(within(table).getByRole("button", { name: "Open P&L" }));
  expect(tickers()).toEqual(["ACME", "UPRO"]);
  expect(within(table).getByRole("columnheader", { name: "Open P&L" })).toHaveAttribute("aria-sort", "descending");
  expect(within(table).getByRole("columnheader", { name: "Weight" })).not.toHaveAttribute("aria-sort");
  // Names sort A first, and a second click reverses.
  fireEvent.click(within(table).getByRole("button", { name: "Ticker" }));
  expect(tickers()).toEqual(["ACME", "UPRO"]);
  expect(within(table).getByRole("columnheader", { name: "Ticker" })).toHaveAttribute("aria-sort", "ascending");
  fireEvent.click(within(table).getByRole("button", { name: "Ticker" }));
  expect(tickers()).toEqual(["UPRO", "ACME"]);
  const running = screen.getByText("1 old-account position, running off").closest("details")!;
  expect(running).not.toHaveAttribute("open");
  expect(within(running).getByRole("button", { name: "OLDY" }).closest("tr")).toHaveTextContent("Old account, running off");
  expect(within(table).getByRole("button", { name: "ACME" }).closest("tr")).not.toHaveTextContent("Old account");
  // The columns a phone hides are marked, and the opened row repeats them. It keeps the ticker with the exit price
  // as a note under it, the day's change and open P&L; its totals line opens on the count in place of "Total".
  const kept = (row: Element) => [...row.children].filter((cell) => !cell.classList.contains("is-wide")).map((cell) => cell.textContent);
  expect(kept(table.querySelector("thead tr")!)).toEqual(["Ticker ↓", "Day change", "Open P&L"]);
  expect(kept(within(table).getByRole("button", { name: "ACME" }).closest("tr")!)).toEqual(["ACMEstop $16.05", "—", "+$374.92+5.00%"]);
  expect(within(table).getByText("stop $16.05")).toHaveClass("rowNote");
  expect(within(table).getByText("no stop")).toHaveClass("rowNote");
  expect(kept(table.querySelector("tfoot tr")!)).toEqual(["2 positions", "—", "+$374.92+5.00%"]);
  // Only ACME, the mix account's own pick, is in the totals. The note says what the totals line cannot: the fund is
  // left out, and when the marks are from. The cost is the totals line's, repeated only for a phone, which hides that column.
  const note = screen.getByRole("heading", { name: "Open positions" }).nextElementSibling!;
  expect(note).toHaveTextContent(/^\$7,498 at cost\. The totals do not count the overlay's funds\. Marks are closes, newest 11 Aug 2026\.$/);
  expect(within(note as HTMLElement).getByText("$7,498 at cost.")).toHaveClass("narrowOnly");
  expect(note).not.toHaveTextContent(/open|old account/);
  // The overlay's rule never changes, so it folds away under the table, closed, with its text whole.
  const rule = screen.getByText("How the overlay half works").closest("details")!;
  expect(rule).not.toHaveAttribute("open");
  expect(rule).toHaveClass("quietDisclosure");
  expect(within(rule).getByText("Overlay half: two thirds UPRO (3x the S&P 500) while SPY is above its 200-session average and its volatility is under 25.00% a year, otherwise half SPY and one sixth UPRO; one sixth IEF (Treasuries) and one sixth GLDM (gold) either way. It is set back to those shares when the signal changes and on each month's first session. Its funds have no stop and no exit date.")).toBeInTheDocument();

  fireEvent.click(within(table).getByRole("button", { name: "UPRO" }));
  expect(within(table).getByText(/At the 10 Aug 2026 close SPY was at \$748\.00, above its 200-session average of \$690\.10, with 20-session volatility of 11\.00% a year against a limit of 25\.00%\. So the overlay aims for two thirds UPRO, one sixth IEF, one sixth GLDM\./)).toBeVisible();
  // The opened row says what a phone's columns do not: the exit as the table words it, then the rest.
  expect(within(table).getByText("No stop or exit date · Rebalanced when the signal changes and each month")).toHaveClass("narrowOnly");
  expect(within(table).getByText("Overlay, two thirds of its money · 221 sh · entry — · mark $95.00 · value $20,995, 20.00% of the account")).toHaveClass("narrowOnly");
  fireEvent.click(within(table).getByRole("button", { name: "ACME" }));
  expect(within(table).getByText("Stop $16.05 · 16.0% below the mark · Sells by 7 Oct 2026 at the latest")).toHaveClass("narrowOnly");
  // The old account's table has no weights and no totals: its money is not in this account.
  expect(within(running).queryByRole("rowheader", { name: "Total" })).not.toBeInTheDocument();
});

test("a pick's day change comes from its last two closes, or from its entry fill on the day it was bought", async () => {
  const pick = strategyPosition({ closes: [{ session: "2026-08-11", close: 19 }, { session: "2026-08-12", close: 19.11 }], mark_date: "2026-08-12" });
  const [position] = strategyOpenPositions({ ...strategyLayers, active_positions: [pick] });
  // 412 shares from $19.00 to $19.11.
  expect(dayChange(position)!.amount).toBeCloseTo(45.32);
  expect(dayChange(position)!.ratio).toBeCloseTo(0.11 / 19);
  expect(marketValue(position)).toBeCloseTo(7873.32);
  const [bought] = strategyOpenPositions({ ...strategyLayers, active_positions: [strategyPosition({ closes: [{ session: "2026-08-11", close: 19.11 }] })] });
  expect(dayChange(bought)!.amount).toBeCloseTo(412 * 0.91);
  // No stored close and no live mark: nothing to measure the day from.
  expect(dayChange(strategyOpenPositions(strategyLayers)[0])).toBeNull();
  expect(dayChange(overlayPositions({ ...strategyLayers, overlay })[0])).toBeNull();
  expect(openTotals([position, ...overlayPositions({ ...strategyLayers, overlay })])).toMatchObject({ dayCount: 1, value: 7873.32 + 20995 });

  api.getPaperExecutions.mockResolvedValue(loaded([]));
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, overlay, active_positions: [pick] }));
  render(await OpenPositionsSection({ account: "strategy" }));
  // The row's mark is its price alone; when the marks are from is said once, beside the heading.
  expect(screen.getByRole("button", { name: "ACME" }).closest("tr")).toHaveTextContent("$19.11+$45.32+0.58%$7,873");
  // The fund has no day change, and the totals say how many rows theirs covers.
  expect(screen.getByRole("rowheader", { name: "Total" }).closest("tr")).toHaveTextContent("+$45.32+0.58%1 of 2 positions");
});

test("the overlay's fund takes its day change from the close before its price's session, and counts in the totals", async () => {
  const pick = strategyPosition({ closes: [{ session: "2026-08-11", close: 19 }, { session: "2026-08-12", close: 19.11 }], mark_date: "2026-08-12" });
  const [position] = strategyOpenPositions({ ...strategyLayers, active_positions: [pick] });
  const priced = { ...overlay, previous_closes: { UPRO: 94 } };
  const [fund] = overlayPositions({ ...strategyLayers, overlay: priced });
  // 221 shares from $94.00 to $95.00, against the $20,774 they were worth at that close.
  expect(dayChange(fund)).toEqual({ amount: 221, ratio: 95 / 94 - 1 });
  expect(openTotals([position, fund])).toMatchObject({ dayCount: 2, dayBase: 7828 + 20774 });
  expect(openTotals([position, fund]).day).toBeCloseTo(45.32 + 221);
  // An API from before the field, a fund the feed gave no earlier close, no price or no shares: no day change.
  const without = (change: object) => dayChange(overlayPositions({ ...strategyLayers, overlay: { ...priced, ...change } as typeof overlay })[0]);
  expect(without({ previous_closes: undefined })).toBeNull();
  expect(without({ previous_closes: { SPY: 600 } })).toBeNull();
  expect(without({ prices: {} })).toBeNull();
  expect(without({ held: {} })).toBeNull();

  api.getPaperExecutions.mockResolvedValue(loaded([]));
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, overlay: priced, active_positions: [pick] }));
  render(await OpenPositionsSection({ account: "strategy" }));
  expect(screen.getByRole("button", { name: "UPRO" }).closest("tr")).toHaveTextContent("$95.00+$221.00+1.06%$20,995");
  // Every row has a day change now, so the totals line no longer counts those it covers.
  const totals = screen.getByRole("rowheader", { name: "Total" }).closest("tr")!;
  expect(totals).toHaveTextContent("+$266.32+0.93%$28,868");
  expect(totals).not.toHaveTextContent("of 2 positions");
});

test("the overlay's fund shows its cost and open P&L once a run has recorded the broker's average cost", async () => {
  api.getPaperExecutions.mockResolvedValue(loaded([]));
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, overlay: { ...overlay, entry_prices: { UPRO: 90 } }, active_positions: [strategyPosition()] }));
  render(await OpenPositionsSection({ account: "strategy" }));

  const fund = screen.getByRole("button", { name: "UPRO" }).closest("tr")!;
  expect(fund).toHaveTextContent("UPROno stopOverlayTwo thirds of its money221$90.00$95.00—$20,995—+$1,105.00+5.56%");
  // The fund's cost now counts: 221 at $90 beside ACME's $7,498, so the note has nothing to leave out.
  expect(screen.getByRole("rowheader", { name: "Total" }).closest("tr")).toHaveTextContent("2 positions$27,388at cost");
  expect(screen.getByRole("heading", { name: "Open positions" }).nextElementSibling).toHaveTextContent(/^\$27,388 at cost\. Marks are closes, newest 11 Aug 2026\.$/);
});

test("the time of the marks is printed once for the table, and a row's own time only when it is opened", async () => {
  // Two picks last traded four minutes apart, and a third whose mark is still a close from three sessions before.
  const picks = [
    strategyPosition({ mark_date: "2026-08-12", mark_at: "2026-08-12T15:00:00Z" }),
    strategyPosition({ id: "b", ticker: "BETA", mark_date: "2026-08-12", mark_at: "2026-08-12T14:56:00Z" }),
    strategyPosition({ id: "c", ticker: "GAMA", mark_date: "2026-08-07" }),
  ];
  api.getPaperExecutions.mockResolvedValue(loaded([]));
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, active_positions: picks }));
  render(await OpenPositionsSection({ account: "strategy" }));

  expect(screen.getByRole("heading", { name: "Open positions" }).nextElementSibling).toHaveTextContent("Marks are last trades, newest 12 Aug 23:00 SGT.");
  const table = screen.getByRole("table", { name: "Open positions in the strategy account" });
  expect(table).not.toHaveTextContent(/last trade|SGT/);
  // A mark from an earlier session than the newest would pass for current, so that row keeps its own note.
  expect(within(table).getByRole("button", { name: "GAMA" }).closest("tr")).toHaveTextContent("$19.11close 7 Aug 2026");
  expect(within(table).getByRole("button", { name: "BETA" }).closest("tr")).not.toHaveTextContent(/close|trade/);
  fireEvent.click(within(table).getByRole("button", { name: "BETA" }));
  expect(within(table).getByText("Mark: last trade 12 Aug 22:56 SGT.")).toBeVisible();
});

test("with nothing waiting, coming up says only that for the strategy account, and what fills the research queue", async () => {
  api.getPaperEntryQueue.mockResolvedValue(loaded({ ...queue, items: [] }));
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, active_positions: [strategyPosition()] }));
  // When the strategy layers next look is the sentence beside the account's stop switch.
  const { unmount } = render(await ComingUpSection({ account: "strategy" }));
  expect(screen.getByText(/^Nothing is waiting/)).toHaveTextContent(/^Nothing is waiting to enter\.$/);
  unmount();
  render(await ComingUpSection({ account: "research" }));
  expect(screen.getByText(/^Nothing is waiting/)).toHaveTextContent("Nothing is waiting to enter. The research queue ranks new approvals every five minutes.");
});

test("an old-account trade is listed but not counted, and the overlay shows its fund before any shares are recorded", async () => {
  const closed = (id: string, old_account: boolean) => strategyPosition({ id, ticker: id.toUpperCase(), status: "closed", old_account, entry_date: "2026-08-05", exit_date: "2026-08-14", entry_price: 20, exit_price: 21, quantity: 100, net_return: 0.031, exit_reason: "time" });
  api.getPaperExecutions.mockResolvedValue(loaded([]));
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, recent_closed: [closed("mixy", false), closed("oldy", true)] }));
  render(await TradesSection({ showAll: false, account: "strategy" }));

  const table = screen.getByRole("table", { name: "Closed trades in the strategy account" });
  expect(within(table).getByRole("button", { name: "OLDY" }).closest("tr")).toHaveTextContent("Drift longOld account");
  expect(within(table).getByRole("button", { name: "MIXY" }).closest("tr")).toHaveTextContent("Drift longStrategy");
  expect(screen.getByText(/1 closed trade, 1 won,.*Not counting 1 trade on the old account\./)).toBeInTheDocument();

  const [fund] = overlayPositions({ ...strategyLayers, overlay: { ...overlay, held: {}, prices: {} } });
  expect(fund).toMatchObject({ ticker: "UPRO", shares: null, mark: null, markNote: null, timeNote: "No shares recorded at the last run" });
  expect(overlayPositions(strategyLayers)).toEqual([]);
});

test("each overlay fund shows its share of the overlay's money, and the mix reads in words", async () => {
  // At 1x, with the feed pricing two funds and five shares of the 2x fund from before the sleeve still held.
  const mixed = { ...overlay, targets: { SPY: 1 / 2, UPRO: 1 / 6, IEF: 1 / 6, GLDM: 1 / 6 }, held: { SPY: 9, UPRO: 30, IEF: 24, GLDM: 33, SSO: 5 }, prices: { SPY: 717, UPRO: 95 } };
  expect(overlayPositions({ ...strategyLayers, overlay: mixed }).map((fund) => [fund.ticker, fund.accountNote])).toEqual([
    ["SPY", "Half of its money"], ["UPRO", "One sixth of its money"], ["IEF", "One sixth of its money"], ["GLDM", "One sixth of its money"], ["SSO", "No longer in the mix"],
  ]);
  expect(overlayText({ ...strategyLayers, overlay: mixed })).toBe("9 SPY, worth $6,453 · 30 UPRO, worth $2,850 · 24 IEF · 33 GLDM · 5 SSO");
  expect(overlayMix(mixed.targets)).toBe("half SPY, one sixth UPRO, one sixth IEF, one sixth GLDM");
  // A run stored before the sleeve reads as all of the one fund it named.
  expect(overlayMix({ SSO: 1 })).toBe("all SSO");

  // A tripped stop is all SPY, and the row says the reading did not decide it.
  api.getPaperExecutions.mockResolvedValue(loaded([]));
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, overlay: { ...overlay, status: "killed", targets: { SPY: 1 }, held: { SPY: 20 }, prices: {} }, active_positions: [] }));
  render(await OpenPositionsSection({ account: "strategy" }));
  fireEvent.click(screen.getByRole("button", { name: "SPY" }));
  expect(screen.getByText(/against a limit of 25\.00%\. Its stop has tripped, so whatever that reading the overlay aims for all SPY\./)).toBeVisible();
});

test("the overlay's fills give a fund its cost and what it made since bought, and a fund it left is listed with the closed trades", async () => {
  const line = { closed: null, sold_shares: 0, sold: 0, dividends: 0, cost: 0, value: 0, benchmark_profit: null };
  const halves = {
    benchmark: "SPY", start_session: "2026-07-17", start_equity: "100000.00", marked_at: null, marked_on: "2026-08-12",
    halves: [{
      half: "overlay" as const, share: 0.5, base: 50000, first_fill: "2026-07-20", profit: 1312, bought: 28000, benchmark_profit: null, daily: [],
      lines: [
        // 300 bought at $90.00 and 79 sold at $95.00: the 221 left cost $19,890 at the broker's average.
        { ...line, symbol: "UPRO", opened: "2026-07-28", bought_shares: 300, sold_shares: 79, bought: 27000, sold: 7505, dividends: 12, cost: 19890, value: 20995, profit: 1512, benchmark_profit: 400 },
        { ...line, symbol: "SSO", opened: "2026-07-20", closed: "2026-07-28", bought_shares: 20, sold_shares: 20, bought: 1000, sold: 800, profit: -200 },
      ],
    }],
  };
  api.getPaperExecutions.mockResolvedValue(loaded([]));
  api.getStrategyHalves.mockResolvedValue(loaded(halves));
  // The run recorded no cost for the fund, so without the fills its row has no P&L.
  api.getStrategyLayers.mockResolvedValue(loaded({ ...strategyLayers, overlay, active_positions: [] }));
  render(<>{await OpenPositionsSection({ account: "strategy" })}{await TradesSection({ showAll: false, account: "strategy" })}</>);

  const row = screen.getByRole("button", { name: "UPRO" }).closest("tr")!;
  expect(row).toHaveTextContent("221$90.00$95.00");
  expect(row).toHaveTextContent("+$1,105.00+5.56%");
  fireEvent.click(screen.getByRole("button", { name: "UPRO" }));
  // The row is the shares still held; the opened row adds what the sales and dividends made.
  expect(screen.getByText(/^Held since 28 Jul 2026\./)).toHaveTextContent("Held since 28 Jul 2026. Bought 300 sh for $27,000.00, sold 79 for $7,505.00, holds 221 worth $20,995.00, dividends $12.00. With its sales and dividends, profit since bought +$1,512.00 (+5.60% of its dollars in). The same dollars in SPY: +$400.00.");

  const trades = screen.getByRole("table", { name: "Closed trades in the strategy account" });
  expect(within(trades).getByRole("button", { name: "SSO" }).closest("tr")).toHaveTextContent("OverlayStrategy20 Jul 2026 to 28 Jul 202620$50.00 → $40.00−$200.00−20.00%Overlay left the fund");
  expect(screen.getByText(/An overlay fund's P&L is from the broker's fills\./)).toBeInTheDocument();
});

test("a live mark shows its trade time and the sector's move since entry", () => {
  const [live] = strategyOpenPositions({ ...strategyLayers, active_positions: [strategyPosition({ mark_at: "2026-08-12T15:00:00Z", sector_return: 0.012 })] });
  expect(live.markNote).toMatch(/^last trade /);
  expect(live.accountNote).toMatch(/XLK \+1\.20% since entry$/);
});
