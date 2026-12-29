import Link from "next/link";

import { getPaperEntryQueue, getPaperExecutions, getPerformance, getStrategyHalves, getStrategyLayers } from "@/lib/api";
import { formatDate, formatDay, formatPercent, formatPrice, formatSession, formatTime, formatUsd, label, plural } from "@/lib/format";
import { ACCOUNT_NAMES } from "@/lib/performance";
import { holdingCloses } from "@/lib/daily";
import { fundTrades, lineSentence, lineSpan, openFundLines } from "@/lib/halves";
import { countActivePaperOrders } from "@/lib/portfolio";
import { dayChange, formatShares, marketValue, openTotals, overlayPositions, researchOpenPositions, strategyOpenPositions, type OpenPosition } from "@/lib/positions";
import { inAccount, layerName, OVERLAY_MAX_VOLATILITY, overlayMix, rankText, signalOutcome } from "@/lib/strategy";
import { researchTrades, sortTrades, strategyTrades, tradeTotals, type AccountKey, type ClosedTrade } from "@/lib/trades";
import type { HalfLine, PaperEntryQueueItem, PaperExecution, StrategyLayers, StrategyPosition } from "@/lib/types";
import { accountHref } from "@/lib/url";

import { HoldingChart } from "@/components/accounts/holding-list";
import { CaseCheck, deriveCaseCheckView } from "@/components/positions/case-check";
import { PositionsTable as PositionsGrid, type PositionLine } from "@/components/positions/positions-table";
import { Amount, Ratio } from "@/components/ui/amount";
import { ExpandableRow } from "@/components/ui/expandable-row";
import { Empty, LedgerSection, TableScroll } from "@/components/ui/ledger";
import { ReadStateNotice } from "@/components/ui/read-state";

const ORDER_PREVIEW = 10;

function orderStatus(status: string) {
  return status === "new" ? "accepted, open" : label(status);
}

/** "5 / 252 days" as a phrase; other horizon labels already read as one. */
function heldText(position: PaperExecution) {
  const horizon = deriveCaseCheckView(position).horizonLabel;
  const days = /^(\d+) \/ (\d+) days$/.exec(horizon);
  return days ? `Held ${days[1]} of ${days[2]} days` : horizon;
}

function OrderTimeline({ executions }: { executions: PaperExecution[] }) {
  return (
    <ol className="orderTimeline">
      {executions.map((execution) => (
        <li key={execution.id}>
          <time dateTime={execution.first_filled_at ?? execution.submitted_at ?? execution.created_at}>
            {formatDate(execution.first_filled_at ?? execution.submitted_at ?? execution.created_at)}
          </time>
          <span>
            {execution.side === "buy" ? "Buy" : "Sell"} {execution.quantity} sh, limit {formatPrice(execution.limit_price)}
            {Number(execution.filled_quantity) > 0 ? `, filled ${execution.filled_quantity} at ${formatPrice(execution.filled_avg_price)}` : ""}
          </span>
          <span className="quiet">{orderStatus(execution.status)}</span>
        </li>
      ))}
    </ol>
  );
}

/** The account filter on the Positions page: both accounts, or one. */
export type AccountFilter = AccountKey | null;

export const parseAccount = (value: string | string[] | undefined): AccountFilter =>
  value === "research" || value === "strategy" ? value : null;

const shows = (filter: AccountFilter, account: AccountKey) => filter == null || filter === account;

