import Link from "next/link";
import type { ReactNode } from "react";

import { getHealth, getPaperExecutionControl, getPaperStrategyScorecard, getPerformance, getStrategyHalves, getStrategyLayers } from "@/lib/api";
import { dailyRows, type ViewOptions } from "@/lib/daily";
import { direction, formatClose, formatDay, formatPercent, formatSession, formatTime, formatUsd, sentenceCase } from "@/lib/format";
import { ACCOUNT_NAMES, chartedHistory } from "@/lib/performance";
import { idleText } from "@/lib/strategy";
import { pathSentence, researchRuns, stopState } from "@/lib/summary";
import type { AccountKey } from "@/lib/trades";
import type { StrategyPosition } from "@/lib/types";

import { points } from "@/components/accounts/figures";
import { HalvesBoard } from "@/components/accounts/halves-board";
import { PerformanceBoard } from "@/components/accounts/performance-board";
import type { TradeMark } from "@/components/accounts/pnl-charts";
import { StopControl } from "@/components/accounts/stop-control";
import { Amount } from "@/components/ui/amount";
import { Empty, LedgerSection, PageLead } from "@/components/ui/ledger";
import { ReadStateNotice } from "@/components/ui/read-state";

/** The account's answer: profit since it started, against the benchmark, and its stop switch. */
export async function AccountLead({ account }: { account: AccountKey }) {
  const [performance, control, health, layers] = await Promise.all([getPerformance(), getPaperExecutionControl(), getHealth(), account === "strategy" ? getStrategyLayers() : null]);
  const research = researchRuns(health.state === "loaded" ? health.data : null);
  const record = performance.state === "loaded" ? performance.data.accounts.find((item) => item.account === account) : undefined;
  const history = record ? chartedHistory(record) : [];
  const sentences: string[] = [];
  let notice: string | null = null;
  let figure: ReactNode = null;
  if (performance.state === "unavailable") {
    notice = "Account equity could not be read.";
  } else if (history.length < 2 || !record?.latest) {
    notice = `No profit to show yet: the ${ACCOUNT_NAMES[account].toLowerCase()} needs two recorded closes.`;
  } else {
    const first = history[0];
    const last = history.at(-1)!;
    const profit = Number(last.equity) - Number(first.equity);
    const closes = new Map(performance.data.benchmark_closes.map((close) => [close.session, close.close]));
    const through = [...history].reverse().find((point) => closes.has(point.session));
    const benchmark = through && closes.get(first.session) ? closes.get(through.session)! / closes.get(first.session)! - 1 : null;
    // Both returns run to the last session that has a benchmark close, so the gap compares the same days.
    const against = through && benchmark != null ? {
      gap: Number(through.equity) / Number(first.equity) - 1 - benchmark,
      note: `${performance.data.benchmark} ${formatPercent(benchmark, { signed: true })}${through.session === last.session ? " over the same days" : `, both to ${formatSession(through.session)}`}`,
    } : null;
    const previous = history.at(-2)!;
    const day = Number(last.equity) - Number(previous.equity);
    const idle = idleText(record.latest.cash, record.latest.equity, layers?.state === "loaded" ? layers.data : null);
    sentences.push(`Since ${formatClose(first.session)}, through ${formatClose(last.session)}.`);
    figure = (
      <dl className="statusLine is-figures" aria-label="Account figures">
        <div><dt>Value</dt><dd>{formatUsd(record.latest.equity, { whole: true })}</dd>{record.latest.cash ? <dd className="quiet">{formatUsd(record.latest.cash, { whole: true })} cash{idle ? ` · ${idle}` : ""}</dd> : null}</div>
        {/* A one-word label, as its neighbours have, keeps the four figures on one line; the base it counts from is the note. */}
        <div><dt>Profit</dt><dd><Amount value={profit.toFixed(2)} whole /></dd><dd className="quiet">{formatPercent(profit / Number(first.equity), { signed: true })} since {formatClose(first.session)}</dd></div>
        <div><dt>Last day</dt><dd><Amount value={day.toFixed(2)} whole /></dd><dd className="quiet">{formatPercent(day / Number(previous.equity), { signed: true })} on {formatSession(last.session)}</dd></div>
        {/* The account's own number leads: its gap to the benchmark, toned by the points printed. The unit is small, so the figure fits a phone's tile. */}
        <div><dt>Against {performance.data.benchmark}</dt><dd>{against ? <span className={`amount is-${direction((against.gap * 100).toFixed(2))}`}>{points(against.gap).replace(" pts", "")} <span className="figureUnit">pts</span></span> : "—"}</dd><dd className="quiet">{against ? against.note : "a close is missing"}</dd></div>
      </dl>
    );
  }
  return (
    <PageLead title={ACCOUNT_NAMES[account]} sentences={sentences} notice={notice}>
      {figure}
      {control.state === "loaded"
        ? <StopControl {...stopState(account, control.data, research)} research={research} latestId={control.data.last_control_event?.id} />
        : <ReadStateNotice kind={control.kind} subject="stop switch" />}
    </PageLead>
  );
}

