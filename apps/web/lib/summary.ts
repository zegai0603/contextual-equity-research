import { formatClose, formatDate, formatPercent, formatUsd, label, plural, sentenceCase } from "@/lib/format";
import type { AccountSummary } from "@/lib/performance";
import type { Health, PaperExecutionControl, PaperStrategyPath } from "@/lib/types";

/** The plain-language state of one entry path against its profit gate and kill rule. */
export type PathState = { word: string; tone: "alert" | "good" | "neutral"; detail: string | null };

export function pathState(path: PaperStrategyPath): PathState {
  if (path.kill_rule.status === "tripped") {
    return {
      word: "Stopped",
      tone: "alert",
      detail: `${path.kill_rule.reason ? label(path.kill_rule.reason) : "kill rule tripped"}${path.kill_rule.tripped_at ? `, ${formatDate(path.kill_rule.tripped_at)}` : ""}`,
    };
  }
  switch (path.profit_gate.status) {
    case "passing":
      return { word: "Passing", tone: "good", detail: null };
    case "failing":
      return { word: "Failing gate", tone: "neutral", detail: "enough lots, but the lower bound or drawdown misses the gate" };
    case "benchmark_incomplete":
      return { word: "Benchmark incomplete", tone: "neutral", detail: "some exits lack sector-ETF prices" };
    default:
      return { word: "Gathering evidence", tone: "neutral", detail: null };
  }
}

const pathName = (path: PaperStrategyPath) => sentenceCase(path.path);

type HeadlineInput = {
  /** Each account's equity summary; null when account equity could not be read. */
  accounts: AccountSummary[] | null;
  benchmark: string;
  paths: PaperStrategyPath[] | null;
};

const move = (value: number) => {
  const text = formatPercent(value).replace("−", "");
  return Number(text.replace("%", "")) === 0 ? "level" : `${value > 0 ? "up" : "down"} ${text}`;
};

/** "The research account is worth $93,415, down 6.62% since the 30 Jan 2026 close, against SPY up 12.40%." */
export function accountSentence(summary: AccountSummary, benchmark: string): string {
  const worth = `The ${summary.name.toLowerCase()} is worth ${formatUsd(summary.equity, { whole: true })}`;
  if (summary.sinceStart == null || !summary.points.length) return `${worth}.`;
  const against = summary.benchmarkSinceStart == null ? "" : `, against ${benchmark} ${move(summary.benchmarkSinceStart)}`;
  return `${worth}, ${move(summary.sinceStart)} since ${formatClose(summary.points[0].session)}${against}.`;
}

/**
 * The Overview's opening sentences, built from fixed templates: each account's value and
 * return beside the benchmark, then the one fact about the entry paths that matters most.
 */
export function overviewHeadline({ accounts, benchmark, paths }: HeadlineInput): string[] {
  const sentences: string[] = accounts == null
    ? ["Account values could not be read."]
    : accounts.length
      ? accounts.map((summary) => accountSentence(summary, benchmark))
      : ["No account value has been recorded yet."];

  if (paths === null) return sentences;
  const live = paths.filter((path) => path.kill_rule.status !== "tripped");
  const stopped = paths.filter((path) => path.kill_rule.status === "tripped");
  const withStatus = (status: PaperStrategyPath["profit_gate"]["status"]) => live.filter((path) => path.profit_gate.status === status);
  const passing = withStatus("passing");
  const failing = withStatus("failing");
  const unjudged = withStatus("benchmark_incomplete");
  const gathering = withStatus("insufficient_sample");
  const has = (list: PaperStrategyPath[]) => (list.length === 1 ? "has" : "have");
  if (stopped.length) {
    sentences.push(`${listNames(stopped)} ${stopped.length === 1 ? "was" : "were"} stopped by the kill rule.`);
  } else if (passing.length) {
    sentences.push(`${listNames(passing)} ${passing.length === 1 ? "passes its" : "pass their"} profit gate.`);
  } else if (failing.length) {
    sentences.push(`${listNames(failing)} ${has(failing)} enough lots but ${failing.length === 1 ? "misses" : "miss"} the profit gate.`);
  } else if (unjudged.length) {
    sentences.push(`${listNames(unjudged)} ${has(unjudged)} enough lots, but the gate waits on sector-ETF prices for every exit.`);
  } else if (gathering.length) {
    const closest = [...gathering].sort((left, right) => right.realized_exit_lots - left.realized_exit_lots || left.path.localeCompare(right.path))[0];
    sentences.push(`No path has reached its ${closest.profit_gate.minimum_lots}-lot gate yet; ${pathName(closest)} is closest with ${closest.realized_exit_lots}.`);
  } else {
    sentences.push("No entry path has closed a trade yet.");
  }
  return sentences;
}