function StrategyPositionDetail({ position, view }: { position: StrategyPosition; view: StrategyLayers }) {
  const mark = position.mark_close;
  const facts = [
    position.quantity && position.entry_price != null
      ? { label: "Bought", value: `${formatShares(position.quantity)} sh`, note: `at ${formatPrice(position.entry_price)}` }
      : { label: "Enters", value: formatSession(position.entry_date) },
    position.stop_price == null
      ? { label: "Stop", value: "After entry" }
      : {
        label: "Stop",
        value: formatPrice(position.stop_price),
        note: `${mark ? `${(Math.abs(mark - position.stop_price) / mark * 100).toFixed(1)}% ${mark >= position.stop_price ? "below" : "above"} the mark` : ""}${view.mode === "shadow" ? " · simulated" : ""}`,
      },
    { label: "Sells by", value: formatSession(position.scheduled_exit_date) },
    { label: "Signal", value: rankText(position.rank), note: formatSession(position.signal_date) },
  ];
  const levels = [
    ...(position.entry_price != null ? [{ label: "Entry", value: position.entry_price }] : []),
    ...(position.stop_price != null && !position.exit_date ? [{ label: "Stop", value: position.stop_price }] : []),
  ];
  return <HoldingChart holding={{ ticker: position.ticker, facts, entry: position.entry_price, quantity: position.quantity, closes: holdingCloses(position), levels, exited: Boolean(position.exit_date) }} />;
}

/** What the fund has made since the overlay bought it, from the broker's fills, then what decided the overlay's mix at its latest reading. */
function OverlayDetail({ overlay, line }: { overlay: NonNullable<OpenPosition["overlay"]>; line?: HalfLine }) {
  return (
    <>
      {line ? (
        <p>
          Held {lineSpan(line)}. {lineSentence(line)}
          {/* With nothing sold or paid out the row's open P&L is the whole of it; otherwise the sales and dividends count here. */}
          {line.sold_shares || line.dividends ? <> With its sales and dividends, profit since bought <Amount value={line.profit.toFixed(2)} /> (<Ratio value={line.bought ? line.profit / line.bought : null} /> of its dollars in).</> : null}
          {line.benchmark_profit == null ? null : <> The same dollars in SPY: <Amount value={line.benchmark_profit.toFixed(2)} />.</>}
        </p>
      ) : null}
      <p>
      At the {formatSession(overlay.signal_day)} close SPY was at {formatPrice(overlay.close)}, {overlay.close > overlay.average ? "above" : "below"} its 200-session average of {formatPrice(overlay.average)}, with 20-session volatility of {formatPercent(overlay.volatility)} a year against a limit of {formatPercent(OVERLAY_MAX_VOLATILITY)}. {overlay.status === "killed" ? "Its stop has tripped, so whatever that reading the" : "So the"} overlay aims for {overlayMix(overlay.targets)}.
      {overlay.status === "paper_stop" ? " The stop is holding it where it is." : ""}
      </p>
    </>
  );
}

/** The position without its account's own records, with the figures only those records give. */
function positionLine(position: OpenPosition, equity: number | null, markedOn?: string): PositionLine {
  const { research, strategy, overlay, ...shared } = position;
  const value = marketValue(position);
  return {
    ...shared,
    fund: Boolean(overlay),
    old: !inAccount(position),
    day: dayChange(position),
    weight: value == null || !equity ? null : value / equity,
    staleMark: Boolean(markedOn && strategy?.mark_date && strategy.mark_date < markedOn),
    flag: !position.flagged ? null : research ? deriveCaseCheckView(research).availabilityLabel : strategy ? signalOutcome(strategy).text : "Needs attention",
  };
}

/** What an opened row shows under its figures: the research case and orders, the overlay's reading, or the pick's chart. */
function PositionDetail({ position, executions, view, lines }: { position: OpenPosition; executions: PaperExecution[]; view: StrategyLayers | null; lines?: Map<string, HalfLine> }) {
  const research = position.research;
  if (research) {
    return (
      <div className="positionDetail">
        <CaseCheck execution={research} />
        <div>
          <h3>Orders</h3>
          <OrderTimeline executions={executions.filter((execution) => execution.symbol === research.symbol)} />
        </div>
      </div>
    );
  }
  if (position.overlay) return <OverlayDetail overlay={position.overlay} line={lines?.get(position.ticker)} />;
  return position.strategy && view ? <StrategyPositionDetail position={position.strategy} view={view} /> : null;
}

