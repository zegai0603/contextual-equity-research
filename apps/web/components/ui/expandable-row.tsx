"use client";

import { useId, useState, type ReactNode } from "react";

/**
 * A table row whose first cell opens a detail row beneath it. The detail is drawn only while
 * the row is open, so a closed row's charts and lists are not in the page.
 */
export function ExpandableRow({
  name,
  note,
  cells,
  detail,
  columns,
  className,
}: {
  name: string;
  /** A quiet line under the name on narrow screens, for the one fact a hidden column would have said. */
  note?: string;
  /** `wide` cells are hidden on narrow screens, where the detail row carries them instead. */
  cells: { content: ReactNode; numeric?: boolean; wide?: boolean }[];
  detail: ReactNode;
  columns: number;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const detailId = useId();
  return (
    <>
      <tr className={`expandableRow${open ? " is-open" : ""}${className ? ` ${className}` : ""}`}>
        <th scope="row">
          <button type="button" aria-expanded={open} aria-controls={detailId} onClick={() => setOpen((value) => !value)}>
            <span className="disclosureGlyph" aria-hidden="true" />
            {name}
          </button>
          {note ? <small className="rowNote">{note}</small> : null}
        </th>
        {cells.map((cell, index) => <td key={index} className={[cell.numeric ? "num" : "", cell.wide ? "is-wide" : ""].join(" ").trim() || undefined}>{cell.content}</td>)}
      </tr>
      <tr className="detailRow" id={detailId} hidden={!open}>
        <td colSpan={columns}>{open ? detail : null}</td>
      </tr>
    </>
  );
}
