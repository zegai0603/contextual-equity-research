import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, expect, test } from "vitest";

import { calendarMonths, closedDays, dailyRows, groupRows, parsePeriod, parseUnit, summarise, weekStart, type ViewOptions } from "@/lib/daily";
import { nextSort, sortRows } from "@/lib/sort";
import type { AccountPerformance } from "@/lib/types";
import { replaceParams } from "@/lib/url";

import { AccountViews } from "@/components/accounts/account-views";
import { PerformanceBoard } from "@/components/accounts/performance-board";

import { strategyPosition } from "./fixtures";

const point = (session: string, equity: string) => ({ session, equity });
// A week with Thursday 26 Nov 2026 closed, then two sessions across the month's end.
const account: AccountPerformance = {
  account: "strategy",
  latest: { session: "2026-12-01", equity: "103020.00", cash: "5000.00", captured_at: "2026-12-01T21:00:00Z" },
  previous_equity: "102000.00",
  history: [
    point("2026-11-20", "100000.00"),
    point("2026-11-23", "101000.00"),
    point("2026-11-24", "100500.00"),
    point("2026-11-25", "102000.00"),
    point("2026-11-27", "101490.00"),
    point("2026-11-30", "102000.00"),
    point("2026-12-01", "103020.00"),
  ],
};
// SPY has no close yet for the last session.
const closes = [["2026-11-20", 600], ["2026-11-23", 603], ["2026-11-24", 603], ["2026-11-25", 606.015], ["2026-11-27", 606.015], ["2026-11-30", 600]].map(([session, close]) => ({ session: String(session), close: Number(close) }));
const acme = strategyPosition({ entry_date: "2026-11-23", entry_price: 20, quantity: 100, closes: [{ session: "2026-11-23", close: 22 }, { session: "2026-11-24", close: 21 }, { session: "2026-11-25", close: 24 }] });
const beta = strategyPosition({ id: "b", ticker: "BETA", entry_date: "2026-11-24", entry_price: 10, quantity: 10, closes: [{ session: "2026-11-24", close: 9 }, { session: "2026-11-25", close: 8 }] });
const rows = dailyRows(account, closes, [acme, beta]);
const options: ViewOptions = { range: "all", from: null, to: null, period: "day", unit: "usd" };
const board = (initial: Partial<ViewOptions> = {}) => render(<PerformanceBoard rows={rows} benchmark="SPY" liveAt={null} trades={[]} remainder="Overlay and cash" initial={{ ...options, ...initial }} />);
const firstCells = (table: HTMLElement) => [...table.querySelectorAll("tbody tr")].map((row) => row.firstElementChild!.textContent);
const calendar = (month: string) => screen.getByRole("table", { name: `Profit or loss by day, ${month}` });
const step = (name: string) => within(screen.getByRole("group", { name: "Month shown" })).getByRole("button", { name });
const weekTotals = (table: HTMLElement) => [...table.querySelectorAll("td.calendarWeek")].map((cell) => cell.textContent);

beforeEach(() => window.history.replaceState(null, "", "/positions?account=strategy"));

test("each day carries the account's value and its dollars since the start", () => {
  expect(rows.map((row) => row.equity)).toEqual([101000, 100500, 102000, 101490, 102000, 103020]);
  expect(rows.map((row) => row.total)).toEqual([1000, 500, 2000, 1490, 2000, 3020]);
});

