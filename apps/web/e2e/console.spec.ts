import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { readdirSync } from "node:fs";
import path from "node:path";

const executionId = "44444444-4444-4444-8444-444444444444";

const routeParameters: Record<string, string> = {};

function discoverWorkbenchRoutes(directory = path.resolve(process.cwd(), "app")): string[] {
  const routes: string[] = [];
  const visit = (current: string) => {
    const entries = readdirSync(current, { withFileTypes: true });
    if (entries.some((entry) => entry.isFile() && entry.name === "page.tsx")) {
      const relative = path.relative(directory, current);
      const segments = relative.split(path.sep).filter((segment) => segment && !/^\(.*\)$/.test(segment));
      routes.push(`/${segments.map((segment) => {
        const parameter = segment.match(/^\[([^\]]+)\]$/)?.[1];
        if (!parameter) return segment;
        const fixture = routeParameters[parameter];
        if (!fixture) throw new Error(`No browser fixture for dynamic route parameter ${parameter}`);
        return fixture;
      }).join("/")}`.replace(/\/$/, "") || "/");
    }
    for (const entry of entries) if (entry.isDirectory()) visit(path.join(current, entry.name));
  };
  visit(directory);
  return routes.sort();
}

const allWorkbenchRoutes = discoverWorkbenchRoutes();
// The account page's other views open from the address, so the accessibility pass covers them too.
const accountPageStates = [["/positions?view=holdings", ".holdingsTable"], ["/positions?view=halves", ".halvesTable"]];

async function gotoSettledRoute(page: Page, route: string) {
  await expect(async () => {
    await page.goto(route, { waitUntil: "domcontentloaded" });
    await expect(page).toHaveURL(new RegExp(`${route.replaceAll("/", "\\/")}$`));
    await expect(page.getByRole("main").locator(".leadSentence")).toHaveCount(1);
  }).toPass({ timeout: 10_000 });
}

test("the console has four destinations and keeps the old paper address", async ({ page }) => {
  expect(allWorkbenchRoutes).toEqual(["/", "/positions", "/strategies", "/system"]);
  const nav = page.getByRole("navigation", { name: "Primary", exact: true });
  await page.goto("/");
  await expect(nav.getByRole("link")).toHaveText(["Accounts", "Performance", "Strategies", "System"]);
  await expect(nav.getByRole("link", { name: "Accounts" })).toHaveAttribute("aria-current", "page");
  await page.goto("/execution");
  await expect(page).toHaveURL(/\/positions$/);
});

test("the home page answers for both accounts, then shows each account and recent activity read-only", async ({ page }) => {
  const mutationRequests: string[] = [];
  page.on("request", (request) => {
    if (!["GET", "HEAD", "OPTIONS"].includes(request.method())) mutationRequests.push(`${request.method()} ${request.url()}`);
  });
  await page.goto("/");
  await expect(page.locator(".leadSentence")).toHaveText("The research account is worth $101,389, up 1.39% since the 10 Jun 2026 close, against SPY up 2.10%. The strategy account is worth $99,854, down 0.15% since the 30 Jun 2026 close, against SPY up 1.43%. No path has reached its 40-lot gate yet; Drift long is closest with 14.");
  const status = page.getByLabel("Trading status");
  await expect(status.getByText("Stopped", { exact: true })).toBeVisible();
  await expect(status.getByText("Paper cycle")).toBeVisible();
  await expect(status.getByText("Strategy layers")).toBeVisible();
  await expect(status).toContainText("Risk-on at the 5 Aug 2026 close");
  const research = page.getByRole("region", { name: "Research account" });
  await expect(research.getByRole("link", { name: "Research account" })).toHaveAttribute("href", "/positions?account=research");
  await expect(research).toContainText("1 position · $4,681 at cost · +$187 open");
  await expect(research.locator(".sparkline")).toBeVisible();
  const strategy = page.getByRole("region", { name: "Strategy account" });
  await expect(strategy).toContainText("1 entry at the next open");
  // The old-account position is not counted beside this account's value; the overlay's fund is shown.
  await expect(strategy).toContainText("1 position · $7,498 at cost");
  await expect(strategy).toContainText("221 UPRO, worth $20,995");
  await expect(strategy.locator(".sparkline")).toBeVisible();
  await expect(page.getByRole("region", { name: "Live account" })).toContainText("Not connected.");
  const feed = page.getByRole("region", { name: "Since yesterday" });
  await expect(feed).toContainText("New entries stopped on both accounts by owner: Paper test");
  await expect(feed).toContainText("Sold 100 sh at $20.70, hold ended, +3.10% net");
  await expect(feed).toContainText("Skipped: No free slot");
  await expect(page.getByRole("textbox")).toHaveCount(0);
  await expect(page.getByRole("main").getByRole("button")).toHaveCount(0);
  expect(mutationRequests).toEqual([]);
});

