import { chartedHistory } from "@/lib/performance";
import type { AccountPerformance, Performance, StrategyPosition } from "@/lib/types";

/** What one holding made or lost on a session, in dollars. */
export type Mover = { ticker: string; pnl: number };

/** One session of an account: its dollar change, the benchmark's, and who moved it. */
export type DayRow = {
  session: string;
  pnl: number;
  /** The change against the previous close's equity. */
  ratio: number | null;
  benchmark: number | null;
  movers: Mover[];
  /** Account value at the session's close. */
  equity: number;
  /** Dollars made since the first charted close. */
  total: number;
};

/** One session of a holding: its close, that day's dollar change, and its total since entry. */
export type HoldingDay = { session: string; close: number; pnl: number; total: number; live?: boolean };

/** A holding's price on a session, as the short form the page is sent: session, price, and 1 when it is a live mark. */
export type HoldingClose = [session: string, close: number, live?: 1];

/** A holding's prices from entry to exit: the stored closes, then the exit fill or a live mark. */
export function holdingCloses(position: StrategyPosition): HoldingClose[] {
  // An API from before stored closes sends none; the page must still render during a mixed deploy.
  const closes = (position.closes ?? [])
    .filter((point) => point.session >= position.entry_date && (position.exit_date == null || point.session < position.exit_date))
    .map((point): HoldingClose => [point.session, point.close]);
  if (position.exit_date && position.exit_price != null) closes.push([position.exit_date, position.exit_price]);
  // A live mark from a session with no stored close yet becomes today's point.
  else if (position.mark_at && position.mark_close != null && position.mark_date && position.mark_date > (closes.at(-1)?.[0] ?? "")) {
    closes.push([position.mark_date, position.mark_close, 1]);
  }
  return closes;
}

const cents = (value: number) => Math.round(value * 100) / 100;

/** Each session's dollar change and total since entry for a number of shares, to the cent. */
export function valueDays(entry: number | null | undefined, quantity: number | null | undefined, closes: HoldingClose[]): HoldingDay[] {
  if (entry == null || !quantity) return [];
  let previous = entry;
  return closes.map(([session, close, live]) => {
    const day: HoldingDay = { session, close, pnl: cents(quantity * (close - previous)), total: cents(quantity * (close - entry)) };
    if (live) day.live = true;
    previous = close;
    return day;
  });
}

/** Each session from entry to exit, valued at the stored closes and the fill prices. */
export const holdingDays = (position: StrategyPosition): HoldingDay[] => valueDays(position.entry_price, position.quantity, holdingCloses(position));

/**
 * Each charted session's change in account equity beside the benchmark's, with the holdings
 * that made it, largest first. Movers cover strategy holdings that have stored closes.
 */
export function dailyRows(account: AccountPerformance, closes: Performance["benchmark_closes"], positions: StrategyPosition[] = []): DayRow[] {
  const history = chartedHistory(account);
  const closeOn = new Map(closes.map((close) => [close.session, close.close]));
  const moves = new Map<string, Mover[]>();
  for (const position of positions) {
    for (const day of holdingDays(position)) {
      moves.set(day.session, [...(moves.get(day.session) ?? []), { ticker: position.ticker, pnl: day.pnl }]);
    }
  }
  const base = Number(history[0]?.equity);
  return history.slice(1).map((point, index) => {
    const before = history[index];
    const equity = Number(point.equity);
    const previous = Number(before.equity);
    const close = closeOn.get(point.session);
    const previousClose = closeOn.get(before.session);
    return {
      session: point.session,
      pnl: cents(equity - previous),
      ratio: previous > 0 ? equity / previous - 1 : null,
      benchmark: close != null && previousClose ? close / previousClose - 1 : null,
      movers: (moves.get(point.session) ?? []).sort((left, right) => Math.abs(right.pnl) - Math.abs(left.pnl)),
      equity,
      total: cents(equity - base),
    };
  });
}

/** The name for a day's change the listed holdings leave: "Other" before the oldest listed exit, where a closed pick may be missing. */
export const restLabel = (session: string, remainder: string | undefined, since: string | null) =>
  remainder && since && session < since ? "Other" : remainder;

export const RANGES = { today: 1, "1w": 5, "2w": 10, "1m": 21, all: Infinity } as const;
export type Range = keyof typeof RANGES;

export const parseRange = (value: unknown): Range => (typeof value === "string" && value in RANGES ? value as Range : "all");

const SESSION = /^\d{4}-\d{2}-\d{2}$/;
export const parseSession = (value: unknown): string | null => (typeof value === "string" && SESSION.test(value) ? value : null);

/** The rows a filter keeps: From and To dates win over the quick range. */
export function filterDays<T extends { session: string }>(rows: T[], { range, from, to }: { range: Range; from: string | null; to: string | null }): T[] {
  if (from || to) return rows.filter((row) => (!from || row.session >= from) && (!to || row.session <= to));
  return rows.slice(-Math.min(rows.length, RANGES[range]));
}

const oneOf = <T extends string>(options: readonly T[]) => (value: unknown): T => (options.includes(value as T) ? value as T : options[0]);

export type Period = "day" | "week" | "month";
export type Unit = "usd" | "pct";
export const parsePeriod = oneOf<Period>(["day", "week", "month"]);
export const parseUnit = oneOf<Unit>(["usd", "pct"]);

/** What the Performance view opens on; each is a URL parameter. */
export type ViewOptions = { range: Range; from: string | null; to: string | null; period: Period; unit: Unit };

