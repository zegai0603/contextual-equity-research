"use client";

import { useState } from "react";

import { formatClose, formatPercent, formatSession, formatUsd, sentenceCase } from "@/lib/format";
import { HALF_NAMES, halfFigures, halfSeries, lineCounts, lineFigures, lineSentence, lineSpan, type HalfFigures } from "@/lib/halves";
import type { AccountHalf, StrategyHalves } from "@/lib/types";

import { Amount, Ratio } from "@/components/ui/amount";
import { ExpandableRow } from "@/components/ui/expandable-row";
import { TableScroll } from "@/components/ui/ledger";
import { TimeChart } from "@/components/ui/time-chart";

const COLUMNS = 7;
const whole = (value: number) => formatUsd(value.toFixed(2), { whole: true });
const signed = (value: number | null) => (value == null ? "not priced yet" : formatUsd(value.toFixed(2), { signed: true }));

/** The cells a half and a line share after the name; a phone keeps the profit and the gap to SPY, with the dates under the name. */
function cells(held: string, figures: HalfFigures) {
  return [
    { wide: true, content: <span key="held">{held}</span> },
    { wide: true, numeric: true, content: <span key="in">{whole(figures.bought)}</span> },
    { wide: true, numeric: true, content: <span key="back">{whole(figures.back)}</span> },
    { numeric: true, content: <span key="profit"><Amount value={figures.profit.toFixed(2)} /><small className="pctChip"><Ratio value={figures.ratio} /></small></span> },
    { wide: true, numeric: true, content: <span key="spy">{figures.benchmark == null ? "—" : <Amount value={figures.benchmark.toFixed(2)} />}</span> },
    { numeric: true, content: <span key="gap">{figures.gap == null ? "—" : <Amount value={figures.gap.toFixed(2)} />}</span> },
  ];
}

/** The columns a phone hides, as one line in the opened row. */
const hidden = (figures: HalfFigures) => `${whole(figures.bought)} in · value or proceeds ${whole(figures.back)} · same dollars in SPY ${signed(figures.benchmark)}`;

function Head({ first }: { first: string }) {
  return (
    <thead>
      <tr>
        <th scope="col">{first}</th>
        <th scope="col" className="is-wide">Held</th>
        <th scope="col" className="num is-wide">Dollars in</th>
        <th scope="col" className="num is-wide">Value or proceeds</th>
        <th scope="col" className="num">Profit</th>
        <th scope="col" className="num is-wide">Same dollars in SPY</th>
        <th scope="col" className="num">Against SPY</th>
      </tr>
    </thead>
  );
}

/** One half opened: every stretch in a symbol from flat to flat, best profit first, each opening to its fills. */
function HalfLines({ half }: { half: AccountHalf }) {
  const name = HALF_NAMES[half.half];
  return (
    <>
      <p className="narrowOnly">{hidden(halfFigures(half))}</p>
      <p className="tableSummary">{lineCounts(half.lines)}</p>
      <table className="ledgerTable tradesTable halfLines">
        <caption className="srOnly">{name}: each position, open and closed</caption>
        <Head first={half.half === "overlay" ? "Fund" : "Ticker"} />
        <tbody>
          {half.lines.map((line) => {
            const figures = lineFigures(line);
            return (
              <ExpandableRow
                key={`${line.symbol}-${line.opened}-${line.closed}`}
                name={line.symbol}
                note={lineSpan(line)}
                columns={COLUMNS}
                cells={cells(sentenceCase(lineSpan(line)), figures)}
                detail={(
                  <>
                    <p className="narrowOnly">{hidden(figures)}</p>
                    <p>{lineSentence(line)}</p>
                  </>
                )}
              />
            );
          })}
        </tbody>
      </table>
    </>
  );
}

/**
 * The strategy account's two halves on the same rows: dollars in, what they are now, profit and
 * the same dollars in SPY, each half opening to its positions; then each half's profit at every
 * close on one dollar axis, where the pointer, a drag or the arrow keys read a day.
 */