test("the account page leads with profit and the stop switch, then every day can be picked", async ({ page }) => {
  await page.goto("/positions");
  await expect(page.getByLabel("Account figures")).toContainText(/Profit[+−]\$[\d,]+[+−][\d.]+% since the \d+ \w+ 2026 close/);
  await expect(page.getByLabel("Account figures")).toContainText("61% idle, 2 of 15 slots");
  // Four figures, all the account's own: the benchmark tile leads with the gap in points, and SPY's return is its note.
  await expect(page.getByLabel("Account figures").locator("dt")).toHaveText([/^Value$/, /^Profit$/, /^Last day$/, /^Against SPY$/]);
  await expect(page.getByLabel("Account figures")).toContainText("Against SPY−1.57 ptsSPY +1.43% over the same days");
  await expect(page.locator(".controlBand")).toContainText("Stopped");
  await page.getByRole("button", { name: "Resume" }).click();
  const sheet = page.getByRole("dialog", { name: "Resume new entries?" });
  await expect(sheet.getByLabel("Type ENABLE PAPER EXECUTION")).toBeVisible();
  await sheet.getByRole("button", { name: "Cancel" }).click();
  await expect(sheet).toBeHidden();

  const picked = page.getByRole("region", { name: "Picked day" });
  await expect(picked).toContainText("5 Aug 2026");
  await expect(picked.getByText("ACME")).toBeVisible();
  await page.locator(".calendarDay").first().click();
  await expect(picked).toContainText("3 Aug 2026");

  const profit = page.getByRole("slider", { name: "Total profit by day" });
  await profit.hover({ position: { x: 4, y: 40 } });
  await expect(profit.locator(".chartTip")).toBeVisible();
  await expect(profit).toHaveAttribute("aria-valuenow", "0");

  await page.getByRole("group", { name: "Days shown" }).getByRole("button", { name: "1W" }).click();
  await expect(page).toHaveURL(/range=1w/);
  await expect(page.locator(".dayTable tbody tr:not(.is-closed)")).toHaveCount(5);
  // Four facts the charts and the table do not print, and a table of seven columns.
  await expect(page.locator(".scoreFacts dt")).toHaveText(["Days up", "Best day", "Worst day", "Largest fall"]);
  await expect(page.locator(".dayTable thead th")).toHaveText([/^Date/, "Day P&L", "Day %", "SPY %", "vs SPY", "Account value", "Total P&L"]);
  await expect(page.locator(".verdictLine").first()).toContainText("has closed 14 of the 40 trades it needs before its verdict");
  // One day is its own best, worst and days up, so it has no facts strip.
  await page.getByRole("group", { name: "Days shown" }).getByRole("button", { name: "Last day" }).click();
  await expect(page.locator(".dayTable tbody tr:not(.is-closed)")).toHaveCount(1);
  await expect(page.locator(".scoreFacts")).toHaveCount(0);

  // The From and To dates sit behind Custom. A date goes to the address, which reopens them.
  const ranges = page.getByRole("group", { name: "Days shown" });
  await expect(page.getByLabel("From")).toHaveCount(0);
  await ranges.getByRole("button", { name: "Custom" }).click();
  await expect(page).not.toHaveURL(/range=/);
  await page.getByLabel("From").fill("2026-08-03");
  await expect(page).toHaveURL(/from=2026-08-03/);
  await expect(page.locator(".dayTable tbody tr:not(.is-closed)")).toHaveCount(3);
  await page.reload();
  await expect(page.getByLabel("From")).toHaveValue("2026-08-03");
  await expect(ranges.getByRole("button", { name: "Custom" })).toHaveAttribute("aria-pressed", "true");
  // A quick range clears the dates and puts them away.
  await expect(async () => {
    await ranges.getByRole("button", { name: "1W" }).click();
    await expect(page).toHaveURL(/range=1w/, { timeout: 500 });
  }).toPass();
  await expect(page).not.toHaveURL(/from=/);
  await expect(page.getByLabel("From")).toHaveCount(0);
});

test("views and view options change on the page without asking the server, and the address reopens them", async ({ page }) => {
  await page.goto("/positions?account=strategy");
  const ranges = page.getByRole("group", { name: "Days shown" });
  // A button answers only once the page is interactive, so this also waits for that.
  await expect(async () => {
    await ranges.getByRole("button", { name: "1W" }).click();
    await expect(page).toHaveURL(/range=1w/, { timeout: 500 });
  }).toPass();
  const asked: string[] = [];
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/positions") asked.push(`${request.method()} ${request.url()}`);
  });

  // Holdings is already in the page: the switch shows it and the address follows.
  const views = page.getByRole("navigation", { name: "View" });
  const held = page.getByRole("table", { name: "Open positions in the strategy account" });
  await expect(held).toBeHidden();
  await views.getByRole("link", { name: "Holdings" }).click();
  await expect(held).toBeVisible();
  await expect(views.getByRole("link", { name: "Holdings" })).toHaveAttribute("aria-current", "page");
  await expect(page).toHaveURL(/range=1w&view=holdings/);
  // Positions sort by a heading: largest share of the account first, then by open P&L.
  await expect(held.getByRole("columnheader", { name: "Weight" })).toHaveAttribute("aria-sort", "descending");
  await held.getByRole("button", { name: "Open P&L" }).click();
  await expect(held.getByRole("columnheader", { name: "Open P&L" })).toHaveAttribute("aria-sort", "descending");
  // A row's name is its ticker here; the exit price under it is a phone's.
  await expect(held.locator("tbody").getByRole("rowheader")).toHaveText(["UPRO", "ACME"], { useInnerText: true });
  await held.getByRole("button", { name: "Open P&L" }).click();
  await expect(held.locator("tbody").getByRole("rowheader")).toHaveText(["ACME", "UPRO"], { useInnerText: true });

  // Back on Performance the range picked before is still in force.
  await views.getByRole("link", { name: "Performance" }).click();
  await expect(held).toBeHidden();
  await expect(page.locator(".dayTable tbody tr:not(.is-closed)")).toHaveCount(5);
  await ranges.getByRole("button", { name: "All" }).click();
  await expect(page).not.toHaveURL(/range|view/);

  // The daily grid: newest first, the closed Friday in its place, then sorted by a figure.
  const days = page.getByRole("table", { name: /^Account performance by day/ });
  await expect(days.getByRole("columnheader", { name: "Date" })).toHaveAttribute("aria-sort", "descending");
  await expect(days.locator("tbody tr").first()).toContainText("5 Aug 2026");
  await expect(days.getByRole("row", { name: /^3 Jul 2026/ })).toHaveText("3 Jul 2026Market closed");
  await days.getByRole("button", { name: "2 Jul 2026", exact: true }).click();
  const picked = page.getByRole("region", { name: "Picked day" });
  await expect(picked).toContainText("2 Jul 2026");
  await days.getByRole("button", { name: "Day P&L" }).click();
  await expect(days.getByRole("columnheader", { name: "Day P&L" })).toHaveAttribute("aria-sort", "descending");
  await expect(days.getByText("Market closed")).toHaveCount(0);
  await expect(days.locator("tfoot")).toContainText("25 days");

  // The calendar followed the picked day to July, where the closed day is a quiet cell and a cell picks its day.
  const july = page.getByRole("table", { name: "Profit or loss by day, July 2026" });
  await expect(july.locator("td.is-closed")).toHaveText(["3Closed"]);
  await july.getByRole("button", { name: /^6 Jul 2026: / }).click();
  await expect(picked).toContainText("6 Jul 2026");
  await expect(july.getByRole("button", { name: /^6 Jul 2026: / })).toHaveAttribute("aria-pressed", "true");
  // The arrows step to the newer month and stop there; the picked day stays.
  const steps = page.getByRole("group", { name: "Month shown" });
  await expect(steps.getByRole("button", { name: "Previous month" })).toHaveAttribute("aria-disabled", "true");
  await steps.getByRole("button", { name: "Next month" }).click();
  const august = page.getByRole("table", { name: "Profit or loss by day, August 2026" });
  await expect(august.getByRole("button", { name: /^5 Aug 2026: [+−]\$/ })).toBeVisible();
  await expect(steps.getByRole("button", { name: "Next month" })).toHaveAttribute("aria-disabled", "true");
  await expect(picked).toContainText("6 Jul 2026");

  // Weeks in the table, then percent on the one switch for the charts and the calendar.
  await page.getByRole("group", { name: "Period" }).getByRole("button", { name: "Week" }).click();
  await expect(page.getByRole("table", { name: /^Account performance by week/ }).getByRole("button", { name: "3 Aug to 5 Aug 2026" })).toBeVisible();
  await expect(page).toHaveURL(/period=week/);
  await page.getByRole("group", { name: "Measure" }).getByRole("button", { name: "Percent" }).click();
  await expect(august.getByRole("button", { name: /^5 Aug 2026: .*%, / })).toBeVisible();
  await expect(page.getByRole("slider", { name: "Return by day" })).toBeVisible();
  expect(asked).toEqual([]);

  // A reload opens the same options on the newest month, and a link opens the view it names.
  await page.reload();
  await expect(august.getByRole("button", { name: /^5 Aug 2026: .*%, / })).toBeVisible();
  await expect(page.getByRole("table", { name: /^Account performance by week/ })).toBeVisible();
  await page.goto("/positions?account=strategy&view=holdings&range=2w");
  await expect(held).toBeVisible();
  await expect(page.locator(".pnlCalendar")).toBeHidden();
  await expect(async () => {
    await held.getByRole("button", { name: "Ticker" }).click();
    await expect(held.getByRole("columnheader", { name: "Ticker" })).toHaveAttribute("aria-sort", /ending/, { timeout: 500 });
  }).toPass();
  await page.getByRole("navigation", { name: "View" }).getByRole("link", { name: "Performance" }).click();
  await expect(page.locator(".dayTable tbody tr:not(.is-closed)")).toHaveCount(10);
});

