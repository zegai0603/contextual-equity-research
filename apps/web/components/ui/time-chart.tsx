"use client";

import type { KeyboardEvent, PointerEvent, ReactNode } from "react";

import { formatSession, formatShortSession as shortSession } from "@/lib/format";

export type Series = {
  label: string;
  values: (number | null)[];
  kind: "account" | "benchmark" | "drawdown";
  /** Where the line stands before the first session, drawn from the left edge (a profit's $0, an entry price). */
  origin?: number;
  /** A dot on every point, classed by the point's own tone (a trade's win or loss). */
  points?: (string | undefined)[];
};
export type Marker = { index: number; kind: "entry" | "exit" };
export type Level = { value: number; label: string };

const WIDTH = 1000;
const HEIGHT = 200;
const PAD = 12;

/** Round gridline values (1, 2, 2.5 or 5 times a power of ten) across low to high. */
export function ticks(low: number, high: number, count = 4): number[] {
  const span = high - low || Math.abs(high) || 1;
  const raw = span / count;
  const power = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((multiple) => multiple * power).find((size) => size >= raw)!;
  const values: number[] = [];
  for (let value = Math.ceil(low / step) * step; value <= high + step * 1e-9; value += step) values.push(Number(value.toFixed(10)));
  return values;
}

/** The index of the slot under a horizontal position, for `count` equal slots across `width`. */
export const slotAt = (offset: number, width: number, count: number) => Math.max(0, Math.min(count - 1, Math.floor((offset / (width || 1)) * count)));

/**
 * One time axis of equal session slots with a crosshair that follows the pointer or a drag and
 * snaps to a session, gridlines with their values, level lines and trade markers. The parent owns
 * the index, so several charts and the calendar can share one picked day; arrow keys step it.
 */
