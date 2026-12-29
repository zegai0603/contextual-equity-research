import { label, sentenceCase } from "@/lib/format";
import type { Health, WorkflowHealth } from "@/lib/types";

/** Health attention codes as sentences a person can act on. Unknown codes fall back to their label. */
export function attentionText(item: string): string {
  const [code, subject] = item.split(":", 2);
  switch (code) {
    case "workflow_failed":
      return `The last ${label(subject ?? "workflow")} run failed.`;
    case "workflow_blocked":
      return `The last ${label(subject ?? "workflow")} run was blocked.`;
    case "scheduler_heartbeat_stale":
      return "The scheduler heartbeat is late, so scheduled jobs may not be starting.";
    case "scheduler_heartbeat_missing":
      return "The scheduler has never recorded a heartbeat.";
    case "scheduler_heartbeat_unavailable":
      return "The scheduler heartbeat could not be read.";
    case "paper_connectivity_lock":
      return "New entries are locked because the broker could not be reached. The lock releases on its own once the broker answers.";
    case "paper_automatic_lock":
      return "New entries were locked automatically. Read the reason under Stopping trading before resuming.";
    case "paper_reconciliation_blocked":
      return "An order could not be reconciled with the broker, which blocks new entries.";
    case "funnel_stalled":
      return `No ${label(subject ?? "output")} since the last close, though the previous ten sessions usually had some. A check is likely holding everything.`;
    case "fundamental_backlog_not_shrinking":
      return "The fundamentals refresh backlog is no smaller than a day ago, so it is not catching up.";
    case "strategy_layers_blocked":
      return "The last strategy run was blocked: an account's keys are missing or a position's order step failed. Its positions may be unmanaged.";
    case "strategy_layer_killed":
      return `The ${label(subject ?? "strategy")} layer's kill rule tripped, so it takes no new entries. Nothing releases it automatically.`;
    case "strategy_position_error":
      return "A strategy position's exit order ended unfilled, so its shares have no exit. Close it in the Alpaca Paper dashboard.";
    default:
      return label(item);
  }
}

type Job = { name: string; title: string; schedule?: string };

/** The two jobs that place and manage trades, with their schedules (orchestration/definitions.py; the strategy server's crontab for the layers). */
export const TRADING_JOBS: Job[] = [
  { name: "paper_lifecycle", title: "Paper cycle", schedule: "Every 5 minutes" },
  { name: "strategy_layers", title: "Strategy layers", schedule: "08:45, 09:45, 10:45 and 11:15 New York, trading days" },
];

export type JobRow = Job & { run: WorkflowHealth | null; known: boolean };

/** Split the health workflows into the trading jobs and everything that feeds or maintains them. */
export function groupJobs(workflows: Health["workflows"]): { trading: JobRow[]; feeding: JobRow[] } {
  const tradingNames = new Set(TRADING_JOBS.map((job) => job.name));
  const trading = TRADING_JOBS.map((job) => ({ ...job, run: workflows[job.name] ?? null, known: job.name in workflows }));
  const feeding = Object.entries(workflows)
    .filter(([name]) => !tradingNames.has(name))
    .map(([name, run]) => ({ name, title: sentenceCase(name), run, known: true }));
  return { trading, feeding };
}

export function runResult(run: WorkflowHealth | null): { text: string; alert: boolean } {
  if (!run) return { text: "Never run", alert: false };
  // Bounded fundamental passes stop with issuers still queued on most days; that is normal catch-up, not an outage.
  if (run.status === "blocked" && run.reason === "blocked_fundamental_backlog") {
    if (!run.backlog) return { text: "Catching up", alert: false };
    const { queued, failing } = run.backlog;
    const failingText = failing > 0 ? `, ${failing.toLocaleString("en")} failing` : "";
    return { text: `Catching up: ${queued.toLocaleString("en")} queued${failingText}`, alert: false };
  }
  if (run.status === "failed" || run.status.startsWith("blocked")) return { text: label(run.status), alert: true };
  return { text: label(run.status), alert: false };
}
