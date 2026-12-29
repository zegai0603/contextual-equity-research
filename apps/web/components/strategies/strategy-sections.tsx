import Link from "next/link";
import type { CSSProperties, ReactNode } from "react";

import { getHealth, getPaperExecutions, getPaperStrategyScorecard, getPerformance, getStrategyLayers } from "@/lib/api";
import { formatClose, formatDate, formatPercent, formatUsd, label, plural, sentenceCase } from "@/lib/format";
import { accountSummaries, maxDrawdown } from "@/lib/performance";
import { researchOpenPositions, strategyOpenPositions, type OpenPosition } from "@/lib/positions";
import { entryFillSentence, EXIT_REASONS, inAccount, layerName, layerRule, overlayMix, regimeSentence } from "@/lib/strategy";
import { pathSentence, pathState, researchRuns } from "@/lib/summary";
import { researchTrades, strategyTrades, tradeTotals, type AccountKey, type ClosedTrade } from "@/lib/trades";
import type { Health, PaperExecution, PaperStrategyPath, PaperStrategyScorecard, Performance, ReadResult, StrategyLayer, StrategyLayers } from "@/lib/types";

import { OpenSummary } from "@/components/accounts/account-panel";
import { DrawdownMeter, LotsMeter } from "@/components/strategies/path-table";
import { RegimeRibbon } from "@/components/strategies/regime-ribbon";
import { TradeLadder, type LadderTrade } from "@/components/strategies/trade-ladder";
import { Amount, Ratio } from "@/components/ui/amount";
import { Empty, LedgerSection, PageLead, TableScroll } from "@/components/ui/ledger";
import { ReadStateNotice } from "@/components/ui/read-state";

const MATURITY: Record<PaperStrategyScorecard["outcome_maturity"], string> = {
  not_mature: "too few closed trades to read",
  developing: "developing",
  mature: "mature",
};

function KillRule({ path }: { path: PaperStrategyPath }) {
  const rule = path.kill_rule;
  if (rule.status === "tripped") {
    return (
      <span className="is-alertText">
        Tripped{rule.tripped_at ? ` ${formatDate(rule.tripped_at)}` : ""}
        <small>{rule.reason ? label(rule.reason) : "Reason not recorded"}</small>
      </span>
    );
  }
  return (
    <span>
      Clear
      <small>
        {path.realized_exit_lots >= rule.minimum_lots ? "Checked after every exit" : `Can trip from lot ${rule.minimum_lots}`}
        {`, on drawdown above ${formatPercent(rule.maximum_drawdown_to_capital)}${rule.net_excess_floor == null ? "" : ` or net excess below ${formatPercent(rule.net_excess_floor)}`}`}
      </small>
    </span>
  );
}

/** One column of the comparison: a research path or a strategy layer, scored the same way. */
type Column = {
  id: string;
  name: string;
  path: PaperStrategyPath;
  /** A research path is scored in dollars; a layer in shares of its own capital, because its positions are sized as fractions of the layer. */
  unit: "dollars" | "capital";
  note: string;
  sentence: string;
  layer?: StrategyLayer;
};

type FactRow = { name: string; note?: string; cell: (column: Column) => ReactNode; alert?: (column: Column) => boolean };

const money = (column: Column, value: string | null) => (column.unit === "dollars" ? <Amount value={value} /> : <Ratio value={value} />);

const exitCounts = (layer: StrategyLayer) => {
  const exits = Object.entries(layer.exit_reasons).sort(([left], [right]) => left.localeCompare(right));
  return exits.length ? exits.map(([reason, count]) => `${count} ${(EXIT_REASONS[reason] ?? sentenceCase(reason)).toLowerCase()}`).join(" · ") : "None yet";
};