test("weeks and months add the dollars and compound the returns", () => {
  expect(weekStart("2026-11-27")).toBe("2026-11-23");
  expect(weekStart("2026-11-29")).toBe("2026-11-23");
  const weeks = groupRows(rows, "week");
  expect(weeks.map((week) => [week.from, week.to, week.days, week.pnl])).toEqual([["2026-11-23", "2026-11-27", 4, 1490], ["2026-11-30", "2026-12-01", 2, 1530]]);
  expect(weeks[0].ratio).toBeCloseTo(0.0149);
  // SPY's two +0.5% days compound, and the account is measured against it over the same sessions.
  expect(weeks[0].benchmark).toBeCloseTo(1.005 ** 2 - 1);
  expect(weeks[0].versus).toBeCloseTo(0.0149 - (1.005 ** 2 - 1));
  expect(weeks[0]).toMatchObject({ equity: 101490, total: 1490 });
  // The second week's SPY return covers only the session that has a close.
  expect(weeks[1].benchmark).toBeCloseTo(600 / 606.015 - 1);
  expect(weeks[1].versus).toBeCloseTo(102000 / 101490 - 600 / 606.015);

  const months = groupRows(rows, "month");
  expect(months.map((month) => [month.from, month.to, month.pnl])).toEqual([["2026-11-23", "2026-11-30", 2000], ["2026-12-01", "2026-12-01", 1020]]);
  expect(months[1]).toMatchObject({ benchmark: null, versus: null });
  expect(groupRows(rows, "day")).toHaveLength(6);

  const all = summarise(rows);
  expect(all).toMatchObject({ days: 6, pnl: 3020, equity: 103020, total: 3020 });
  expect(all.ratio).toBeCloseTo(0.0302);
});

test("a weekday with no session between two sessions is a closed day, and weekends are not", () => {
  expect(closedDays(rows.map((row) => row.session))).toEqual(["2026-11-26"]);
  expect(closedDays(["2026-11-27", "2026-11-30"])).toEqual([]);
  expect(closedDays([])).toEqual([]);
});

test("weekdays after the last session and before today are closed days too, and today is not", () => {
  const sessions = rows.map((row) => row.session);
  // The last session is Tuesday 1 Dec; on Friday the 4th, Wednesday and Thursday have passed without one.
  expect(closedDays(sessions, "2026-12-04")).toEqual(["2026-11-26", "2026-12-02", "2026-12-03"]);
  // On the last session's own day, the day after it or an earlier date, nothing is added.
  for (const today of ["2026-12-01", "2026-12-02", "2026-11-25", null]) expect(closedDays(sessions, today)).toEqual(["2026-11-26"]);
  // A weekend in between is never a closed day.
  expect(closedDays(sessions, "2026-12-08").slice(1)).toEqual(["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07"]);

  const [december] = calendarMonths(rows, "2026-12-04");
  expect(december.weeks).toHaveLength(1);
  expect(december.weeks[0].map((day) => day?.closed ?? null)).toEqual([null, false, true, true, false]);
  // A closed Monday seen on Tuesday gets its week, though no session has been recorded in it.
  const [next] = calendarMonths(rows, "2026-12-08");
  expect(next.weeks).toHaveLength(2);
  expect(next.weeks[1].map((day) => day?.closed)).toEqual([true, false, false, false, false]);
  // A closed day in a month with no session yet (New Year's Day, seen on the 4th) draws that month, without a figure.
  const year = rows.slice(0, 1).map((row) => ({ ...row, session: "2026-12-31" }));
  expect(closedDays(["2026-12-31"], "2027-01-04")).toEqual(["2027-01-01"]);
  const [january, december2026] = calendarMonths(year, "2027-01-04");
  expect([january.month, january.summary, december2026.month]).toEqual(["2027-01", null, "2026-12"]);
  expect(january.weeks).toEqual([[null, null, null, null, { session: "2027-01-01", row: null, closed: true }]]);
  // Without a closed weekday in it, the month after the last session is not drawn.
  expect(calendarMonths(year, "2027-01-01")).toHaveLength(1);
  expect(calendarMonths(rows.slice(0, 5), "2026-12-01").map((item) => item.month)).toEqual(["2026-11"]);
});

