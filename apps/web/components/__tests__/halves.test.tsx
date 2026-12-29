import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, test, vi } from "vitest";

import { fundTrades, halfFigures, halfSeries, lineCounts, lineFigures, lineSentence, lineSpan, openFundLines } from "@/lib/halves";
import { overlayPositions } from "@/lib/positions";
import type { HalfLine, StrategyHalves } from "@/lib/types";

import { HalvesSection } from "@/components/accounts/account-sections";
import { HalvesBoard } from "@/components/accounts/halves-board";

import { overlay, strategyLayers } from "./fixtures";

const api = vi.hoisted(() => ({ getStrategyHalves: vi.fn() }));
vi.mock("@/lib/api", () => api);
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));

const line = (overrides: Partial<HalfLine> & Pick<HalfLine, "symbol" | "opened">): HalfLine => ({ closed: null, bought_shares: 0, sold_shares: 0, bought: 0, sold: 0, dividends: 0, cost: 0, value: 0, profit: 0, benchmark_profit: null, ...overrides });
// Drift: one stock part sold. Overlay: a spell in SSO it left, the fund bought again, and UPRO held after a part sale.
const stock = line({ symbol: "AAA", opened: "2026-11-02", bought_shares: 10, sold_shares: 4, bought: 1000, sold: 440, cost: 600, value: 654, profit: 94, benchmark_profit: 46 });
const left = line({ symbol: "SSO", opened: "2026-11-11", closed: "2026-11-20", bought_shares: 20, sold_shares: 20, bought: 1000, sold: 900, profit: -100, benchmark_profit: 12.5 });
const again = line({ symbol: "SSO", opened: "2026-11-24", bought_shares: 10, bought: 460, cost: 460, value: 480, profit: 20 });
const fund = line({ symbol: "UPRO", opened: "2026-11-02", bought_shares: 300, sold_shares: 79, bought: 27000, sold: 7505, dividends: 12, cost: 19890, value: 20995, profit: 1512, benchmark_profit: 400 });
const view: StrategyHalves = {
  benchmark: "SPY",
  start_session: "2026-10-30",
  start_equity: "30000.00",
  marked_at: null,
  marked_on: "2026-11-25",
  halves: [
    { half: "drift", share: 0.5, base: 15000, first_fill: "2026-11-02", profit: 94, bought: 1000, benchmark_profit: 46, daily: [{ session: "2026-11-02", profit: 10 }, { session: "2026-11-24", profit: 88 }, { session: "2026-11-25", profit: 94 }], lines: [stock] },
    { half: "overlay", share: 0.5, base: 15000, first_fill: "2026-11-11", profit: 1432, bought: 28460, benchmark_profit: null, daily: [{ session: "2026-11-24", profit: -96 }, { session: "2026-11-25", profit: 1432 }], lines: [fund, again, left] },
  ],
};

test("a half's percent is of its starting allocation, a line's of its dollars in, and the gap is against the same dollars in SPY", () => {
  expect(halfFigures(view.halves[0])).toEqual({ bought: 1000, back: 1094, profit: 94, ratio: 94 / 15000, benchmark: 46, gap: 48 });
  // A fill with no SPY price leaves the match and the gap unknown, not zero.
  expect(halfFigures(view.halves[1])).toMatchObject({ benchmark: null, gap: null });
  expect(lineFigures(left)).toEqual({ bought: 1000, back: 900, profit: -100, ratio: -0.1, benchmark: 12.5, gap: -112.5 });
  // No account value before the first fill: the half has dollars and no percent.
  expect(halfFigures({ ...view.halves[0], base: null }).ratio).toBeNull();
});

test("a line reads as its dates and its fills, and a half counts its lines", () => {
  expect(lineSpan(left)).toBe("11 Nov to 20 Nov 2026");
  expect(lineSpan(again)).toBe("since 24 Nov 2026");
  expect(lineSentence(left)).toBe("Bought 20 sh for $1,000.00, sold 20 for $900.00.");
  expect(lineSentence(fund)).toBe("Bought 300 sh for $27,000.00, sold 79 for $7,505.00, holds 221 worth $20,995.00, dividends $12.00.");
  expect(lineCounts(view.halves[1].lines)).toBe("3 positions, 2 up: 2 open, 1 closed.");
  expect(lineCounts([stock])).toBe("1 position, 1 up: 1 open, 0 closed.");
});

test("the halves share one run of sessions, each empty before its first fill", () => {
  expect(halfSeries(view.halves)).toEqual({ sessions: ["2026-11-02", "2026-11-24", "2026-11-25"], values: [[10, 88, 94], [null, -96, 1432]] });
  expect(halfSeries([])).toEqual({ sessions: [], values: [] });
});