/** Each filled entry and each exit, by session, for the markers on the profit line. */
export function tradeMarks(positions: StrategyPosition[]): TradeMark[] {
  return positions.flatMap((position): TradeMark[] => [
    ...(position.entry_price != null ? [{ session: position.entry_date, ticker: position.ticker, kind: "entry" as const }] : []),
    ...(position.exit_date ? [{ session: position.exit_date, ticker: position.ticker, kind: "exit" as const }] : []),
  ]);
}

/** Day-by-day profit: every charted day goes to the page, which filters and regroups them without a request. */
export async function PerformanceSection({ account, options }: { account: AccountKey; options: ViewOptions }) {
  const [performance, layers] = await Promise.all([getPerformance(), account === "strategy" ? getStrategyLayers() : Promise.resolve(null)]);
  if (performance.state === "unavailable") {
    return <LedgerSection title="Performance"><ReadStateNotice kind={performance.kind} subject="account equity" /></LedgerSection>;
  }
  const record = performance.data.accounts.find((item) => item.account === account);
  // Old-account positions never moved this account's value.
  const positions: StrategyPosition[] = layers?.state === "loaded" ? [...layers.data.active_positions, ...layers.data.recent_closed].filter((position) => !position.old_account) : [];
  const rows = record ? dailyRows(record, performance.data.benchmark_closes, positions) : [];
  // Recent exits are capped per layer, so before the oldest one listed a closed Drift pick may be missing.
  const remainderSince = layers?.state === "loaded" ? layers.data.recent_closed.map((position) => position.exit_date).filter((date): date is string => date != null).sort()[0] ?? null : null;
  // New York's date when the API read the figures: fixed here, so the server and the browser draw the same closed days.
  const today = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }).format(new Date(performance.data.generated_at));
  const note = account === "strategy"
    ? "Each day's change in account value. What moved it lists the Drift picks from each one's close, then the overlay's funds and cash as the rest of the day's change. Before the oldest exit listed, a closed pick may be missing, so the rest reads Other."
    : "Each day's change in account value.";
  return (
    <LedgerSection title="Performance" note={note}>
      {layers?.state === "unavailable" ? <ReadStateNotice kind={layers.kind} subject="holdings" /> : null}
      {rows.length
        ? <PerformanceBoard rows={rows} benchmark={performance.data.benchmark} liveAt={performance.data.benchmark_closes.at(-1)?.at ?? null} trades={tradeMarks(positions)} remainder={layers?.state === "loaded" ? "Overlay and cash" : undefined} remainderSince={remainderSince} initial={options} today={today} />
        : <Empty>The chart starts after a second recorded close.</Empty>}
    </LedgerSection>
  );
}

/**
 * The strategy account's two halves, Drift's stocks and the overlay's funds: what each has made
 * against the same dollars in SPY, each position behind it, and its profit at every close.
 */
export async function HalvesSection() {
  const halves = await getStrategyHalves();
  if (halves.state === "unavailable") {
    return <LedgerSection title="By half"><ReadStateNotice kind={halves.kind} subject="each half's fills and prices" /></LedgerSection>;
  }
  const view = halves.data;
  // When the prices are from, said once for the table and the chart.
  const note = view.marked_at
    ? `Priced at last trades, newest ${formatDay(view.marked_at)} ${formatTime(view.marked_at)}.`
    : view.marked_on ? `Priced at ${formatClose(view.marked_on)}.` : undefined;
  return (
    <LedgerSection title="By half" note={note} showNote>
      {view.halves.length
        ? <HalvesBoard view={view} />
        : <Empty>No fill is stored for this account yet. The equity job stores the broker&apos;s fills every half hour while the market is open, and each half shows after its first.</Empty>}
    </LedgerSection>
  );
}

/** Where the account's strategies stand against their verdict, in words. */
export async function VerdictSection({ account }: { account: AccountKey }) {
  const [scorecard, layers] = await Promise.all([getPaperStrategyScorecard(), getStrategyLayers()]);
  const source = account === "strategy" ? layers : scorecard;
  if (source.state === "unavailable") return <LedgerSection title="Verdict"><ReadStateNotice kind={source.kind} subject="scorecard" /></LedgerSection>;
  const paths = account === "strategy" && layers.state === "loaded"
    ? layers.data.layers.map((layer) => layer.scorecard)
    : scorecard.state === "loaded" ? scorecard.data.paths : [];
  return (
    <LedgerSection title="Verdict" note={<Link href="/strategies">Every gate and exit reason</Link>}>
      {paths.length ? paths.map((path) => {
        const gate = path.profit_gate.minimum_lots;
        const drawdown = path.drawdown_to_capital == null ? null : Number(path.drawdown_to_capital);
        const progress = path.kill_rule.status !== "tripped" && path.profit_gate.status === "insufficient_sample"
          ? `${sentenceCase(path.path)} has closed ${path.realized_exit_lots} of the ${gate} trades it needs before its verdict.`
          : pathSentence(path);
        const kill = path.kill_rule.status === "tripped" || drawdown == null
          ? ""
          : ` It is stopped automatically if the losses on its closed trades reach ${formatPercent(path.kill_rule.maximum_drawdown_to_capital)} of its peak invested capital; they are at ${formatPercent(drawdown)} now.`;
        return <p key={path.path} className="verdictLine">{progress}{kill}</p>;
      }) : <Empty>No strategy has closed a trade yet.</Empty>}
    </LedgerSection>
  );
}
