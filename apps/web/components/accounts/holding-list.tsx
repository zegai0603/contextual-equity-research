"use client";

import { useState } from "react";

import { valueDays, type HoldingClose } from "@/lib/daily";
import { formatPrice, formatSession } from "@/lib/format";

import { money, tone } from "@/components/accounts/figures";
import { TimeChart, type Level, type Marker } from "@/components/ui/time-chart";

export type Holding = {
  ticker: string;
  facts: { label: string; value: string; note?: string }[];
  /** The fill, the shares and each session's price; the days are valued from them here, so a closed row costs the page little. */
  entry: number | null;
  quantity: number | null;
  closes: HoldingClose[];
  /** Price lines drawn across the chart: the entry fill and the stop. */
  levels?: Level[];
  /** Whether the last day is the exit. */
  exited?: boolean;
};

/** One holding opened: its price against the entry and stop with a crosshair, a few key figures, then the days. */
export function HoldingChart({ holding: { entry, quantity, closes, ...holding } }: { holding: Holding }) {
  const days = valueDays(entry, quantity, closes);
  const [picked, setPicked] = useState(days.length - 1);
  const [hover, setHover] = useState<number | null>(null);
  const shown = hover ?? picked;
  const day = days[shown];
  const markers: Marker[] = days.length ? [{ index: 0, kind: "entry" }] : [];
  if (holding.exited && days.length > 1) markers.push({ index: days.length - 1, kind: "exit" });
  return (
    <div className="holdingDetail">
      {day ? (
        <>
          <p className="pnlReading" aria-live="polite">
            <strong>{formatSession(day.session)}</strong> · {day.live ? "last trade" : "close"} {formatPrice(day.close.toFixed(2))} · that day <strong className={tone(day.pnl)}>{money(day.pnl)}</strong> · total <strong className={tone(day.total)}>{money(day.total)}</strong>
          </p>
          <TimeChart
            sessions={days.map((point) => point.session)}
            index={shown}
            onHover={setHover}
            onPick={(index) => {
              setPicked(index);
              setHover(null);
            }}
            size="is-small"
            label={`${holding.ticker} close by day`}
            series={[{ label: holding.ticker, kind: "account", values: days.map((point) => point.close), origin: holding.levels?.find((level) => level.label === "Entry")?.value }]}
            levels={holding.levels}
            markers={markers}
            zero={false}
            format={(value) => formatPrice(value.toFixed(2))}
            readout={<><strong>{formatSession(day.session)}</strong><span>{formatPrice(day.close.toFixed(2))}</span><span className={tone(day.total)}>{money(day.total)} total</span></>}
          />
        </>
      ) : <p className="emptyLine">The chart starts after its first close.</p>}
      <dl className="scoreFacts">
        {holding.facts.map((fact) => <div key={fact.label}><dt>{fact.label}</dt><dd>{fact.value}</dd>{fact.note ? <dd className="quiet">{fact.note}</dd> : null}</div>)}
      </dl>
      {days.length ? (
        <details className="quietDisclosure">
          <summary>Each day</summary>
          <p className="pnlRow is-head" aria-hidden="true"><span>Day</span><span>Close</span><span>That day</span><span>Total</span></p>
          <ol className="pnlList">
            {[...days].reverse().map((point) => {
              const index = days.indexOf(point);
              return (
                <li key={point.session}>
                  <button type="button" aria-pressed={index === shown} className="pnlRow" onClick={() => setPicked(index)}>
                    <span>{formatSession(point.session)}</span>
                    <span>{formatPrice(point.close.toFixed(2))}</span>
                    <span className={tone(point.pnl)}>{money(point.pnl)}</span>
                    <span className={tone(point.total)}>{money(point.total)}</span>
                  </button>
                </li>
              );
            })}
          </ol>
        </details>
      ) : null}
    </div>
  );
}
