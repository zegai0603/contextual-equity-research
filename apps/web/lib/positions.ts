import { holdingDays } from "@/lib/daily";
import { formatDay, formatPercent, formatPrice, formatSession, formatTime, formatUsd, sentenceCase } from "@/lib/format";
import { isActivePaperOrder, latestPositions, type ReconciledPaperExecution } from "@/lib/portfolio";
import { heldPositions, layerName, overlayShare } from "@/lib/strategy";
import type { HalfLine, PaperExecution, StrategyLayers, StrategyPosition } from "@/lib/types";

/** A price the position will leave at, resting at the broker or simulated in shadow mode. */
export type RestingExit = { kind: "stop" | "limit"; price: number; resting: boolean };

/** One open position from either account, in the columns both share. */
export type OpenPosition = {
  key: string;
  ticker: string;
  account: "research" | "strategy";
  accountLabel: string;
  accountNote: string;
  shares: number | null;
  entry: number | null;
  mark: number | null;
  markNote: string | null;
  /** Open P&L in dollars as a decimal string, and as a fraction of cost. */
  pnl: string | null;
  pnlRatio: number | null;
  exit: RestingExit | null;
  /** When the position leaves on time, or how long it has been held. */
  timeNote: string;
  flagged: boolean;
  research?: ReconciledPaperExecution;
  strategy?: StrategyPosition;
  /** Set on each of the overlay's funds, which have no entry, stop or exit date. */
  overlay?: NonNullable<StrategyLayers["overlay"]>;
};