/** One line of the daily grid: a session, or a week or month of them. */
export type GridRow = {
  /** First and last session covered. */
  from: string;
  to: string;
  days: number;
  pnl: number;
  /** The account's compounded return, and the benchmark's over the sessions that have both. */
  ratio: number | null;
  benchmark: number | null;
  /** Account less benchmark over the sessions that have both, in points (a fraction). */
  versus: number | null;
  /** Account value and dollars since the start, at the last session. */
  equity: number;
  total: number;
};

const compound = (values: number[]) => values.reduce((growth, value) => growth * (1 + value), 1) - 1;

/** Sessions folded into one line: dollars add and returns compound. */
export function summarise(rows: DayRow[]): GridRow {
  const last = rows.at(-1)!;
  const returned = rows.filter((row) => row.ratio != null);
  const paired = returned.filter((row) => row.benchmark != null);
  const benchmark = paired.length ? compound(paired.map((row) => row.benchmark!)) : null;
  return {
    from: rows[0].session,
    to: last.session,
    days: rows.length,
    pnl: rows.reduce((sum, row) => sum + row.pnl, 0),
    ratio: returned.length ? compound(returned.map((row) => row.ratio!)) : null,
    benchmark,
    versus: benchmark == null ? null : compound(paired.map((row) => row.ratio!)) - benchmark,
    equity: last.equity,
    total: last.total,
  };
}

const utc = (session: string) => new Date(`${session}T00:00:00Z`);
const iso = (date: Date) => date.toISOString().slice(0, 10);

/** The Monday of a session's week. */
export function weekStart(session: string): string {
  const date = utc(session);
  date.setUTCDate(date.getUTCDate() - ((date.getUTCDay() + 6) % 7));
  return iso(date);
}

/** The grid's lines, oldest first: one per session, or per calendar week or month of sessions. */
export function groupRows(rows: DayRow[], period: Period): GridRow[] {
  if (period === "day") return rows.map((row) => summarise([row]));
  const groups = new Map<string, DayRow[]>();
  for (const row of rows) {
    const key = period === "week" ? weekStart(row.session) : row.session.slice(0, 7);
    groups.set(key, [...(groups.get(key) ?? []), row]);
  }
  return [...groups.values()].map(summarise);
}

/** The date after a session's. */
export function dayAfter(session: string): string {
  const date = utc(session);
  date.setUTCDate(date.getUTCDate() + 1);
  return iso(date);
}

/**
 * Where closed days stop: the last session, or `before` when it is later. `before` is today's
 * date in New York, so a weekday since the last session counts as closed once it is over, while
 * today, whose session may not be recorded yet, never does.
 */
const closedEnd = (last: string, before?: string | null) => (before && before > last ? before : last);

/**
 * Weekdays without a session, when the market was closed: those between the first and last of the
 * sessions (oldest first), and those after the last and before `before`.
 */
export function closedDays(sessions: string[], before?: string | null): string[] {
  if (!sessions.length) return [];
  const traded = new Set(sessions);
  const closed: string[] = [];
  const end = closedEnd(sessions.at(-1)!, before);
  for (const day = utc(sessions[0]); iso(day) < end; day.setUTCDate(day.getUTCDate() + 1)) {
    if (day.getUTCDay() % 6 && !traded.has(iso(day))) closed.push(iso(day));
  }
  return closed;
}

/** A weekday on the calendar: a session, a closed day inside the range shown, or a date outside it. */
export type CalendarDay = { session: string; row: DayRow | null; closed: boolean };
/** `summary` is null for a month that holds closed days after the last session and no session yet. */
export type CalendarMonth = { month: string; summary: GridRow | null; weeks: (CalendarDay | null)[][] };

/**
 * Each month the rows (oldest first) touch, newest first, as the Monday-to-Friday weeks that hold a
 * session or a closed day; a slot outside the month is null. Weekdays after the last session and
 * before `before` are closed too, as in closedDays.
 */
export function calendarMonths(rows: DayRow[], before?: string | null): CalendarMonth[] {
  if (!rows.length) return [];
  const bySession = new Map(rows.map((row) => [row.session, row]));
  const first = rows[0].session;
  const last = rows.at(-1)!.session;
  const end = closedEnd(last, before);
  const months: CalendarMonth[] = [];
  for (const cursor = utc(`${first.slice(0, 7)}-01`); iso(cursor) <= last || iso(cursor) < end; cursor.setUTCMonth(cursor.getUTCMonth() + 1)) {
    const month = iso(cursor).slice(0, 7);
    const sessions = rows.filter((row) => row.session.startsWith(month));
    // A whole month without a session is not drawn, unless it follows the last session and holds a closed day.
    if (!sessions.length && month <= last.slice(0, 7)) continue;
    const weeks = new Map<string, (CalendarDay | null)[]>();
    for (const day = new Date(cursor); iso(day).startsWith(month); day.setUTCDate(day.getUTCDate() + 1)) {
      const weekday = day.getUTCDay();
      if (!(weekday % 6)) continue;
      const session = iso(day);
      const week = weeks.get(weekStart(session)) ?? [null, null, null, null, null];
      const row = bySession.get(session) ?? null;
      week[weekday - 1] = { session, row, closed: !row && session > first && session < end };
      weeks.set(weekStart(session), week);
    }
    // A week wholly before the first session or after the last would be a row of empty boxes.
    const shown = [...weeks.values()].filter((week) => week.some((day) => day?.row || day?.closed));
    if (shown.length) months.unshift({ month, summary: sessions.length ? summarise(sessions) : null, weeks: shown });
  }
  return months;
}
