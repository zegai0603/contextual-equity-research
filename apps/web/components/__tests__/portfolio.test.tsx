import { expect, test } from "vitest";

import { countActivePaperOrders, latestPositions } from "@/lib/portfolio";
import type { PaperExecution } from "@/lib/types";

import { executions } from "./fixtures";

test("keeps only the latest reconciled position per symbol", () => {
  const olderPosition: PaperExecution = {
    ...executions[0],
    id: "execution-older",
    created_at: "2026-08-10T02:00:00Z",
    last_reconciled_at: "2026-08-10T02:00:00Z",
    position_diagnostics: { ...executions[0].position_diagnostics!, cost_basis: "100.00", unrealized_pl: "-50.00", unrealized_plpc: "-0.5" },
  };
  const openOrder: PaperExecution = { ...executions[0], id: "execution-working", symbol: "WAIT", status: "new", position_diagnostics: null };

  const positions = latestPositions([olderPosition, executions[0], openOrder]);

  expect(positions.map((position) => position.id)).toEqual(["execution-1"]);
  expect(countActivePaperOrders([olderPosition, executions[0], openOrder])).toBe(1);
});

test("orders positions by open P&L without binary floating-point loss", () => {
  const position = (symbol: string, amount: string): PaperExecution => ({
    ...executions[0],
    id: `execution-${symbol}`,
    symbol,
    position_diagnostics: { ...executions[0].position_diagnostics!, symbol, cost_basis: amount, unrealized_pl: amount },
  });
  const positions = latestPositions([
    position("FRACTION", "0.10"),
    position("LARGE", "9007199254740992.20"),
    position("SMALLER", "9007199254740992.10"),
  ]);

  expect(positions.map((item) => item.symbol)).toEqual(["LARGE", "SMALLER", "FRACTION"]);
});

test("counts cancellations and reconciliation ambiguity as orders that may still fill", () => {
  const statuses = ["pending_cancel", "done_for_day", "replaced", "submission_unknown", "filled", "canceled", "expired", "rejected"];
  const orders = statuses.map((status, index) => ({ ...executions[0], id: `status-${index}`, status }));
  expect(countActivePaperOrders(orders)).toBe(4);
});