/** The same facts for every column, so a row reads across paths and layers. */
const FACTS: FactRow[] = [
  { name: "Closed trades", note: "the verdict comes after the minimum", cell: ({ path }) => <LotsMeter path={path} /> },
  { name: "Drawdown", note: "losses on closed trades from their best running total", cell: ({ path }) => <DrawdownMeter path={path} /> },
  { name: "Lower bound", note: "of net excess return per lot (bootstrap); the gate needs it above zero", cell: ({ path }) => <Ratio value={path.net_excess_return_lower_bound} /> },
  {
    name: "Net P&L",
    note: "after modelled costs",
    cell: (column) => <>{money(column, column.path.modeled_net_realized_pnl)}{column.unit === "capital" ? <small>of layer capital</small> : null}</>,
  },
  {
    name: "Over benchmark",
    note: "against the sector ETF",
    cell: (column) => (
      <>
        {money(column, column.path.net_excess_pnl)}
        {column.unit === "capital"
          ? <small>of layer capital</small>
          : column.path.net_excess_to_capital != null ? <small>{formatPercent(column.path.net_excess_to_capital, { signed: true })} of peak capital</small> : null}
      </>
    ),
  },
  { name: "Mean excess", note: "per benchmarked lot", cell: ({ path }) => <><Ratio value={path.mean_net_excess_return} /><small>{path.benchmarked_exit_lots} of {path.realized_exit_lots} lots</small></> },
  {
    name: "Peak capital",
    cell: (column) => (column.unit === "dollars"
      ? formatUsd(column.path.capital_base, { whole: true })
      : <>{formatPercent(column.path.capital_base)}<small>of layer capital invested at once</small></>),
  },
  { name: "Kill rule", note: "net excess is measured against peak capital", cell: ({ path }) => <KillRule path={path} />, alert: ({ path }) => path.kill_rule.status === "tripped" },
  { name: "Exits", cell: ({ layer }) => (layer ? exitCounts(layer) : <span className="quiet">Not split by reason</span>) },
];

function StateNote({ path }: { path: PaperStrategyPath }) {
  const state = pathState(path);
  return <span className={`stateWord is-${state.tone}`}>{state.word}</span>;
}

/**
 * Every path and layer side by side: one column each, one row per gate fact, so comparing two
 * strategies is reading across a row instead of scrolling between sections.
 */
