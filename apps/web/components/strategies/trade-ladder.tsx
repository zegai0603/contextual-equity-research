"use client";

import { useState } from "react";

import { formatPercent, formatSession, formatUsd } from "@/lib/format";

import { money, tone } from "@/components/accounts/figures";
import { TimeChart } from "@/components/ui/time-chart";

export type LadderTrade = { ticker: string; opened: string; closed: string; pnl: number; ratio: number | null; reason: string };

/** The running net P&L after each trade and how far it sits below its own high, in dollars. */
export function ladder(trades: LadderTrade[]): { total: number[]; drop: number[] } {
  const total: number[] = [];
  const drop: number[] = [];
  let peak = 0;
  for (const trade of trades) {
    total.push((total.at(-1) ?? 0) + trade.pnl);
    peak = Math.max(peak, total.at(-1)!);
    drop.push(total.at(-1)! - peak);
  }
  return { total, drop };
}

/**
 * A layer's closed trades in exit order: the running net P&L with each trade a dot coloured by
 * its own result, and the fall from the running high under it. The crosshair reads one trade.
 */
export function TradeLadder({ name, trades }: { name: string; trades: LadderTrade[] }) {
  const [picked, setPicked] = useState(trades.length - 1);
  const [hover, setHover] = useState<number | null>(null);
  const index = hover ?? picked;
  const { total, drop } = ladder(trades);
  const trade = trades[index];
  const worst = Math.min(0, ...drop);
  const charts = {
    sessions: trades.map((item) => item.closed),
    index,
    onHover: setHover,
    onPick: (position: number) => {
      setPicked(position);
      setHover(null);
    },
  };
  const readout = (
    <>
      <strong>{trade.ticker}</strong>
      <span>{formatSession(trade.opened)} to {formatSession(trade.closed)}</span>
      <span className={tone(trade.pnl)}>{money(trade.pnl)}{trade.ratio == null ? "" : ` · ${formatPercent(trade.ratio, { signed: true })}`}</span>
      <span>{trade.reason}</span>
      <span>Running {money(total[index])}</span>
    </>
  );
  return (
    <section className="tradeLadder" aria-label={`${name} closed trades`}>
      <h3>{name}<span className="quiet"> · {trades.length} closed, net {money(total.at(-1)!)}{worst < 0 ? `, worst fall ${money(worst)}` : ""}</span></h3>
      <TimeChart
        {...charts}
        size="is-small"
        label={`${name} running net P&L by trade`}
        series={[{ label: "Net P&L", kind: "account", values: total, origin: 0, points: trades.map((item) => tone(item.pnl)) }]}
        format={(value) => formatUsd(value, { signed: true, whole: true })}
        readout={readout}
        axis={false}
      />
      <TimeChart
        {...charts}
        size="is-strip"
        label={`${name} fall from its high by trade`}
        series={[{ label: "Below high", kind: "drawdown", values: drop, origin: 0 }]}
        format={(value) => formatUsd(value, { signed: true, whole: true })}
        readout={<><strong>{trade.ticker}</strong><span>{drop[index] < 0 ? `${money(drop[index])} below its high` : "At its high"}</span></>}
      />
    </section>
  );
}