/**
 * Open positions as a sortable table. `equities` gives each account's value for the weights and
 * the totals line; a table without it (the old account's) shows neither.
 */
function PositionsTable({ positions, caption, executions, view, lines, equities, account, markedOn }: {
  positions: OpenPosition[];
  caption: string;
  executions: PaperExecution[];
  view: StrategyLayers | null;
  /** The overlay's open line in each fund, for the fund's opened row. */
  lines?: Map<string, HalfLine>;
  equities?: Partial<Record<AccountKey, number>>;
  /** The one account shown, whose value the totals are weighed against. */
  account?: AccountFilter;
  /** The session of the newest mark; a row marked on an earlier one says so itself. */
  markedOn?: string;
}) {
  return (
    <TableScroll label={caption}>
      <PositionsGrid
        caption={caption}
        lines={positions.map((position) => positionLine(position, equities?.[position.account] ?? null, markedOn))}
        details={Object.fromEntries(positions.map((position) => [position.key, <PositionDetail key={position.key} position={position} executions={executions} view={view} lines={lines} />]))}
        totals={equities ? { ...openTotals(positions), count: positions.length, equity: account ? equities[account] ?? null : null } : undefined}
      />
    </TableScroll>
  );
}

/**
 * Every open position, each with the exit waiting for it: the overlay's fund, then the account's
 * own picks. Positions still running off on the old strategy account fold away beneath.
 */
export async function OpenPositionsSection({ account = null }: { account?: AccountFilter } = {}) {
  const [executions, layers, performance, halves] = await Promise.all([getPaperExecutions(), getStrategyLayers(), getPerformance(), shows(account, "strategy") ? getStrategyHalves() : null]);
  // The overlay's fills give a fund its cost where the run recorded none, and its profit since bought; without them the row keeps the run's figures.
  const lines = halves?.state === "loaded" ? openFundLines(halves.data) : undefined;
  // Each account's latest value, for the weights; without it the weights read as unknown.
  const equities: Partial<Record<AccountKey, number>> = {};
  for (const record of performance.state === "loaded" ? performance.data.accounts : []) {
    if (record.latest) equities[record.account] = Number(record.latest.equity);
  }
  const research = executions.state === "loaded" && shows(account, "research") ? researchOpenPositions(executions.data, heldText) : [];
  const overlay = layers.state === "loaded" && shows(account, "strategy") ? overlayPositions(layers.data, lines) : [];
  const strategy = layers.state === "loaded" && shows(account, "strategy") ? strategyOpenPositions(layers.data) : [];
  const positions = [...research, ...overlay, ...strategy.filter(inAccount)];
  const old = strategy.filter((position) => !inAccount(position));
  // Totals cover the account's own money: old-account money is elsewhere, and the fund counts once its cost is recorded.
  const totals = openTotals(positions);
  // One time for the table's marks: the newest last trade, or the newest close when no mark is live. An opened row
  // gives its own, and a row marked on an earlier session than the newest says so in its Mark cell.
  const picks = positions.flatMap((position) => (position.strategy ? [position.strategy] : []));
  const newest = (stamps: (string | null | undefined)[]) => stamps.filter((stamp): stamp is string => Boolean(stamp)).sort((left, right) => Date.parse(left) - Date.parse(right)).at(-1);
  const tradedAt = newest(picks.map((pick) => pick.mark_at));
  const closedOn = newest(picks.map((pick) => pick.mark_date));
  const marks = tradedAt ? `Marks are last trades, newest ${formatDay(tradedAt)} ${formatTime(tradedAt)}.` : closedOn ? `Marks are closes, newest ${formatSession(closedOn)}.` : null;
  // The totals line owns cost and open P&L, and the disclosure the old account's count. A phone's
  // totals line has no cost column, so the cost is said here on a phone only.
  const note = positions.length ? (
    <>
      <span className="narrowOnly">{formatUsd(totals.cost.toFixed(2), { whole: true })} at cost. </span>
      {overlay.some((fund) => fund.pnl == null) ? "The totals do not count the overlay's funds. " : null}
      {marks}
    </>
  ) : undefined;
  const tables = { executions: executions.state === "loaded" ? executions.data : [], view: layers.state === "loaded" ? layers.data : null, lines, markedOn: closedOn };
  return (
    <LedgerSection title="Open positions" note={note}>
      {executions.state === "unavailable" && shows(account, "research") ? <ReadStateNotice kind={executions.kind} subject="research positions" /> : null}
      {layers.state === "unavailable" && shows(account, "strategy") ? <ReadStateNotice kind={layers.kind} subject="strategy positions" /> : null}
      {positions.length
        ? <PositionsTable {...tables} positions={positions} equities={equities} account={account} caption={account ? `Open positions in the ${ACCOUNT_NAMES[account].toLowerCase()}` : "Open positions in both accounts"} />
        : executions.state === "loaded" && layers.state === "loaded"
          ? <Empty>{account ? `No position is open in the ${ACCOUNT_NAMES[account].toLowerCase()}.` : "No position is open in either account."} Research entries fill from the queue below; strategy entries buy at the open after a signal.</Empty>
          : null}
      {strategy.length && layers.state === "loaded" && layers.data.mode === "shadow" ? (
        <p className="tableNote">Shadow mode: fills and stops are simulated from daily bars.</p>
      ) : null}
      {/* The rule never changes, so it folds away under the table it explains. */}
      {overlay.length ? (
        <details className="quietDisclosure">
          <summary>How the overlay half works</summary>
          <p>Overlay half: two thirds UPRO (3x the S&amp;P 500) while SPY is above its 200-session average and its volatility is under {formatPercent(OVERLAY_MAX_VOLATILITY)} a year, otherwise half SPY and one sixth UPRO; one sixth IEF (Treasuries) and one sixth GLDM (gold) either way. It is set back to those shares when the signal changes and on each month&apos;s first session. Its funds have no stop and no exit date.</p>
        </details>
      ) : null}
      {old.length ? (
        <details className="quietDisclosure">
          <summary>{plural(old.length, "old-account position")}, running off</summary>
          <PositionsTable {...tables} positions={old} caption="Old-account positions, running off" />
        </details>
      ) : null}
    </LedgerSection>
  );
}

