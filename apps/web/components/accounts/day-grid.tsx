"use client";

import { useState, type CSSProperties, type ReactNode } from "react";

import { calendarMonths, closedDays, groupRows, summarise, type CalendarMonth, type DayRow, type GridRow, type Period, type Unit } from "@/lib/daily";
import { formatMonth, formatSession, formatShortSession, formatUsd, plural } from "@/lib/format";
import { sortRows, type Sort, type SortValue } from "@/lib/sort";
import { replaceParams } from "@/lib/url";

import { money, percent, points, tone } from "@/components/accounts/figures";
import { TableScroll } from "@/components/ui/ledger";
import { SortHeader, type SortColumn } from "@/components/ui/sortable";
import { Switch } from "@/components/ui/switch";

const PERIODS: { value: Period; label: string }[] = [{ value: "day", label: "Day" }, { value: "week", label: "Week" }, { value: "month", label: "Month" }];
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"];

type Column = SortColumn & { value: (row: GridRow) => SortValue; cell: (row: GridRow) => ReactNode };

const toned = (value: number | null, text: (value: number) => string, by: (value: number) => string | undefined = (amount) => (amount < 0 ? "is-loss" : amount > 0 ? "is-gain" : undefined)) =>
  (value == null ? "—" : <span className={by(value)}>{text(value)}</span>);

/** "24 Nov 2026", "16 Nov to 20 Nov 2026" or "Nov 2026". A phone drops what a week's end already says: "16 to 20 Nov". */
function rowLabel(row: GridRow, period: Period): ReactNode {
  if (period === "month") return formatMonth(row.from);
  if (row.from === row.to) return formatSession(row.from);
  const [day, month] = formatShortSession(row.from).split(" ");
  const sameMonth = row.from.slice(0, 7) === row.to.slice(0, 7);
  // The spaces stay outside the spans, so the label reads the same with them shown or hidden.
  return <>{day} <span className={sameMonth ? "is-wide" : undefined}>{month}</span> to {formatShortSession(row.to)} <span className="is-wide">{row.to.slice(0, 4)}</span></>;
}

/**
 * Seven columns: what each line made, against the benchmark, and where that left the account. The charts draw the rest.
 * A phone keeps the first three and the gap: the picked day prints the benchmark's day, and the chart draws the total.
 */
function columns(benchmark: string, period: Period): Column[] {
  const name = PERIODS.find((option) => option.value === period)!.label;
  return [
    { key: "date", label: period === "day" ? "Date" : name, value: (row) => row.from, cell: () => null },
    { key: "pnl", label: `${name} P&L`, numeric: true, value: (row) => row.pnl, cell: (row) => toned(row.pnl, money, tone) },
    { key: "ratio", label: `${name} %`, numeric: true, value: (row) => row.ratio, cell: (row) => toned(row.ratio, percent) },
    { key: "benchmark", label: `${benchmark} %`, numeric: true, wide: true, value: (row) => row.benchmark, cell: (row) => (row.benchmark == null ? "—" : percent(row.benchmark)) },
    { key: "versus", label: `vs ${benchmark}`, numeric: true, value: (row) => row.versus, cell: (row) => toned(row.versus, points) },
    { key: "equity", label: "Account value", numeric: true, wide: true, value: (row) => row.equity, cell: (row) => formatUsd(row.equity.toFixed(2), { whole: true }) },
    { key: "total", label: "Total P&L", numeric: true, wide: true, value: (row) => row.total, cell: (row) => toned(row.total, money, tone) },
  ];
}

