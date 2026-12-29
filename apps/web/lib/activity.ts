import { formatPrice, label, sentenceCase } from "@/lib/format";
import { cancelText, EXIT_REASONS, layerName, skipText } from "@/lib/strategy";
import type { Activity, ActivityEvent } from "@/lib/types";

const RESEARCH_EXITS: Record<string, string> = {
  base_value_target_resting_limit: "target reached",
  base_value_target_reached: "target reached",
};

const DAY_MS = 86_400_000;

/** The New York calendar date of an instant, as YYYY-MM-DD. */
const newYorkDate = (value: string) =>
  new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }).format(new Date(value));

const weekday = (session: string) =>
  new Intl.DateTimeFormat("en-SG", { weekday: "long", timeZone: "UTC" }).format(new Date(`${session}T00:00:00Z`));

/** "yesterday" when the window began the day before, otherwise the weekday it began on. */
export function activityWindow(activity: Activity): string {
  const today = Date.parse(`${newYorkDate(activity.generated_at)}T00:00:00Z`);
  const since = Date.parse(`${activity.since}T00:00:00Z`);
  return today - since === DAY_MS ? "yesterday" : weekday(activity.since);
}

export type ActivityLine = {
  subject: string;
  text: string;
  /** The closed lot's net return, shown signed after the text. */
  lotReturn: number | null;
  /** Account and path, or null for a stop that covers both accounts. */
  source: string | null;
  alert: boolean;
};

const shares = (event: ActivityEvent) => (event.quantity == null ? "" : ` ${event.quantity.toLocaleString("en")} sh`);
const at = (event: ActivityEvent) => (event.price == null ? "" : ` at ${formatPrice(event.price)}`);

function pathLabel(event: ActivityEvent): string | null {
  if (!event.account) return null;
  const account = event.account === "research" ? "Research" : "Strategy";
  if (!event.path) return account;
  return `${account} · ${event.account === "strategy" ? layerName(event.path) : sentenceCase(event.path)}`;
}

function exitText(event: ActivityEvent): string {
  if (!event.reason) return "";
  const known = event.account === "strategy" ? EXIT_REASONS[event.reason]?.toLowerCase() : RESEARCH_EXITS[event.reason];
  return `, ${known ?? label(event.reason)}`;
}

/** One feed line in fixed words; the subject is the ticker, the path, or "Trading". */
export function activityLine(event: ActivityEvent): ActivityLine {
  const line = { subject: event.ticker ?? "", lotReturn: null, source: pathLabel(event), alert: false };
  switch (event.kind) {
    case "queued":
      return { ...line, text: "Signal taken, entering at the open" };
    case "bought":
      return {
        ...line,
        text: event.account === "strategy" && event.quantity == null
          ? `Entered${at(event)} at the open, in shadow`
          : `Bought${shares(event)}${at(event)}${event.account === "strategy" ? " at the open" : ""}`,
      };
    case "sold":
      return { ...line, text: `Sold${shares(event)}${at(event)}${exitText(event)}`, lotReturn: event.lot_return };
    case "skipped":
      return { ...line, text: `Skipped: ${skipText(event.reason)}` };
    case "cancelled":
      return { ...line, text: `Cancelled: ${cancelText(event.reason)}` };
    case "rejected":
      return { ...line, text: `${event.reason === "sell" ? "Sell" : "Buy"} order rejected`, alert: true };
    case "killed":
      return {
        ...line,
        subject: event.path ? sentenceCase(event.path) : "Path",
        text: `Kill rule tripped${event.reason ? ` on ${label(event.reason)}` : ""}. It takes no new entries.`,
        alert: true,
      };
    case "stopped":
    case "resumed": {
      const because = event.reason ? `: ${event.reason}` : "";
      // An automatic connectivity lock covers only the research account and releases itself.
      if (event.account === "research") {
        return { ...line, subject: "Trading", text: `Research entries ${event.kind === "stopped" ? "locked" : "unlocked"} automatically${because}`, alert: event.kind === "stopped" };
      }
      return event.kind === "stopped"
        ? { ...line, subject: "Trading", text: `New entries stopped on both accounts by ${event.actor ?? "an operator"}${because}`, alert: true }
        : { ...line, subject: "Trading", text: `New entries resumed by ${event.actor ?? "an operator"}${because}` };
    }
  }
}

const newYorkDay = new Intl.DateTimeFormat("en-SG", { day: "numeric", month: "short", timeZone: "America/New_York" });
const sessionDay = new Intl.DateTimeFormat("en-SG", { day: "numeric", month: "short", timeZone: "UTC" });
const newYorkTime = new Intl.DateTimeFormat("en-SG", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "America/New_York" });

/**
 * When it happened, in New York time like the sessions themselves, so an exit known only by its
 * session sorts and reads in the same clock as a timed fill.
 */
export function eventWhen(event: ActivityEvent): { day: string; time: string } {
  if (event.at) return { day: newYorkDay.format(new Date(event.at)), time: newYorkTime.format(new Date(event.at)) };
  // A stop can fill at any point in the session, a gap open included.
  return { day: sessionDay.format(new Date(`${event.session}T00:00:00Z`)), time: event.kind !== "sold" ? "Open" : event.reason === "stop" ? "In session" : "Close" };
}

export type FeedRow = { event: ActivityEvent; line: ActivityLine; when: { day: string; time: string }; tickers: string[] };

/** Feed rows, with consecutive skips of the same reason at the same moment folded into one. */
export function feedRows(events: ActivityEvent[]): FeedRow[] {
  const rows: FeedRow[] = [];
  for (const event of events) {
    const line = activityLine(event);
    const when = eventWhen(event);
    const last = rows.at(-1);
    if (event.kind === "skipped" && last?.event.kind === "skipped" && last.line.text === line.text
      && last.line.source === line.source && last.when.day === when.day && last.when.time === when.time) {
      last.tickers.push(line.subject);
      continue;
    }
    rows.push({ event, line, when, tickers: [line.subject] });
  }
  return rows;
}