export function TimeChart({
  sessions,
  series,
  index,
  onHover,
  onPick,
  format,
  label,
  readout,
  markers = [],
  levels = [],
  zero = true,
  size,
  axis = true,
}: {
  sessions: string[];
  series: Series[];
  index: number;
  onHover: (index: number | null) => void;
  onPick: (index: number) => void;
  format: (value: number) => string;
  label: string;
  /** What the crosshair reads at the index, shown beside it. */
  readout: ReactNode;
  markers?: Marker[];
  levels?: Level[];
  zero?: boolean;
  size?: "is-small" | "is-strip";
  axis?: boolean;
}) {
  const count = sessions.length;
  const values = series.flatMap((line) => [...line.values, line.origin ?? null].filter((value): value is number => value != null));
  const all = [...values, ...levels.map((level) => level.value), ...(zero ? [0] : [])];
  let low = Math.min(...all);
  let high = Math.max(...all);
  if (low === high) [low, high] = [low - (Math.abs(low) || 1) * 0.05, high + (Math.abs(high) || 1) * 0.05];
  const x = (slot: number) => ((slot + 0.5) / count) * WIDTH;
  const y = (value: number) => PAD + (1 - (value - low) / (high - low)) * (HEIGHT - 2 * PAD);
  const left = (slot: number) => `${(x(slot) / WIDTH) * 100}%`;
  const top = (value: number) => `${(y(value) / HEIGHT) * 100}%`;
  const path = (line: (number | null)[], origin?: number) => {
    let drawing = origin != null && line[0] != null;
    const start = drawing ? `M0,${y(origin!).toFixed(1)}` : "";
    return start + line.map((value, slot) => {
      if (value == null) {
        drawing = false;
        return "";
      }
      const command = `${drawing ? "L" : "M"}${x(slot).toFixed(1)},${y(value).toFixed(1)}`;
      drawing = true;
      return command;
    }).join("");
  };
  const grid = ticks(low, high, size === "is-strip" ? 2 : 4).filter((value) => value >= low && value <= high);
  const dates = count > 1 ? [...new Set([0, Math.round((count - 1) / 3), Math.round(((count - 1) * 2) / 3), count - 1])] : [0];

  const slot = (event: PointerEvent<HTMLDivElement>) => {
    const box = event.currentTarget.getBoundingClientRect();
    return slotAt(event.clientX - box.left, box.width, count);
  };
  const keys: Record<string, number> = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: count - 1 };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!(event.key in keys)) return;
    event.preventDefault();
    onPick(Math.max(0, Math.min(count - 1, keys[event.key])));
  };

  return (
    <div className={`timeChart${size ? ` ${size}` : ""}`}>
      <div
        className="timePlot"
        role="slider"
        tabIndex={0}
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={count - 1}
        aria-valuenow={index}
        aria-valuetext={formatSession(sessions[index])}
        onKeyDown={onKeyDown}
        onPointerDown={(event) => {
          event.currentTarget.setPointerCapture?.(event.pointerId);
          onPick(slot(event));
        }}
        onPointerMove={(event) => (event.buttons ? onPick(slot(event)) : onHover(slot(event)))}
        onPointerLeave={() => onHover(null)}
      >
        <svg viewBox={`0 0 ${WIDTH} ${HEIGHT}`} preserveAspectRatio="none" aria-hidden="true" focusable="false">
          {grid.map((value) => <line key={value} className={value === 0 ? "chartZero" : "chartGrid"} x1={0} x2={WIDTH} y1={y(value)} y2={y(value)} vectorEffect="non-scaling-stroke" />)}
          {levels.map((level) => <line key={level.label} className="chartLevel" x1={0} x2={WIDTH} y1={y(level.value)} y2={y(level.value)} vectorEffect="non-scaling-stroke" />)}
          {series.map((line) => line.kind === "drawdown"
            ? <path key={line.label} className="chartArea is-drawdown" d={`${path(line.values, line.origin)}L${x(count - 1).toFixed(1)},${y(0).toFixed(1)}L${line.origin == null ? x(0).toFixed(1) : 0},${y(0).toFixed(1)}Z`} />
            : null)}
          {series.map((line) => <path key={line.label} className={`chartLine is-${line.kind}`} d={path(line.values, line.origin)} vectorEffect="non-scaling-stroke" />)}
          <line className="chartCrosshair" x1={x(index)} x2={x(index)} y1={0} y2={HEIGHT} vectorEffect="non-scaling-stroke" />
        </svg>
        {grid.map((value) => <span key={value} className="chartTick" style={{ top: top(value) }}>{format(value)}</span>)}
        {levels.map((level) => <span key={level.label} className="chartTick is-level" style={{ top: top(level.value) }}>{level.label} {format(level.value)}</span>)}
        {series.flatMap((line) => (line.points ?? []).map((tone, slot) => (line.values[slot] == null ? null : (
          <span key={`${line.label}-${slot}`} className={`chartPoint ${tone ?? ""}`} style={{ left: left(slot), top: top(line.values[slot]!) }} />
        ))))}
        {markers.map((marker) => {
          const value = series[0]?.values[marker.index];
          return value == null ? null : <span key={`${marker.kind}-${marker.index}`} className={`chartMarker is-${marker.kind}`} style={{ left: left(marker.index), top: top(value) }} />;
        })}
        {series.map((line) => (line.values[index] == null ? null : (
          <span key={line.label} className={`chartDot is-${line.kind}`} style={{ left: left(index), top: top(line.values[index]!) }} />
        )))}
        <div className={`chartTip${x(index) > WIDTH * 0.55 ? " is-left" : ""}`} style={{ left: left(index) }} aria-hidden="true">{readout}</div>
      </div>
      {axis ? (
        <p className="chartAxis" aria-hidden="true">
          {dates.map((slotIndex) => <span key={slotIndex} style={{ left: left(slotIndex) }}>{shortSession(sessions[slotIndex])}</span>)}
        </p>
      ) : null}
    </div>
  );
}