function listNames(paths: PaperStrategyPath[]) {
  const names = paths.map(pathName);
  return names.length <= 2 ? names.join(" and ") : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
}

export type StatusItem = { label: string; value: string; alert: boolean };

/** True on the Mac, false on the strategy server (which never runs the research cycle), null when health could not be read. */
export const researchRuns = (health: Health | null): boolean | null => (health ? health.workflows.paper_lifecycle !== null : null);

/** The strategy runner halts new entries only on a person's stop; automatic research locks do not reach it. */
export const strategyStopped = (control: PaperExecutionControl) =>
  control.last_control_event?.action === "disable" && control.last_control_event.reviewer !== "system";

const SCHEDULE = {
  strategy: "Looks for signals at 08:45 New York on trading days.",
  research: "Buys from the entry queue when a quote is at or below its limit.",
};

/**
 * Whether a stop is in force for this account, and the sentence beside the switch. A stop is the
 * last control event being a disable: an automatic lock from a failure leaves the switch on Stop
 * (`locked`, with the failure as the note), so a person can still record a stop that outlives it.
 * The strategy layers ignore the research flag and its automatic locks, and the strategy server
 * has no research account at all (`research` false), so nothing about research is said there.
 */
export function stopState(account: "research" | "strategy", control: PaperExecutionControl, research: boolean | null): { stopped: boolean; locked?: boolean; note: string } {
  const last = control.last_control_event;
  const stopped = account === "research" ? last?.action === "disable" : strategyStopped(control);
  if (stopped && last) return { stopped, note: `Stopped ${formatDate(last.created_at)}: ${last.reason}` };
  const blocking = control.blocking_failures.filter((failure) => failure !== "kill_switch_locked").map(label).join(", ");
  if (account === "research" && control.kill_switch === "locked") {
    return { stopped, locked: true, note: blocking ? `New entries are off: ${blocking}.` : "No control event is recorded, so new entries stay off." };
  }
  if (research === true && control.kill_switch === "locked") {
    const why = last?.action === "disable" ? `paused automatically (${last.reason})` : `off (${blocking || "no reason recorded"})`;
    return { stopped, note: `Research orders are ${why}; this account keeps trading.` };
  }
  const resumed = last?.action === "enable" && last.reviewer !== "system" ? ` Resumed ${formatDate(last.created_at)}.` : "";
  return { stopped, note: `${SCHEDULE[account]}${resumed}` };
}

/**
 * The overview's status tiles. Without the research account (the strategy server) only the
 * strategy's own stop and its job apply: the research flag, orders, cycle and Dagster do not run there.
 * When health could not be read (`research` null) the machine is unknown: a person's stop holds
 * on either machine, and any other lock is left as unknown instead of a research reason.
 */