/** Every day, week or month as a sortable table with a totals line; a weekday without a session reads "Market closed". */
function GridTable({ rows, benchmark, period, picked, onPick, closedBefore }: { rows: DayRow[]; benchmark: string; period: Period; picked: string; onPick: (session: string) => void; closedBefore?: string | null }) {
  const [sort, setSort] = useState<Sort>({ key: "date", descending: true });
  const shown = columns(benchmark, period);
  const by = shown.find((column) => column.key === sort.key) ?? shown[0];
  const lines = sortRows(groupRows(rows, period), by.value, sort.descending);
  // Closed days have no figures, so they only take their place while the days are in date order.
  const closed = period === "day" && by.key === "date" ? closedDays(rows.map((row) => row.session), closedBefore) : [];
  const items: (GridRow | string)[] = closed.length ? sortRows<GridRow | string>([...lines, ...closed], (item) => (typeof item === "string" ? item : item.from), sort.descending) : lines;
  const totals = summarise(rows);
  const caption = `Account performance by ${period}`;
  const wide = shown.filter((column) => column.wide).length;
  const cells = (row: GridRow) => shown.slice(1).map((column) => <td key={column.key} className={column.wide ? "num is-wide" : "num"}>{column.cell(row)}</td>);
  return (
    <TableScroll label={caption}>
      <table className="ledgerTable dayTable">
        <caption className="srOnly">{caption}. Total P&amp;L counts from the account&apos;s first charted close.</caption>
        <thead>
          <tr>{shown.map((column) => <SortHeader key={column.key} column={column} sort={{ ...sort, key: by.key }} onSort={setSort} />)}</tr>
        </thead>
        <tbody>
          {items.map((item) => (typeof item === "string" ? (
            <tr key={item} className="is-closed">
              <th scope="row">{formatSession(item)}</th>
              {/* Two cells, so the row spans only the columns a phone keeps when the wide ones are hidden. */}
              <td colSpan={shown.length - 1 - wide}>Market closed</td>
              <td colSpan={wide} className="is-wide" />
            </tr>
          ) : (
            // The button in the first cell is the control; a click anywhere on the row reaches the same handler.
            <tr key={item.from} className={picked >= item.from && picked <= item.to ? "is-picked" : undefined} onClick={() => onPick(item.to)}>
              <th scope="row"><button type="button" aria-pressed={picked >= item.from && picked <= item.to}>{rowLabel(item, period)}</button></th>
              {cells(item)}
            </tr>
          )))}
        </tbody>
        <tfoot>
          <tr>
            <th scope="row">{plural(lines.length, period)}{period === "day" ? "" : `, ${plural(rows.length, "day")}`}</th>
            {cells(totals)}
          </tr>
        </tfoot>
      </table>
    </TableScroll>
  );
}

/**
 * One month of weekdays as a calendar: a cell a date with that day's P&L and return, tinted by
 * gain or loss, and each week's total at the end of its row. Arrows step through the months of
 * the days shown.
 */
