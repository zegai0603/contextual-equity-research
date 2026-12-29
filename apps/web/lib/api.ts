import "server-only";

import { cache } from "react";

import type {
  Activity,
  Health,
  PaperExecution,
  PaperExecutionControl,
  PaperEntryQueue,
  PaperStrategyScorecard,
  Performance,
  ReadFailureKind,
  ReadResult,
  StrategyHalves,
  StrategyLayers,
} from "@/lib/types";

const SERVER_API = `${(process.env.API_INTERNAL_URL ?? "http://127.0.0.1:8000").replace(/\/$/, "")}`;
const READ_TIMEOUT_MS = Number(process.env.API_READ_TIMEOUT_MS ?? 8_000);

export class ApiError extends Error {
  constructor(message: string, readonly status: number, readonly kind: ReadFailureKind = "unavailable") {
    super(message);
    this.name = "ApiError";
  }
}

export async function apiRead<T>(path: string): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${SERVER_API}${path}`, {
      cache: "no-store",
      signal: AbortSignal.timeout(READ_TIMEOUT_MS),
    });
  } catch (error) {
    const errorName = typeof error === "object" && error !== null && "name" in error ? String(error.name) : "";
    const timedOut = ["AbortError", "TimeoutError"].includes(errorName);
    throw new ApiError(timedOut ? "Current data request timed out" : "Current data is unavailable", 0, timedOut ? "timed_out" : "unavailable");
  }
  if (!response.ok) {
    const kind: ReadFailureKind = response.status === 401 || response.status === 403
      ? "denied"
      : response.status === 404
        ? "not_found"
        : "unavailable";
    throw new ApiError(kind === "denied" ? "Access to current data was denied" : `Current data is unavailable (${response.status})`, response.status, kind);
  }
  try {
    return await response.json() as T;
  } catch {
    throw new ApiError("Current data returned an invalid response", response.status, "invalid_response");
  }
}

/** The one write the console makes: the paper stop switch. Returns the API's error text on refusal. */
export async function postControl(body: { action: "disable" | "enable"; reason: string; confirmation: string; expected_latest_id?: string }): Promise<string | null> {
  try {
    const response = await fetch(`${SERVER_API}/paper-execution/control`, {
      method: "POST",
      cache: "no-store",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(READ_TIMEOUT_MS),
    });
    if (response.ok) return null;
    const detail = await response.json().then((value: { detail?: unknown }) => value.detail, () => null);
    return typeof detail === "string" ? detail : `The stop switch refused the change (${response.status}).`;
  } catch {
    // A timeout can land after the API wrote the event, so the outcome is unknown.
    return "The stop switch did not answer, so whether it changed is unknown. Reload to see its state.";
  }
}

export async function readResult<T>(path: string, validate?: (value: unknown) => value is T): Promise<ReadResult<T>> {
  try {
    const data = await apiRead<T>(path);
    if (validate && !validate(data)) return { state: "unavailable", kind: "invalid_response" };
    return { state: "loaded", data, observedAt: new Date().toISOString() };
  } catch (error) {
    if (error instanceof ApiError) return { state: "unavailable", kind: error.kind, status: error.status || undefined };
    return { state: "unavailable", kind: "unavailable" };
  }
}

const isRecord = (value: unknown): value is Record<string, unknown> => typeof value === "object" && value !== null;
const isNullableString = (value: unknown) => typeof value === "string" || value === null;

const isWorkflowHealth = (value: unknown) => value === null || (isRecord(value)
  && typeof value.status === "string"
  && typeof value.started_at === "string"
  && isNullableString(value.finished_at)
  && isNullableString(value.error));

const isHealth = (value: unknown): value is Health => isRecord(value)
  && ["ok", "degraded"].includes(String(value.status))
  && Array.isArray(value.attention)
  && value.attention.every((item) => typeof item === "string")
  && typeof value.source_revision === "string"
  && typeof value.generated_at === "string"
  && isRecord(value.orchestrator)
  && typeof value.orchestrator.status === "string"
  && isRecord(value.workflows)
  && Object.values(value.workflows).every(isWorkflowHealth)
  && isRecord(value.paper_control)
  && typeof value.paper_control.kill_switch === "string"
  && Array.isArray(value.paper_control.blocking_failures)
  && value.paper_control.blocking_failures.every((item) => typeof item === "string")
  && (value.paper_control.last_control_event === null || isRecord(value.paper_control.last_control_event))
  && typeof value.unresolved_dead_letters === "number"
  && isRecord(value.data_counts)
  && Object.values(value.data_counts).every((count) => typeof count === "number");

// Each section of a page reads what it needs; cache() dedupes the same read within one request.
export const getPaperExecutionControl = cache(async (): Promise<ReadResult<PaperExecutionControl>> => {
  const result = await readResult<PaperExecutionControl | null>("/paper-execution/control");
  return result.state === "loaded" && result.data === null
    ? { state: "unavailable", kind: "invalid_response" }
    : result as ReadResult<PaperExecutionControl>;
});
export const getPaperExecutions = cache(() =>
  readResult<PaperExecution[]>("/paper-executions?include_active=true", Array.isArray));
export const getPaperEntryQueue = cache(() =>
  readResult<PaperEntryQueue>("/paper-execution/entry-queue", (value): value is PaperEntryQueue => isRecord(value) && Array.isArray(value.items)));
export const getPaperStrategyScorecard = cache(() =>
  readResult<PaperStrategyScorecard>("/paper-execution/strategy-scorecard", (value): value is PaperStrategyScorecard => isRecord(value)
    && typeof value.realized_exit_lots === "number"
    && Array.isArray(value.paths)));
export const getHealth = cache(() => readResult<Health>("/health", isHealth));
export const getActivity = cache(() =>
  readResult<Activity>("/activity", (value): value is Activity => isRecord(value)
    && typeof value.since === "string"
    && typeof value.generated_at === "string"
    && typeof value.omitted === "number"
    && Array.isArray(value.events)
    && value.events.every((event) => isRecord(event) && typeof event.kind === "string" && typeof event.session === "string")));
export const getStrategyLayers = cache(() =>
  readResult<StrategyLayers>("/strategy-layers", (value): value is StrategyLayers => isRecord(value)
    && Array.isArray(value.layers)
    && value.layers.every((layer) => isRecord(layer) && isRecord(layer.scorecard) && isRecord(layer.exit_reasons))
    && Array.isArray(value.active_positions)
    && Array.isArray(value.latest_signals)
    && Array.isArray(value.recent_closed)));
export const getPerformance = cache(() =>
  readResult<Performance>("/performance", (value): value is Performance => isRecord(value)
    && typeof value.benchmark === "string"
    && Array.isArray(value.benchmark_closes)
    && Array.isArray(value.accounts)
    && value.accounts.every((account) => isRecord(account) && typeof account.account === "string" && Array.isArray(account.history))));
export const getStrategyHalves = cache(() =>
  readResult<StrategyHalves>("/strategy-halves", (value): value is StrategyHalves => isRecord(value)
    && Array.isArray(value.halves)
    && value.halves.every((half) => isRecord(half) && typeof half.half === "string" && Array.isArray(half.daily) && Array.isArray(half.lines))));
