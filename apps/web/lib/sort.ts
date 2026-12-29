/** The column a table is ordered by, and which way. */
export type Sort = { key: string; descending: boolean };
export type SortValue = number | string | null | undefined;

/** A copy of the rows ordered by one column. Rows with no value stay last in either direction. */
export function sortRows<T>(rows: T[], value: (row: T) => SortValue, descending: boolean): T[] {
  return [...rows].sort((left, right) => {
    const [a, b] = [value(left), value(right)];
    if (a == null || b == null) return a == null ? (b == null ? 0 : 1) : -1;
    const order = typeof a === "number" && typeof b === "number" ? a - b : String(a).localeCompare(String(b));
    return descending ? -order : order;
  });
}

/** A header click: the sorted column reverses; a new one starts with its largest (or, for names, A) first. */
export const nextSort = (sort: Sort, key: string, text = false): Sort =>
  (sort.key === key ? { key, descending: !sort.descending } : { key, descending: !text });
