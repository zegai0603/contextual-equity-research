import { getHealth, getPaperExecutionControl, getPaperExecutions, getPaperStrategyScorecard, getPerformance, getStrategyLayers } from "@/lib/api";
import { formatSession } from "@/lib/format";
import { accountSummaries } from "@/lib/performance";
import { countActivePaperOrders } from "@/lib/portfolio";
import { headlinePaths, REGIME } from "@/lib/strategy";
import { overviewHeadline, researchRuns, statusItems } from "@/lib/summary";

import { PageLead } from "@/components/ui/ledger";

export async function OverviewLead() {
  const [executions, scorecard, control, health, layers, performance] = await Promise.all([
    getPaperExecutions(),
    getPaperStrategyScorecard(),
    getPaperExecutionControl(),
    getHealth(),
    getStrategyLayers(),
    getPerformance(),
  ]);
  const sentences = overviewHeadline({
    accounts: performance.state === "loaded" ? accountSummaries(performance.data) : null,
    benchmark: performance.state === "loaded" ? performance.data.benchmark : "SPY",
    paths: headlinePaths(scorecard.state === "loaded" ? scorecard.data.paths : null, layers.state === "loaded" ? layers.data.layers : null),
  });
  const items = statusItems(
    control.state === "loaded" ? control.data : null,
    health.state === "loaded" ? health.data : null,
    executions.state === "loaded" ? countActivePaperOrders(executions.data) : null,
    researchRuns(health.state === "loaded" ? health.data : null),
  );
  if (layers.state === "loaded" && layers.data.regime) {
    items.push({
      label: "Market",
      value: `${REGIME[layers.data.regime]}${layers.data.regime_as_of ? ` at the ${formatSession(layers.data.regime_as_of)} close` : ""}`,
      alert: false,
    });
  }
  // The first sentence then says the account values could not be read, which nothing else on screen does.
  const failed = performance.state !== "loaded";
  return (
    <PageLead title="Accounts" sentences={failed ? sentences.slice(1) : sentences} notice={failed ? sentences[0] : null}>
      <dl className="statusLine" aria-label="Trading status">
        {items.map((item) => (
          <div key={item.label} className={item.alert ? "is-alert" : undefined}>
            <dt>{item.label}</dt>
            <dd>{item.value}</dd>
          </div>
        ))}
      </dl>
    </PageLead>
  );
}