test("a fund the run recorded no cost for takes the average cost of its fills, and a fund the overlay left is a closed trade", () => {
  // The fixture's run recorded no entry price: 221 UPRO at a $95.00 last trade, and no P&L.
  expect(overlayPositions({ ...strategyLayers, overlay })[0]).toMatchObject({ ticker: "UPRO", entry: null, pnl: null });
  const lines = openFundLines(view);
  expect([...lines.keys()]).toEqual(["UPRO", "SSO"]);
  // $19,890 for the 221 still held is $90.00 a share, the broker's average after the part sale, not the $90.00 × 300 bought.
  expect(overlayPositions({ ...strategyLayers, overlay }, lines)[0]).toMatchObject({ entry: 90, pnl: "1105.00", pnlRatio: 95 / 90 - 1 });
  // The run's own cost wins where it has one.
  expect(overlayPositions({ ...strategyLayers, overlay: { ...overlay, entry_prices: { UPRO: 80 } } }, lines)[0].entry).toBe(80);

  expect(fundTrades(view)).toEqual([{
    key: "overlay-SSO-2026-11-11-2026-11-20", ticker: "SSO", account: "strategy", accountLabel: "Overlay", opened: "2026-11-11", closed: "2026-11-20", shares: 20, entry: 50, exit: 45,
    pnl: "-100.00", pnlRatio: -0.1, reason: "Overlay left the fund", detail: "Bought 20 sh for $1,000.00, sold 20 for $900.00. Same dollars in SPY: +$12.50.",
  }]);
  expect(fundTrades(null)).toEqual([]);
  expect(openFundLines(undefined).size).toBe(0);
});

test("By half shows each half against SPY, opens to its positions, and reads a day off the chart", () => {
  render(<HalvesBoard view={view} />);
  const table = screen.getByRole("table", { name: "Each half of the account against the same dollars in SPY" });
  expect(within(table).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual(["Half", "Held", "Dollars in", "Value or proceeds", "Profit", "Same dollars in SPY", "Against SPY"]);
  const drift = within(table).getByRole("row", { name: /^Drift stocks/ });
  expect(within(drift).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["Since 2 Nov 2026", "$1,000", "$1,094", "+$94.00+0.63%", "+$46.00", "+$48.00"]);
  // The overlay's match is unknown, so its cells are dashes.
  expect(within(within(table).getByRole("row", { name: /^Overlay funds/ })).getAllByRole("cell").slice(3).map((cell) => cell.textContent)).toEqual(["+$1,432.00+9.55%", "—", "—"]);
  // Each percent's base is said once, in words.
  expect(screen.getByText(/A half's percent is of what it started with: Drift stocks \$15,000 \(50%\) and Overlay funds \$15,000 \(50%\) of the account's \$30,000 at the 30 Oct 2026 close\. A position's percent is of its dollars in\./)).toBeInTheDocument();

  // A closed half's positions are not in the page until it is opened.
  expect(screen.queryByRole("table", { name: "Overlay funds: each position, open and closed" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Overlay funds" }));
  const funds = screen.getByRole("table", { name: "Overlay funds: each position, open and closed" });
  expect(screen.getByText("3 positions, 2 up: 2 open, 1 closed.")).toBeInTheDocument();
  // Best profit first; the fund held twice is two rows, told apart by their dates.
  expect(within(funds).getAllByRole("rowheader").map((cell) => cell.textContent)).toEqual(["UPROsince 2 Nov 2026", "SSOsince 24 Nov 2026", "SSO11 Nov to 20 Nov 2026"]);
  const spell = within(funds).getByRole("row", { name: /^SSO 11 Nov/ });
  expect(within(spell).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["11 Nov to 20 Nov 2026", "$1,000", "$900", "−$100.00−10.00%", "+$12.50", "−$112.50"]);
  fireEvent.click(within(spell).getByRole("button", { name: "SSO" }));
  expect(screen.getByText("Bought 20 sh for $1,000.00, sold 20 for $900.00.")).toBeInTheDocument();

  // The chart opens on the newest close; the arrow keys step back a day.
  const reading = screen.getByText("25 Nov 2026", { selector: ".pnlReading strong" }).parentElement!;
  expect(reading).toHaveTextContent("25 Nov 2026Drift stocks +$94Overlay funds +$1,432");
  fireEvent.keyDown(screen.getByRole("slider", { name: "Profit of each half by day" }), { key: "ArrowLeft" });
  fireEvent.keyDown(screen.getByRole("slider", { name: "Profit of each half by day" }), { key: "ArrowLeft" });
  expect(reading).toHaveTextContent("2 Nov 2026Drift stocks +$10Overlay funds not started");
});

test("By half says so when no fill is stored yet, and when the read fails", async () => {
  api.getStrategyHalves.mockResolvedValue({ state: "loaded", data: { ...view, halves: [], marked_on: null }, observedAt: "2026-11-25T21:00:00Z" });
  render(await HalvesSection());
  expect(screen.getByText(/No fill is stored for this account yet\./)).toBeInTheDocument();

  api.getStrategyHalves.mockResolvedValue({ state: "loaded", data: view, observedAt: "2026-11-25T21:00:00Z" });
  render(await HalvesSection());
  expect(screen.getByText("Priced at the 25 Nov 2026 close.")).toBeInTheDocument();

  api.getStrategyHalves.mockResolvedValue({ state: "unavailable", kind: "unavailable", message: "prices for the halves are unavailable" });
  render(await HalvesSection());
  expect(screen.getAllByRole("region", { name: "By half" })).toHaveLength(3);
  expect(screen.queryAllByRole("table")).toHaveLength(1);
});
