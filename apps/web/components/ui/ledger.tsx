import type { ReactNode } from "react";

/**
 * One ledger row: the section's name in the left margin, its content on the right.
 * Sections are separated by a rule, never boxed.
 */
export function LedgerSection({
  title,
  note,
  id,
  half = false,
  showNote = false,
  children,
}: {
  title: string;
  note?: ReactNode;
  /** Keeps a plain-text note on screen: for one that says something the section's figures do not. */
  showNote?: boolean;
  id?: string;
  /** Takes one of the page grid's two columns instead of the full width. */
  half?: boolean;
  children: ReactNode;
}) {
  const headingId = `${id ?? title.toLowerCase().replace(/[^a-z0-9]+/g, "-")}-heading`;
  return (
    <section className={half ? "ledgerRow is-half" : "ledgerRow"} id={id} aria-labelledby={headingId}>
      <div className="ledgerMargin">
        <h2 id={headingId}>{title}</h2>
        {/* A plain-text note is context for screen readers; a note with figures or links stays on screen. */}
        {note ? <p className={typeof note === "string" && !showNote ? "srOnly" : undefined}>{note}</p> : null}
      </div>
      <div className="ledgerBody">{children}</div>
    </section>
  );
}

/** A page's opening: the answer as a sentence, then optional supporting lines. */
export function PageLead({ title, sentences, notice, children }: { title: string; sentences: string[]; notice?: string | null; children?: ReactNode }) {
  return (
    <header className="pageLead">
      <h1 className="pageTitle">{title}</h1>
      {/* The key figures carry the page on screen; the sentence is its summary for screen readers. */}
      {sentences.length ? <p className="leadSentence srOnly">{sentences.join(" ")}</p> : null}
      {/* What could not be read, or why there are no figures, has nothing else to carry it, so it shows. */}
      {notice ? <p className="leadSentence">{notice}</p> : null}
      {children}
    </header>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="emptyLine">{children}</p>;
}

export function SectionLoading({ title }: { title: string }) {
  return (
    <LedgerSection title={title}>
      <p className="emptyLine" aria-live="polite">Loading</p>
    </LedgerSection>
  );
}

/**
 * A wide table's own scroll container. It is focusable so keyboard users can scroll it
 * sideways on narrow screens, and named after the table it holds.
 */
export function TableScroll({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="tableScroll" role="group" aria-label={label} tabIndex={0}>
      {children}
    </div>
  );
}
