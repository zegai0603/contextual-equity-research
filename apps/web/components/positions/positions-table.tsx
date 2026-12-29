"use client";

import { useState, type ReactNode } from "react";

import { formatPercent, formatPrice, plural } from "@/lib/format";
import { exitDistance, exitText, formatShares, formatWhole, marketValue, type OpenPosition, type openTotals } from "@/lib/positions";
import { sortRows, type Sort, type SortValue } from "@/lib/sort";

import { Amount, Ratio } from "@/components/ui/amount";
import { ExpandableRow } from "@/components/ui/expandable-row";
import { SortHeader, type SortColumn } from "@/components/ui/sortable";

/**
 * An open position as the table needs it: the shared columns without the account's own records,
 * which stay on the server, so a row costs the page a few hundred bytes.
 */
export type PositionLine = Omit<OpenPosition, "research" | "strategy" | "overlay"> & {
  /** The overlay's fund, which has no stop or exit date. */
  fund: boolean;
  /** On the old strategy account: listed, but its money is not in the account shown. */
  old: boolean;
  /** The change on its latest session; null where the API gives no earlier close. */
  day: { amount: number; ratio: number | null } | null;
  /** Its share of its account's value; null without that account's equity. */
  weight: number | null;
  /** Marked on an earlier session than the table's newest mark, so the row says when. */
  staleMark: boolean;
  /** Why a flagged position needs attention. */
  flag: string | null;
};

export type PositionTotals = ReturnType<typeof openTotals> & { count: number; equity: number | null };

const COLUMNS: (SortColumn & { value: (line: PositionLine) => SortValue })[] = [
  { key: "ticker", label: "Ticker", text: true, value: (line) => line.ticker },
  { key: "account", label: "Account", wide: true, text: true, value: (line) => line.accountLabel },
  { key: "shares", label: "Shares", numeric: true, wide: true, value: (line) => line.shares },
  { key: "entry", label: "Entry", numeric: true, wide: true, value: (line) => line.entry },
  { key: "mark", label: "Mark", numeric: true, wide: true, value: (line) => line.mark },
  { key: "day", label: "Day change", numeric: true, value: (line) => line.day?.amount },
  { key: "value", label: "Market value", numeric: true, wide: true, value: marketValue },
  { key: "weight", label: "Weight", numeric: true, wide: true, value: (line) => line.weight },
  { key: "pnl", label: "Open P&L", numeric: true, value: (line) => (line.pnl == null ? null : Number(line.pnl)) },
  // Sorted by how far the mark is from the exit.
  { key: "exit", label: "Exit", wide: true, value: exitDistance },
];

