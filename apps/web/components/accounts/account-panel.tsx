import Link from "next/link";
import type { ReactNode } from "react";

import { formatClose, formatPercent, formatUsd, plural } from "@/lib/format";
import { ACCOUNT_NAMES, type AccountSummary, type PerformancePoint } from "@/lib/performance";
import { openTotals, type OpenPosition } from "@/lib/positions";
import type { AccountKey } from "@/lib/trades";

import { Amount, Ratio } from "@/components/ui/amount";

const SPARK_WIDTH = 300;
const SPARK_HEIGHT = 56;

/**
 * A small static chart of the account and benchmark since the first charted session, with zero
 * marked. It only shows the shape: every number it draws is printed beside it.
 */
export function Sparkline({ points }: { points: PerformancePoint[] }) {
  const values = points.flatMap((point) => (point.benchmark == null ? [point.account, 0] : [point.account, point.benchmark, 0]));
  const low = Math.min(...values);
  const high = Math.max(...values);
  const x = (index: number) => (points.length > 1 ? (index / (points.length - 1)) * SPARK_WIDTH : SPARK_WIDTH / 2);
  const y = (value: number) => SPARK_HEIGHT - ((value - low) / (high - low || 1)) * SPARK_HEIGHT;
  const path = (pick: (point: PerformancePoint) => number | null) => {
    let drawing = false;
    return points.map((point, index) => {
      const value = pick(point);
      if (value == null) {
        drawing = false;
        return "";
      }
      const command = `${drawing ? "L" : "M"}${x(index).toFixed(1)},${y(value).toFixed(1)}`;
      drawing = true;
      return command;
    }).join("");
  };
  return (
    <svg className="sparkline" viewBox={`0 0 ${SPARK_WIDTH} ${SPARK_HEIGHT}`} preserveAspectRatio="none" aria-hidden="true" focusable="false">
      <line className="chartZero" x1={0} x2={SPARK_WIDTH} y1={y(0)} y2={y(0)} vectorEffect="non-scaling-stroke" />
      <path className="chartLine is-benchmark" d={path((point) => point.benchmark)} vectorEffect="non-scaling-stroke" />
      <path className="chartLine is-account" d={path((point) => point.account)} vectorEffect="non-scaling-stroke" />
    </svg>
  );
}

export type AccountFact = { label: string; value: ReactNode; alert?: boolean };

/**
 * One account at a glance: its value, a sparkline, the latest change and the return since it
 * started beside the benchmark, then any facts the page adds.
 */
export function AccountPanel({
  account,
  summary,
  benchmark,
  href,
  facts = [],
  cashNote,
  missing,
}: {
  account: AccountKey;
  summary: AccountSummary | null;
  benchmark: string;
  href?: string;
  facts?: AccountFact[];
  /** Under Cash: how much of the account is idle and, for the strategy account, its slots. */
  cashNote?: string | null;
  /** Said in place of the value when there is no summary. */
  missing: string;
}) {
  const name = ACCOUNT_NAMES[account];
  const charted = summary != null && summary.points.length > 1;
  return (
    <section className="accountColumn" aria-label={name}>
      <h3>{href ? <Link href={href}>{name}</Link> : name}</h3>
      {summary ? (
        <>
          <p className="accountEquity">{formatUsd(summary.equity)}</p>
          {charted ? (
            <div className="sparkFrame">
              <Sparkline points={summary.points} />
              <p className="chartKeys" aria-hidden="true">
                <span className="chartKey is-account">{account === "research" ? "Research" : "Strategy"}</span>
                <span className="chartKey is-benchmark">{benchmark}</span>
              </p>
            </div>
          ) : null}
        </>
      ) : <p className="emptyLine">{missing}</p>}
      <dl className="factLines is-panel">
        {summary ? (
          <>
            <div>
              <dt>Day change</dt>
              <dd className="num">{summary.change == null ? "First session" : <><Amount value={summary.change} /> <small><Ratio value={summary.changeRatio} /></small></>}</dd>
            </div>
            <div>
              <dt>Since {summary.points.length ? formatClose(summary.points[0].session) : "start"}</dt>
              <dd className="num">
                <Ratio value={summary.sinceStart} />
                <small>{benchmark} {summary.benchmarkSinceStart == null ? "no close yet" : formatPercent(summary.benchmarkSinceStart, { signed: true })}</small>
              </dd>
            </div>
            <div><dt>Cash</dt><dd className="num">{formatUsd(summary.cash)}{cashNote ? <small>{cashNote}</small> : null}</dd></div>
          </>
        ) : null}
        {facts.map((fact) => (
          <div key={fact.label} className={fact.alert ? "is-alert" : undefined}>
            <dt>{fact.label}</dt>
            <dd>{fact.value}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

/** "2 positions · $1,240 at cost · +$32 open", or "Nothing open". */
export function OpenSummary({ positions }: { positions: OpenPosition[] }) {
  if (!positions.length) return <>Nothing open</>;
  const totals = openTotals(positions);
  return <>{plural(positions.length, "position")} · {formatUsd(totals.cost.toFixed(2), { whole: true })} at cost · <Amount value={totals.pnl.toFixed(2)} whole /> open</>;
}
