import { afterEach, describe, expect, test, vi } from "vitest";

import { getPaperExecutions, getHealth, getPaperExecutionControl, postControl, readResult } from "@/lib/api";
import { formatPrice, formatUsd } from "@/lib/format";

afterEach(() => vi.unstubAllGlobals());

describe("financial API read states", () => {
  test("rounds prices to the broker tick and money exactly", () => {
    expect(formatPrice("8.50")).toBe("$8.50");
    expect(formatPrice("9.3")).toBe("$9.30");
    expect(formatPrice("9.3325")).toBe("$9.33");
    expect(formatPrice(111.85000000000001)).toBe("$111.85");
    expect(formatPrice("158.92222999999998")).toBe("$158.92");
    expect(formatPrice("0.12345")).toBe("$0.1235");
    expect(formatPrice("1250")).toBe("$1,250.00");
    expect(formatUsd("4991.55")).toBe("$4,991.55");
    expect(formatUsd("-187.250")).toBe("−$187.25");
    expect(formatUsd("28.515501999999998")).toBe("$28.52");
    expect(formatUsd("1263.889998")).toBe("$1,263.89");
    expect(formatUsd("9007199254740992.305")).toBe("$9,007,199,254,740,992.31");
    expect(formatUsd("-0.004")).toBe("$0.00");
  });

  test.each([
    [403, "denied"],
    [500, "unavailable"],
  ] as const)("classifies HTTP %s without inventing a fallback", async (status, kind) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: "test" }), { status })));
    await expect(readResult<unknown[]>("/test")).resolves.toMatchObject({ state: "unavailable", kind });
  });

  test("classifies invalid JSON and recovers on the next verified read", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response("not json", { status: 200, headers: { "content-type": "application/json" } }))
      .mockResolvedValueOnce(new Response(JSON.stringify([{ id: "verified" }]), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    await expect(readResult<unknown[]>("/test", Array.isArray)).resolves.toMatchObject({ state: "unavailable", kind: "invalid_response" });
    await expect(readResult<unknown[]>("/test", Array.isArray)).resolves.toMatchObject({ state: "loaded", data: [{ id: "verified" }] });
  });

  test("a control write that does not answer is reported as unknown, never as unchanged", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new DOMException("timed out", "TimeoutError")));
    const error = await postControl({ action: "disable", reason: "checking", confirmation: "" });
    expect(error).toMatch(/unknown\. Reload/);
    expect(error).not.toMatch(/Nothing changed/);
  });

  test("classifies a bounded timeout", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new DOMException("timed out", "TimeoutError")));
    await expect(readResult<unknown>("/test")).resolves.toMatchObject({ state: "unavailable", kind: "timed_out" });
  });

  test("treats null execution control as invalid and fail-closed", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("null", { status: 200 })));
    await expect(getPaperExecutionControl()).resolves.toMatchObject({ state: "unavailable", kind: "invalid_response" });
  });

  test("rejects an incomplete health payload instead of rendering an operational claim", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ status: "ok", attention: [] }), { status: 200 })));
    await expect(getHealth()).resolves.toMatchObject({ state: "unavailable", kind: "invalid_response" });
  });

  test("accepts a complete health payload", async () => {
    const health = {
      status: "degraded",
      attention: ["scheduler_heartbeat_stale"],
      source_revision: "abc123",
      generated_at: "2026-10-18T00:00:00Z",
      orchestrator: { status: "stale", scheduler_heartbeat_at: null, scheduler_heartbeat_age_seconds: 600, scheduler_heartbeat_max_age_seconds: 180 },
      workflows: { paper_lifecycle: null, publish_daily_queue: { status: "failed", started_at: "2026-10-18T00:00:00Z", finished_at: null, error: "boom" } },
      paper_control: { kill_switch: "locked", blocking_failures: ["kill_switch_locked"], last_control_event: null },
      unresolved_dead_letters: 0,
      data_counts: { candidates: 0 },
    };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(health), { status: 200 })));
    await expect(getHealth()).resolves.toMatchObject({ state: "loaded", data: { status: "degraded" } });

    const withoutFailures = { ...health, paper_control: { kill_switch: "locked", last_control_event: null } };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(withoutFailures), { status: 200 })));
    await expect(getHealth()).resolves.toMatchObject({ state: "unavailable", kind: "invalid_response" });
  });
});

test("paper monitor requests current safety rows beyond bounded history", async () => {
  const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(new Response("[]", { status: 200 })));
  vi.stubGlobal("fetch", fetchMock);
  await getPaperExecutions();
  expect(fetchMock).toHaveBeenNthCalledWith(1, expect.stringContaining("/paper-executions?include_active=true"), expect.any(Object));
});
