import { formatSession, plural } from "@/lib/format";
import { REGIME, layerName, regimeCounts, regimeHistorySentences, regimeRuns, tradingLayer, type RegimeRun } from "@/lib/strategy";
import type { StrategyLayers } from "@/lib/types";

import { TableScroll } from "@/components/ui/ledger";

const trader = (view: StrategyLayers, run: Pick<RegimeRun, "regime">) => {
  const layer = tradingLayer(view, run.regime);
  return layer ? layerName(layer.layer) : "no layer";
};

/**
 * One cell per session, dark while the S&P 500 closed above its 200-session average and light
 * below it, so it reads in greyscale. The sentences and the runs table carry every value.
 * It sits under the strategy account's facts, because the regime is what switches its layers.
 */
export function RegimeRibbon({ view }: { view: StrategyLayers }) {
  const history = view.regime_history;
  // The strategy server stores no SPY bars (its runner reads them from Alpaca), so there the block could never draw.
  if (!history.length && !view.benchmark_sessions) return null;
  const runs = regimeRuns(history);
  const counts = regimeCounts(history);
  return (
    <section className="regimeBlock" aria-labelledby="market-regime-heading">
      <h3 id="market-regime-heading">Market regime</h3>
      <p className="srOnly">One cell per session, rebuilt from stored SPY closes against their 200-session average.</p>
      {/* With too few closes for a ribbon, the sentence saying so is all the block has, so it shows. */}
      <p className={runs.length ? "accountSentence srOnly" : "quiet"}>{regimeHistorySentences(view).join(" ")}</p>
      {runs.length ? (
        <>
          <figure className="ribbon">
            <div
              className="ribbonTrack"
              role="img"
              aria-label={`Market regime by session from ${formatSession(history[0].session)} to ${formatSession(history.at(-1)!.session)}, in ${plural(runs.length, "run")}. The runs table below lists each one.`}
              style={{ gridTemplateColumns: `repeat(${history.length}, minmax(0, 1fr))` }}
            >
              {runs.map((run) => (
                <span
                  key={run.from}
                  className={`ribbonRun is-${run.regime}`}
                  style={{ gridColumn: `span ${run.sessions}` }}
                  title={`${REGIME[run.regime]}, ${formatSession(run.from)} to ${formatSession(run.to)}: ${plural(run.sessions, "session")}, ${trader(view, run)} trading`}
                />
              ))}
            </div>
            <div className="ribbonAxis" aria-hidden="true">
              <span>{formatSession(history[0].session)}</span>
              <span>{formatSession(history.at(-1)!.session)}</span>
            </div>
            <figcaption className="ribbonLegend">
              {(["risk_on", "risk_off"] as const).map((regime) => (
                <span key={regime}>
                  <span className={`ribbonKey is-${regime}`} aria-hidden="true" />
                  {REGIME[regime]}, {trader(view, { regime })} trades <span className="quiet">{plural(counts[regime], "session")}</span>
                </span>
              ))}
            </figcaption>
          </figure>
          <details className="quietDisclosure">
            <summary>Runs as a table</summary>
            <TableScroll label="Market regime runs">
              <table className="ledgerTable">
                <caption className="srOnly">Market regime runs, newest first</caption>
                <thead>
                  <tr>
                    <th scope="col">Regime</th>
                    <th scope="col">Dates</th>
                    <th scope="col" className="num is-wide">Sessions</th>
                    <th scope="col">Trading</th>
                  </tr>
                </thead>
                <tbody>
                  {[...runs].reverse().map((run) => (
                    <tr key={run.from}>
                      <th scope="row">{REGIME[run.regime]}</th>
                      <td>{run.from === run.to ? formatSession(run.from) : `${formatSession(run.from)} to ${formatSession(run.to)}`}</td>
                      <td className="num is-wide">{run.sessions}</td>
                      <td>{trader(view, run)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </TableScroll>
          </details>
        </>
      ) : null}
    </section>
  );
}
