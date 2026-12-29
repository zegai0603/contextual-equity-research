import { formatPercent, formatSession, formatUsd, plural, sentenceCase } from "@/lib/format";
import type { PaperStrategyPath, RegimeSession, StrategyLayer, StrategyLayers, StrategyPosition } from "@/lib/types";

export const REGIME = { risk_on: "Risk-on", risk_off: "Risk-off" } as const;

export const layerName = (layer: string) => sentenceCase(layer);

/** Which layer the regime switches on, in a sentence a reader can check against the S&P 500. */
export function regimeSentence(view: StrategyLayers): string {
  if (!view.regime) return "No run has recorded the market regime yet.";
  const trading = view.layers.find((layer) => layer.trades_in.includes(view.regime!));
  const side = view.regime === "risk_on" ? "above" : "below";
  const when = view.regime_as_of ? ` on ${formatSession(view.regime_as_of)}` : "";
  return `The S&P 500 closed ${side} its 200-session average${when}, so ${trading ? layerName(trading.layer) : "no layer"} takes new signals.`;
}

/** What switches a layer on, and what it trades. */
export function layerRule(layer: StrategyLayer): string {
  const when = layer.trades_in.length === 1
    ? `while the S&P 500 is ${layer.trades_in[0] === "risk_on" ? "above" : "below"} its 200-session average`
    : layer.trades_in.length
      ? "whether the S&P 500 is above or below its 200-session average"
      : "in no regime: it takes no new signals";
  return `Trades post-earnings drift as plain longs ${when}.`;
}

export type RegimeRun = { regime: RegimeSession["regime"]; from: string; to: string; sessions: number };

/** Consecutive sessions in the same regime, oldest first. */
export function regimeRuns(history: RegimeSession[]): RegimeRun[] {
  const runs: RegimeRun[] = [];
  for (const day of history) {
    const last = runs.at(-1);
    if (last?.regime === day.regime) {
      last.to = day.session;
      last.sessions += 1;
    } else {
      runs.push({ regime: day.regime, from: day.session, to: day.session, sessions: 1 });
    }
  }
  return runs;
}

/** Sessions spent in each regime. */
export function regimeCounts(history: RegimeSession[]): Record<RegimeSession["regime"], number> {
  const counts = { risk_on: 0, risk_off: 0 };
  for (const day of history) counts[day.regime] += 1;
  return counts;
}

/** The layer that takes new signals in a regime. */
export const tradingLayer = (view: StrategyLayers, regime: RegimeSession["regime"]) =>
  view.layers.find((layer) => layer.trades_in.includes(regime));

/**
 * What the ribbon shows, in sentences: the split up to its last session, any layer left idle,
 * the latest run, a disagreement with the regime the run recorded, and a short span.
 */
export function regimeHistorySentences(view: StrategyLayers): string[] {
  const history = view.regime_history;
  if (!history.length) {
    return [view.benchmark_sessions
      ? `Only ${plural(view.benchmark_sessions, "consecutive SPY close")} ${view.benchmark_sessions === 1 ? "is" : "are"} stored, and the first 200-session average needs 200.`
      : "No SPY daily closes are stored, so the regime history cannot be drawn."];
  }
  const counts = regimeCounts(history);
  const last = history.at(-1)!;
  const sentences = [
    `Over the ${plural(history.length, "session")} to ${formatSession(last.session)} the S&P 500 closed above its 200-session average on ${counts.risk_on} and below it on ${counts.risk_off}.`,
  ];
  for (const layer of view.layers) {
    if (layer.trades_in.length === 1 && !counts[layer.trades_in[0]]) {
      sentences.push(`${layerName(layer.layer)} trades only ${layer.trades_in[0] === "risk_on" ? "above" : "below"} the average, so it had no session to take signals in.`);
    }
  }
  const latest = regimeRuns(history).at(-1)!;
  sentences.push(latest.sessions === history.length
    ? `Every one was ${REGIME[latest.regime].toLowerCase()}.`
    : `The last ${plural(latest.sessions, "session")} ${latest.sessions === 1 ? "was" : "were"} ${REGIME[latest.regime].toLowerCase()}, from ${formatSession(latest.from)}.`);
  const recorded = view.regime_as_of ? history.find((day) => day.session === view.regime_as_of) : undefined;
  if (recorded && view.regime && recorded.regime !== view.regime) {
    sentences.push(`Stored closes read ${formatSession(recorded.session)} as ${REGIME[recorded.regime].toLowerCase()}, but the run's own bars read it as ${REGIME[view.regime].toLowerCase()}, and the run's reading is the one that traded.`);
  }
  if (history.length < view.ribbon_sessions) {
    sentences.push(`Consecutive stored SPY closes reach back ${plural(view.benchmark_sessions, "session")}, so this starts ${formatSession(history[0].session)} rather than a year back.`);
  }
  return sentences;
}

const SKIPS: Record<string, string> = {
  no_free_slot: "No free slot",
  position_held: "Already held",
  layer_killed: "Layer stopped by its kill rule",
  earnings_calendar_unavailable: "Earnings calendar unavailable",
};

const CANCELS: Record<string, string> = {
  entry_window_missed: "Missed the opening auction",
  paper_stop: "New entries were stopped",
  no_price: "No price to size it",
  below_one_share: "Too small for one share",
  entry_unfilled: "Entry did not fill",
  no_entry_bar: "No bar on the entry day",
  no_capital: "Not enough cash for it",
  strategy_account_closed: "Old account takes no new positions",
};

