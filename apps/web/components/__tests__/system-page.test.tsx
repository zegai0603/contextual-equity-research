import { render, screen, within } from "@testing-library/react";
import { expect, test, vi } from "vitest";

import SystemPage from "@/app/system/page";
import { runResult } from "@/lib/system";

const api = vi.hoisted(() => ({ getHealth: vi.fn() }));
vi.mock("@/lib/api", () => api);
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));

const health = {
  status: "degraded",
  attention: ["workflow_failed:publish_daily_queue", "paper_connectivity_lock", "strategy_position_error"],
  source_revision: "abc123",
  generated_at: "2026-10-18T00:00:00Z",
  orchestrator: {
    status: "ok",
    scheduler_heartbeat_at: "2026-10-18T00:00:00Z",
    scheduler_heartbeat_age_seconds: 12.4,
    scheduler_heartbeat_max_age_seconds: 180,
  },
  workflows: {
    publish_daily_queue: { status: "failed", started_at: "2026-10-18T00:00:00Z", finished_at: null, error: "RuntimeError" },
    paper_lifecycle: { status: "succeeded", started_at: "2026-10-18T00:00:00Z", finished_at: "2026-10-18T00:01:00Z", error: null },
    daily_fundamental_refresh: {
      status: "blocked",
      started_at: "2026-10-18T00:00:00Z",
      finished_at: "2026-10-18T00:12:00Z",
      error: null,
      reason: "blocked_fundamental_backlog",
      backlog: { queued: 1490, failing: 36 },
    },
    after_close_universe_scans: {
      status: "blocked",
      started_at: "2026-10-18T00:00:00Z",
      finished_at: "2026-10-18T00:01:00Z",
      error: null,
      reason: "blocked_market_inputs",
      backlog: null,
    },
    weekly_backtest: null,
  },
  paper_control: {
    environment: "paper",
    kill_switch: "locked",
    feature_enabled: true,
    autonomous_enabled: true,
    transmission_ready: false,
    blocking_failures: ["kill_switch_locked"],
    last_control_event: {
      id: "event-1",
      action: "disable",
      reason: "automatic paper lock: portfolio_sync:ConnectError",
      reviewer: "system",
      created_at: "2026-10-18T00:00:00Z",
    },
  },
  unresolved_dead_letters: 2,
  data_counts: { active_securities: 1200, candidates: 5, paper_executions: 3, active_paper_orders: 1 },
};