function PositionRow({ line, detail }: { line: PositionLine; detail: ReactNode }) {
  const exit = line.fund ? { title: "No stop or exit date", note: null } : exitText(line);
  const value = marketValue(line);
  // The fund's mark note is its value, which has its own column here.
  const markNote = line.fund ? null : line.markNote;
  const shadow = line.exit && !line.exit.resting ? "simulated, shadow mode" : null;
  return (
    <ExpandableRow
      name={line.ticker}
      // A phone has no exit column, so the price the position leaves at sits under its ticker. A flagged
      // row says so in words there, since its colour cannot be the only cue; the opened row gives the reason.
      note={line.flag ? "needs attention" : line.fund ? "no stop" : exit.title.toLowerCase()}
      columns={COLUMNS.length}
      className={line.flagged ? "is-flagged" : undefined}
      cells={[
        { wide: true, content: <span key="account">{line.accountLabel}<small>{line.accountNote}</small>{line.old ? <small>Old account, running off</small> : null}</span> },
        { wide: true, numeric: true, content: <span key="shares">{formatShares(line.shares)}</span> },
        { wide: true, numeric: true, content: <span key="entry">{formatPrice(line.entry)}</span> },
        { wide: true, numeric: true, content: <span key="mark">{formatPrice(line.mark)}{line.staleMark && markNote ? <small>{markNote}</small> : null}</span> },
        { numeric: true, content: <span key="day">{line.day ? <><Amount value={line.day.amount.toFixed(2)} /><small className="pctChip"><Ratio value={line.day.ratio} /></small></> : "—"}</span> },
        { wide: true, numeric: true, content: <span key="value">{value == null ? "—" : formatWhole(value)}</span> },
        { wide: true, numeric: true, content: <span key="weight">{formatPercent(line.weight)}</span> },
        { numeric: true, content: <span key="pnl">{line.pnl == null ? "—" : <Amount value={line.pnl} />}<small className="pctChip"><Ratio value={line.pnlRatio} /></small></span> },
        { wide: true, content: <span key="exit" className="exitCell">
          <span>
            {exit.title}
            {shadow ? <small>{shadow}</small> : null}
          </span>
          <small>{[exit.note, line.timeNote].filter(Boolean).join(" · ")}</small>
          {line.flag ? <small className="is-alertText">{line.flag}</small> : null}
        </span> },
      ]}
      detail={(
        <>
          {/* The columns a phone hides, so nothing is lost there: the exit as the table words it, then the rest. */}
          <p className="narrowOnly">
            {[exit.title, exit.note, shadow, line.timeNote].filter(Boolean).join(" · ")}
            {line.flag ? <span className="is-alertText"> · {line.flag}</span> : null}
          </p>
          <p className="narrowOnly">
            {line.accountLabel}, {line.accountNote.toLowerCase()} · {formatShares(line.shares)} sh · entry {formatPrice(line.entry)} · mark {formatPrice(line.mark)}
            {value == null ? "" : ` · value ${formatWhole(value)}${line.weight == null ? "" : `, ${formatPercent(line.weight)} of the account`}`}
          </p>
          {/* When this row was marked: the section's note gives only the newest for the table. */}
          {markNote ? <p className="markLine">Mark: {markNote}.</p> : null}
          {detail}
        </>
      )}
    />
  );
}

/**
 * Open positions as a brokerage table, largest share of the account first; a heading sorts by
 * its column. The totals line puts cost under Entry, then the day's change, value, weight and
 * open P&L, each over the rows that have one. Each row's opened detail arrives ready-made.
 * A phone keeps the ticker with its exit price beneath, the day's change and open P&L.
 */
export function PositionsTable({ caption, lines, details, totals }: {
  caption: string;
  lines: PositionLine[];
  details: Record<string, ReactNode>;
  /** Left out for a table whose money is not in the account shown. */
  totals?: PositionTotals;
}) {
  const [sort, setSort] = useState<Sort>({ key: "weight", descending: true });
  const by = COLUMNS.find((column) => column.key === sort.key)!;
  return (
    <table className="ledgerTable holdingsTable">
      <caption className="srOnly">{caption}</caption>
      <thead>
        <tr>{COLUMNS.map((column) => <SortHeader key={column.key} column={column} sort={sort} onSort={setSort} />)}</tr>
      </thead>
      <tbody>
        {sortRows(lines, by.value, sort.descending).map((line) => <PositionRow key={line.key} line={line} detail={details[line.key]} />)}
      </tbody>
      {totals ? (
        <tfoot>
          <tr>
            {/* A phone's line opens on the count, which names it there, then the day and open P&L totals. */}
            <th scope="row" className="is-wide">Total</th>
            <td>{plural(totals.count, "position")}</td>
            <td className="is-wide" />
            <td className="num is-wide">{formatWhole(totals.cost)}<small>at cost</small></td>
            <td className="is-wide" />
            <td className="num">
              {totals.dayCount ? <><Amount value={totals.day.toFixed(2)} /><small className="pctChip"><Ratio value={totals.dayBase > 0 ? totals.day / totals.dayBase : null} /></small></> : "—"}
              {totals.dayCount && totals.dayCount < totals.count ? <small>{totals.dayCount} of {plural(totals.count, "position")}</small> : null}
            </td>
            <td className="num is-wide">{formatWhole(totals.value)}</td>
            <td className="num is-wide">{formatPercent(totals.equity ? totals.value / totals.equity : null)}</td>
            <td className="num"><Amount value={totals.pnl.toFixed(2)} /><small className="pctChip"><Ratio value={totals.cost > 0 ? totals.pnl / totals.cost : null} /></small></td>
            <td className="is-wide" />
          </tr>
        </tfoot>
      ) : null}
    </table>
  );
}
