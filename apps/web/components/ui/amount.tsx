import { direction, formatPercent, formatUsd } from "@/lib/format";

/** A signed dollar amount; colour follows the sign, and the sign is always printed. */
export function Amount({ value, whole = false }: { value?: string | null; whole?: boolean }) {
  return <span className={`amount is-${direction(value)}`}>{formatUsd(value, { signed: true, whole })}</span>;
}

export function Ratio({ value }: { value?: string | number | null }) {
  const tone = value == null || value === "" ? "flat" : Number(value) > 0 ? "gain" : Number(value) < 0 ? "loss" : "flat";
  return <span className={`amount is-${tone}`}>{formatPercent(value, { signed: true })}</span>;
}