export function PnlCalendar({ rows, unit, month, home, onMonth, picked, onPick, onHover, closedBefore }: {
  rows: DayRow[];
  unit: Unit;
  /** The month (YYYY-MM) the arrows last moved to, or null to show the month of `home`. */
  month: string | null;
  /** The picked session, whose month the calendar opens on. */
  home: string;
  onMonth: (month: string) => void;
  /** The session the charts' readout shows: the picked day, or the one under the pointer. */
  picked: string;
  onPick: (session: string) => void;
  onHover: (session: string | null) => void;
  closedBefore?: string | null;
}) {
  const usd = (row: { pnl: number }) => money(row.pnl);
  const pct = (row: { ratio: number | null }) => (row.ratio == null ? "—" : percent(row.ratio));
  const [main, other] = unit === "usd" ? [usd, pct] : [pct, usd];
  const measure = (row: DayRow) => Math.abs(unit === "usd" ? row.pnl : row.ratio ?? 0);
  const largest = Math.max(...rows.map(measure)) || 1;
  const figures = (row: { pnl: number; ratio: number | null }) => <><span className="calendarFigure">{main(row)}</span><span className="calendarOther">{other(row)}</span></>;

  // Newest first. A month stepped to that the days shown no longer hold falls back to the picked day's.
  const months = calendarMonths(rows, closedBefore);
  const find = (key: string | null) => months.findIndex((item) => item.month === key);
  const stepped = find(month);
  const at = stepped >= 0 ? stepped : Math.max(0, find(home.slice(0, 7)));
  const { month: key, summary, weeks } = months[at];
  const title = formatMonth(key, "long");
  const step = (label: string, to: CalendarMonth | undefined, arrow: string) => (
    // Kept focusable at either end, so the keyboard does not lose its place on the last step.
    <button type="button" aria-label={label} aria-disabled={!to} onClick={() => to && onMonth(to.month)}>{arrow}</button>
  );

  return (
    <div className="pnlCalendar">
      <div className="chartHead">
        <h3 aria-live="polite">
          {title}
          {summary ? <> <span className="calendarTotal"><span className={tone(summary.pnl)}>{main(summary)}</span> <span className="quiet">{other(summary)}</span></span></> : null}
        </h3>
        {months.length > 1 ? (
          <div className="chartSwitch calendarSteps" role="group" aria-label="Month shown">
            {step("Previous month", months[at + 1], "←")}
            {step("Next month", months[at - 1], "→")}
          </div>
        ) : null}
      </div>
      {/* Six columns fit a phone; the scroller only acts once an account's figures outgrow them. */}
      <TableScroll label={`${title} by day`}>
        <table className="calendarTable">
          <caption className="srOnly">Profit or loss by day, {title}</caption>
          <thead>
            <tr>
              {WEEKDAYS.map((weekday) => <th key={weekday} scope="col">{weekday}</th>)}
              <th scope="col" className="calendarWeek">Week</th>
            </tr>
          </thead>
          <tbody>
            {weeks.map((week, index) => {
              const sessions = week.flatMap((day) => (day?.row ? [day.row] : []));
              const total = sessions.length ? summarise(sessions) : null;
              return (
                <tr key={index}>
                  {week.map((day, slot) => {
                    if (!day) return <td key={slot} />;
                    const date = <span className="calendarDate">{Number(day.session.slice(8))}</span>;
                    if (!day.row) return <td key={slot} className={day.closed ? "is-closed" : "is-outside"}><span className="calendarCell">{date}{day.closed ? <span>Closed</span> : null}</span></td>;
                    // The tint deepens with the size of the day's move against the largest shown.
                    const tint = { "--tint": (0.08 + 0.32 * (measure(day.row) / largest)).toFixed(3) } as CSSProperties;
                    return (
                      <td key={slot}>
                        <button
                          type="button"
                          className={`calendarCell calendarDay ${tone(day.row.pnl) ?? ""}`}
                          style={tint}
                          aria-pressed={day.session === picked}
                          aria-label={`${formatSession(day.session)}: ${main(day.row)}, ${other(day.row)}`}
                          onClick={() => onPick(day.session)}
                          onPointerEnter={() => onHover(day.session)}
                          onPointerLeave={() => onHover(null)}
                        >
                          {date}
                          {figures(day.row)}
                        </button>
                      </td>
                    );
                  })}
                  <td className="calendarWeek">{total ? <span className={`calendarCell ${tone(total.pnl) ?? ""}`}>{figures(total)}</span> : null}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </TableScroll>
    </div>
  );
}

/**
 * Every day of the range shown, as a sortable table by day, week or month. Picking a line picks
 * that day in the charts' readout and on the calendar.
 */
export function DayGrid({ rows, benchmark, picked, onPick, initial, closedBefore }: {
  rows: DayRow[];
  benchmark: string;
  /** The session the charts' readout shows. */
  picked: string;
  onPick: (session: string) => void;
  initial?: { period: Period };
  /** Weekdays after the last row and before this date are closed days. */
  closedBefore?: string | null;
}) {
  const [period, setPeriod] = useState<Period>(initial?.period ?? "day");
  return (
    <div className="dayGrid">
      <div className="chartHead">
        <h3>Every day</h3>
        <Switch label="Period" value={period} options={PERIODS} onChange={(next) => { setPeriod(next); replaceParams({ period: next === "day" ? null : next }); }} />
      </div>
      <GridTable rows={rows} benchmark={benchmark} period={period} picked={picked} onPick={onPick} closedBefore={closedBefore} />
    </div>
  );
}
