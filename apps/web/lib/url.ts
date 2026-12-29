import type { Range } from "@/lib/daily";
import type { AccountKey } from "@/lib/trades";

export type AccountView = "performance" | "halves" | "holdings";

export const parseView = (value: unknown): AccountView => (value === "holdings" || value === "halves" ? value : "performance");

/** An account page URL that keeps the view and the day filter. */
export function accountHref(account: AccountKey, { view, filter, trades, orders }: { view?: AccountView; filter?: { range?: Range; from?: string | null; to?: string | null }; trades?: boolean; orders?: boolean } = {}) {
  const params = new URLSearchParams({ account });
  if (view && view !== "performance") params.set("view", view);
  if (filter?.range && filter.range !== "all") params.set("range", filter.range);
  if (filter?.from) params.set("from", filter.from);
  if (filter?.to) params.set("to", filter.to);
  if (trades) params.set("trades", "all");
  if (orders) params.set("orders", "all");
  return `/positions?${params}`;
}

/**
 * Rewrites the address bar's query without a navigation, so a reload or a shared link opens the
 * same view and options. A null value removes its parameter.
 */
export function replaceParams(changes: Record<string, string | null>) {
  const params = new URLSearchParams(window.location.search);
  for (const [key, value] of Object.entries(changes)) {
    if (value == null) params.delete(key);
    else params.set(key, value);
  }
  const query = params.toString();
  window.history.replaceState(null, "", `${window.location.pathname}${query ? `?${query}` : ""}`);
}
