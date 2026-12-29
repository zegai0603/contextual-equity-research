import type { Unit } from "@/lib/daily";
import { formatPercent, formatUsd } from "@/lib/format";

/** Signed whole dollars from a number: "+$1,000". */
export const money = (value: number) => formatUsd(value.toFixed(2), { signed: true, whole: true });
/** The gain or loss class for a dollar amount; under a dollar either way is neither. */
export const tone = (value: number) => (Math.round(value) < 0 ? "is-loss" : Math.round(value) > 0 ? "is-gain" : undefined);
export const percent = (value: number) => formatPercent(value, { signed: true });
/** A difference between two returns, in points: "+0.48 pts". */
export const points = (value: number) => percent(value).replace("%", " pts");

/** The dollars-or-percent switch, shared by the charts and the calendar. */
export const UNITS: { value: Unit; label: string; name: string }[] = [{ value: "usd", label: "$", name: "Dollars" }, { value: "pct", label: "%", name: "Percent" }];