test("the daily grid fits a phone by day, week and month with four columns, and the calendar fits", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/positions?account=strategy");
  const periods = page.getByRole("group", { name: "Period" });
  for (const [period, columns] of [["Day", [/^Date/, "Day P&L", "Day %", "vs SPY"]], ["Week", [/^Week/, "Week P&L", "Week %", "vs SPY"]], ["Month", [/^Month/, "Month P&L", "Month %", "vs SPY"]]] as const) {
    const scroller = page.getByRole("group", { name: `Account performance by ${period.toLowerCase()}` });
    await expect(async () => {
      await periods.getByRole("button", { name: period }).click();
      await expect(scroller).toBeVisible({ timeout: 500 });
    }).toPass();
    // The benchmark's own return, the account's value and the total are for wider screens: the picked day and the chart carry them here.
    await expect(scroller.getByRole("columnheader")).toHaveText(columns);
    for (const width of [360, 375, 390, 430]) {
      await page.setViewportSize({ width, height: 844 });
      expect(await scroller.evaluate((element) => element.scrollWidth - element.clientWidth), `${period} at ${width}px`).toBeLessThanOrEqual(1);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth), `${period} at ${width}px`).toBeLessThanOrEqual(1);
    }
    await page.setViewportSize({ width: 390, height: 844 });
  }
  // A week is labelled by its days and the month it ends in, and the newest day's figures are all on screen.
  await periods.getByRole("button", { name: "Week" }).click();
  await expect(page.getByRole("button", { name: "3 to 5 Aug", exact: true })).toBeVisible();
  await periods.getByRole("button", { name: "Day" }).click();
  const newest = page.getByRole("group", { name: "Account performance by day" }).locator("tbody tr").first();
  await newest.scrollIntoViewIfNeeded();
  for (const cell of await newest.getByRole("cell").all()) await expect(cell).toBeInViewport({ ratio: 1 });
  await expect(newest.getByRole("cell")).toHaveCount(3);

  // A full month of the calendar keeps its six columns inside a 375px screen, each day a 44px target.
  await page.setViewportSize({ width: 375, height: 812 });
  await expect(async () => {
    await page.getByRole("button", { name: "Previous month" }).click();
    await expect(page.getByRole("table", { name: "Profit or loss by day, July 2026" })).toBeVisible({ timeout: 500 });
  }).toPass();
  expect(await page.getByRole("group", { name: "July 2026 by day" }).evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(1);
  for (const target of [page.locator(".calendarDay").first(), page.getByRole("button", { name: "Next month" })]) {
    expect(await target.evaluate((element) => element.getBoundingClientRect().height)).toBeGreaterThanOrEqual(44);
  }
});