test("a closed day after the last session sits above it in the table and on the calendar, unless the days shown end before it", () => {
  render(<PerformanceBoard rows={rows} benchmark="SPY" liveAt={null} trades={[]} initial={options} today="2026-12-03" />);
  const table = () => screen.getByRole("table", { name: /^Account performance by day/ });
  expect(firstCells(table()).slice(0, 2)).toEqual(["2 Dec 2026", "1 Dec 2026"]);
  expect(within(table()).getByRole("rowheader", { name: "2 Dec 2026" }).closest("tr")).toHaveTextContent("2 Dec 2026Market closed");
  // A quick range still ends at the newest session, so the closed day stays above it.
  fireEvent.click(within(screen.getByRole("group", { name: "Days shown" })).getByRole("button", { name: "Last day" }));
  expect(firstCells(table())).toEqual(["2 Dec 2026", "1 Dec 2026"]);
  // A To date on or before the newest session ends the days shown before the closed day.
  fireEvent.click(within(screen.getByRole("group", { name: "Days shown" })).getByRole("button", { name: "Custom" }));
  fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-12-01" } });
  expect(firstCells(table())[0]).toBe("1 Dec 2026");
  fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-11-30" } });
  expect(firstCells(table()).slice(0, 2)).toEqual(["30 Nov 2026", "27 Nov 2026"]);
  // A To date that reaches the closed day keeps it, and a From date alone never drops it.
  fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-12-02" } });
  expect(firstCells(table())[0]).toBe("2 Dec 2026");
  fireEvent.change(screen.getByLabelText("To"), { target: { value: "" } });
  fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-11-30" } });
  expect(firstCells(table())).toEqual(["2 Dec 2026", "1 Dec 2026", "30 Nov 2026"]);

  // The calendar is on the newest day's month, with the closed Wednesday in its column.
  const closed = within(calendar("December 2026")).getByText("Closed").closest("td")!;
  expect(closed).toHaveTextContent("2Closed");
  expect(closed.cellIndex).toBe(2);
});

test("the calendar steps on to a month that so far holds only a closed day", () => {
  render(<PerformanceBoard rows={rows.slice(0, 5)} benchmark="SPY" liveAt={null} trades={[]} initial={options} today="2026-12-02" />);
  expect(calendar("November 2026")).toBeInTheDocument();
  fireEvent.click(step("Next month"));
  // No session yet, so the month has no total beside its name.
  expect(screen.getByRole("heading", { name: "December 2026" })).toBeInTheDocument();
  expect(within(calendar("December 2026")).getByText("Closed").closest("td")).toHaveTextContent("1Closed");
  expect(weekTotals(calendar("December 2026"))).toEqual([""]);
});

test("the calendar's months are laid out Monday to Friday, newest first, with closed days inside the range only", () => {
  const [december, november] = calendarMonths(rows);
  expect([december.month, november.month]).toEqual(["2026-12", "2026-11"]);
  expect(november.summary?.pnl).toBe(2000);
  // The three weeks of November before the first session are left out: the week of the 23rd, then Monday the 30th alone.
  expect(november.weeks).toHaveLength(2);
  const week = november.weeks[0];
  expect(week.map((day) => day?.session.slice(8))).toEqual(["23", "24", "25", "26", "27"]);
  expect(week.map((day) => day?.closed)).toEqual([false, false, false, true, false]);
  expect(week[3]?.row).toBeNull();
  expect(week[4]?.row?.pnl).toBe(-510);
  expect(november.weeks[1].map((day) => day?.session ?? null)).toEqual(["2026-11-30", null, null, null, null]);
  // After the last session nothing is known, so those days are neither sessions nor closed, and their weeks are left out.
  expect(december.weeks).toHaveLength(1);
  expect(december.weeks[0].slice(0, 3).map((day) => day?.session ?? null)).toEqual([null, "2026-12-01", "2026-12-02"]);
  expect(december.weeks[0][2]).toMatchObject({ row: null, closed: false });
  // A range that starts mid-week keeps the days before it as plain dates.
  expect(calendarMonths(rows.slice(1))[1].weeks[0][0]).toMatchObject({ session: "2026-11-23", row: null, closed: false });
  expect(calendarMonths([])).toEqual([]);
});