test("puts trading jobs first and explains attention, the kill switch and how to stop", async () => {
  api.getHealth.mockResolvedValue({ state: "loaded", data: health, observedAt: "2026-10-18T00:00:00Z" });
  render(await SystemPage());

  const status = screen.getByLabelText("System status");
  expect(within(status).getByText("Degraded")).toBeInTheDocument();
  expect(within(status).getByText("Locked")).toBeInTheDocument();
  expect(screen.getByText("The last publish daily queue run failed.")).toBeInTheDocument();
  expect(screen.getByText(/broker could not be reached/)).toBeInTheDocument();
  expect(screen.getByText(/exit order ended unfilled/)).toBeInTheDocument();

  const trading = screen.getByRole("table", { name: "Trading jobs" });
  expect(within(trading).getByText("Paper cycle")).toBeInTheDocument();
  expect(within(trading).getByText("Every 5 minutes")).toBeInTheDocument();
  // strategy_layers is absent from this payload, so it is reported as such rather than as never run.
  expect(within(trading).getAllByText("Not reported")).toHaveLength(2);

  const feeding = screen.getByRole("table", { name: "Feeding jobs that did not succeed" });
  expect(within(feeding).queryByText("Paper cycle")).not.toBeInTheDocument();
  // A phone hides the columns between a job and its result. The line under the job carries them, then the
  // error, so the error is in the page twice and shown once at either width.
  const [inColumn, underJob] = within(feeding).getAllByText("RuntimeError");
  expect(inColumn).toHaveClass("is-wide");
  expect(underJob.closest("tr")).toHaveClass("narrowRow");
  expect(within(trading).getByText("18 Oct 2026, 8:00 am SGT · took 1 minute · Every 5 minutes").closest("tr")).toHaveClass("narrowRow");
  expect(within(feeding).getByText("Never run")).toBeInTheDocument();
  // A job that never ran has nothing for that line to add.
  expect(within(feeding).getByText("Weekly backtest").closest("tr")!.nextElementSibling).toBeNull();
  // A fundamental backlog is normal catch-up; every other block keeps its alert.
  const catchingUp = within(feeding).getByText("Catching up: 1,490 queued, 36 failing");
  expect(catchingUp).not.toHaveClass("is-alertText");
  expect(catchingUp.closest("tr")).not.toHaveClass("is-flagged");
  const blocked = within(feeding).getByText("blocked");
  expect(blocked).toHaveClass("is-alertText");
  expect(blocked.closest("tr")).toHaveClass("is-flagged");

  // Succeeded feeding jobs fold away; this payload has none, so no disclosure is shown.
  expect(screen.queryByText(/succeeded on their last run/)).not.toBeInTheDocument();
  expect(within(trading).getByText("took 1 minute")).toBeInTheDocument();
  expect(screen.getByText("abc123")).toHaveAttribute("title", "abc123");

  expect(screen.getByText("Last beat 12s ago · limit 180s")).toBeInTheDocument();
  expect(screen.getByText('make paper-stop REASON="..."')).toBeInTheDocument();
  expect(screen.getByText("Nothing else")).toBeInTheDocument();
  expect(screen.getByText("1,200")).toBeInTheDocument();
  expect(screen.getByText("$14.40")).toBeInTheDocument();
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
});

test("on the strategy server the stop follows a person's stop and research-only rows are left out", async () => {
  const ok = { status: "succeeded", started_at: "2026-11-13T15:45:33Z", finished_at: "2026-11-13T15:45:36Z", error: null };
  const server = {
    ...health,
    attention: [],
    orchestrator: { status: "missing", scheduler_heartbeat_at: null, scheduler_heartbeat_age_seconds: null, scheduler_heartbeat_max_age_seconds: 180 },
    workflows: { hourly_primary_ingestion: null, publish_daily_queue: null, paper_lifecycle: null, strategy_layers: ok, account_equity: ok, earnings_calendar_capture: ok },
    // The research feature flag is off there, which keeps the switch locked while the account trades.
    paper_control: {
      ...health.paper_control,
      feature_enabled: false,
      blocking_failures: ["paper_execution_feature_disabled"],
      last_control_event: { id: "event-2", action: "enable", reason: "automatic release after 3 clean reconciliations", reviewer: "system", created_at: "2026-10-15T05:23:27Z" },
    },
    unresolved_dead_letters: 0,
    data_counts: { active_securities: 0, candidates: 0, paper_executions: 0, active_paper_orders: 0 },
  };
  api.getHealth.mockResolvedValue({ state: "loaded", data: server, observedAt: "2026-11-14T00:00:00Z" });
  const { unmount } = render(await SystemPage());

  const status = within(screen.getByLabelText("System status"));
  expect(status.getByText("Entries").nextSibling).toHaveTextContent("On");
  expect(status.queryByText("Kill switch")).not.toBeInTheDocument();
  expect(status.queryByText("Scheduler")).not.toBeInTheDocument();
  expect(screen.getByText("On, so entries can be sent")).toBeInTheDocument();
  expect(screen.queryByText(/Locked/)).not.toBeInTheDocument();
  expect(screen.getByText("No stop or resume by a person is recorded")).toBeInTheDocument();
  expect(screen.getByText('make server-stop REASON="..."')).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Resume from the account page" })).toHaveAttribute("href", "/positions");
  expect(screen.queryByText(/make paper-/)).not.toBeInTheDocument();
  expect(screen.queryByText("Also blocking")).not.toBeInTheDocument();

  const trading = screen.getByRole("table", { name: "Trading jobs" });
  expect(within(trading).getByText("Strategy layers")).toBeInTheDocument();
  expect(within(trading).queryByText("Paper cycle")).not.toBeInTheDocument();
  // Jobs that never run there, the scheduler, Dagster and the empty counts are gone.
  expect(screen.queryByText("Never run")).not.toBeInTheDocument();
  expect(screen.getByText("All 2 jobs succeeded on their last run")).toBeInTheDocument();
  expect(screen.queryByText("Heartbeat")).not.toBeInTheDocument();
  expect(screen.queryByText("Dead letters")).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: /Open Dagster/ })).not.toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "Records" })).not.toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Release" })).toBeInTheDocument();
  unmount();

  const stop = { id: "event-3", action: "disable", reason: "checking fills", reviewer: "console:zk", created_at: "2026-11-14T01:00:00Z" };
  api.getHealth.mockResolvedValue({ state: "loaded", data: { ...server, paper_control: { ...server.paper_control, last_control_event: stop } }, observedAt: "2026-11-14T00:00:00Z" });
  render(await SystemPage());
  expect(within(screen.getByLabelText("System status")).getByText("Entries").nextSibling).toHaveTextContent("Stopped");
  expect(screen.getByText("Stopped by a person, so no new entries are sent")).toBeInTheDocument();
  expect(screen.getByText(/^Stopped by console:zk, 14 Nov 2026/)).toBeInTheDocument();
});

