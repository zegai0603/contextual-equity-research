export const label = (value: string) => value.replaceAll("_", " ");

/** An identifier as a name: underscores to spaces, first letter capitalised. */
export const sentenceCase = (value: string) => {
  const text = label(value);
  return text ? `${text[0].toUpperCase()}${text.slice(1)}` : text;
};

const TIME_ZONE = "Asia/Singapore";
// Clock times name their zone, since schedules beside them are in New York time.
const ZONE = "SGT";
const MINUS = "−";

export const formatDate = (value?: string | null) => value
  ? `${new Intl.DateTimeFormat("en-SG", { dateStyle: "medium", timeStyle: "short", timeZone: TIME_ZONE }).format(new Date(value))} ${ZONE}`
  : "Not recorded";

export const formatDay = (value?: string | null) => value
  ? new Intl.DateTimeFormat("en-SG", { day: "numeric", month: "short", timeZone: TIME_ZONE }).format(new Date(value))
  : "Not recorded";

export const formatTime = (value?: string | null) => value
  ? `${new Intl.DateTimeFormat("en-SG", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: TIME_ZONE }).format(new Date(value))} ${ZONE}`
  : "Not recorded";

/** A trading session given as a plain date (YYYY-MM-DD), shown without a time-zone shift. */
export const formatSession = (value?: string | null) => value
  ? new Intl.DateTimeFormat("en-SG", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }).format(new Date(`${value}T00:00:00Z`))
  : "Not recorded";

/** A session without its year, for a span that ends in a full date: "16 Nov". */
export const formatShortSession = (value: string) => new Intl.DateTimeFormat("en-SG", { day: "numeric", month: "short", timeZone: "UTC" }).format(new Date(`${value}T00:00:00Z`));

/** The month of a session or of a YYYY-MM key: "Nov 2026", or "November 2026" in words. */
export const formatMonth = (value: string, month: "short" | "long" = "short") => new Intl.DateTimeFormat("en-SG", { month, year: "numeric", timeZone: "UTC" }).format(new Date(`${value.slice(0, 7)}-01T00:00:00Z`));

/** A session named as the base a figure is measured from: "the 10 Nov 2026 close". */
export const formatClose = (value: string) => `the ${formatSession(value)} close`;

const DECIMAL = /^([+-]?)(\d+)(?:\.(\d+))?$/;
const group = (digits: string) => digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");

/** Round an exact decimal string half-up to `places` without going through a binary float. */
function roundDecimal(value: string, places: number): { negative: boolean; integer: string; fraction: string; zero: boolean } | null {
  const match = DECIMAL.exec(value.trim());
  if (!match) return null;
  const [, sign, integer, sourceFraction = ""] = match;
  const fraction = sourceFraction.padEnd(places + 1, "0");
  const retained = `${integer}${fraction.slice(0, places)}`;
  const rounded = BigInt(retained) + (fraction[places] >= "5" ? BigInt(1) : BigInt(0));
  const digits = rounded.toString().padStart(places + 1, "0");
  const split = digits.length - places;
  return {
    negative: sign === "-" && rounded !== BigInt(0),
    integer: digits.slice(0, split),
    fraction: digits.slice(split),
    zero: rounded === BigInt(0),
  };
}

type MoneyOptions = { signed?: boolean; whole?: boolean };

/**
 * Dollars from an exact decimal string, rounded half-up to cents (or whole dollars) with
 * BigInt so values beyond Number.MAX_SAFE_INTEGER keep every digit. `signed` adds a
 * leading plus for gains; losses always carry a true minus sign.
 */
export const formatUsd = (value?: string | number | null, { signed = false, whole = false }: MoneyOptions = {}) => {
  if (value == null || value === "") return "—";
  const parts = roundDecimal(String(value), whole ? 0 : 2);
  if (!parts) return String(value);
  const sign = parts.negative ? MINUS : signed && !parts.zero ? "+" : "";
  return `${sign}$${group(parts.integer)}${whole ? "" : `.${parts.fraction}`}`;
};

/**
 * Price per share at the broker's tick: cents from $1, four decimals below it. Stored
 * prices are often binary floats (111.85000000000001), so every source digit is not shown.
 */
export const formatPrice = (value?: string | number | null) => {
  if (value == null || value === "") return "—";
  const text = String(value).trim();
  const match = DECIMAL.exec(text);
  if (!match) return text;
  const parts = roundDecimal(text, match[2] === "0" ? 4 : 2);
  if (!parts) return text;
  return `${parts.negative ? MINUS : ""}$${group(parts.integer)}.${parts.fraction}`;
};

/** A ratio such as 0.0123 as a percentage with two decimals. */
export const formatPercent = (value?: string | number | null, { signed = false }: { signed?: boolean } = {}) => {
  if (value == null || value === "") return "—";
  const number = Number(value) * 100;
  if (!Number.isFinite(number)) return "—";
  const fixed = Math.abs(number).toFixed(2);
  const zero = Number(fixed) === 0;
  const sign = number < 0 && !zero ? MINUS : signed && !zero ? "+" : "";
  return `${sign}${fixed}%`;
};

/** Direction of an exact decimal string, for colouring gains and losses. */
export const direction = (value?: string | number | null): "gain" | "loss" | "flat" => {
  if (value == null || value === "") return "flat";
  const parts = roundDecimal(String(value), 2);
  if (!parts || parts.zero) return "flat";
  return parts.negative ? "loss" : "gain";
};

export const plural = (count: number, singular: string, pluralForm = `${singular}s`) =>
  `${count.toLocaleString("en")} ${count === 1 ? singular : pluralForm}`;