test("sorting keeps rows without a value last, and a new column starts largest first", () => {
  const items = [{ name: "b", value: 2 }, { name: "a", value: null }, { name: "c", value: 5 }];
  expect(sortRows(items, (item) => item.value, true).map((item) => item.name)).toEqual(["c", "b", "a"]);
  expect(sortRows(items, (item) => item.value, false).map((item) => item.name)).toEqual(["b", "c", "a"]);
  expect(sortRows(items, (item) => item.name, false).map((item) => item.name)).toEqual(["a", "b", "c"]);
  expect(nextSort({ key: "date", descending: true }, "date")).toEqual({ key: "date", descending: false });
  expect(nextSort({ key: "date", descending: true }, "pnl")).toEqual({ key: "pnl", descending: true });
  expect(nextSort({ key: "date", descending: true }, "ticker", true)).toEqual({ key: "ticker", descending: false });
});

test("view options come from the address and fall back to the default", () => {
  expect([parsePeriod("week"), parsePeriod("year"), parseUnit("pct"), parseUnit(["pct"])]).toEqual(["week", "day", "pct", "usd"]);
  replaceParams({ view: "holdings", range: null });
  expect(window.location.search).toBe("?account=strategy&view=holdings");
  replaceParams({ view: null, account: null });
  expect(window.location.search).toBe("");
});