type Upcoming = { key: string; ticker: string; account: string; plan: string; planNote: string; state: string; stateNote: string | null; muted: boolean };

function queueRow(item: PaperEntryQueueItem): Upcoming {
  const quote = item.observed_quote ? `quote ${formatPrice(item.observed_quote)}` : "no quote yet";
  return {
    key: item.intent_id,
    ticker: item.ticker,
    account: "Research",
    plan: `Buy at or below ${formatPrice(item.entry_ceiling)}`,
    planNote: `${quote} · targets ${formatPercent(item.net_target_return, { signed: true })} after costs${item.intent_expires_at ? ` · expires ${formatDate(item.intent_expires_at)}` : ""}`,
    state: item.state === "blocked" ? "Blocked" : `${rankWord(item.rank)} in line`,
    stateNote: item.blocker || item.fallback_reason
      ? label(item.blocker ?? item.fallback_reason ?? "")
      : item.state === "fifo_fallback" ? "In arrival order" : `Arrival order ${item.fifo_rank}`,
    muted: item.state === "blocked",
  };
}

function signalRow(position: StrategyPosition): Upcoming {
  return {
    key: position.id,
    ticker: position.ticker,
    account: layerName(position.layer),
    plan: `Buy at the open, ${formatSession(position.entry_date)}`,
    planNote: `${rankText(position.rank)} earnings reaction · ${formatPercent(position.weight)} of layer capital`,
    state: "Signal taken",
    stateNote: `From the ${formatSession(position.signal_date)} session`,
    muted: false,
  };
}

