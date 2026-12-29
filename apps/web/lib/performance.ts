import { formatSession } from "@/lib/format";
import { decimalDifference } from "@/lib/portfolio";
import type { AccountPerformance, Performance } from "@/lib/types";

export const ACCOUNT_NAMES: Record<AccountPerformance["account"], string> = {
  research: "Research account",
  strategy: "Strategy account",
};

/** One session on the chart: each line's return since the chart's first session. */
export type PerformancePoint = { session: string; account: number; benchmark: number | null };

export type AccountSummary = {
  account: AccountPerformance["account"];
  name: string;
  equity: string;
  cash: string | null;
  session: string;
  capturedAt: string;
  /** The latest session's change against the session before, when there is one. */
  change: string | null;
  changeRatio: number | null;
  points: PerformancePoint[];
  /** The session the account's metrics count from, when earlier activity is set aside. */
  metricsStart: string | null;
  /** Return since the chart starts, and the benchmark's over the sessions it has closes for. */
  sinceStart: number | null;
  benchmarkSinceStart: number | null;
  benchmarkThrough: string | null;
};

/**
 * Where the chart starts: the last session before equity first moved, so months of an idle
 * account before its first trade do not flatten both lines into the axis.
 */
export function firstActiveIndex(equity: number[]): number {
  const moved = equity.findIndex((value) => value !== equity[0]);
  return moved <= 0 ? 0 : moved - 1;
}

/** The account's sessions from the chart's start: the metrics start, else the session before equity first moved. */
export function chartedHistory(account: AccountPerformance): AccountPerformance["history"] {
  const start = account.metrics_start ? 0 : firstActiveIndex(account.history.map((point) => Number(point.equity)));
  return account.history.slice(start);
}

/**
 * Each session's account and benchmark return since the first charted session. With a metrics
 * start the history already begins at the close before it, which is the base.
 */
export function performancePoints(account: AccountPerformance, closes: Performance["benchmark_closes"]): PerformancePoint[] {
  const charted = chartedHistory(account).map((point) => ({ session: point.session, equity: Number(point.equity) }));
  if (!charted.length) return [];
  const closeOn = new Map(closes.map((close) => [close.session, close.close]));
  const base = charted[0];
  const benchmarkBase = closeOn.get(base.session);
  return charted.map((point) => {
    const close = closeOn.get(point.session);
    return {
      session: point.session,
      account: point.equity / base.equity - 1,
      benchmark: benchmarkBase && close != null ? close / benchmarkBase - 1 : null,
    };
  });
}

export function accountSummary(account: AccountPerformance, closes: Performance["benchmark_closes"]): AccountSummary | null {
  const latest = account.latest;
  if (!latest) return null;
  const points = performancePoints(account, closes);
  const lastBenchmark = [...points].reverse().find((point) => point.benchmark != null);
  const change = account.previous_equity == null ? null : decimalDifference(latest.equity, account.previous_equity);
  const previous = Number(account.previous_equity);
  return {
    account: account.account,
    name: ACCOUNT_NAMES[account.account],
    equity: latest.equity,
    cash: latest.cash,
    session: latest.session,
    capturedAt: latest.captured_at,
    change,
    changeRatio: change == null || !(previous > 0) ? null : Number(change) / previous,
    metricsStart: account.metrics_start ?? null,
    points,
    sinceStart: points.length > 1 ? points.at(-1)!.account : null,
    benchmarkSinceStart: points.length > 1 && lastBenchmark && lastBenchmark !== points[0] ? lastBenchmark.benchmark : null,
    benchmarkThrough: lastBenchmark?.session ?? null,
  };
}

/** Every account with recorded equity, in the API's order. */
export function accountSummaries(performance: Performance): AccountSummary[] {
  return performance.accounts
    .map((account) => accountSummary(account, performance.benchmark_closes))
    .filter((summary): summary is AccountSummary => summary !== null);
}

const METRICS_START_REASON: Record<AccountPerformance["account"], string> = {
  research: "as earlier activity predates the system fixes",
  strategy: "when the mix account took over from the old strategy account",
};

/** Where each account with equity starts its metrics, as sentences for a section note; empty when they count everything. */
export function metricsStartNote(performance: Performance): string {
  return performance.accounts
    .filter((account) => account.latest && account.metrics_start)
    .map((account) => ` The ${ACCOUNT_NAMES[account.account].toLowerCase()} counts from ${formatSession(account.metrics_start)}, ${METRICS_START_REASON[account.account]}.`)
    .join("");
}

/** The largest fall from a running peak of the account's equity over the charted sessions, as a fraction. */
export function maxDrawdown(points: PerformancePoint[]): number | null {
  if (points.length < 2) return null;
  let peak = 1 + points[0].account;
  let worst = 0;
  for (const point of points) {
    const value = 1 + point.account;
    peak = Math.max(peak, value);
    worst = Math.max(worst, 1 - value / peak);
  }
  return worst;
}