test("the daily grid lists every day newest first with the closed day in place, sorts by a heading and totals the rows shown", () => {
  board();
  const table = screen.getByRole("table", { name: /^Account performance by day/ });
  expect(firstCells(table)).toEqual(["1 Dec 2026", "30 Nov 2026", "27 Nov 2026", "26 Nov 2026", "25 Nov 2026", "24 Nov 2026", "23 Nov 2026"]);
  expect(within(table).getByRole("columnheader", { name: "Date" })).toHaveAttribute("aria-sort", "descending");
  const closed = within(table).getByRole("rowheader", { name: "26 Nov 2026" }).closest("tr")!;
  expect(closed).toHaveTextContent("26 Nov 2026Market closed");
  expect(within(closed).queryByRole("button")).not.toBeInTheDocument();
  // Seven columns: the charts draw the fall below the high, and the picked day lists every mover.
  expect(within(table).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual(["Date ↓", "Day P&L", "Day %", "SPY %", "vs SPY", "Account value", "Total P&L"]);
  // A phone keeps four of them, in every row, the closed day's and the totals line.
  const kept = (row: Element) => [...row.children].filter((cell) => !cell.classList.contains("is-wide"));
  expect(kept(table.querySelector("thead tr")!).map((cell) => cell.textContent)).toEqual(["Date ↓", "Day P&L", "Day %", "vs SPY"]);
  expect(kept(within(table).getByRole("button", { name: "25 Nov 2026" }).closest("tr")!).map((cell) => cell.textContent)).toEqual(["25 Nov 2026", "+$1,500", "+1.49%", "+0.99 pts"]);
  expect(kept(table.querySelector("tfoot tr")!)).toHaveLength(4);
  expect(kept(closed).reduce((columns, cell) => columns + ((cell as HTMLTableCellElement).colSpan || 1), 0)).toBe(4);
  expect([...closed.children].reduce((columns, cell) => columns + (cell as HTMLTableCellElement).colSpan, 0)).toBe(7);
  expect(within(table).getByRole("button", { name: "25 Nov 2026" }).closest("tr")).toHaveTextContent(/^25 Nov 2026\+\$1,500\+1\.49%\+0\.50%\+0\.99 pts\$102,000\+\$2,000$/);
  expect(within(table).getByRole("button", { name: "27 Nov 2026" }).closest("tr")).toHaveTextContent(/−0\.50%0\.00%−0\.50 pts\$101,490\+\$1,490$/);
  expect(within(table).getByRole("rowheader", { name: "6 days" }).closest("tr")).toHaveTextContent(/^6 days\+\$3,020\+3\.02%.*\$103,020\+\$3,020$/);

  // Sorted by a figure, the closed day has nothing to sort by and leaves the table.
  fireEvent.click(within(table).getByRole("button", { name: "Day P&L" }));
  expect(firstCells(table)).toEqual(["25 Nov 2026", "1 Dec 2026", "23 Nov 2026", "30 Nov 2026", "24 Nov 2026", "27 Nov 2026"]);
  expect(within(table).getByRole("columnheader", { name: "Day P&L" })).toHaveAttribute("aria-sort", "descending");
  expect(within(table).getByRole("columnheader", { name: "Date" })).not.toHaveAttribute("aria-sort");
  fireEvent.click(within(table).getByRole("button", { name: "Day P&L" }));
  expect(firstCells(table)[0]).toBe("27 Nov 2026");
  expect(within(table).getByRole("columnheader", { name: "Day P&L" })).toHaveAttribute("aria-sort", "ascending");
  // Oldest first by date puts the closed day back between its neighbours.
  fireEvent.click(within(table).getByRole("button", { name: "Date" }));
  fireEvent.click(within(table).getByRole("button", { name: "Date" }));
  expect(firstCells(table).slice(2, 5)).toEqual(["25 Nov 2026", "26 Nov 2026", "27 Nov 2026"]);
});

test("picking a row picks that day in the readout, and weeks and months regroup the same rows", () => {
  board();
  const picked = screen.getByRole("region", { name: "Picked day" });
  expect(picked).toHaveTextContent("1 Dec 2026+$1,020");
  fireEvent.click(screen.getByRole("button", { name: "24 Nov 2026" }));
  expect(picked).toHaveTextContent("24 Nov 2026−$500");
  expect(within(picked).getAllByRole("listitem").map((item) => item.textContent)).toEqual(["ACME−$100", "BETA−$10", "Overlay and cash−$390"]);
  expect(screen.getByRole("button", { name: "24 Nov 2026" })).toHaveAttribute("aria-pressed", "true");

  fireEvent.click(within(screen.getByRole("group", { name: "Period" })).getByRole("button", { name: "Week" }));
  const weeks = screen.getByRole("table", { name: /^Account performance by week/ });
  expect(firstCells(weeks)).toEqual(["30 Nov to 1 Dec 2026", "23 Nov to 27 Nov 2026"]);
  // A phone drops the year, and the first month when the week ends in the same one: "30 Nov to 1 Dec", "23 to 27 Nov".
  expect([...weeks.querySelectorAll("tbody th button")].map((button) => [...button.querySelectorAll(".is-wide")].map((part) => part.textContent))).toEqual([["2026"], ["Nov", "2026"]]);
  expect(within(weeks).getByRole("columnheader", { name: "Week P&L" })).toBeInTheDocument();
  // The week holding the picked day is the pressed one; picking a week picks its last session.
  expect(within(weeks).getByRole("button", { name: "23 Nov to 27 Nov 2026" })).toHaveAttribute("aria-pressed", "true");
  expect(within(weeks).getByRole("rowheader", { name: "2 weeks, 6 days" })).toBeInTheDocument();
  expect(window.location.search).toContain("period=week");
  fireEvent.click(within(weeks).getByRole("button", { name: "30 Nov to 1 Dec 2026" }));
  expect(picked).toHaveTextContent("1 Dec 2026+$1,020");

  fireEvent.click(within(screen.getByRole("group", { name: "Period" })).getByRole("button", { name: "Month" }));
  expect(firstCells(screen.getByRole("table", { name: /^Account performance by month/ }))).toEqual(["Dec 2026", "Nov 2026"]);
  fireEvent.click(within(screen.getByRole("group", { name: "Period" })).getByRole("button", { name: "Day" }));
  expect(window.location.search).not.toContain("period");
});

test("the calendar opens on the picked day's month, steps between months and totals each week", () => {
  board();
  const picked = screen.getByRole("region", { name: "Picked day" });
  // The newest day's month, its total beside its name, and nothing newer to step to.
  expect(screen.getByRole("heading", { name: "December 2026 +$1,020 +1.00%" })).toBeInTheDocument();
  expect(within(calendar("December 2026")).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual(["Mon", "Tue", "Wed", "Thu", "Fri", "Week"]);
  expect(within(calendar("December 2026")).getByRole("button", { name: "1 Dec 2026: +$1,020, +1.00%" })).toHaveAttribute("aria-pressed", "true");
  expect(step("Next month")).toHaveAttribute("aria-disabled", "true");
  expect(step("Previous month")).toHaveAttribute("aria-disabled", "false");

  // The arrows move the month and leave the picked day alone; at the first month the arrow does nothing.
  fireEvent.click(step("Previous month"));
  expect(screen.getByRole("heading", { name: "November 2026 +$2,000 +2.00%" })).toBeInTheDocument();
  expect(step("Previous month")).toHaveAttribute("aria-disabled", "true");
  expect(step("Next month")).toHaveAttribute("aria-disabled", "false");
  fireEvent.click(step("Previous month"));
  const november = calendar("November 2026");
  expect(picked).toHaveTextContent("1 Dec 2026+$1,020");
  expect(within(november).queryByRole("button", { pressed: true })).not.toBeInTheDocument();

  // A closed weekday keeps its column, and a row ends in the total of its days: dollars add, returns compound.
  const closed = within(november).getByText("Closed").closest("td")!;
  expect(closed).toHaveTextContent("26Closed");
  expect(closed.cellIndex).toBe(3);
  expect(weekTotals(november)).toEqual(["+$1,490+1.49%", "+$510+0.50%"]);
  expect(november.querySelector("td.calendarWeek .is-gain")).toHaveTextContent("+$1,490");

  // A larger move is tinted more deeply, and the cell says both measures with their signs.
  const best = within(november).getByRole("button", { name: "25 Nov 2026: +$1,500, +1.49%" });
  const small = within(november).getByRole("button", { name: "24 Nov 2026: −$500, −0.50%" });
  expect(best).toHaveClass("is-gain");
  expect(small).toHaveClass("is-loss");
  expect(Number(best.style.getPropertyValue("--tint"))).toBeGreaterThan(Number(small.style.getPropertyValue("--tint")));
  expect(best.style.getPropertyValue("--tint")).toBe("0.400");

  // The pointer over a cell shows that day until it leaves; a click picks it.
  fireEvent.pointerEnter(best);
  expect(picked).toHaveTextContent("25 Nov 2026+$1,500");
  fireEvent.pointerLeave(best);
  expect(picked).toHaveTextContent("1 Dec 2026+$1,020");
  fireEvent.click(small);
  expect(picked).toHaveTextContent("24 Nov 2026−$500");
  expect(small).toHaveAttribute("aria-pressed", "true");
  // A step while the pointer rests on a cell ends that hover with the month it was in.
  fireEvent.pointerEnter(best);
  fireEvent.click(step("Next month"));
  expect(picked).toHaveTextContent("24 Nov 2026−$500");
});

test("a day picked on the chart or in the table moves the calendar to its month, and the pointer over the chart does not", () => {
  board();
  const picked = screen.getByRole("region", { name: "Picked day" });
  const chart = screen.getByRole("slider", { name: "Total profit by day" });
  // The pointer at the chart's left edge reads the first day; the calendar keeps its month.
  fireEvent.pointerMove(chart, { clientX: 0 });
  expect(picked).toHaveTextContent("23 Nov 2026+$1,000");
  expect(calendar("December 2026")).toBeInTheDocument();
  fireEvent.pointerLeave(chart);
  expect(picked).toHaveTextContent("1 Dec 2026+$1,020");

  // One day back on the chart is the last session of November.
  fireEvent.keyDown(chart, { key: "ArrowLeft" });
  expect(within(calendar("November 2026")).getByRole("button", { name: /^30 Nov 2026: / })).toHaveAttribute("aria-pressed", "true");
  // A month stepped to stays until a day is picked elsewhere.
  fireEvent.click(step("Next month"));
  expect(calendar("December 2026")).toBeInTheDocument();
  fireEvent.click(within(screen.getByRole("table", { name: /^Account performance by day/ })).getByRole("button", { name: "24 Nov 2026" }));
  expect(within(calendar("November 2026")).getByRole("button", { name: /^24 Nov 2026: / })).toHaveAttribute("aria-pressed", "true");
});

test("one switch sets dollars or percent for the charts and the calendar", () => {
  board();
  expect(screen.queryByRole("group", { name: "Layout" })).not.toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Unit" })).not.toBeInTheDocument();
  fireEvent.click(step("Previous month"));
  fireEvent.click(within(screen.getByRole("group", { name: "Measure" })).getByRole("button", { name: "Percent" }));
  // The percent leads and the dollars follow, in the month's name, each day and each week.
  expect(screen.getByRole("heading", { name: "November 2026 +2.00% +$2,000" })).toBeInTheDocument();
  expect(within(calendar("November 2026")).getByRole("button", { name: "25 Nov 2026: +1.49%, +$1,500" })).toHaveTextContent("25+1.49%+$1,500");
  expect(weekTotals(calendar("November 2026"))).toEqual(["+1.49%+$1,490", "+0.50%+$510"]);
  expect(screen.getByRole("slider", { name: "Return by day" })).toBeInTheDocument();
  expect(window.location.search).toBe("?account=strategy&unit=pct");
});

test("days within one month show no month arrows, and a day without a return reads as a dash in percent", () => {
  render(<PerformanceBoard rows={[{ ...rows[5], ratio: null }]} benchmark="SPY" liveAt={null} trades={[]} initial={{ ...options, unit: "pct" }} />);
  expect(screen.queryByRole("group", { name: "Month shown" })).not.toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "December 2026 — +$1,020" })).toBeInTheDocument();
  expect(within(calendar("December 2026")).getByRole("button", { name: "1 Dec 2026: —, +$1,020" })).toHaveClass("is-gain");
});

