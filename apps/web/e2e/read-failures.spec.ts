import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

const modeUrl = (mode: string) => `http://127.0.0.1:8200/__test/read-mode?value=${mode}`;

test.afterEach(async ({ request }) => { await request.get(modeUrl("healthy")); });

for (const [mode, message] of [
  ["403", "Access denied"],
  ["500", "Current data unavailable"],
  ["invalid", "Invalid service response"],
  ["timeout", "Current data timed out"],
] as const) {
  test(`system exposes ${mode} and recovers without a fabricated health claim`, async ({ page, request }) => {
    await request.get(modeUrl(mode));
    await page.goto("/system");
    await expect(page.locator(".readStateNotice")).toContainText(message);
    await expect(page.getByLabel("System status").getByText("Unknown", { exact: true })).toBeVisible();

    await request.get(modeUrl("healthy"));
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(page.getByRole("heading", { name: "Trading jobs" })).toBeVisible();
  });
}

test("each overview section fails on its own and names what could not be read", async ({ page, request }) => {
  await request.get(modeUrl("500"));
  await page.goto("/");
  await expect(page.getByLabel("Trading status").getByText("State unknown", { exact: true })).toBeVisible();
  for (const subject of ["account equity", "activity"]) {
    await expect(page.locator(".readStateNotice").filter({ hasText: subject })).toContainText("Current data unavailable");
  }
  // The header's server cost is a fixed bill, not read data, so only the page body is checked.
  await expect(page.getByRole("main").getByText(/\$\d/)).toHaveCount(0);
});

test("null execution control fails closed on the overview", async ({ page, request }) => {
  await request.get(modeUrl("null-control"));
  await page.goto("/");
  await expect(page.getByLabel("Trading status").getByText("State unknown", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: /Transmit|Enable/ })).toHaveCount(0);
});

test("paper case check distinguishes fresh, overdue, unknown, and unassessable context", async ({ page, request }) => {
  const openCaseCheck = async () => {
    await page.goto("/positions?account=research&view=holdings");
    await page.getByRole("table", { name: "Open positions in the research account" }).getByRole("button", { name: "TEST" }).click();
  };
  await request.get(modeUrl("healthy"));
  await openCaseCheck();
  await expect(page.getByText("Evidence refresh due 12 Aug 2026", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("Falsifiers not evaluated", { exact: true })).toBeVisible();
  await expect(page.getByText(/Alpaca Paper portfolio snapshot · as of/)).toBeVisible();
  await expect(page.getByText("Price zone only, not thesis confirmation.", { exact: true })).toBeVisible();

  await request.get(modeUrl("case-check-overdue"));
  await openCaseCheck();
  await expect(page.getByText("Overdue since 5 Aug 2026", { exact: true }).first()).toBeVisible();

  await request.get(modeUrl("case-check-unknown"));
  await openCaseCheck();
  await expect(page.getByText("Case context unknown.", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("Source unknown · as-of unknown", { exact: true })).toBeVisible();

  await request.get(modeUrl("case-check-error"));
  await page.goto("/");
  await expect(page.getByRole("region", { name: "Research account" })).toContainText("1 position flagged: TEST");
  await openCaseCheck();
  await expect(page.getByText("Case check unassessable.", { exact: true }).first()).toBeVisible();
});

test("closed paper positions stay historical without monitoring warnings", async ({ page, request }) => {
  const pageErrors: string[] = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  await request.get(modeUrl("case-check-closed"));
  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewport);
    await page.goto("/positions?account=research&view=holdings");
    await expect(page.getByRole("table", { name: "Open positions in the research account" }).getByRole("button", { name: "TEST" })).toHaveCount(0);
    await expect(page.getByRole("table", { name: "Closed trades in the research account" }).getByRole("button", { name: "TEST" })).toBeVisible();
    await page.getByText(/^2 research orders/).click();
    const orders = page.getByRole("table", { name: "Paper order history" });
    const buy = orders.getByRole("row").filter({ hasText: "Buy" }).first();
    await buy.getByRole("button", { name: "TEST" }).click();
    await expect(orders.getByText("Position closed.", { exact: true })).toBeVisible();
    await expect(orders).not.toContainText(/Holding horizon|Next evidence review|Falsifier status not recorded/);
    await orders.getByText("Approval record").click();
    await expect(orders.getByText("evidencehash123", { exact: true })).toBeVisible();
    const violations = (await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze()).violations;
    expect(violations).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(1);
  }
  expect(pageErrors).toEqual([]);
});