test("folds feeding jobs that succeeded and keeps dead letters out of the alert colour", async () => {
  const ok = { status: "succeeded", started_at: "2026-10-18T00:00:00Z", finished_at: "2026-10-18T00:00:20Z", error: null };
  api.getHealth.mockResolvedValue({
    state: "loaded",
    observedAt: "2026-10-18T00:00:00Z",
    data: { ...health, status: "ok", attention: [], source_revision: "0f17a2f3c8d85dd71343341b86ab9a3d80d79552", workflows: { paper_lifecycle: ok, account_equity: ok, nightly_reconciliation: ok } },
  });
  render(await SystemPage());

  expect(screen.getByText("No scheduled job has failed and nothing needs attention.")).toBeInTheDocument();
  expect(screen.queryByRole("table", { name: "Feeding jobs that did not succeed" })).not.toBeInTheDocument();
  expect(screen.getByText("All 2 jobs succeeded on their last run")).toBeInTheDocument();
  expect(screen.getAllByText("took under a minute").length).toBeGreaterThan(0);
  expect(screen.getByText("0f17a2f")).toBeInTheDocument();
  expect(screen.getByText("2 unresolved").closest("div")).not.toHaveClass("is-alert");
});

test.each([
  [{ queued: 1490, failing: 0 }, "Catching up: 1,490 queued"],
  [null, "Catching up"],
])("describes a fundamental backlog of %o without an alert", (backlog, text) => {
  expect(runResult({ status: "blocked", started_at: "2026-10-18T00:00:00Z", finished_at: null, error: null, reason: "blocked_fundamental_backlog", backlog })).toEqual({ text, alert: false });
});

test("makes no operational claim when health cannot be read", async () => {
  api.getHealth.mockResolvedValue({ state: "unavailable", kind: "unavailable" });
  render(await SystemPage());

  expect(within(screen.getByLabelText("System status")).getByText("Unknown")).toBeInTheDocument();
  expect(screen.getByText("System health could not be read, so nothing here says whether jobs ran.")).not.toHaveClass("srOnly");
  expect(screen.queryByRole("heading", { name: "Trading jobs" })).not.toBeInTheDocument();
  expect(screen.getByRole("alert")).toHaveTextContent("Current data unavailable: system health.");
});

test("accrues the server cost by the day from its first day", async () => {
  const { costToDate, monthlyCost } = await import("@/lib/costs");
  expect(monthlyCost()).toBeCloseTo(14.4);
  expect(costToDate("2026-11-04")).toEqual({ days: 0, amount: 0 });
  expect(costToDate("2026-11-05").days).toBe(1);
  expect(costToDate("2027-11-04").amount).toBeCloseTo(172.8);
});
