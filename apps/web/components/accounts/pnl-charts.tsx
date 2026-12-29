"use client";

import { useState } from "react";

import { restLabel, type DayRow, type Period, type Unit } from "@/lib/daily";
import { formatPercent, formatSession, formatTime, formatUsd } from "@/lib/format";
import { replaceParams } from "@/lib/url";

import { DayGrid, PnlCalendar } from "@/components/accounts/day-grid";
import { money, percent, points, tone, UNITS } from "@/components/accounts/figures";
import { Switch } from "@/components/ui/switch";
import { TimeChart, type Marker } from "@/components/ui/time-chart";

/** A buy or a sell on a session, for the markers on the profit line. */
export type TradeMark = { session: string; ticker: string; kind: Marker["kind"] };

/**
 * What the benchmark would have made on the account's own money each day, as a running total.
 * It stops at the first day without a benchmark close.
 */
export function benchmarkTotals(rows: DayRow[]) {
  const totals = [0];
  for (const row of rows) {
    if (row.benchmark == null) break;
    // The previous close's equity; a flat day (ratio 0) still has one.
    totals.push(totals.at(-1)! + (row.equity - row.pnl) * row.benchmark);
  }
  return totals;
}

/** Each day's compounded return since the range began, stopping at the first missing return. */
export function compounded(returns: (number | null)[]): (number | null)[] {
  let growth = 1;
  let stopped = false;
  return returns.map((value) => {
    if (stopped || value == null) {
      stopped = true;
      return null;
    }
    growth *= 1 + value;
    return growth - 1;
  });
}

/** How far the account sits below its highest close in the range, as a fraction (0 or below). */
export function drawdowns(rows: DayRow[]): number[] {
  let growth = 1;
  let peak = 1;
  return rows.map((row) => {
    growth *= 1 + (row.ratio ?? 0);
    peak = Math.max(peak, growth);
    return growth / peak - 1;
  });
}

/**
 * The account's profit over the filtered days: the running total beside the benchmark on the
 * same money (or both as returns), the drawdown under it, a calendar of each day's gain or loss,
 * the day under the pointer or picked with the holdings that moved it, then the table of every day.
 */