const number = (value?: string | number | null) => {
  if (value == null || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
};

/** The sell limit resting at the broker for a research position, if one is working. */
export function restingSell(executions: PaperExecution[], symbol: string): PaperExecution | null {
  return executions
    .filter((execution) => execution.symbol === symbol && execution.side === "sell" && isActivePaperOrder(execution))
    .sort((left, right) => Date.parse(right.submitted_at ?? right.created_at) - Date.parse(left.submitted_at ?? left.created_at))[0] ?? null;
}

export function researchOpenPositions(executions: PaperExecution[], horizonLabel: (position: ReconciledPaperExecution) => string): OpenPosition[] {
  return latestPositions(executions).map((position) => {
    const sell = restingSell(executions, position.symbol);
    const limit = number(sell?.limit_price);
    const check = position.case_check;
    return {
      key: `research-${position.symbol}`,
      ticker: position.symbol,
      account: "research",
      accountLabel: "Research",
      accountNote: "Long, held to its value case",
      // The broker's count: summing fills misses any that scrolled off the executions page.
      shares: number(position.position_diagnostics.qty),
      entry: number(position.position_diagnostics.avg_entry_price),
      mark: number(position.position_diagnostics.current_price),
      markNote: null,
      pnl: position.position_diagnostics.unrealized_pl,
      pnlRatio: number(position.position_diagnostics.unrealized_plpc),
      exit: limit == null ? null : { kind: "limit", price: limit, resting: true },
      timeNote: horizonLabel(position),
      flagged: Boolean(check?.review_required || check?.status === "break"),
      research: position,
    };
  });
}

/** Dollars from a per-share return. */
function strategyPnl(position: StrategyPosition): string | null {
  if (position.open_return == null || position.entry_price == null || !position.quantity) return null;
  return (position.open_return * position.entry_price * position.quantity).toFixed(2);
}

export function strategyOpenPositions(view: StrategyLayers): OpenPosition[] {
  return heldPositions(view).map((position) => ({
    key: `strategy-${position.id}`,
    ticker: position.ticker,
    account: "strategy",
    accountLabel: layerName(position.layer),
    accountNote: `vs ${position.sector_ticker}${position.sector_return == null ? "" : ` ${formatPercent(position.sector_return, { signed: true })} since entry`}`,
    shares: position.quantity,
    entry: position.entry_price,
    mark: position.mark_close,
    markNote: position.mark_at ? `last trade ${formatDay(position.mark_at)} ${formatTime(position.mark_at)}` : position.mark_date ? `close ${formatSession(position.mark_date)}` : null,
    pnl: strategyPnl(position),
    pnlRatio: position.open_return,
    exit: position.stop_price == null || position.status !== "open" ? null : { kind: "stop", price: position.stop_price, resting: view.mode === "paper" },
    timeNote: position.status === "closing" ? "Exit order sent" : `Sells by ${formatSession(position.scheduled_exit_date)} at the latest`,
    flagged: position.status === "error",
    strategy: position,
  }));
}

/**
 * Each fund the overlay holds, as a holding of the strategy account; its value shows once the feed
 * gives a price. `lines` are the overlay's open lines from the broker's fills, by ticker: a fund
 * the run recorded no cost for takes its line's average cost, so the row still has its P&L.
 */
export function overlayPositions(view: StrategyLayers, lines?: Map<string, HalfLine>): OpenPosition[] {
  const overlay = view.overlay;
  if (!overlay) return [];
  // An API from before the sleeve sends no targets; the page must still render during a mixed deploy.
  const targets: Record<string, number> = overlay.targets ?? {};
  // With no shares recorded (before a broker run, or before the first buy) the funds due are named alone.
  const held: [string, number | null][] = Object.keys(overlay.held).length ? Object.entries(overlay.held) : Object.keys(targets).map((fund) => [fund, null]);
  return held.map(([ticker, shares]) => {
    const price = overlay.prices[ticker] ?? null;
    const target = targets[ticker];
    // The broker's average cost, recorded by runs from 2026-11-14 on, else the same average worked
    // from its fills. Without either the row has no P&L.
    const line = lines?.get(ticker);
    const left = line ? line.bought_shares - line.sold_shares : 0;
    const entry = overlay.entry_prices?.[ticker] ?? (line && left > 0 ? line.cost / left : null);
    const priced = entry != null && entry > 0 && price != null && shares != null;
    return {
      key: `overlay-${ticker}`,
      ticker,
      account: "strategy",
      accountLabel: "Overlay",
      // A fund held with no target (SPY at 2x, or the 2x fund from before the sleeve) is sold at the next run.
      accountNote: target ? sentenceCase(`${overlayShare(target)} of its money`) : "No longer in the mix",
      shares,
      entry,
      mark: price,
      markNote: price == null || shares == null ? null : `worth ${formatWhole(price * shares)}`,
      pnl: priced ? ((price - entry) * shares).toFixed(2) : null,
      pnlRatio: priced ? price / entry - 1 : null,
      exit: null,
      timeNote: shares == null ? "No shares recorded at the last run" : "Rebalanced when the signal changes and each month",
      flagged: false,
      overlay,
    };
  });
}

/** The exit price's distance from the mark, as a signed fraction of the mark. */
export function exitDistance(position: Pick<OpenPosition, "exit" | "mark">): number | null {
  if (!position.exit || position.mark == null || position.mark <= 0) return null;
  return position.exit.price / position.mark - 1;
}

/** "Stop $16.05" or "Sell limit $9.33", with how far the mark has to move to reach it. */
export function exitText(position: Pick<OpenPosition, "exit" | "mark">): { title: string; note: string | null } {
  if (!position.exit) return { title: "No resting exit", note: null };
  const title = `${position.exit.kind === "stop" ? "Stop" : "Sell limit"} ${formatPrice(position.exit.price)}`;
  const distance = exitDistance(position);
  if (distance == null) return { title, note: null };
  const size = `${Math.abs(distance * 100).toFixed(1)}%`;
  return { title, note: `${size} ${distance < 0 ? "below" : "above"} the mark` };
}

/** What the position is worth at its mark. */
export const marketValue = (position: Pick<OpenPosition, "shares" | "mark">) =>
  (position.shares == null || position.mark == null ? null : position.shares * position.mark);

/**
 * The position's change on its latest session, in dollars and against its value the session
 * before: from the last two stored closes, or from the last close to a live mark. The overlay's
 * fund is measured from the close the API sends for the session before its price's own, so with
 * the market shut it reads the last session's change. Research positions have no earlier close.
 */
export function dayChange(position: Pick<OpenPosition, "strategy" | "overlay" | "ticker" | "shares" | "mark">): { amount: number; ratio: number | null } | null {
  if (position.overlay) {
    // An API from before the field sends none; the row then reads "—" as it did.
    // shortcut: today's shares are assumed held since that close, so the day the overlay buys, switches or resizes its fund is overstated; measure from the fill once the API dates the fund's purchase.
    const previous = position.overlay.previous_closes?.[position.ticker];
    if (!previous || position.shares == null || position.mark == null) return null;
    return { amount: position.shares * (position.mark - previous), ratio: position.mark / previous - 1 };
  }
  const last = position.strategy ? holdingDays(position.strategy).at(-1) : undefined;
  if (!last || !position.strategy?.quantity) return null;
  const before = position.strategy.quantity * last.close - last.pnl;
  return { amount: last.pnl, ratio: before > 0 ? last.pnl / before : null };
}

/**
 * Totals across open positions: cost and open P&L over those with a dollar P&L, value over those
 * with a mark, and the day's change (with the value it is measured against) over those with one.
 */
export function openTotals(positions: OpenPosition[]) {
  const totals = { cost: 0, pnl: 0, value: 0, day: 0, dayBase: 0, dayCount: 0 };
  for (const position of positions) {
    const value = marketValue(position);
    const day = dayChange(position);
    totals.value += value ?? 0;
    if (day && value != null) {
      totals.day += day.amount;
      totals.dayBase += value - day.amount;
      totals.dayCount += 1;
    }
    if (position.pnl != null && position.entry != null && position.shares != null) {
      totals.cost += position.entry * position.shares;
      totals.pnl += Number(position.pnl);
    }
  }
  return totals;
}

/** "221 UPRO, worth $20,995" for each fund the overlay holds; null without an overlay reading. */
export const overlayText = (view: StrategyLayers) => overlayPositions(view)
  .map((fund) => [fund.shares == null ? fund.ticker : `${formatShares(fund.shares)} ${fund.ticker}`, fund.markNote].filter(Boolean).join(", "))
  .join(" · ") || null;

export const formatShares = (shares: number | null) => (shares == null ? "—" : shares.toLocaleString("en", { maximumFractionDigits: 4 }));
export const formatWhole = (value: number) => formatUsd(value.toFixed(2), { whole: true });