export const EXIT_REASONS: Record<string, string> = {
  time: "Hold ended",
  stop: "Stop",
  next_report: "Next report",
};

function reasonText(reason: string, known: Record<string, string>) {
  if (known[reason]) return known[reason];
  const report = /^earnings_report_within_(\d+)_sessions:(\d{4}-\d{2}-\d{2})$/.exec(reason);
  if (report) return `Reports ${formatSession(report[2])}, within ${report[1]} sessions`;
  return sentenceCase(reason);
}

export const skipText = (reason: string | null) => reasonText(reason ?? "skipped", SKIPS);
export const cancelText = (reason: string | null) => reasonText(reason ?? "cancelled", CANCELS);

/** A signal's outcome: taken, or why not. */
export function signalOutcome(position: StrategyPosition): { word: "Taken" | "Skipped" | "Cancelled"; text: string; taken: boolean } {
  if (position.status === "skipped") return { word: "Skipped", text: skipText(position.skip_reason), taken: false };
  // A cancelled signal was taken, then its entry failed or was stopped.
  if (position.status === "cancelled") return { word: "Cancelled", text: cancelText(position.cancel_reason), taken: false };
  const taken = { word: "Taken" as const, taken: true };
  if (position.status === "pending") return { ...taken, text: `Entering at the open, ${formatSession(position.entry_date)}` };
  if (position.status === "error") return { ...taken, text: position.error ? sentenceCase(position.error) : "Needs attention" };
  if (position.status === "closed") return { ...taken, text: `Closed ${formatSession(position.exit_date)}` };
  return { ...taken, text: position.status === "closing" ? "Exiting" : "Held" };
}

/** The strategy layers' held positions, on either account: open, entering, exiting or stuck. */
export const heldPositions = (view: StrategyLayers) => view.active_positions.filter((position) => position.status !== "pending");

/** False for a position on the old strategy account: its money is not in the account shown, so totals leave it out. */
export const inAccount = (item: { strategy?: StrategyPosition }) => !item.strategy?.old_account;

/** Slots the mix account has taken, as the runner counts them: each position held or entering, less one whose stop has filled. */
export const slotsUsed = (view: StrategyLayers) => view.active_positions
  .filter((position) => !position.old_account && position.status !== "error" && !(position.status === "closing" && position.exit_reason === "stop")).length;

/** "35% idle, 5 of 15 slots": cash as a share of the account, and for the strategy account its slots. */
export function idleText(cash: string | null | undefined, equity: string | null | undefined, view: StrategyLayers | null = null): string | null {
  const share = cash == null || equity == null ? NaN : Number(cash) / Number(equity);
  return [Number.isFinite(share) ? `${Math.round(share * 100)}% idle` : null, view?.slots ? `${slotsUsed(view)} of ${view.slots} slots` : null]
    .filter(Boolean).join(", ") || null;
}

/** The overlay is at 2x only while SPY's 20-session volatility is under this (overlay_layer.MAX_VOLATILITY). */
export const OVERLAY_MAX_VOLATILITY = 0.25;

/** A fund's share of the overlay's money in words; the rule's shares are all sixths. */
export const overlayShare = (share: number) => ({ 6: "all", 4: "two thirds", 3: "half", 1: "one sixth" })[Math.round(share * 6)] ?? formatPercent(share);

/**
 * "two thirds UPRO, one sixth IEF, one sixth GLDM": the mix the overlay is set to on a rebalance.
 * An API from before the sleeve sends no targets; the page must still render during a mixed deploy.
 */
export const overlayMix = (targets: Record<string, number> = {}) => Object.entries(targets).map(([fund, share]) => `${overlayShare(share)} ${fund}`).join(", ");

/** "Entries have filled 0.45% above the open on average over 12 fills. Priced at the open, the account would hold $41 more. …", or null before the first broker fill. */
export function entryFillSentence(fills?: StrategyLayers["entry_fills"]): string | null {
  // An API from before this field sends none; the page must still render during a mixed deploy.
  const mean = fills?.mean_above_open;
  if (!fills?.count || mean == null) return null;
  const cost = fills.cost_above_open;
  const atOpen = cost == null ? "" : ` Priced at the open, the account would hold ${formatUsd(Math.abs(cost), { whole: true })} ${cost < 0 ? "less" : "more"}.`;
  return `Entries have filled ${Math.abs(mean * 100).toFixed(2)}% ${mean < 0 ? "below" : "above"} the open on average over ${plural(fills.count, "fill")}.${atOpen} The tests assumed 0.3% to 0.7%.`;
}

/** A reaction's rank against the trailing two earnings seasons, as the share it beat. */
export const rankText = (rank: number | null) => (rank == null ? "Not recorded" : `Top ${Math.max(1, Math.round((1 - rank) * 100))}%`);

/**
 * The paths the Overview headline weighs. A layer joins once it has closed a lot or tripped its
 * kill rule, so an empty layer is never named closest to its gate. Without the research
 * scorecard only a stopped layer is safe to name, since nothing else can be ranked.
 */
export function headlinePaths(research: PaperStrategyPath[] | null, layers: StrategyLayer[] | null): PaperStrategyPath[] | null {
  const scored = (layers ?? []).map((layer) => layer.scorecard);
  if (research === null) {
    const stopped = scored.filter((path) => path.kill_rule.status === "tripped");
    return stopped.length ? stopped : null;
  }
  return [...research, ...scored.filter((path) => path.realized_exit_lots > 0 || path.kill_rule.status === "tripped")];
}