export function PnlCharts({ rows, benchmark, liveAt = null, trades = [], remainder, remainderSince = null, initial, closedBefore }: {
  rows: DayRow[];
  benchmark: string;
  liveAt?: string | null;
  trades?: TradeMark[];
  /** Names the day's change the listed holdings do not explain. */
  remainder?: string;
  /** Before this session the listed holdings are incomplete, so the rest is only "Other". */
  remainderSince?: string | null;
  /** The options a link opened the page on. */
  initial?: { unit: Unit; period: Period };
  /** Weekdays after the last day shown and before this date are closed days in the calendar and the table. */
  closedBefore?: string | null;
}) {
  // The picked day is kept by session, so it survives a change of the days shown.
  const [picked, setPicked] = useState<string | null>(null);
  const [hover, setHover] = useState<number | null>(null);
  const [unit, setUnit] = useState<Unit>(initial?.unit ?? "usd");
  // The month the calendar's arrows moved to; picking a day anywhere takes it back to that day's month.
  const [month, setMonth] = useState<string | null>(null);
  const sessions = rows.map((row) => row.session);
  const last = rows.length - 1;
  const held = picked == null ? -1 : sessions.indexOf(picked);
  const index = hover != null && hover <= last ? hover : held >= 0 ? held : last;
  const pick = (position: number) => {
    setPicked(sessions[position]);
    setHover(null);
    setMonth(null);
  };
  const changeUnit = (next: Unit) => {
    setUnit(next);
    replaceParams({ unit: next === "pct" ? next : null });
  };

  const totals: number[] = [];
  for (const row of rows) totals.push((totals.at(-1) ?? 0) + row.pnl);
  const market = benchmarkTotals(rows).slice(1);
  const own = compounded(rows.map((row) => row.ratio ?? 0));
  const marketReturns = compounded(rows.map((row) => row.benchmark));
  const account = unit === "usd" ? totals : own;
  const benchmarkLine = unit === "usd" ? rows.map((_, position) => market[position] ?? null) : marketReturns;
  const shown = (value: number | null) => (value == null ? "—" : unit === "usd" ? money(value) : percent(value));

  const drop = drawdowns(rows);

  const marks: Marker[] = [];
  const traded = new Map<number, { bought: string[]; sold: string[] }>();
  for (const trade of trades) {
    const position = sessions.indexOf(trade.session);
    if (position < 0) continue;
    const day = traded.get(position) ?? { bought: [], sold: [] };
    (trade.kind === "entry" ? day.bought : day.sold).push(trade.ticker);
    traded.set(position, day);
    if (!marks.some((mark) => mark.index === position && mark.kind === trade.kind)) marks.push({ index: position, kind: trade.kind });
  }

  const day = rows[index];
  const rest = day.pnl - day.movers.reduce((sum, mover) => sum + mover.pnl, 0);
  const restName = restLabel(day.session, remainder, remainderSince);
  const gap = account[index] != null && benchmarkLine[index] != null ? account[index]! - benchmarkLine[index]! : null;
  const dayTrades = traded.get(index);
  const charts = { sessions, index, onHover: setHover, onPick: pick };

  return (
    <div className="pnlCharts">
      <div className="pnlChartsMain">
        <div className="chartHead">
          <h3>{unit === "usd" ? "Total profit, day by day" : "Return, day by day"}</h3>
          <Switch label="Measure" className="chartSwitch" value={unit} options={UNITS} onChange={changeUnit} />
        </div>
        {/* The one place the result for the days shown is printed, so screen readers get it too. */}
        <p className="chartKeys is-row">
          <span className="chartKey is-account">Account {shown(account.at(-1)!)}</span>
          {market.length ? <span className="chartKey is-benchmark">{benchmark}{unit === "usd" ? " on the same money" : ""} {shown(benchmarkLine.findLast((value) => value != null) ?? null)}{market.length < rows.length ? ` to ${formatSession(rows[market.length - 1].session)}` : liveAt ? `, live ${formatTime(liveAt)}` : ""}</span> : null}
          {marks.length ? <span className="chartKey is-marks" aria-hidden="true"><i className="chartMarker is-entry" /> bought <i className="chartMarker is-exit" /> sold</span> : null}
        </p>
        <TimeChart
          {...charts}
          label={unit === "usd" ? "Total profit by day" : "Return by day"}
          series={[{ label: "Account", kind: "account", values: account, origin: 0 }, { label: benchmark, kind: "benchmark", values: benchmarkLine, origin: 0 }]}
          markers={marks}
          format={unit === "usd" ? (value) => formatUsd(value, { signed: true, whole: true }) : (value) => percent(value)}
          axis={false}
          readout={(
            <>
              <strong>{formatSession(day.session)}</strong>
              <span><i className="chartKey is-account" />{shown(account[index])}</span>
              <span><i className="chartKey is-benchmark" />{benchmark} {shown(benchmarkLine[index])}</span>
              {gap == null ? null : <span className={gap < 0 ? "is-loss" : gap > 0 ? "is-gain" : undefined}>{unit === "usd" ? money(gap) : points(gap)} vs {benchmark}</span>}
              {dayTrades?.bought.length ? <span>Bought {dayTrades.bought.join(", ")}</span> : null}
              {dayTrades?.sold.length ? <span>Sold {dayTrades.sold.join(", ")}</span> : null}
            </>
          )}
        />

        <h3>Below its high</h3>
        <TimeChart
          {...charts}
          size="is-strip"
          label="Drawdown by day"
          series={[{ label: "Drawdown", kind: "drawdown", values: drop, origin: 0 }]}
          format={(value) => formatPercent(value)}
          readout={<><strong>{formatSession(day.session)}</strong><span>{drop[index] < 0 ? `${percent(drop[index])} below its high` : "At its high"}</span></>}
        />

        <PnlCalendar
          rows={rows}
          unit={unit}
          month={month}
          home={rows[held >= 0 ? held : last].session}
          // A step swaps the cell under a resting pointer without a leave, so the hover ends here.
          onMonth={(next) => { setMonth(next); setHover(null); }}
          picked={day.session}
          onPick={(session) => pick(sessions.indexOf(session))}
          onHover={(session) => setHover(session == null ? null : sessions.indexOf(session))}
          closedBefore={closedBefore}
        />
      </div>

      <div className="pnlChartsSide">
        <section className="pnlDay" aria-live="polite" aria-label="Picked day">
          <p className="pnlDayHead"><strong>{formatSession(day.session)}</strong><strong className={tone(day.pnl)}>{money(day.pnl)}</strong></p>
          <p className="quiet">
            Account {day.ratio == null ? "—" : formatPercent(day.ratio, { signed: true })} · {benchmark} {day.benchmark == null ? "no close" : formatPercent(day.benchmark, { signed: true })}
          </p>
          {day.movers.length || remainder ? (
            <>
              <h4>What moved that day</h4>
              <ul className="pnlMovers">
                {day.movers.map((mover) => <li key={mover.ticker}><span>{mover.ticker}</span><span className={tone(mover.pnl)}>{money(mover.pnl)}</span></li>)}
                {restName ? <li key="remainder" className="is-rest"><span>{restName}</span><span className={tone(rest)}>{money(rest)}</span></li> : null}
              </ul>
            </>
          ) : null}
        </section>
      </div>

      <DayGrid rows={rows} benchmark={benchmark} picked={day.session} onPick={(session) => pick(sessions.indexOf(session))} initial={initial} closedBefore={closedBefore} />
    </div>
  );
}