const rankWord = (rank: number) => {
  const tens = rank % 100;
  const suffix = tens >= 11 && tens <= 13 ? "th" : ({ 1: "st", 2: "nd", 3: "rd" } as Record<number, string>)[rank % 10] ?? "th";
  return `${rank}${suffix}`;
};

function LatestSignalsTable({ positions }: { positions: StrategyPosition[] }) {
  return (
    <TableScroll label="Latest strategy signals">
      <table className="ledgerTable comingTable">
        <caption className="srOnly">Latest strategy signals</caption>
        <thead>
          <tr>
            <th scope="col">Ticker</th>
            <th scope="col">Layer</th>
            <th scope="col" className="num">Rank</th>
            <th scope="col">Outcome</th>
          </tr>
        </thead>
        <tbody>
          {positions.map((position) => {
            const outcome = signalOutcome(position);
            return (
              <tr key={position.id} className={outcome.taken ? undefined : "is-muted"}>
                <th scope="row">{position.ticker}</th>
                <td>{layerName(position.layer)}</td>
                <td className="num">{rankText(position.rank)}</td>
                <td>{outcome.word}<small>{outcome.text}</small></td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </TableScroll>
  );
}

/** What the accounts will buy next: the research queue and strategy entries at the next open. */
export async function ComingUpSection({ account = null }: { account?: AccountFilter } = {}) {
  const [queue, layers] = await Promise.all([getPaperEntryQueue(), getStrategyLayers()]);
  const research = shows(account, "research");
  const strategy = shows(account, "strategy");
  const rows: Upcoming[] = [
    ...(layers.state === "loaded" && strategy ? layers.data.active_positions.filter((position) => position.status === "pending").map(signalRow) : []),
    ...(queue.state === "loaded" && research ? queue.data.items.map(queueRow) : []),
  ];
  const signals = layers.state === "loaded" && strategy ? layers.data.latest_signals : [];
  const skipped = signals.filter((position) => !signalOutcome(position).taken).length;
  return (
    <LedgerSection
      title="Coming up"
      note={[research ? "Research entries buy when a quote is at or below the limit." : null, strategy ? "Strategy entries buy in the opening auction." : null].filter(Boolean).join(" ")}
    >
      {queue.state === "unavailable" && research ? <ReadStateNotice kind={queue.kind} subject="entry queue" /> : null}
      {layers.state === "unavailable" && strategy ? <ReadStateNotice kind={layers.kind} subject="strategy signals" /> : null}
      {rows.length ? (
        <TableScroll label="Coming up">
          {/* On a phone its sentences wrap in their columns, as the signals table's do, so nothing is cut at the edge. */}
          <table className="ledgerTable comingTable">
            <caption className="srOnly">Entries coming up in both accounts</caption>
            <thead>
              <tr>
                <th scope="col">Ticker</th>
                <th scope="col">Account</th>
                <th scope="col">Plan</th>
                <th scope="col">State</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.key} className={row.muted ? "is-muted" : undefined}>
                  <th scope="row">{row.ticker}</th>
                  <td>{row.account}</td>
                  <td>{row.plan}<small>{row.planNote}</small></td>
                  <td>{row.state}{row.stateNote ? <small>{row.stateNote}</small> : null}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </TableScroll>
      ) : (queue.state === "loaded" || !research) && (layers.state === "loaded" || !strategy)
        // When the strategy layers next look is the sentence beside the account's stop switch.
        ? <Empty>Nothing is waiting to enter.{research ? " The research queue ranks new approvals every five minutes." : ""}</Empty>
        : null}
      {queue.state === "loaded" && research && queue.data.items.length ? (
        <details className="quietDisclosure">
          <summary>How the research queue is ranked</summary>
          <p>
            {label(queue.data.priority_mode)}, strategy {queue.data.strategy_version}, ranked {formatDate(queue.data.generated_at)}. Rank changes order only; size, limits and exits are fixed at approval.
            Lookback {queue.data.settings?.volatility_lookback ?? "unknown"} returns, quotes up to {queue.data.settings?.quote_max_age_seconds ?? "unknown"} seconds old, {queue.data.settings?.round_trip_cost_bps ?? "unknown"} bps modelled round trip.
            {queue.data.publication_id ? ` Publication ${queue.data.publication_id}.` : ""}
          </p>
        </details>
      ) : null}
      {signals.length ? (
        <details className="quietDisclosure">
          <summary>Strategy signals from the {formatSession(signals[0].signal_date)} session: {signals.length - skipped} taken, {skipped} not</summary>
          <LatestSignalsTable positions={signals} />
        </details>
      ) : null}
    </LedgerSection>
  );
}

const TRADE_PREVIEW = 10;

/** "12 Aug 2026 to 3 Sep 2026", from an instant (research) or a session (strategy). */
function heldSpan(trade: ClosedTrade) {
  const day = (value: string) => (trade.account === "strategy" ? formatSession(value) : formatDay(value));
  return `${day(trade.opened)} to ${day(trade.closed)}`;
}

function TradeRow({ trade, view }: { trade: ClosedTrade; view: StrategyLayers | null }) {
  const book = trade.account === "strategy" ? (inAccount(trade) ? "Strategy" : "Old account") : null;
  const prices = `${formatPrice(trade.entry?.toFixed(2))} → ${formatPrice(trade.exit?.toFixed(2))}`;
  return (
    <ExpandableRow
      name={trade.ticker}
      columns={7}
      cells={[
        { wide: true, content: <span key="account">{trade.accountLabel}{book ? <small>{book}</small> : null}</span> },
        { wide: true, content: <span key="held">{heldSpan(trade)}</span> },
        { wide: true, numeric: true, content: <span key="shares">{formatShares(trade.shares)}</span> },
        { wide: true, numeric: true, content: <span key="prices">{prices}</span> },
        { numeric: true, content: <span key="pnl">{trade.pnl == null ? "—" : <Amount value={trade.pnl} />}<small><Ratio value={trade.pnlRatio} /></small></span> },
        { content: <span key="reason">{trade.reason}</span> },
      ]}
      detail={(
        <>
          {/* The columns a phone hides, so nothing is lost there. */}
          <p className="narrowOnly">{trade.accountLabel}{book ? `, ${book.toLowerCase()}` : ""} · {heldSpan(trade)} · {formatShares(trade.shares)} sh · {prices}</p>
          {trade.orders ? (
            <div className="orderDetail">
              <h3>Orders</h3>
              <OrderTimeline executions={trade.orders} />
            </div>
          ) : trade.strategy && view ? <StrategyPositionDetail position={trade.strategy} view={view} /> : trade.detail ? <p>{trade.detail}</p> : null}
        </>
      )}
    />
  );
}

/** Closed round trips from both accounts, newest first: what was bought, what it sold for, and why. */
export async function TradesSection({ account = null, showAll }: { account?: AccountFilter; showAll: boolean }) {
  const strategy = shows(account, "strategy");
  const [executions, layers, performance, halves] = await Promise.all([getPaperExecutions(), getStrategyLayers(), getPerformance(), strategy ? getStrategyHalves() : null]);
  const researchStart = performance.state === "loaded" ? performance.data.accounts.find((item) => item.account === "research")?.metrics_start : null;
  const research = shows(account, "research");
  const trades = sortTrades([
    ...(executions.state === "loaded" && research ? researchTrades(executions.data, researchStart) : []),
    ...(layers.state === "loaded" && strategy ? strategyTrades(layers.data) : []),
    // Each time the overlay left a fund, beside Drift's closed picks.
    ...(halves?.state === "loaded" ? fundTrades(halves.data) : []),
  ]);
  const shown = showAll ? trades : trades.slice(0, TRADE_PREVIEW);
  // Old-account trades stay listed, but their money was never in the account shown.
  const counted = trades.filter(inAccount);
  const totals = tradeTotals(counted);
  const note = [
    research ? `Research P&L is from fills against average cost, before modelled costs${researchStart ? `, for trades opened from ${formatSession(researchStart)}` : ""}.` : null,
    strategy ? `Strategy P&L is net of modelled costs; the latest ${layers.state === "loaded" ? "20 closes per layer" : "closes"} are kept. An overlay fund's P&L is from the broker's fills.` : null,
  ].filter(Boolean).join(" ");
  return (
    <LedgerSection title="Trades" id="trades" note={note}>
      {executions.state === "unavailable" && research ? <ReadStateNotice kind={executions.kind} subject="research orders" /> : null}
      {layers.state === "unavailable" && strategy ? <ReadStateNotice kind={layers.kind} subject="strategy positions" /> : null}
      {halves?.state === "unavailable" ? <ReadStateNotice kind={halves.kind} subject="the overlay's closed funds" /> : null}
      {trades.length ? (
        <>
          <p className="tableSummary">
            {plural(counted.length, "closed trade")}{totals.count ? <>, {totals.wins} won, <Amount value={totals.pnl.toFixed(2)} /> in total</> : null}.
            {counted.length < trades.length ? ` Not counting ${plural(trades.length - counted.length, "trade")} on the old account.` : ""}
          </p>
          <TableScroll label="Closed trades">
            {/* A phone keeps the ticker, the P&L and why it closed; an opened row carries the rest. */}
            <table className="ledgerTable tradesTable">
              <caption className="srOnly">{account ? `Closed trades in the ${ACCOUNT_NAMES[account].toLowerCase()}` : "Closed trades in both accounts"}</caption>
              <thead>
                <tr>
                  <th scope="col">Ticker</th>
                  <th scope="col" className="is-wide">Account</th>
                  <th scope="col" className="is-wide">Held</th>
                  <th scope="col" className="num is-wide">Shares</th>
                  <th scope="col" className="num is-wide">Entry → exit</th>
                  <th scope="col" className="num">P&amp;L</th>
                  <th scope="col">Why it closed</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((trade) => <TradeRow key={trade.key} trade={trade} view={layers.state === "loaded" ? layers.data : null} />)}
              </tbody>
            </table>
          </TableScroll>
          {trades.length > TRADE_PREVIEW ? (
            <p className="moreLink">
              {showAll ? <Link href={accountHref(account ?? "strategy", { view: "holdings" })}>Show the latest {TRADE_PREVIEW}</Link> : <Link href={accountHref(account ?? "strategy", { view: "holdings", trades: true })}>Show all {trades.length}</Link>}
            </p>
          ) : null}
        </>
      ) : (executions.state === "loaded" || !research) && (layers.state === "loaded" || !strategy)
        ? <Empty>No trade has closed yet{account ? ` in the ${ACCOUNT_NAMES[account].toLowerCase()}` : ""}. A trade appears here once its last share is sold.</Empty>
        : null}
    </LedgerSection>
  );
}

/** Every research order as the broker saw it, collapsed: the Trades table above is the readable view. */
export async function OrderLogSection({ showAll, account = null }: { showAll: boolean; account?: AccountFilter }) {
  const executions = await getPaperExecutions();
  if (executions.state === "unavailable") {
    return <LedgerSection title="Order log"><ReadStateNotice kind={executions.kind} subject="paper orders" /></LedgerSection>;
  }
  const placedAt = (execution: PaperExecution) => Date.parse(execution.submitted_at ?? execution.created_at);
  const ordered = [...executions.data].sort((left, right) => placedAt(right) - placedAt(left));
  const shown = showAll ? ordered : ordered.slice(0, ORDER_PREVIEW);
  return (
    <LedgerSection
      title="Order log"
      note="Research-account orders, newest first. Strategy orders go to the broker in the opening and closing auctions and are not logged one by one."
    >
      {ordered.length ? (
        <details className="quietDisclosure" open={showAll}>
          <summary>{plural(ordered.length, "research order")}, {plural(countActivePaperOrders(executions.data), "order")} resting</summary>
          <TableScroll label="Paper order history">
            <table className="ledgerTable">
              <caption className="srOnly">Paper order history</caption>
              <thead>
                <tr>
                  <th scope="col">Ticker</th>
                  <th scope="col">Placed</th>
                  <th scope="col">Side</th>
                  <th scope="col" className="num">Filled</th>
                  <th scope="col" className="num">Price</th>
                  <th scope="col">Status</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((execution) => (
                  <ExpandableRow
                    key={execution.id}
                    name={execution.symbol}
                    columns={6}
                    className={execution.reconciliation_error ? "is-flagged" : undefined}
                    cells={[
                      { content: <span key="placed">{formatDate(execution.submitted_at ?? execution.created_at)}</span> },
                      { content: <span key="side">{execution.side === "buy" ? "Buy" : "Sell"}</span> },
                      { numeric: true, content: <span key="filled">{execution.filled_quantity} of {execution.quantity}</span> },
                      { numeric: true, content: <span key="price">
                        {Number(execution.filled_quantity) > 0 ? formatPrice(execution.filled_avg_price) : formatPrice(execution.limit_price)}
                        <small>{Number(execution.filled_quantity) > 0 ? `limit ${formatPrice(execution.limit_price)}` : "limit"}</small>
                      </span> },
                      { content: <span key="status">{orderStatus(execution.status)}{execution.reconciliation_error ? <small className="is-alertText">{execution.reconciliation_error}</small> : null}</span> },
                    ]}
                    detail={
                      <div className="orderDetail">
                        <dl className="recordList">
                          <div><dt>Broker status</dt><dd className="mono">{execution.status}</dd></div>
                          <div><dt>Policy</dt><dd>{execution.submission_mode === "autonomous_policy" ? label(execution.policy_reason ?? "policy decision") : "Manual confirmation"}</dd></div>
                          <div><dt>Reconciled</dt><dd>{formatDate(execution.last_reconciled_at)}</dd></div>
                          <div><dt>Broker order</dt><dd className="mono">{execution.broker_order_id ?? "pending"}</dd></div>
                          <div><dt>Client order</dt><dd className="mono">{execution.client_order_id}</dd></div>
                          <div><dt>Order record</dt><dd className="mono">{execution.id}</dd></div>
                        </dl>
                        <h3>Broker events</h3>
                        {execution.events.length ? (
                          <ol className="orderTimeline">
                            {execution.events.map((event) => (
                              <li key={event.id}>
                                <time dateTime={event.event_at}>{formatDate(event.event_at)}</time>
                                <span>{label(event.event_type)}</span>
                                <span className="mono quiet">{event.broker_status ?? "local"}</span>
                              </li>
                            ))}
                          </ol>
                        ) : (
                          <p><a href={`/api/research/paper-executions/${execution.id}`} target="_blank" rel="noreferrer">Open the full order record as JSON</a></p>
                        )}
                        {execution.case_check?.status === "closed" ? <CaseCheck execution={execution} /> : null}
                      </div>
                    }
                  />
                ))}
              </tbody>
            </table>
          </TableScroll>
          {ordered.length > ORDER_PREVIEW ? (
            <p className="moreLink">
              {showAll ? <Link href={accountHref(account ?? "strategy", { view: "holdings" })}>Show the latest {ORDER_PREVIEW}</Link> : <Link href={accountHref(account ?? "strategy", { view: "holdings", orders: true })}>Show all {ordered.length}</Link>}
            </p>
          ) : null}
        </details>
      ) : <Empty>No research order has been placed yet.</Empty>}
    </LedgerSection>
  );
}