export function HalvesBoard({ view }: { view: StrategyHalves }) {
  const { sessions, values } = halfSeries(view.halves);
  const [picked, setPicked] = useState(sessions.length - 1);
  const [hover, setHover] = useState<number | null>(null);
  const index = hover ?? picked;
  // Drift in the account's ink, the overlay in the quieter dashed grey: lightness and dash, not colour, tell them apart.
  const kind = (half: AccountHalf) => (half.half === "drift" ? "account" as const : "benchmark" as const);
  const based = view.halves.filter((half) => half.base != null);
  return (
    <div className="halvesBoard">
      <TableScroll label="Each half of the account against the same dollars in SPY">
        <table className="ledgerTable tradesTable halvesTable">
          <caption className="srOnly">Each half of the account against the same dollars in SPY</caption>
          <Head first="Half" />
          <tbody>
            {view.halves.map((half) => (
              <ExpandableRow
                key={half.half}
                name={HALF_NAMES[half.half]}
                note={`since ${formatSession(half.first_fill)}`}
                columns={COLUMNS}
                cells={cells(`Since ${formatSession(half.first_fill)}`, halfFigures(half))}
                detail={<HalfLines half={half} />}
              />
            ))}
          </tbody>
        </table>
      </TableScroll>
      {/* The base of each percent, in words: a half's is its share of the account at the start, a position's its own dollars. */}
      <p className="tableNote">
        {based.length && view.start_equity && view.start_session
          ? `A half's percent is of what it started with: ${based.map((half) => `${HALF_NAMES[half.half]} ${whole(half.base!)} (${formatPercent(half.share).replace(".00", "")})`).join(" and ")} of the account's ${formatUsd(view.start_equity, { whole: true })} at ${formatClose(view.start_session)}. `
          : "A half has no percent: no account value is recorded before its first fill. "}
        A position&apos;s percent is of its dollars in.
      </p>
      <details className="quietDisclosure">
        <summary>How the SPY figure is worked out</summary>
        <p>Every buy buys the same dollars of SPY at SPY&apos;s price in that fill&apos;s minute, and every sale sells the same fraction of those SPY shares in its minute; what is left is priced like the holding. SPY&apos;s own dividends are not counted. Profit is sales less buys, plus what is held and any dividends, from the broker&apos;s fills.</p>
      </details>

      {sessions.length ? (
        <>
          <h3>Profit of each half, day by day</h3>
          {/* The key and the picked day in one line, so the names never rest on the line styles alone. */}
          <p className="pnlReading chartKeys is-row" aria-live="polite">
            <strong>{formatSession(sessions[index])}</strong>
            {view.halves.map((half, position) => (
              <span key={half.half} className={`chartKey is-${kind(half)}`}>
                {HALF_NAMES[half.half]} {values[position][index] == null ? "not started" : <Amount value={values[position][index]!.toFixed(2)} whole />}
              </span>
            ))}
          </p>
          <TimeChart
            sessions={sessions}
            index={index}
            onHover={setHover}
            onPick={(next) => {
              setPicked(next);
              setHover(null);
            }}
            label="Profit of each half by day"
            series={view.halves.map((half, position) => ({ label: HALF_NAMES[half.half], kind: kind(half), values: values[position], origin: 0 }))}
            format={(value) => formatUsd(value, { signed: true, whole: true })}
            readout={(
              <>
                <strong>{formatSession(sessions[index])}</strong>
                {view.halves.map((half, position) => (
                  <span key={half.half}><i className={`chartKey is-${kind(half)}`} />{HALF_NAMES[half.half]} {values[position][index] == null ? "—" : formatUsd(values[position][index]!.toFixed(2), { signed: true, whole: true })}</span>
                ))}
              </>
            )}
          />
        </>
      ) : null}
    </div>
  );
}
