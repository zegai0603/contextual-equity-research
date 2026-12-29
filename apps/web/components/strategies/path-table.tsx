import { formatPercent } from "@/lib/format";
import type { PaperStrategyPath } from "@/lib/types";

export function LotsMeter({ path }: { path: PaperStrategyPath }) {
  const minimum = path.profit_gate.minimum_lots;
  return <span>{path.realized_exit_lots} of {minimum} closed<small>{Math.max(0, minimum - path.realized_exit_lots)} to go before its verdict</small></span>;
}

/** Losses on closed trades from their best running total, as a share of the most capital invested at once. */
export function DrawdownMeter({ path }: { path: PaperStrategyPath }) {
  const value = path.drawdown_to_capital == null ? null : Number(path.drawdown_to_capital);
  if (value == null || !Number.isFinite(value)) return <span className="quiet">Not measured</span>;
  const gate = path.profit_gate.maximum_drawdown_to_capital;
  return (
    <span className={value > gate ? "is-alertText" : undefined}>
      {formatPercent(value)} of peak invested capital
      <small>lost on closed trades; passes up to {formatPercent(gate)}, stopped at {formatPercent(path.kill_rule.maximum_drawdown_to_capital)}</small>
    </span>
  );
}