test("ranges and dates filter on the page, keep the picked day and write themselves to the address", () => {
  board({ range: "1w" });
  const ranges = screen.getByRole("group", { name: "Days shown" });
  expect(within(ranges).getByRole("button", { name: "1W" })).toHaveAttribute("aria-pressed", "true");
  const days = () => screen.getByRole("table", { name: /^Account performance by day/ }).querySelector("tfoot th")!.textContent;
  expect(days()).toBe("5 days");
  fireEvent.click(screen.getByRole("button", { name: "25 Nov 2026" }));

  fireEvent.click(within(ranges).getByRole("button", { name: "All" }));
  expect(days()).toBe("6 days");
  expect(window.location.search).toBe("?account=strategy");
  expect(screen.getByRole("region", { name: "Picked day" })).toHaveTextContent("25 Nov 2026+$1,500");
  // The result for the days shown is printed once, in the chart's key, where a screen reader can reach it.
  expect(screen.queryByText(/over \d+ days/)).not.toBeInTheDocument();
  expect(screen.getByText("Account +$3,020").closest("[aria-hidden]")).toBeNull();
  // Four facts the rest of the view does not print, and nothing annualised: the total and the gap to SPY are the key's and the table's.
  const facts = screen.getByText("Largest fall").closest("dl")!;
  expect([...facts.querySelectorAll("dt")].map((label) => label.textContent)).toEqual(["Days up", "Best day", "Worst day", "Largest fall"]);
  expect(within(facts).getByText("Days up").closest("div")).toHaveTextContent("Days up4 of 6SPY up 2 of 5");
  expect(within(facts).getByText("Largest fall").closest("div")).toHaveTextContent("Largest fall−0.50%below its high, 27 Nov 2026");
  expect(facts).not.toHaveTextContent(/Sharpe|annual/i);
  // The strip under the chart is only named: its worst figure and date are the Largest fall tile's.
  expect(screen.getByRole("heading", { name: "Below its high" })).toBeInTheDocument();

  // The dates sit behind Custom: put away under a quick range, shown once it is chosen.
  expect(screen.queryByLabelText("From")).not.toBeInTheDocument();
  fireEvent.click(within(ranges).getByRole("button", { name: "Custom" }));
  fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-11-27" } });
  expect(days()).toBe("3 days");
  expect(window.location.search).toBe("?account=strategy&from=2026-11-27");
  // Dates win over the quick ranges, so Custom is the one pressed.
  expect(within(ranges).getAllByRole("button", { pressed: true }).map((button) => button.textContent)).toEqual(["Custom"]);
  fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-11-26" } });
  expect(screen.getByText("No trading day falls in that range.")).toBeInTheDocument();
  // A quick range clears the dates and puts them away.
  fireEvent.click(within(ranges).getByRole("button", { name: "Last day" }));
  expect(window.location.search).toBe("?account=strategy&range=today");
  expect(screen.queryByLabelText("From")).not.toBeInTheDocument();
  // One day is its own best, worst and days up, so it has no facts strip.
  expect(days()).toBe("1 day");
  expect(screen.queryByText("Largest fall")).not.toBeInTheDocument();
  expect(screen.queryByText("Best day")).not.toBeInTheDocument();
  // Custom again starts from every day with both dates empty.
  fireEvent.click(within(ranges).getByRole("button", { name: "Custom" }));
  expect(screen.getByLabelText("From")).toHaveValue("");
  expect(screen.getByLabelText("To")).toHaveValue("");
  expect(days()).toBe("6 days");
  expect(window.location.search).toBe("?account=strategy");
});

