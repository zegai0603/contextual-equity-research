import { formatSession, formatShortSession, formatUsd } from "@/lib/format";
import type { ClosedTrade } from "@/lib/trades";
import type { AccountHalf, HalfLine, StrategyHalves } from "@/lib/types";

export const HALF_NAMES: Record<AccountHalf["half"], string> = { drift: "Drift stocks", overlay: "Overlay funds" };

/** The columns a half and each of its lines share. */
export type HalfFigures = {
  /** Dollars its buys cost. */
  bought: number;
  /** What those dollars are now: sales and dividends so far, plus what is still held at its newest price. */
  back: number;
  profit: number;
  /** Profit as a fraction of its base: a half's starting allocation, a line's dollars in. */
  ratio: number | null;
  /** The same dollars in SPY, and the profit's gap to it; null while a fill's SPY price is missing. */
  benchmark: number | null;
  gap: number | null;
};

const figures = (bought: number, profit: number, base: number | null | undefined, benchmark: number | null | undefined): HalfFigures => ({
  bought,
  back: bought + profit,
  profit,
  ratio: base ? profit / base : null,
  benchmark: benchmark ?? null,
  gap: benchmark == null ? null : profit - benchmark,
});

export const halfFigures = (half: AccountHalf) => figures(half.bought, half.profit, half.base, half.benchmark_profit);
export const lineFigures = (line: HalfLine) => figures(line.bought, line.profit, line.bought, line.benchmark_profit);

/** "11 Nov to 20 Nov 2026" for a line that is closed, "since 11 Nov 2026" for one still held. */
export const lineSpan = (line: Pick<HalfLine, "opened" | "closed">) =>
  (line.closed ? `${formatShortSession(line.opened)} to ${formatSession(line.closed)}` : `since ${formatSession(line.opened)}`);

const dollars = (value: number) => formatUsd(value.toFixed(2));
const shares = (value: number) => value.toLocaleString("en", { maximumFractionDigits: 4 });

/** A line's fills in a sentence: the shares and dollars each way, what is held, and any dividends. */
export function lineSentence(line: HalfLine): string {
  return `${[
    `Bought ${shares(line.bought_shares)} sh for ${dollars(line.bought)}`,
    line.sold_shares ? `sold ${shares(line.sold_shares)} for ${dollars(line.sold)}` : null,
    line.closed ? null : `holds ${shares(line.bought_shares - line.sold_shares)} worth ${dollars(line.value)}`,
    line.dividends ? `dividends ${dollars(line.dividends)}` : null,
  ].filter(Boolean).join(", ")}.`;
}

/** "17 positions, 9 up: 15 open, 2 closed." */
export function lineCounts(lines: HalfLine[]): string {
  const closed = lines.filter((line) => line.closed).length;
  return `${lines.length} ${lines.length === 1 ? "position" : "positions"}, ${lines.filter((line) => line.profit > 0).length} up: ${lines.length - closed} open, ${closed} closed.`;
}

/** Every session either half has a profit for, oldest first, with each half's profit on it (null before its first fill). */
export function halfSeries(halves: AccountHalf[]): { sessions: string[]; values: (number | null)[][] } {
  const sessions = [...new Set(halves.flatMap((half) => half.daily.map((day) => day.session)))].sort();
  return {
    sessions,
    values: halves.map((half) => {
      const profits = new Map(half.daily.map((day) => [day.session, day.profit]));
      return sessions.map((session) => profits.get(session) ?? null);
    }),
  };
}

const overlayLines = (view: StrategyHalves | null | undefined) => view?.halves.find((half) => half.half === "overlay")?.lines ?? [];

/** The overlay's line still held in each fund, by ticker. */
export const openFundLines = (view: StrategyHalves | null | undefined): Map<string, HalfLine> =>
  new Map(overlayLines(view).filter((line) => !line.closed).map((line) => [line.symbol, line]));

/** Each time the overlay left a fund, as a closed trade: P&L from the broker's fills, with no modelled cost. */
export function fundTrades(view: StrategyHalves | null | undefined): ClosedTrade[] {
  return overlayLines(view).filter((line) => line.closed).map((line) => ({
    key: `overlay-${line.symbol}-${line.opened}-${line.closed}`,
    ticker: line.symbol,
    account: "strategy",
    accountLabel: "Overlay",
    opened: line.opened,
    closed: line.closed!,
    shares: line.bought_shares,
    entry: line.bought_shares ? line.bought / line.bought_shares : null,
    exit: line.sold_shares ? line.sold / line.sold_shares : null,
    pnl: line.profit.toFixed(2),
    pnlRatio: line.bought ? line.profit / line.bought : null,
    reason: "Overlay left the fund",
    detail: `${lineSentence(line)}${line.benchmark_profit == null ? "" : ` Same dollars in SPY: ${formatUsd(line.benchmark_profit.toFixed(2), { signed: true })}.`}`,
  }));
}
