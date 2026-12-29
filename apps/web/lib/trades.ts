import { sentenceCase } from "@/lib/format";
import { EXIT_REASONS, layerName } from "@/lib/strategy";
import type { PaperExecution, StrategyLayers, StrategyPosition } from "@/lib/types";

export type AccountKey = "research" | "strategy";

/** One finished round trip, bought and sold back to flat, in the columns both accounts share. */
export type ClosedTrade = {
  key: string;
  ticker: string;
  account: AccountKey;
  accountLabel: string;
  /** When the first share was bought and the last one sold: an instant for research, a session for strategy. */
  opened: string;
  closed: string;
  shares: number | null;
  entry: number | null;
  exit: number | null;
  /** Dollars as a decimal string, and as a fraction of cost. */
  pnl: string | null;
  pnlRatio: number | null;
  reason: string;
  orders?: PaperExecution[];
  strategy?: StrategyPosition;
  /** What an opened row says when it has no orders or chart to show: the overlay's fund. */
  detail?: string;
};

const RESEARCH_EXIT_REASONS: Record<string, string> = {
  base_value_target_resting_limit: "Target reached",
  base_value_target_reached: "Target reached",
  downside_threshold_reached: "Downside review price",
  maximum_holding_period_reached: "Held to its limit",
};

const filledAt = (execution: PaperExecution) => execution.first_filled_at ?? execution.submitted_at ?? execution.created_at;

const newYorkDate = (value: string) => new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }).format(new Date(value));

/**
 * Research round trips from the order fills: each symbol's fills in time order, a trade opening
 * when the position leaves zero and closing when it returns there. P&L is against average cost,
 * before modelled costs. A position still open, even partly sold, is not a closed trade. With
 * `since` (a session), only trades opened on or after it count.
 */
export function researchTrades(executions: PaperExecution[], since?: string | null): ClosedTrade[] {
  const fills = executions
    .filter((execution) => Number(execution.filled_quantity) > 0 && execution.filled_avg_price != null)
    .sort((left, right) => Date.parse(filledAt(left)) - Date.parse(filledAt(right)));
  const bySymbol = new Map<string, PaperExecution[]>();
  for (const execution of fills) bySymbol.set(execution.symbol, [...(bySymbol.get(execution.symbol) ?? []), execution]);
  const trades: ClosedTrade[] = [];
  for (const [symbol, symbolFills] of bySymbol) {
    let held = 0;
    let cost = 0;
    let trade: { orders: PaperExecution[]; bought: number; spent: number; sold: number; received: number; realized: number } | null = null;
    for (const execution of symbolFills) {
      const quantity = Number(execution.filled_quantity);
      const price = Number(execution.filled_avg_price);
      if (execution.side === "buy") {
        trade ??= { orders: [], bought: 0, spent: 0, sold: 0, received: 0, realized: 0 };
        trade.orders.push(execution);
        trade.bought += quantity;
        trade.spent += quantity * price;
        held += quantity;
        cost += quantity * price;
        continue;
      }
      if (!trade || held <= 0) continue;
      const sold = Math.min(quantity, held);
      const averageCost = cost / held;
      trade.orders.push(execution);
      trade.sold += sold;
      trade.received += sold * price;
      trade.realized += sold * (price - averageCost);
      held -= sold;
      cost -= sold * averageCost;
      if (held > 1e-9) continue;
      const lastSell = execution;
      trades.push({
        key: `research-${symbol}-${trade.orders[0].id}`,
        ticker: symbol,
        account: "research",
        accountLabel: "Research",
        opened: filledAt(trade.orders[0]),
        closed: filledAt(lastSell),
        shares: trade.bought,
        entry: trade.spent / trade.bought,
        exit: trade.received / trade.sold,
        pnl: trade.realized.toFixed(2),
        pnlRatio: trade.spent > 0 ? trade.realized / trade.spent : null,
        reason: lastSell.policy_reason ? RESEARCH_EXIT_REASONS[lastSell.policy_reason] ?? sentenceCase(lastSell.policy_reason) : "Sold",
        orders: trade.orders,
      });
      trade = null;
      held = 0;
      cost = 0;
    }
  }
  return since ? trades.filter((trade) => newYorkDate(trade.opened) >= since) : trades;
}

/** Closed strategy-account positions; dollars from the net return. */
export function strategyTrades(view: StrategyLayers): ClosedTrade[] {
  return view.recent_closed.filter((position) => position.status === "closed" && position.exit_date).map((position) => ({
    key: `strategy-${position.id}`,
    ticker: position.ticker,
    account: "strategy",
    accountLabel: layerName(position.layer),
    opened: position.entry_date,
    closed: position.exit_date!,
    shares: position.quantity,
    entry: position.entry_price,
    exit: position.exit_price,
    pnl: position.net_return == null || position.entry_price == null || !position.quantity
      ? null
      : (position.net_return * position.entry_price * position.quantity).toFixed(2),
    pnlRatio: position.net_return,
    reason: EXIT_REASONS[position.exit_reason ?? ""] ?? (position.exit_reason ? sentenceCase(position.exit_reason) : "Not recorded"),
    strategy: position,
  }));
}

/** Newest close first; a strategy exit, known only by its session, sorts at that session's close. */
export function sortTrades(trades: ClosedTrade[]): ClosedTrade[] {
  const time = (trade: ClosedTrade) => Date.parse(trade.account === "strategy" ? `${trade.closed}T21:00:00Z` : trade.closed);
  return [...trades].sort((left, right) => time(right) - time(left) || left.ticker.localeCompare(right.ticker));
}

/** Wins, losses and the dollar total across trades that have a dollar P&L. */
export function tradeTotals(trades: ClosedTrade[]): { count: number; wins: number; pnl: number } {
  const priced = trades.filter((trade) => trade.pnl != null);
  return {
    count: priced.length,
    wins: priced.filter((trade) => Number(trade.pnl) > 0).length,
    pnl: priced.reduce((sum, trade) => sum + Number(trade.pnl), 0),
  };
}