test("a date in the address opens the dates under Custom, and they stay while one is cleared", () => {
  board({ to: "2026-11-25" });
  const ranges = screen.getByRole("group", { name: "Days shown" });
  expect(within(ranges).getAllByRole("button", { pressed: true }).map((button) => button.textContent)).toEqual(["Custom"]);
  expect(screen.getByLabelText("To")).toHaveValue("2026-11-25");
  expect(screen.getByRole("table", { name: /^Account performance by day/ }).querySelector("tfoot th")).toHaveTextContent("3 days");
  fireEvent.change(screen.getByLabelText("To"), { target: { value: "" } });
  expect(screen.getByLabelText("To")).toHaveValue("");
  expect(within(ranges).getByRole("button", { name: "Custom" })).toHaveAttribute("aria-pressed", "true");
  // Pressing Custom again keeps a date already typed.
  fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-11-30" } });
  fireEvent.click(within(ranges).getByRole("button", { name: "Custom" }));
  expect(screen.getByLabelText("From")).toHaveValue("2026-11-30");
  expect(window.location.search).toBe("?account=strategy&from=2026-11-30");
});

test("an account's views are all in the page, and the switch shows one and writes the address", () => {
  const each = [{ view: "performance" as const, label: "Performance", content: <p>Charts</p> }, { view: "halves" as const, label: "By half", content: <p>Halves</p> }, { view: "holdings" as const, label: "Holdings", content: <p>Positions</p> }];
  render(<AccountViews account="strategy" accounts={["strategy", "research"]} initialView="performance" views={each} />);
  expect(screen.getByText("Charts")).toBeVisible();
  // The other view is drawn when it is first shown, then kept.
  expect(screen.queryByText("Positions")).not.toBeInTheDocument();
  const views = screen.getByRole("navigation", { name: "View" });
  expect(within(views).getByRole("link", { name: "Holdings" })).toHaveAttribute("href", "/positions?account=strategy&view=holdings");

  fireEvent.click(within(views).getByRole("link", { name: "Holdings" }));
  expect(screen.getByText("Positions")).toBeVisible();
  expect(screen.getByText("Charts")).not.toBeVisible();
  expect(within(views).getByRole("link", { name: "Holdings" })).toHaveAttribute("aria-current", "page");
  expect(within(views).getByRole("link", { name: "Performance" })).not.toHaveAttribute("aria-current");
  expect(window.location.search).toBe("?account=strategy&view=holdings");
  // The other account's link keeps the view that is showing.
  expect(screen.getByRole("link", { name: "Research account" })).toHaveAttribute("href", "/positions?account=research&view=holdings");

  fireEvent.click(within(views).getByRole("link", { name: "By half" }));
  expect(screen.getByText("Halves")).toBeVisible();
  expect(screen.getByText("Positions")).not.toBeVisible();
  expect(window.location.search).toBe("?account=strategy&view=halves");

  fireEvent.click(within(views).getByRole("link", { name: "Performance" }));
  expect(screen.getByText("Charts")).toBeVisible();
  expect(window.location.search).toBe("?account=strategy");
});
