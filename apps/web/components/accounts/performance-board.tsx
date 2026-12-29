"use client";

import { useState } from "react";

import { dayAfter, filterDays, parseSession, RANGES, type DayRow, type Range, type ViewOptions } from "@/lib/daily";
import { formatSession } from "@/lib/format";
import { replaceParams } from "@/lib/url";

import { money, percent } from "@/components/accounts/figures";
import { drawdowns, PnlCharts, type TradeMark } from "@/components/accounts/pnl-charts";
import { Empty } from "@/components/ui/ledger";
import { Switch } from "@/components/ui/switch";

type DayFilter = Pick<ViewOptions, "range" | "from" | "to">;

const RANGE_LABELS: Record<Range, string> = { today: "Last day", "1w": "1W", "2w": "2W", "1m": "1M", all: "All" };
// The quick ranges, then Custom, which shows the From and To dates.
const RANGE_OPTIONS: { value: Range | "custom"; label: string }[] = [...(Object.keys(RANGES) as Range[]).map((value) => ({ value, label: RANGE_LABELS[value] })), { value: "custom", label: "Custom" }];

/**
 * What the days shown print nowhere else: how many rose, the best, the worst and the largest
 * fall. Their total and their gap to the benchmark are in the chart's key and the table's totals
 * line. Nothing is annualised, since a few weeks cannot support it.
 */
export function Scorecard({ rows, benchmark }: { rows: DayRow[]; benchmark: string }) {
  const best = rows.reduce((top, row) => (row.pnl > top.pnl ? row : top));
  const worst = rows.reduce((low, row) => (row.pnl < low.pnl ? row : low));
  const benchmarked = rows.filter((row) => row.benchmark != null);
  // The same fall the chart beneath draws: from the highest close in the days shown.
  const drop = drawdowns(rows);
  const deepest = drop.reduce((low, value, position) => (value < drop[low] ? position : low), 0);
  const facts = [
    { label: "Days up", value: `${rows.filter((row) => row.pnl > 0).length} of ${rows.length}`, note: benchmarked.length ? `${benchmark} up ${benchmarked.filter((row) => row.benchmark! > 0).length} of ${benchmarked.length}` : `no ${benchmark} close yet` },
    { label: "Best day", value: money(best.pnl), note: formatSession(best.session) },
    { label: "Worst day", value: money(worst.pnl), note: formatSession(worst.session) },
    { label: "Largest fall", value: drop[deepest] < 0 ? percent(drop[deepest]) : "None", note: drop[deepest] < 0 ? `below its high, ${formatSession(rows[deepest].session)}` : "never below its high" },
  ];
  return (
    <dl className="scoreFacts">
      {facts.map((fact) => (
        <div key={fact.label}><dt>{fact.label}</dt><dd>{fact.value}</dd><dd className="quiet">{fact.note}</dd></div>
      ))}
    </dl>
  );
}

/**
 * The Performance view's figures, charts and daily grid for the days picked. The account's whole
 * history is here, so a range, a date or any other option changes the view without a request.
 */
export function PerformanceBoard({ rows: all, benchmark, liveAt, trades, remainder, remainderSince, initial, today }: {
  /** Every charted day, oldest first. */
  rows: DayRow[];
  benchmark: string;
  liveAt: string | null;
  trades: TradeMark[];
  remainder?: string;
  remainderSince?: string | null;
  initial: ViewOptions;
  /** Today's date in New York when the figures were read, fixed on the server so both renders agree. */
  today?: string;
}) {
  const [filter, setFilter] = useState<DayFilter>({ range: initial.range, from: initial.from, to: initial.to });
  const change = (next: DayFilter) => {
    setFilter(next);
    replaceParams({ range: next.range === "all" || next.from || next.to ? null : next.range, from: next.from, to: next.to });
  };
  const rows = filterDays(all, filter);
  // The dates show once Custom is chosen or a date is in force, and stay while one is being cleared and retyped.
  const [dates, setDates] = useState(Boolean(initial.from || initial.to));
  const custom = dates || Boolean(filter.from || filter.to);
  const pick = (range: Range | "custom") => {
    setDates(range === "custom");
    if (range !== "custom") change({ range, from: null, to: null });
    // Custom with no dates yet is every day, so the days shown always match the empty inputs.
    else if (!filter.from && !filter.to) change({ range: "all", from: null, to: null });
  };
  const first = all[0].session;
  const last = all.at(-1)!.session;
  // Weekdays since the newest session are closed days up to yesterday, or up to a To date before
  // that; days shown that stop short of the newest session have none after them.
  const closedBefore = !today || rows.at(-1)?.session !== last ? null : filter.to && filter.to < today ? dayAfter(filter.to) : today;
  return (
    <>
      <div className="dayFilter">
        <Switch label="Days shown" value={custom ? "custom" : filter.range} options={RANGE_OPTIONS} onChange={pick} />
        {custom ? (
          <div className="dateRange">
            <label>From<input type="date" min={first} max={last} value={filter.from ?? ""} onChange={(event) => change({ ...filter, range: "all", from: parseSession(event.target.value) })} /></label>
            <label>To<input type="date" min={first} max={last} value={filter.to ?? ""} onChange={(event) => change({ ...filter, range: "all", to: parseSession(event.target.value) })} /></label>
          </div>
        ) : null}
      </div>
      {rows.length ? (
        <>
          {/* One day is its own best, worst and days up, and the picked day already prints it. */}
          {rows.length > 1 ? <Scorecard rows={rows} benchmark={benchmark} /> : null}
          <PnlCharts rows={rows} benchmark={benchmark} liveAt={liveAt} trades={trades} remainder={remainder} remainderSince={remainderSince} initial={initial} closedBefore={closedBefore} />
        </>
      ) : <Empty>No trading day falls in that range.</Empty>}
    </>
  );
}