export function statusItems(control: PaperExecutionControl | null, health: Health | null, activeOrders: number | null, research: boolean | null = true): StatusItem[] {
  const items: StatusItem[] = [];
  if (research === null) {
    // A lock that is not a person's stop is a research lock on the Mac and only the research flag on the server.
    if (control && strategyStopped(control)) items.push({ label: "Entries", value: "Stopped", alert: true });
    else if (!control || control.kill_switch === "locked" || !control.transmission_ready) items.push({ label: "Entries", value: "State unknown", alert: true });
    else items.push({ label: "Entries", value: "On", alert: false });
    items.push({ label: "Health", value: "Unknown", alert: true });
    return items;
  }
  if (!research) {
    items.push(control ? { label: "Entries", value: strategyStopped(control) ? "Stopped" : "On", alert: strategyStopped(control) } : { label: "Entries", value: "State unknown", alert: true });
    const run = health?.workflows.strategy_layers;
    if (run) items.push({ label: "Strategy layers", value: `${run.status === "running" ? "Running since" : "Last ran"} ${formatDate(run.finished_at ?? run.started_at)}`, alert: run.status === "failed" || run.status.startsWith("blocked") });
    return items;
  }
  if (!control) {
    items.push({ label: "Entries", value: "State unknown", alert: true });
  } else if (control.kill_switch === "locked" || !control.transmission_ready) {
    const reasons = control.blocking_failures.filter((failure) => failure !== "kill_switch_locked");
    const why = reasons.length ? `: ${reasons.map(label).join(", ")}` : "";
    items.push({ label: "Entries", value: `Stopped${why}`, alert: true });
  } else {
    items.push({ label: "Entries", value: "On", alert: false });
  }
  const stopped = !control || control.kill_switch === "locked" || !control.transmission_ready;
  if (activeOrders === null) {
    items.push({ label: "Resting orders", value: "Unknown", alert: true });
  } else if (activeOrders > 0 && stopped) {
    // Stopping new entries never cancels orders already at the broker.
    items.push({ label: "Resting orders", value: `${activeOrders}, still live at the broker`, alert: true });
  } else {
    items.push({ label: "Resting orders", value: String(activeOrders), alert: false });
  }
  for (const [name, title] of [["paper_lifecycle", "Paper cycle"], ["strategy_layers", "Strategy layers"]] as const) {
    if (!health) continue;
    const run = health.workflows[name];
    if (run === undefined) continue;
    if (run === null) {
      items.push({ label: title, value: "Never run", alert: false });
    } else if (run.status === "failed" || run.status.startsWith("blocked")) {
      items.push({ label: title, value: `${label(run.status)} ${formatDate(run.started_at)}`, alert: true });
    } else {
      items.push({ label: title, value: `${run.status === "running" ? "Running since" : "Last ran"} ${formatDate(run.finished_at ?? run.started_at)}`, alert: false });
    }
  }
  if (health && health.orchestrator.status !== "ok") {
    items.push({ label: "Scheduler", value: label(health.orchestrator.status), alert: true });
  }
  return items;
}

/** One sentence per entry path: where it stands against its gate, in the gate's own terms. */
export function pathSentence(path: PaperStrategyPath): string {
  const name = pathName(path);
  const lots = path.realized_exit_lots;
  const gate = path.profit_gate;
  const bound = path.net_excess_return_lower_bound;
  const boundText = bound == null ? null : formatPercent(bound, { signed: true });
  if (path.kill_rule.status === "tripped") {
    const when = path.kill_rule.tripped_at ? ` on ${formatDate(path.kill_rule.tripped_at)}` : "";
    const why = path.kill_rule.reason === "drawdown_above_limit"
      ? "its drawdown passed the kill limit"
      : path.kill_rule.reason === "cumulative_net_excess_below_floor"
        ? "its net excess over the sector benchmark fell below the floor"
        : "a kill condition was met";
    return `${name} was stopped by the kill rule${when}: ${why}.`;
  }
  switch (gate.status) {
    case "passing":
      return `${name} passes its gate with ${plural(lots, "closed lot")} and a lower bound of ${boundText}.`;
    case "failing":
      return `${name} has enough lots but misses the gate: the lower bound is ${boundText ?? "not measured"} and drawdown is ${formatPercent(path.drawdown_to_capital)} against a ${formatPercent(gate.maximum_drawdown_to_capital)} limit.`;
    case "benchmark_incomplete": {
      const missing = lots - path.benchmarked_exit_lots;
      return `${name} has ${plural(lots, "closed lot")}, but ${plural(missing, "exit")} ${missing === 1 ? "lacks" : "lack"} sector-ETF prices, so the gate cannot be judged yet.`;
    }
    default: {
      const remaining = Math.max(0, gate.minimum_lots - lots);
      const bounded = boundText ? ` Its lower bound is ${boundText}; the gate is judged after ${plural(remaining, "more lot")}.` : ` It is judged after ${plural(remaining, "more lot")}.`;
      return `${name} has ${lots} of ${gate.minimum_lots} lots.${bounded}`;
    }
  }
}