test("holdings open to their days, and the account switch keeps the view", async ({ page }) => {
  await page.goto("/positions?account=strategy&view=holdings");
  const held = page.getByRole("table", { name: "Open positions in the strategy account" });
  // The overlay's fund leads with its value, cost and open P&L; a position on the old account folds away and is not totalled.
  await expect(held.getByRole("rowheader")).toHaveText(["UPRO", "ACME", "Total"], { useInnerText: true });
  // The fund's day change from its previous close, its value and its share of the account's $99,854.
  await expect(held.getByRole("row", { name: /^UPRO/ })).toContainText("+$221.00+1.06%$20,99521.03%");
  await expect(held.getByRole("row", { name: /^UPRO/ })).toContainText("+$1,105.00");
  await expect(held.getByRole("row", { name: /^ACME/ })).toContainText("+$374.92+5.00%$7,8737.88%");
  await expect(held.getByRole("row", { name: /^Total/ })).toContainText("2 positions$27,388at cost");
  await expect(held.getByRole("row", { name: /^Total/ })).toContainText("+$595.92+2.11%$28,86828.91%+$1,479.92+5.40%");
  await expect(held.getByRole("row", { name: /^UPRO/ })).toContainText("No stop or exit date");
  const running = page.getByRole("table", { name: "Old-account positions, running off" });
  await expect(running).toBeHidden();
  await page.getByText("1 old-account position, running off").click();
  await expect(running.getByRole("row", { name: /^OLDY/ })).toContainText("Old account, running off");
  // The overlay's rule is folded away under the table until it is asked for.
  const rule = page.getByText("Overlay half: two thirds UPRO (3x the S&P 500) while SPY is above its 200-session average and its volatility is under 25.00% a year, otherwise half SPY and one sixth UPRO; one sixth IEF (Treasuries) and one sixth GLDM (gold) either way. It is set back to those shares when the signal changes and on each month's first session. Its funds have no stop and no exit date.");
  await expect(rule).toBeHidden();
  await page.getByText("How the overlay half works").click();
  await expect(rule).toBeVisible();
  // Cost and open P&L are the totals line's and the old account's count the disclosure's. The note says once when
  // the marks are from, so no row repeats it; its cost is for a phone, whose totals line has no cost column.
  const note = page.getByRole("region", { name: "Open positions" }).locator(".ledgerMargin p");
  await expect(note).toContainText("Marks are closes, newest 5 Aug 2026.");
  await expect(note).not.toContainText(/open|old account/);
  await expect(note.locator(".narrowOnly")).toBeHidden();
  await expect(held.locator("tbody")).not.toContainText(/close 5 Aug|last trade/);
  // Opening a position shows its own chart and key figures.
  await page.getByRole("table", { name: "Open positions in the strategy account" }).getByRole("button", { name: "ACME" }).click();
  const opened = page.locator(".detailRow:not([hidden]) .holdingDetail");
  await expect(opened).toContainText("5 Aug 2026 · close $19.11 · that day +$375 · total +$375");
  await expect(opened).toContainText(/Sells by\s*30 Sept? 2026/);
  await expect(page.getByRole("table", { name: "Closed trades in the strategy account" }).getByRole("button", { name: "DONE" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Order log" })).toHaveCount(0);

  await page.getByRole("navigation", { name: "Account" }).getByRole("link", { name: "Research account" }).click();
  await expect(page).toHaveURL(/account=research&view=holdings/);
  const open = page.getByRole("table", { name: "Open positions in the research account" });
  await open.getByRole("button", { name: "TEST" }).click();
  await expect(page.getByText("Price zone only, not thesis confirmation.", { exact: true })).toBeVisible();
  await page.getByText(/^2 research orders/).click();
  await expect(page.getByRole("table", { name: "Paper order history" }).getByText("accepted, open")).toBeVisible();
});

test("By half sets Drift's stocks beside the overlay's funds, opens each to its positions, and Holdings shows a fund's profit", async ({ page }) => {
  await page.goto("/positions?account=strategy");
  await page.getByRole("navigation", { name: "View" }).getByRole("link", { name: "By half" }).click();
  await expect(page).toHaveURL(/account=strategy&view=halves$/);
  const halves = page.getByRole("table", { name: "Each half of the account against the same dollars in SPY" });
  await expect(halves.getByRole("columnheader")).toHaveText(["Half", "Held", "Dollars in", "Value or proceeds", "Profit", "Same dollars in SPY", "Against SPY"]);
  // Dollars in, what they are now, profit with its percent of the half's $50,000, the SPY match and the gap to it.
  await expect(halves.getByRole("row", { name: /^Drift stocks/ }).getByRole("cell")).toHaveText(["Since 21 Jul 2026", "$12,498", "$13,083", "+$584.92+1.17%", "+$150.25", "+$434.67"]);
  await expect(halves.getByRole("row", { name: /^Overlay funds/ }).getByRole("cell")).toHaveText(["Since 20 Jul 2026", "$27,890", "$28,695", "+$805.00+1.61%", "+$410.50", "+$394.50"]);
  await expect(page.getByText("A half's percent is of what it started with: Drift stocks $50,000 (50%) and Overlay funds $50,000 (50%) of the account's $100,000 at the 17 Jul 2026 close. A position's percent is of its dollars in.")).toBeVisible();
  await expect(page.getByRole("region", { name: "By half" }).locator(".ledgerMargin p")).toContainText("Priced at the 5 Aug 2026 close.");

  // A half opens to every stretch in a fund, held or left, with the same columns.
  await halves.getByRole("button", { name: "Overlay funds" }).click();
  const funds = page.getByRole("table", { name: "Overlay funds: each position, open and closed" });
  await expect(page.getByText("2 positions, 1 up: 1 open, 1 closed.")).toBeVisible();
  await expect(funds.getByRole("row", { name: /^UPRO/ }).getByRole("cell")).toHaveText(["Since 28 Jul 2026", "$19,890", "$20,995", "+$1,105.00+5.56%", "+$380.50", "+$724.50"]);
  await expect(funds.getByRole("row", { name: /^SSO/ }).getByRole("cell")).toHaveText(["20 Jul to 28 Jul 2026", "$8,000", "$7,700", "−$300.00−3.75%", "+$30.00", "−$330.00"]);
  await funds.getByRole("button", { name: "SSO" }).click();
  await expect(page.getByText("Bought 100 sh for $8,000.00, sold 100 for $7,700.00.")).toBeVisible();
  await halves.getByRole("button", { name: "Drift stocks" }).click();
  await expect(page.getByRole("table", { name: "Drift stocks: each position, open and closed" }).getByRole("rowheader")).toHaveText(["ACME", "DONE"], { useInnerText: true });

  // The opened halves and position pass the same automated WCAG pass as the closed page.
  const violations = (await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze()).violations.map(({ id, nodes }) => ({ id, nodes: nodes.map((node) => node.html) }));
  expect(violations, JSON.stringify(violations, null, 2)).toEqual([]);

  // Each half's profit at every close on one axis; the arrow keys read a day.
  const chart = page.getByRole("slider", { name: "Profit of each half by day" });
  const reading = page.locator(".halvesBoard .pnlReading");
  await expect(reading).toHaveText("5 Aug 2026Drift stocks +$585Overlay funds +$805");
  await chart.focus();
  await page.keyboard.press("Home");
  await expect(reading).toHaveText("20 Jul 2026Drift stocks not startedOverlay funds +$40");

  // Holdings: the fund's row has its cost and profit since bought, its opened row what the fills made, and a fund it left is a closed trade.
  await page.getByRole("navigation", { name: "View" }).getByRole("link", { name: "Holdings" }).click();
  const held = page.getByRole("table", { name: "Open positions in the strategy account" });
  await expect(held.getByRole("row", { name: /^UPRO/ })).toContainText("+$1,105.00+5.56%");
  await held.getByRole("button", { name: "UPRO" }).click();
  await expect(held.locator(".detailRow:not([hidden])")).toContainText("Held since 28 Jul 2026. Bought 221 sh for $19,890.00, holds 221 worth $20,995.00. The same dollars in SPY: +$380.50.");
  const closed = page.getByRole("table", { name: "Closed trades in the strategy account" });
  await expect(closed.getByRole("row", { name: /^SSO/ })).toContainText("−$300.00");
  await closed.getByRole("button", { name: "SSO" }).click();
  await expect(closed.locator(".detailRow:not([hidden])")).toContainText("Bought 100 sh for $8,000.00, sold 100 for $7,700.00. Same dollars in SPY: +$30.00.");

  // The research account is one book, so it has no By half: switching to it from By half lands on Performance.
  await page.getByRole("navigation", { name: "View" }).getByRole("link", { name: "By half" }).click();
  await page.getByRole("navigation", { name: "Account" }).getByRole("link", { name: "Research account" }).click();
  await expect(page).toHaveURL(/account=research/);
  await expect(page.getByRole("navigation", { name: "View" }).getByRole("link")).toHaveText(["Performance", "Holdings"]);
  await expect(page.getByRole("navigation", { name: "View" }).getByRole("link", { name: "Performance" })).toHaveAttribute("aria-current", "page");
  await expect(page.locator(".dayTable").first()).toBeVisible();
});

test("By half fits a phone: each half's profit and its gap to SPY, and the rest in the opened row", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await page.goto("/positions?account=strategy&view=halves", { waitUntil: "networkidle" });
  const halves = page.getByRole("table", { name: "Each half of the account against the same dollars in SPY" });
  await expect(halves.getByRole("columnheader")).toHaveText(["Half", "Profit", "Against SPY"]);
  await expect(halves.getByRole("row", { name: /^Overlay funds/ }).locator(".rowNote")).toHaveText("since 20 Jul 2026");
  await expect(halves.getByRole("row", { name: /^Overlay funds/ }).locator(".rowNote")).toBeVisible();
  await halves.getByRole("button", { name: "Overlay funds" }).click();
  // The hidden columns are one line in the opened row, and each position keeps its dates under its name.
  await expect(page.getByText("$27,890 in · value or proceeds $28,695 · same dollars in SPY +$410.50")).toBeVisible();
  const funds = page.getByRole("table", { name: "Overlay funds: each position, open and closed" });
  await expect(funds.getByRole("row", { name: /^SSO/ }).locator(".rowNote")).toHaveText("20 Jul to 28 Jul 2026");
  await expect(funds.getByRole("row", { name: /^SSO/ }).locator(".rowNote")).toBeVisible();
  await funds.getByRole("button", { name: "SSO" }).click();
  await expect(page.getByText("$8,000 in · value or proceeds $7,700 · same dollars in SPY +$30.00")).toBeVisible();
  expect(await page.getByRole("group", { name: "Each half of the account against the same dollars in SPY" }).evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(1);
  await phoneFit(page, "By half with a half and a position opened");
});

test("holdings and trades fit a phone: the ticker over its stop, the day's change and open P&L, and the rest in the opened row", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await page.goto("/positions?account=strategy&view=holdings");
  const sideways = (name: string) => page.getByRole("group", { name }).evaluate((element) => element.scrollWidth - element.clientWidth);
  const held = page.getByRole("table", { name: "Open positions in the strategy account" });
  await expect(held.getByRole("columnheader")).toHaveText(["Ticker", "Day change", "Open P&L"]);
  // The table is no wider than its container, so nothing sits off screen.
  expect(await sideways("Open positions in the strategy account")).toBeLessThanOrEqual(1);
  const row = held.getByRole("row", { name: /^ACME/ });
  await row.scrollIntoViewIfNeeded();
  // The stop's price is under the ticker; the day's change and open P&L are dollars over percent.
  await expect(row.getByText("stop $16.05", { exact: true })).toBeInViewport({ ratio: 1 });
  await expect(row.getByRole("cell")).toHaveText(["+$374.92+5.00%", "+$374.92+5.00%"]);
  for (const cell of await row.getByRole("cell").all()) await expect(cell).toBeInViewport({ ratio: 1 });
  await expect(held.getByRole("row", { name: /^UPRO/ }).getByText("no stop", { exact: true })).toBeVisible();
  await expect(row.getByText(/below the mark/)).toBeHidden();
  // Two lines a row, near 56px, with the whole ticker cell a 44px target.
  expect(await row.evaluate((element) => element.getBoundingClientRect().height)).toBeLessThanOrEqual(60);
  expect(await row.getByRole("button", { name: "ACME" }).evaluate((element) => element.getBoundingClientRect().height)).toBeGreaterThanOrEqual(44);
  // The totals line is the count, the day's total and open P&L; it has no cost column, so the note beside the heading says the cost.
  await expect(held.locator("tfoot").getByRole("cell")).toHaveText(["2 positions", "+$595.92+2.11%", "+$1,479.92+5.40%"]);
  await expect(page.getByRole("region", { name: "Open positions" }).locator(".ledgerMargin .narrowOnly")).toBeVisible();
  await expect(page.getByRole("region", { name: "Open positions" }).locator(".ledgerMargin .narrowOnly")).toHaveText("$27,388 at cost.");
  // The columns hidden here move into the opened row: the exit as the table words it, then the rest.
  await held.getByRole("button", { name: "ACME" }).click();
  await expect(page.locator(".detailRow:not([hidden]) .narrowOnly")).toHaveText([/^Stop \$16\.05 · 16\.0% below the mark · .*Sells by 30 Sept? 2026 at the latest$/, /412 sh · entry \$18\.20 · mark \$19\.11/]);
  await held.getByRole("button", { name: "ACME" }).click();
  await expect(page.getByRole("button", { name: "OLDY" })).toBeHidden();

  // Closed trades keep the ticker, the P&L and why each closed.
  const trades = page.getByRole("table", { name: "Closed trades in the strategy account" });
  await expect(trades.getByRole("columnheader")).toHaveText(["Ticker", "P&L", "Why it closed"]);
  expect(await sideways("Closed trades")).toBeLessThanOrEqual(1);
  // What is coming up wraps in its columns instead of running off the edge.
  expect(await sideways("Coming up")).toBeLessThanOrEqual(1);
  await trades.getByRole("button", { name: "DONE" }).click();
  await expect(page.locator(".detailRow:not([hidden]) .narrowOnly")).toHaveText(/^Drift long, strategy · .* to .* · [\d,.]+ sh · \$[\d.]+ → \$[\d.]+$/);
  expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(1);
});

/** A phone page as it stands: every control a 44px target, no sideways page scroll, nothing left under the bottom bar. */
async function phoneFit(page: Page, state: string) {
  // What folds away is opened, so its controls are measured too.
  const sizes = await page.evaluate(() => {
    document.querySelectorAll<HTMLDetailsElement>("main details").forEach((item) => { item.open = true; });
    const shown = (selector: string) => [...document.querySelectorAll(selector)].map((element) => ({ name: (element.getAttribute("aria-label") || element.textContent || "").trim().slice(0, 30), box: element.getBoundingClientRect() })).filter(({ box }) => box.height > 0);
    window.scrollTo(0, document.documentElement.scrollHeight);
    const main = document.querySelector("main")!;
    return {
      low: shown("main button, main a, main summary, main input, nav a").filter(({ box }) => box.height < 44).map(({ name, box }) => `${name} ${box.height}`),
      narrow: shown(".accountSwitch a, .rangeChips button, .chartSwitch button").filter(({ box }) => box.width < 44).map(({ name, box }) => `${name} ${box.width}`),
      sideways: document.documentElement.scrollWidth - window.innerWidth,
      // How far the last content reaches under the fixed bar with the page scrolled to its end.
      covered: main.getBoundingClientRect().bottom - Number.parseFloat(getComputedStyle(main).paddingBottom) - document.querySelector(".navMobile")!.getBoundingClientRect().top,
    };
  });
  expect(sizes.low, `${state}: under 44px high`).toEqual([]);
  expect(sizes.narrow, `${state}: switches under 44px wide`).toEqual([]);
  expect(sizes.sideways, `${state}: sideways scroll`).toBeLessThanOrEqual(1);
  expect(sizes.covered, `${state}: under the bottom bar`).toBeLessThanOrEqual(0);
}

test("every control on the account page is a 44px target on a phone, and nothing scrolls the page sideways from 360px to 430px", async ({ page }) => {
  const views = [["/positions?account=strategy", ".dayTable"], ["/positions?account=strategy&view=halves", ".halvesTable"], ["/positions?account=strategy&view=holdings", ".holdingsTable"], ["/positions?account=research", ".dayTable"], ["/positions?account=research&view=holdings", ".holdingsTable"]];
  const check = (state: string) => phoneFit(page, state);
  for (const width of [360, 375, 390, 430]) {
    await page.setViewportSize({ width, height: 844 });
    for (const [view, shows] of views) {
      // Settled first: a disclosure opened before the page is interactive would not match what the server sent.
      await page.goto(view, { waitUntil: "networkidle" });
      await expect(page.locator(shows).first()).toBeVisible();
      await check(`${view} at ${width}px`);
    }
  }
  // With the dates shown, and a holding and a trade opened to their charts and day lists.
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/positions?account=strategy&from=2026-07-01", { waitUntil: "networkidle" });
  await expect(page.getByLabel("From")).toBeVisible();
  await check("the dates under Custom");
  await page.goto("/positions?account=strategy&view=holdings");
  const pick = page.getByRole("table", { name: "Open positions in the strategy account" }).getByRole("button", { name: "ACME" });
  // The button answers only once the page is interactive; a second click would close the row again.
  await expect(async () => {
    if (await pick.getAttribute("aria-expanded") !== "true") await pick.click();
    await expect(pick).toHaveAttribute("aria-expanded", "true", { timeout: 500 });
  }).toPass();
  await page.getByRole("table", { name: "Closed trades in the strategy account" }).getByRole("button", { name: "DONE" }).click();
  await check("opened rows");
});

test("strategies sit side by side, one column per path and layer", async ({ page }) => {
  await page.goto("/strategies#path-realization_velocity");
  const table = page.getByRole("table", { name: "Each research path and strategy layer against its profit gate and kill rule" });
  await expect(page.locator("#path-realization_velocity")).toBeInViewport();
  await expect(page.locator("#path-realization_velocity")).toContainText("Realization velocity");
  await expect(page.getByText("Realization velocity has 3 of 40 lots.")).toHaveCount(1);
  await expect(table.getByRole("row", { name: /^Kill rule/ })).toContainText("Can trip from lot 20");
  await expect(table.getByRole("row", { name: /^Net P&L/ })).toContainText("+3.10%");
  await expect(page.getByText("Entries have filled 0.45% above the open on average over 12 fills. The tests assumed 0.3% to 0.7%.")).toBeVisible();
  const accounts = page.getByRole("table", { name: "Both accounts on the same rows" });
  await expect(accounts.getByRole("row", { name: /^Value/ })).toContainText("$101,388.92");
  await expect(accounts.getByRole("row", { name: /^Value/ })).toContainText("$99,854.17");
  await expect(accounts.getByRole("row", { name: /^Closed trades/ })).toContainText("1 trade, 1 won");
  await expect(accounts.getByRole("row", { name: /^Strategies/ })).toContainText("so Drift long takes new signals");
  await page.getByText(/^Research scorecard: strategy/).click();
  await expect(page.getByText("2 ranked entries compared with arrival order")).toBeVisible();
});

test("public read routes are exact allowlists and never forward browser authorization", async ({ request }) => {
  const execution = await request.get(`/api/research/paper-executions/${executionId}`, { headers: { authorization: "Bearer must-not-forward" } });
  expect(execution.status()).toBe(200);
  expect((await execution.json()).id).toBe(executionId);

  expect((await request.get("/api/research/health")).status()).toBe(404);
  expect((await request.get(`/api/research/candidates/${executionId}/audit-bundle`)).status()).toBe(404);
  expect((await request.get("/api/research/paper-executions/not-a-uuid")).status()).toBe(404);
  expect((await request.get(`/api/research/paper-executions/${executionId}?unexpected=true`)).status()).toBe(404);
  expect((await request.post(`/api/research/paper-executions/${executionId}`, { data: {} })).status()).toBe(405);
});

test("system reports trading jobs first, attention and how to stop, read-only", async ({ page }) => {
  await page.goto("/system");
  const systemStatus = page.getByLabel("System status");
  await expect(systemStatus.getByText("Degraded", { exact: true })).toBeVisible();
  await expect(systemStatus.getByText("Locked", { exact: true })).toBeVisible();
  await expect(page.getByText("The last daily reference refresh run failed.", { exact: true })).toBeVisible();
  const trading = page.getByRole("table", { name: "Trading jobs", exact: true });
  await expect(trading.getByRole("rowheader")).toHaveText(["Paper cycle", "Strategy layers"]);
  const feeding = page.getByRole("table", { name: "Feeding jobs that did not succeed" });
  // The error is under its result here; a phone's copy, under the job, is hidden at this width.
  await expect(feeding.getByText("Alpaca tradable-asset refresh failed", { exact: true }).filter({ visible: true })).toHaveCount(1);
  await expect(feeding.getByRole("columnheader")).toHaveText(["Job", "Last started", "Result"]);
  await expect(feeding.getByText("Never run", { exact: true })).toBeVisible();
  await expect(page.getByText("Last beat 12s ago · limit 180s", { exact: true })).toBeVisible();
  await expect(page.getByText("Stopped by cli:owner", { exact: false })).toBeVisible();
  await expect(page.getByText('make paper-stop REASON="..."', { exact: true })).toBeVisible();
  await expect(page.getByText("1,200", { exact: true })).toBeVisible();
  await expect(page.getByRole("main").getByRole("button")).toHaveCount(0);
  await expect(page.getByRole("textbox")).toHaveCount(0);
});

// The mock answers as the Mac until its read mode is "server", when it answers as the strategy server does:
// one account, no research cycle or scheduler, and no stored SPY closes.
test.describe("the overview, strategies and system pages on a phone", () => {
  const machine = (mode: "healthy" | "server") => `http://127.0.0.1:8200/__test/read-mode?value=${mode}`;
  const machines = [["the Mac", "healthy"], ["the strategy server", "server"]] as const;
  const compared = "Each research path and strategy layer against its profit gate and kill rule";

  test.afterEach(async ({ request }) => { await request.get(machine("healthy")); });

  test("fit from 360px to 430px on both machines, every control a 44px target, and only a comparison of several columns scrolls", async ({ page, request }) => {
    for (const [name, mode] of machines) {
      await request.get(machine(mode));
      for (const width of [360, 375, 390, 430]) {
        await page.setViewportSize({ width, height: 844 });
        for (const route of ["/", "/strategies", "/system"]) {
          // Settled first: a disclosure opened before the page is interactive would not match what the server sent.
          await page.goto(route, { waitUntil: "networkidle" });
          await expect(page.getByRole("main").locator(".ledgerRow").first()).toBeVisible();
          const state = `${route} on ${name} at ${width}px`;
          await phoneFit(page, state);
          // With everything opened, a table is as wide as the screen unless it sets two or more columns side by side.
          const scrolling = await page.locator("main .tableScroll").evaluateAll((items) => items.filter((item) => item.scrollWidth - item.clientWidth > 1).map((item) => item.getAttribute("aria-label")));
          expect(scrolling, `${state}: tables that scroll sideways`).toEqual(route === "/strategies" && mode === "healthy" ? [compared, "Both accounts on the same rows"] : []);
        }
      }
    }
  });

  test("the overview reads its status as rows and has each account's value on the first screen", async ({ page, request }) => {
    // An iPhone 13's screen with the browser's bars on it.
    await page.setViewportSize({ width: 390, height: 664 });
    for (const [name, mode] of machines) {
      await request.get(machine(mode));
      await page.goto("/");
      const status = page.getByLabel("Trading status");
      await expect(status).toBeVisible();
      await expect(page.locator(".accountEquity").first()).toBeVisible();
      // An item is one row: its label, then its value at the right edge, and a stop keeps the alert colour.
      const label = (await status.locator("dt").first().boundingBox())!;
      const value = (await status.locator("dd").first().boundingBox())!;
      expect(value.x, name).toBeGreaterThan(label.x + label.width);
      expect(Math.abs(value.y - label.y), name).toBeLessThan(label.height);
      await expect(status.getByText("Stopped", { exact: true })).toHaveCSS("color", "rgb(245, 185, 66)");
      // The first account's value is whole above the bottom bar.
      const equity = (await page.locator(".accountEquity").first().boundingBox())!;
      const bar = (await page.getByRole("navigation", { name: "Primary mobile" }).boundingBox())!;
      expect(equity.y + equity.height, name).toBeLessThanOrEqual(bar.y);
      // The page title already says "Accounts", so the section's heading stays for screen readers only.
      const heading = page.getByRole("heading", { name: "Accounts", exact: true, level: 2 });
      await expect(heading).toHaveCount(1);
      expect((await heading.boundingBox())!.height, name).toBeLessThanOrEqual(1);
      // A fact's label keeps one line, and its value ends at the right edge.
      const fact = page.getByRole("region", { name: "Strategy account" }).locator(".factLines > div").nth(1);
      await expect(fact.locator("dt")).toHaveText(/^Since the .* close$/);
      expect((await fact.locator("dt").boundingBox())!.height, name).toBeLessThan(30);
    }
    // Under any other title the heading shows.
    await page.goto("/strategies");
    await expect(page.getByRole("heading", { name: "Accounts", exact: true, level: 2 })).toBeVisible();
    expect((await page.getByRole("heading", { name: "Accounts", exact: true, level: 2 }).boundingBox())!.height).toBeGreaterThan(20);
  });

  test("system shows whether each job ran without scrolling its table", async ({ page, request }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await request.get(machine("server"));
    await page.goto("/system");
    const trading = page.getByRole("table", { name: "Trading jobs", exact: true });
    await expect(trading.getByRole("columnheader")).toHaveText(["Job", "Result"]);
    // The job and its result share a line; the line under them says when it ran, for how long and on what schedule.
    const ran = trading.getByRole("row", { name: /^Strategy layers/ });
    await expect(ran.getByRole("cell")).toHaveText(["succeeded"]);
    await expect(ran.getByRole("cell")).toBeInViewport({ ratio: 1 });
    await expect(trading.getByRole("row").nth(2)).toHaveText("6 Aug 2026, 5:15 pm SGT · took under a minute · 08:45, 09:45, 10:45 and 11:15 New York, trading days");
    // A short value gives its label the row.
    expect((await page.getByText("Droplet, 2 GB, NYC", { exact: true }).boundingBox())!.height).toBeLessThan(30);

    // A failed job keeps the alert colour, and its error wraps under the line.
    await request.get(machine("healthy"));
    await page.goto("/system");
    const failed = page.getByRole("table", { name: "Feeding jobs that did not succeed" });
    const result = failed.getByRole("row", { name: /^Daily reference refresh/ }).getByRole("cell");
    await result.scrollIntoViewIfNeeded();
    await expect(result).toHaveText("failed", { useInnerText: true });
    await expect(result).toBeInViewport({ ratio: 1 });
    await expect(result.locator("span")).toHaveCSS("color", "rgb(245, 185, 66)");
    const error = failed.getByText("Alpaca tradable-asset refresh failed", { exact: true }).filter({ visible: true });
    await expect(error).toHaveCount(1);
    expect((await error.boundingBox())!.y).toBeGreaterThan((await result.boundingBox())!.y);
  });

  test("strategies wraps one account's table to the screen and pins the row names beside two", async ({ page, request }) => {
    await request.get(machine("server"));
    for (const width of [360, 375, 390, 430]) {
      await page.setViewportSize({ width, height: 844 });
      await page.goto("/strategies");
      const scroller = page.getByRole("group", { name: "The strategy account" });
      await expect(scroller).toBeVisible();
      expect(await scroller.evaluate((element) => element.scrollWidth - element.clientWidth), `at ${width}px`).toBeLessThanOrEqual(1);
      // A value's note ends inside the screen, and the row's name stands clear of it.
      const row = scroller.getByRole("row", { name: /^Since it started/ });
      const note = (await row.locator("small").boundingBox())!;
      const named = (await row.getByRole("rowheader").boundingBox())!;
      expect(note.x + note.width, `at ${width}px`).toBeLessThanOrEqual(width - 16);
      expect(note.x, `at ${width}px`).toBeGreaterThanOrEqual(named.x + named.width);
      // The fills sentence stands clear of the comparison above it.
      const fills = (await page.getByText(/^Entries have filled/).boundingBox())!;
      const table = (await page.getByRole("group", { name: compared }).boundingBox())!;
      expect(fills.y - (table.y + table.height), `at ${width}px`).toBeGreaterThanOrEqual(12);
      // Five trades name four dates under their ladder, none run into the next.
      const dates = await page.locator(".tradeLadder .chartAxis span").evaluateAll((spans) => spans.map((span) => span.getBoundingClientRect()).map(({ left, right }) => [left, right]));
      expect(dates).toHaveLength(4);
      for (let index = 1; index < dates.length; index += 1) expect(dates[index][0], `at ${width}px`).toBeGreaterThan(dates[index - 1][1]);
    }
    // No SPY closes are stored there, so there is no regime history to draw and no block for it.
    await expect(page.getByRole("heading", { name: "Trade by trade" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Market regime" })).toHaveCount(0);

    await request.get(machine("healthy"));
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/strategies", { waitUntil: "networkidle" });
    const both = page.getByRole("group", { name: "Both accounts on the same rows" });
    await expect(both).toBeVisible();
    expect(await both.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeGreaterThan(1);
    await expect(both.getByRole("rowheader", { name: "Value" })).toHaveCSS("position", "sticky");
    // The regime's runs fit as a table: the session counts stay on the ribbon's key.
    await page.getByText("Runs as a table").click();
    await expect(page.getByRole("table", { name: "Market regime runs, newest first" }).getByRole("columnheader")).toHaveText(["Regime", "Dates", "Trading"]);
  });
});

test("route landmarks and skip navigation remain singular and keyboard operable", async ({ page }) => {
  for (const route of allWorkbenchRoutes) {
    await page.goto(route);
    await expect(page.getByRole("main")).toHaveCount(1);
    await page.keyboard.press("Tab");
    const skipLink = page.getByRole("link", { name: "Skip to content" });
    await expect(skipLink).toBeFocused();
    await expect(skipLink).toBeVisible();
    await page.keyboard.press("Enter");
    await expect(page.getByRole("main")).toBeFocused();
  }
});

test("metadata stays legible and targets stay usable on desktop and mobile", async ({ page }) => {
  await page.goto("/system");
  const dagsterTargetHeight = await page.getByRole("link", { name: "Open Dagster" }).evaluate((element) => element.getBoundingClientRect().height);
  expect(dagsterTargetHeight, "Dagster link target").toBeGreaterThanOrEqual(16);
  const noteSize = await page.locator(".ledgerMargin p").first().evaluate((element) => Number.parseFloat(getComputedStyle(element).fontSize));
  expect(noteSize).toBeGreaterThanOrEqual(12);
  const navTargetHeight = await page.getByRole("navigation", { name: "Primary", exact: true }).getByRole("link", { name: "System" }).evaluate((element) => element.getBoundingClientRect().height);
  expect(navTargetHeight).toBeGreaterThanOrEqual(24);

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/positions?account=research&view=holdings");
  const mobileNav = page.getByRole("navigation", { name: "Primary mobile" });
  await expect(mobileNav).toBeVisible();
  const mobileTarget = await mobileNav.getByRole("link", { name: "Performance" }).evaluate((element) => element.getBoundingClientRect().height);
  expect(mobileTarget).toBeGreaterThanOrEqual(44);
  const toggleHeight = await page.getByRole("table", { name: "Open positions in the research account" }).getByRole("button", { name: "TEST" }).evaluate((element) => element.getBoundingClientRect().height);
  expect(toggleHeight).toBeGreaterThanOrEqual(24);
  await page.goto("/positions");
  for (const target of [page.getByRole("button", { name: "Resume" }), page.getByRole("group", { name: "Measure" }).getByRole("button").first(), page.locator(".dayTable tbody tr").first(), page.getByRole("group", { name: "Days shown" }).getByRole("button").first()]) {
    expect(await target.evaluate((element) => element.getBoundingClientRect().height)).toBeGreaterThanOrEqual(44);
  }
});

test("every discovered route has no automated WCAG A or AA violations on desktop and mobile", async ({ page }) => {
  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewport);
    for (const route of allWorkbenchRoutes) {
      await gotoSettledRoute(page, route);
      const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
      const violations = results.violations.map(({ id, impact, nodes }) => ({ id, impact, nodes: nodes.map((node) => node.html) }));
      expect(violations, `${route} at ${viewport.width}px\n${JSON.stringify(violations, null, 2)}`).toEqual([]);
    }
    for (const [state, shows] of accountPageStates) {
      await page.goto(state);
      await expect(page.locator(shows).first()).toBeVisible();
      const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
      const violations = results.violations.map(({ id, impact, nodes }) => ({ id, impact, nodes: nodes.map((node) => node.html) }));
      expect(violations, `${state} at ${viewport.width}px\n${JSON.stringify(violations, null, 2)}`).toEqual([]);
    }
  }
});

for (const viewport of [{ width: 320, height: 700, name: "minimum mobile" }, { width: 1440, height: 900, name: "desktop" }, { width: 1024, height: 900, name: "compact desktop" }, { width: 768, height: 1024, name: "tablet" }, { width: 390, height: 844, name: "mobile" }]) {
  test(`all workbench routes remain inspectable at ${viewport.name}`, async ({ page }) => {
    await page.setViewportSize(viewport);
    for (const route of allWorkbenchRoutes) {
      await gotoSettledRoute(page, route);
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      expect(overflow, `${route} overflowed at ${viewport.width}px`).toBeLessThanOrEqual(1);
    }
  });
}

test("route metadata and app icon identify each operations surface", async ({ page, request }) => {
  for (const [route, title] of [
    ["/", "Accounts · Contextual"],
    ["/positions", "Account · Contextual"],
    ["/strategies", "Strategies · Contextual"],
    ["/system", "System · Contextual"],
  ] as const) {
    await page.goto(route);
    await expect(page).toHaveTitle(title);
  }
  expect((await request.get("/icon.svg")).status()).toBe(200);
});
