import type { PaperExecution } from "@/lib/types";

const TERMINAL_PAPER_ORDER_STATUSES = new Set(["filled", "canceled", "expired", "rejected"]);

/** An order that may still fill: anything the broker has not finished, including cancels in flight. */
export const isActivePaperOrder = (execution: PaperExecution) => !TERMINAL_PAPER_ORDER_STATUSES.has(execution.status);

export function countActivePaperOrders(executions: PaperExecution[]) {
  return executions.filter(isActivePaperOrder).length;
}

export type ReconciledPaperExecution = PaperExecution & {
  position_diagnostics: NonNullable<PaperExecution["position_diagnostics"]> & {
    cost_basis: string;
    unrealized_pl: string;
  };
};

type ExactDecimal = {
  coefficient: bigint;
  scale: number;
};

function powerOfTen(exponent: number): bigint {
  return BigInt(10) ** BigInt(exponent);
}

function parseDecimal(value: string): ExactDecimal {
  const match = /^([+-]?)(\d+)(?:\.(\d+))?$/.exec(value.trim());
  if (!match) {
    throw new Error(`Invalid decimal value: ${value}`);
  }
  const fraction = match[3] ?? "";
  const coefficient =
    BigInt(`${match[2]}${fraction}`) * (match[1] === "-" ? BigInt(-1) : BigInt(1));
  return { coefficient, scale: fraction.length };
}

function rescale(value: ExactDecimal, scale: number): bigint {
  return value.coefficient * powerOfTen(scale - value.scale);
}

function addDecimals(left: ExactDecimal, right: ExactDecimal): ExactDecimal {
  const scale = Math.max(left.scale, right.scale);
  return { coefficient: rescale(left, scale) + rescale(right, scale), scale };
}

function formatDecimal(value: ExactDecimal): string {
  const negative = value.coefficient < BigInt(0);
  const digits = (negative ? -value.coefficient : value.coefficient).toString();
  if (value.scale === 0) {
    return `${negative ? "-" : ""}${digits}`;
  }
  const padded = digits.padStart(value.scale + 1, "0");
  const split = padded.length - value.scale;
  return `${negative ? "-" : ""}${padded.slice(0, split)}.${padded.slice(split)}`;
}

/** The exact difference of two decimal strings, as a decimal string. */
export function decimalDifference(left: string, right: string): string {
  const subtrahend = parseDecimal(right);
  return formatDecimal(addDecimals(parseDecimal(left), { ...subtrahend, coefficient: -subtrahend.coefficient }));
}

function compareAbsoluteDecimals(left: string, right: string): number {
  const leftValue = parseDecimal(left);
  const rightValue = parseDecimal(right);
  const scale = Math.max(leftValue.scale, rightValue.scale);
  const leftMagnitude = rescale(leftValue, scale);
  const rightMagnitude = rescale(rightValue, scale);
  const absoluteLeft = leftMagnitude < BigInt(0) ? -leftMagnitude : leftMagnitude;
  const absoluteRight = rightMagnitude < BigInt(0) ? -rightMagnitude : rightMagnitude;
  return absoluteLeft < absoluteRight ? -1 : absoluteLeft > absoluteRight ? 1 : 0;
}

function reconciliationTime(execution: PaperExecution): number {
  return new Date(execution.last_reconciled_at ?? execution.created_at).getTime();
}

function hasPositionDiagnostics(
  execution: PaperExecution,
): execution is ReconciledPaperExecution {
  return execution.position_diagnostics != null
    && typeof execution.position_diagnostics.cost_basis === "string"
    && typeof execution.position_diagnostics.unrealized_pl === "string";
}

/** The latest reconciled position per symbol, largest open P&L first, carrying the newest case check. */
export function latestPositions(executions: PaperExecution[]): ReconciledPaperExecution[] {
  const latestBySymbol = new Map<string, ReconciledPaperExecution>();
  const caseCheckBySymbol = new Map<string, PaperExecution>();

  for (const execution of executions) {
    if (execution.case_check) {
      const previousCaseCheck = caseCheckBySymbol.get(execution.symbol);
      if (!previousCaseCheck || reconciliationTime(execution) > reconciliationTime(previousCaseCheck)) {
        caseCheckBySymbol.set(execution.symbol, execution);
      }
    }
    if (!hasPositionDiagnostics(execution)) {
      continue;
    }

    const previous = latestBySymbol.get(execution.symbol);
    if (!previous || reconciliationTime(execution) > reconciliationTime(previous)) {
      latestBySymbol.set(execution.symbol, execution);
    }
  }

  return [...latestBySymbol.values()].map((execution) => {
    const caseExecution = caseCheckBySymbol.get(execution.symbol);
    return !execution.case_check && caseExecution?.case_check
      ? { ...execution, case_check: caseExecution.case_check }
      : execution;
  }).sort(
    (left, right) =>
      compareAbsoluteDecimals(
        right.position_diagnostics.unrealized_pl,
        left.position_diagnostics.unrealized_pl,
      ),
  );
}
