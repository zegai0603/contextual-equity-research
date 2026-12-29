import { getActivity, getPaperEntryQueue, getPaperExecutions, getPerformance, getStrategyLayers } from "@/lib/api";
import { activityWindow, feedRows } from "@/lib/activity";
import { formatSession, formatUsd, plural } from "@/lib/format";
import { accountSummaries, metricsStartNote } from "@/lib/performance";
import { countActivePaperOrders } from "@/lib/portfolio";
import { overlayText, researchOpenPositions, strategyOpenPositions } from "@/lib/positions";
import { idleText, inAccount } from "@/lib/strategy";
import type { AccountKey } from "@/lib/trades";

import { AccountPanel, OpenSummary, type AccountFact } from "@/components/accounts/account-panel";
import { accountHref } from "@/lib/url";
import { Ratio } from "@/components/ui/amount";
import { Empty, LedgerSection } from "@/components/ui/ledger";
import { ReadStateNotice } from "@/components/ui/read-state";

/** Each account at a glance: value and return beside the benchmark, what it holds and what comes next. */
export async function AccountsSection() {
  const [performance, executions, queue, layers] = await Promise.all([getPerformance(), getPaperExecutions(), getPaperEntryQueue(), getStrategyLayers()]);
  const summaries = performance.state === "loaded" ? accountSummaries(performance.data) : [];
  const summaryOf = (account: AccountKey) => summaries.find((summary) => summary.account === account) ?? null;
  const benchmark = performance.state === "loaded" ? performance.data.benchmark : "SPY";
  const missing = performance.state === "loaded"
    ? "No equity recorded yet. The account equity job reads Alpaca every 30 minutes in market hours."
    : "Equity could not be read.";

  // The strategy account is always shown; the research account only where it has equity (the Mac).
  const accounts: AccountKey[] = summaries.some((summary) => summary.account === "research") ? ["strategy", "research"] : ["strategy"];
  const researchFacts: AccountFact[] = [];
  if (executions.state === "unavailable") {
    researchFacts.push({ label: "Open", value: "Positions could not be read", alert: true });
  } else {
    const positions = researchOpenPositions(executions.data, () => "");
    const flagged = positions.filter((position) => position.flagged).map((position) => position.ticker);
    researchFacts.push({ label: "Open", value: <OpenSummary positions={positions} /> });
    if (flagged.length) researchFacts.push({ label: "Review", value: `${plural(flagged.length, "position")} flagged: ${flagged.join(", ")}`, alert: true });
    const queued = queue.state === "loaded" ? queue.data.items.filter((item) => item.state !== "blocked").length : null;
    const resting = countActivePaperOrders(executions.data);
    researchFacts.push({
      label: "Next",
      value: `${queued == null ? "Entry queue unavailable" : queued ? `${plural(queued, "entry", "entries")} queued` : "No entry queued"}${resting ? ` · ${plural(resting, "order")} resting` : ""}`,
    });
  }

  const strategyFacts: AccountFact[] = [];
  if (layers.state === "unavailable") {
    strategyFacts.push({ label: "Open", value: "Positions could not be read", alert: true });
  } else {
    const positions = strategyOpenPositions(layers.data);
    const flagged = positions.filter((position) => position.flagged).map((position) => position.ticker);
    const entering = layers.data.active_positions.filter((position) => position.status === "pending").length;
    // Old-account positions are listed on the account page; their money is not in this account.
    strategyFacts.push({ label: "Open", value: <OpenSummary positions={positions.filter(inAccount)} /> });
    const overlay = overlayText(layers.data);
    if (overlay) strategyFacts.push({ label: "Overlay", value: overlay });
    if (flagged.length) strategyFacts.push({ label: "Review", value: `${plural(flagged.length, "position")} in error: ${flagged.join(", ")}`, alert: true });
    strategyFacts.push({ label: "Next", value: entering ? `${plural(entering, "entry", "entries")} at the next open` : "No entry at the next open" });
  }

  return (
    <LedgerSection title="Accounts" note={`Each account against ${benchmark} since the day before its equity first moved, or its own start. Open one for its profit day by day.${performance.state === "loaded" ? metricsStartNote(performance.data) : ""}`}>
      {performance.state === "unavailable" ? <ReadStateNotice kind={performance.kind} subject="account equity" /> : null}
      <div className="accountColumns">
        {accounts.map((account) => (
          <AccountPanel
            key={account}
            account={account}
            summary={summaryOf(account)}
            benchmark={benchmark}
            href={accountHref(account)}
            facts={account === "research" ? researchFacts : strategyFacts}
            cashNote={idleText(summaryOf(account)?.cash, summaryOf(account)?.equity, account === "strategy" && layers.state === "loaded" ? layers.data : null)}
            missing={missing}
          />
        ))}
        <section className="accountColumn" aria-label="Live account">
          <h3>Live account</h3>
          <p className="emptyLine">Not connected. It appears here the same way once it has keys and your go-ahead.</p>
        </section>
      </div>
    </LedgerSection>
  );
}

export async function ActivitySection() {
  const activity = await getActivity();
  if (activity.state === "unavailable") {
    return <LedgerSection title="Since yesterday"><ReadStateNotice kind={activity.kind} subject="activity" /></LedgerSection>;
  }
  const { data } = activity;
  const since = activityWindow(data);
  return (
    <LedgerSection title={`Since ${since}`} showNote note={`Newest first, from the start of ${formatSession(data.since)}. Times are New York.`}>
      {data.events.length ? (
        <ol className="activityList">
          {feedRows(data.events).map(({ event, line, when, tickers }, index) => (
            <li key={`${event.session}-${event.at}-${index}`} className={line.alert ? "is-alert" : undefined}>
              <time dateTime={event.at ?? event.session}><span>{when.day}</span> {when.time}</time>
              <strong>{tickers.length > 1 ? plural(tickers.length, "signal") : line.subject}</strong>
              <span>
                {line.text}
                {line.lotReturn != null ? <>, <Ratio value={line.lotReturn} /> net</> : null}
                {tickers.length > 1 ? <small>{tickers.join(", ")}</small> : null}
                {line.source ? <small>{line.source}</small> : null}
              </span>
            </li>
          ))}
        </ol>
      ) : <Empty>No fills, skips, kill trips or stops since {since}.</Empty>}
      {data.omitted ? <p className="quiet">{plural(data.omitted, "older event is", "older events are")} not shown.</p> : null}
    </LedgerSection>
  );
}