function CompareTable({ columns }: { columns: Column[] }) {
  const caption = "Each research path and strategy layer against its profit gate and kill rule";
  return (
    <TableScroll label={caption}>
      {/* Columns keep a readable width; past what fits, the table scrolls sideways with the fact names pinned. */}
      <table className="ledgerTable compareTable" style={{ "--columns": columns.length } as CSSProperties}>
        <caption className="srOnly">{caption}</caption>
        <thead>
          <tr>
            <td />
            {columns.map((column) => (
              <th key={column.id} scope="col" id={column.id}>
                <span className="compareName">{column.name}</span>
                <small><StateNote path={column.path} /> · {column.note}</small>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {FACTS.map((fact) => (
            <tr key={fact.name}>
              <th scope="row">{fact.name}{fact.note ? <small>{fact.note}</small> : null}</th>
              {columns.map((column) => (
                <td key={column.id} className={fact.alert?.(column) ? "is-alertText" : undefined}>{fact.cell(column)}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </TableScroll>
  );
}

function CompareSection({ scorecard, layers, research }: { scorecard: ReadResult<PaperStrategyScorecard>; layers: ReadResult<StrategyLayers>; research: boolean }) {
  const view = layers.state === "loaded" ? layers.data : null;
  const fills = view ? entryFillSentence(view.entry_fills) : null;
  const columns: Column[] = [
    ...(research && scorecard.state === "loaded"
      ? scorecard.data.paths.map((path): Column => ({
        id: `path-${path.path}`, name: sentenceCase(path.path), path, unit: "dollars", note: "Research account", sentence: pathSentence(path),
      }))
      : []),
    ...(view
      ? view.layers.map((layer): Column => ({
        id: `layer-${layer.layer}`,
        name: layerName(layer.layer),
        path: layer.scorecard,
        unit: "capital",
        note: `Strategy account${view.regime ? (layer.trades_in.includes(view.regime) ? ", taking new signals" : ", idle in this regime") : ""}`,
        sentence: `${layerRule(layer)} ${pathSentence(layer.scorecard)}`,
        layer,
      }))
      : []),
  ];
  return (
    <LedgerSection
      title="Side by side"
      note="One column per research path and strategy layer. Paths are scored in dollars, layers as a share of their own capital."
    >
      {research && scorecard.state === "unavailable" ? <ReadStateNotice kind={scorecard.kind} subject="research scorecard" /> : null}
      {layers.state === "unavailable" ? <ReadStateNotice kind={layers.kind} subject="strategy layers" /> : null}
      {columns.length ? (
        <>
          <ul className="readings srOnly">
            {columns.map((column) => <li key={column.id}>{column.sentence}</li>)}
          </ul>
          <CompareTable columns={columns} />
          {fills ? <p className="tableNote">{fills}</p> : null}
        </>
      ) : null}
    </LedgerSection>
  );
}

type AccountCell = { value: ReactNode; note?: ReactNode; alert?: boolean };
type AccountRow = { name: string; research: AccountCell; strategy: AccountCell };

function lastRun(health: Health | null, workflow: "paper_lifecycle" | "strategy_layers"): AccountCell {
  if (!health) return { value: "Could not be read", alert: true };
  const run = health.workflows[workflow];
  if (!run) return { value: "Never run" };
  const failed = run.status === "failed" || run.status.startsWith("blocked");
  return {
    value: `${sentenceCase(run.status)} ${formatDate(run.finished_at ?? run.started_at)}`,
    note: workflow === "paper_lifecycle" ? "Paper cycle, every five minutes in market hours" : "Strategy layers, 08:45, 09:45, 10:45 and 11:15 New York",
    alert: failed,
  };
}

function closedCell(trades: ClosedTrade[] | null, note: string): AccountCell {
  if (trades == null) return { value: "Could not be read", alert: true };
  if (!trades.length) return { value: "None closed yet" };
  const totals = tradeTotals(trades);
  return { value: <>{plural(trades.length, "trade")}, {totals.wins} won · <Amount value={totals.pnl.toFixed(2)} /></>, note };
}

/**
 * Both accounts on the same rows, from the same sources: equity and its drawdown from the
 * recorded account value, holdings and closed trades from the positions, runs from health.
 * Anything only one account has sits below, behind its own disclosure.
 */
function AccountsCompare({ scorecard, layers, performance, executions, health, research }: {
  scorecard: ReadResult<PaperStrategyScorecard>;
  layers: ReadResult<StrategyLayers>;
  performance: ReadResult<Performance>;
  executions: ReadResult<PaperExecution[]>;
  health: ReadResult<Health>;
  research: boolean;
}) {
  const summaries = performance.state === "loaded" ? accountSummaries(performance.data) : null;
  const benchmark = performance.state === "loaded" ? performance.data.benchmark : "SPY";
  const view = layers.state === "loaded" ? layers.data : null;
  const healthData = health.state === "loaded" ? health.data : null;
  const summaryCells = (account: AccountKey): [AccountCell, AccountCell, AccountCell] => {
    if (summaries == null) return [{ value: "Could not be read", alert: true }, { value: "—" }, { value: "—" }];
    const summary = summaries.find((item) => item.account === account);
    if (!summary) return [{ value: "No equity recorded yet" }, { value: "—" }, { value: "—" }];
    const since = summary.points.length ? formatClose(summary.points[0].session) : null;
    const drop = maxDrawdown(summary.points);
    return [
      { value: formatUsd(summary.equity), note: `recorded ${formatDate(summary.capturedAt)}` },
      {
        value: <Ratio value={summary.sinceStart} />,
        note: `${benchmark} ${summary.benchmarkSinceStart == null ? "no close yet" : formatPercent(summary.benchmarkSinceStart, { signed: true })}${since ? `, since ${since}` : ""}`,
      },
      { value: drop == null ? "—" : formatPercent(drop), note: since ? `from a peak, since ${since}` : undefined },
    ];
  };
  const [researchValue, researchReturn, researchDrop] = summaryCells("research");
  const [strategyValue, strategyReturn, strategyDrop] = summaryCells("strategy");

  const researchOpen = executions.state === "loaded" ? researchOpenPositions(executions.data, () => "") : null;
  const strategyOpen = view ? strategyOpenPositions(view) : null;
  const openCell = (positions: OpenPosition[] | null): AccountCell => (positions == null ? { value: "Could not be read", alert: true } : { value: <OpenSummary positions={positions} /> });
  const reviewCell = (positions: OpenPosition[] | null, word: string): AccountCell => {
    const flagged = positions?.filter((position) => position.flagged).map((position) => position.ticker) ?? [];
    return flagged.length ? { value: `${plural(flagged.length, "position")} ${word}: ${flagged.join(", ")}`, alert: true } : { value: positions == null ? "—" : "Nothing" };
  };
  const strategyErrors = Object.keys(view?.last_run?.position_errors ?? {});

  const rows: AccountRow[] = [
    { name: "Value", research: researchValue, strategy: strategyValue },
    { name: "Since it started", research: researchReturn, strategy: strategyReturn },
    { name: "Largest drop", research: researchDrop, strategy: strategyDrop },
    { name: "Open", research: openCell(researchOpen), strategy: openCell(strategyOpen?.filter(inAccount) ?? null) },
    {
      name: "Closed trades",
      research: closedCell(executions.state === "loaded" ? researchTrades(executions.data, summaries?.find((summary) => summary.account === "research")?.metricsStart) : null, "from fills, before modelled costs"),
      strategy: closedCell(view ? strategyTrades(view).filter(inAccount) : null, "net of modelled costs, latest 20 per layer"),
    },
    {
      name: "Strategies",
      research: scorecard.state === "loaded"
        ? { value: scorecard.data.paths.length ? plural(scorecard.data.paths.length, "path") : "No path has closed a trade", note: scorecard.data.paths.map((path) => sentenceCase(path.path)).join(", ") || undefined }
        : { value: "Could not be read", alert: true },
      strategy: view
        ? { value: `${plural(view.layers.length, "layer")}${view.overlay ? " and the overlay" : ""}`, note: regimeSentence(view) }
        : { value: "Could not be read", alert: true },
    },
    {
      name: "How it trades",
      research: { value: "Limit buys from the ranked queue", note: "a resting sell limit at the value target; each position checked against its case" },
      strategy: view
        ? {
          value: view.mode === "paper" ? "Opening-auction buys, a resting stop" : view.mode === "shadow" ? "Shadow: fills from daily bars, no orders sent" : "Not run yet",
          note: `hold ${plural(view.hold_sessions, "session")}, stop ${view.stop_atr} ATR below entry, held through the next report${view.overlay ? `; the overlay half aims for ${overlayMix(view.overlay.targets)}` : ""}`,
        }
        : { value: "—" },
    },
    { name: "Last run", research: lastRun(healthData, "paper_lifecycle"), strategy: lastRun(healthData, "strategy_layers") },
    {
      name: "Needs review",
      research: reviewCell(researchOpen, "flagged"),
      strategy: strategyErrors.length ? { value: `${plural(strategyErrors.length, "position")} in error: ${strategyErrors.join(", ")}`, alert: true } : reviewCell(strategyOpen, "in error"),
    },
  ];
  const cell = (value: AccountCell) => (
    <td className={value.alert ? "is-alertText" : undefined}>{value.value}{value.note ? <small>{value.note}</small> : null}</td>
  );
  const caption = research ? "Both accounts on the same rows" : "The strategy account";
  return (
    <LedgerSection title="Accounts" note={`Each Alpaca Paper account, measured the same way. Returns are against ${benchmark} over the same sessions.`}>
      {performance.state === "unavailable" ? <ReadStateNotice kind={performance.kind} subject="account equity" /> : null}
      <TableScroll label={caption}>
        <table className="ledgerTable accountsTable">
          <caption className="srOnly">{caption}</caption>
          <thead>
            <tr>
              <td />
              {research ? <th scope="col"><Link href="/positions?account=research">Research account</Link></th> : null}
              <th scope="col"><Link href="/positions?account=strategy">Strategy account</Link></th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.name}>
                <th scope="row">{row.name}</th>
                {research ? cell(row.research) : null}
                {cell(row.strategy)}
              </tr>
            ))}
          </tbody>
        </table>
      </TableScroll>
      <p className="moreLink"><Link href="/positions#trades">{research ? "Every closed trade from both accounts" : "Every closed trade"}</Link></p>
      {research && scorecard.state === "loaded" ? <ResearchScorecard scorecard={scorecard.data} /> : null}
      {view ? <RegimeRibbon view={view} /> : null}
    </LedgerSection>
  );
}

/** The research scorecard's own measures, which only the research account records. */
function ResearchScorecard({ scorecard }: { scorecard: PaperStrategyScorecard }) {
  const rows: [string, ReactNode][] = [
    ["Gross P&L", <Amount key="gross" value={scorecard.gross_realized_pnl} />],
    ["Net P&L", <><Amount value={scorecard.modeled_net_realized_pnl} /> <small>after {scorecard.round_trip_cost_bps} bps modelled round trip</small></>],
    ["Per 1,000 capital-days", <><Amount value={scorecard.net_pnl_per_1000_capital_days} /> <small>{scorecard.capital_days == null ? "capital-days not measured" : `over ${Number(scorecard.capital_days).toLocaleString("en", { maximumFractionDigits: 0 })} capital-days`}</small></>],
    ["Drawdown", scorecard.cumulative_realized_pnl_drawdown == null ? "Not measured" : formatUsd(scorecard.cumulative_realized_pnl_drawdown)],
    ["Win rate", scorecard.win_rate == null ? "Not measured" : formatPercent(scorecard.win_rate)],
    ["Downside exits", scorecard.downside_exit_rate == null ? "Not measured" : <>{formatPercent(scorecard.downside_exit_rate)} <small>of closed lots</small></>],
    ["Median hold", scorecard.median_holding_days == null ? "Not measured" : plural(scorecard.median_holding_days, "day")],
    ["Lots", <>{scorecard.realized_exit_lots} closed, {scorecard.open_entry_lots} open <small>of {scorecard.observed_entry_lots} entered{scorecard.oldest_entry_days != null ? `; oldest open ${plural(scorecard.oldest_entry_days, "day")}` : ""}</small></>],
    ["Evidence windows", scorecard.evidence_windows.length ? scorecard.evidence_windows.map((window) => `${window.eligible_entry_lots} in ${window.days} days`).join(" · ") : "None"],
    ["FIFO replay", scorecard.fifo_counterfactual.comparison_count ? `${plural(scorecard.fifo_counterfactual.comparison_count, "ranked entry", "ranked entries")} compared with arrival order` : "No ranked entry to compare yet"],
  ];
  if (scorecard.price_basis_excluded_entry_lots || scorecard.price_basis_excluded_exit_lots) {
    rows.push(["Excluded", `${plural(scorecard.price_basis_excluded_entry_lots, "entry lot")} and ${plural(scorecard.price_basis_excluded_exit_lots, "exit lot")} without a usable price basis`]);
  }
  return (
    <details className="quietDisclosure">
      <summary>Research scorecard: strategy {scorecard.strategy_version}, outcomes {MATURITY[scorecard.outcome_maturity]}</summary>
      <dl className="factLines">
        {rows.map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}
      </dl>
      {scorecard.realized_pnl_coverage_status !== "complete" ? (
        <p className="is-alertText">Realized P&amp;L coverage is {scorecard.realized_pnl_coverage_status}, so totals leave out some exits.</p>
      ) : null}
    </details>
  );
}

/** The lead's summary, and what could not be read, which shows on screen. */
function leadSentences(scorecard: ReadResult<PaperStrategyScorecard>, layers: ReadResult<StrategyLayers>, research: boolean): { sentences: string[]; failures: string[] } {
  const paths = research && scorecard.state === "loaded" ? scorecard.data.paths : null;
  const minimum = (paths?.[0] ?? (layers.state === "loaded" ? layers.data.layers[0]?.scorecard : undefined))?.profit_gate.minimum_lots;
  const pathCount = paths?.length ?? 0;
  const layerCount = layers.state === "loaded" ? layers.data.layers.length : 0;
  const parts = [
    pathCount ? plural(pathCount, "research path") : null,
    layerCount ? plural(layerCount, "strategy layer") : null,
  ].filter(Boolean);
  const sentences: string[] = [];
  if (parts.length) {
    sentences.push(`${parts.join(" and ")}, ${pathCount + layerCount > 1 ? "each " : ""}judged on its own${minimum ? ` against a ${minimum}-lot profit gate` : ""}.`);
  }
  const failures: string[] = [];
  if (research && scorecard.state === "unavailable") failures.push("The research scorecard could not be read.");
  else if (research && scorecard.state === "loaded" && !scorecard.data.paths.length) sentences.push("No research path has closed a trade yet.");
  if (layers.state === "unavailable") failures.push("The strategy layers could not be read.");
  return { sentences, failures };
}

/** Each layer's closed trades as a running total, so a run of losses shows before the kill rule does. */
function LaddersSection({ view }: { view: StrategyLayers }) {
  const trades = strategyTrades(view).filter(inAccount).filter((trade) => trade.pnl != null);
  const layers = view.layers.map((layer) => ({
    name: layerName(layer.layer),
    trades: trades
      .filter((trade) => trade.strategy?.layer === layer.layer)
      .sort((left, right) => left.closed.localeCompare(right.closed) || left.ticker.localeCompare(right.ticker))
      .map((trade): LadderTrade => ({ ticker: trade.ticker, opened: trade.opened, closed: trade.closed, pnl: Number(trade.pnl), ratio: trade.pnlRatio, reason: trade.reason })),
  })).filter((layer) => layer.trades.length);
  return (
    <LedgerSection title="Trade by trade" note="Each layer's latest closed trades in exit order, net of modelled costs.">
      {layers.length ? layers.map((layer) => <TradeLadder key={layer.name} {...layer} />) : <Empty>No layer has closed a trade yet.</Empty>}
    </LedgerSection>
  );
}

export async function StrategiesContent() {
  const [scorecard, layers, performance, executions, health] = await Promise.all([
    getPaperStrategyScorecard(),
    getStrategyLayers(),
    getPerformance(),
    getPaperExecutions(),
    getHealth(),
  ]);
  // With health unread the machine is unknown: the research columns then show only where the research account has equity.
  const research = researchRuns(health.state === "loaded" ? health.data : null)
    ?? (performance.state === "loaded" && performance.data.accounts.some((item) => item.account === "research" && item.latest != null));
  const lead = leadSentences(scorecard, layers, research);
  return (
    <>
      <PageLead title="Strategies" sentences={lead.sentences} notice={lead.failures.join(" ") || null} />
      <CompareSection scorecard={scorecard} layers={layers} research={research} />
      {layers.state === "loaded" ? <LaddersSection view={layers.data} /> : null}
      <AccountsCompare scorecard={scorecard} layers={layers} performance={performance} executions={executions} health={health} research={research} />
    </>
  );
}
