"use client";

import { nextSort, type Sort } from "@/lib/sort";

export type SortColumn = {
  key: string;
  label: string;
  numeric?: boolean;
  /** Hidden on narrow screens, where the opened row carries the column instead. */
  wide?: boolean;
  /** Names sort A first on the first click; figures sort largest first. */
  text?: boolean;
};

/** A column heading that sorts its table: the first click orders by it, the next reverses. */
export function SortHeader({ column, sort, onSort }: { column: SortColumn; sort: Sort; onSort: (sort: Sort) => void }) {
  const active = sort.key === column.key;
  return (
    <th
      scope="col"
      className={[column.numeric ? "num" : "", column.wide ? "is-wide" : ""].join(" ").trim() || undefined}
      aria-sort={active ? (sort.descending ? "descending" : "ascending") : undefined}
    >
      <button type="button" className="sortButton" onClick={() => onSort(nextSort(sort, column.key, column.text))}>
        {column.label}
        {active ? <span aria-hidden="true">{sort.descending ? " ↓" : " ↑"}</span> : null}
      </button>
    </th>
  );
}
