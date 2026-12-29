import { formatDate, formatPrice, label } from "@/lib/format";
import type { PaperExecution, PaperExecutionCaseCheck } from "@/lib/types";

type Decimal = { coefficient: bigint; scale: number };

type Falsifier = {
  statement: string;
  status: "not_evaluated" | "triggered" | "not_triggered" | "unknown";
  evaluated_at: string | null;
};

export type CaseCheckView = {
  availability: "available" | "unavailable" | "unknown";
  availabilityLabel: string;
  zone: "below" | "inside" | "above" | "unknown";
  zoneLabel: string;
  zoneNote: string;
  horizonLabel: string;
  evidenceTone: "fresh" | "overdue" | "unknown";
  evidenceLabel: string;
  evidenceDetail: string;
  falsifierLabel: string;
  falsifiers: Falsifier[];
};

const ISO_DAY = /\b(\d{4}-\d{2}-\d{2})\b/;
const MILLISECONDS_PER_DAY = 86_400_000;

function parseDecimal(value: string): Decimal | null {
  const match = /^([+-]?)(\d+)(?:\.(\d+))?$/.exec(value.trim());
  if (!match) return null;
  const fraction = match[3] ?? "";
  const coefficient = BigInt(`${match[2]}${fraction}`) * (match[1] === "-" ? BigInt(-1) : BigInt(1));
  return { coefficient, scale: fraction.length };
}

function compareDecimals(left: string, right: string): number | null {
  const leftValue = parseDecimal(left);
  const rightValue = parseDecimal(right);
  if (!leftValue || !rightValue) return null;
  const scale = Math.max(leftValue.scale, rightValue.scale);
  const leftCoefficient = leftValue.coefficient * BigInt(10) ** BigInt(scale - leftValue.scale);
  const rightCoefficient = rightValue.coefficient * BigInt(10) ** BigInt(scale - rightValue.scale);
  return leftCoefficient < rightCoefficient ? -1 : leftCoefficient > rightCoefficient ? 1 : 0;
}

function validIsoDay(value?: string): string | null {
  if (!value || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const date = new Date(`${value}T00:00:00Z`);
  return Number.isNaN(date.getTime()) || date.toISOString().slice(0, 10) !== value ? null : value;
}

function formatIsoDay(value: string): string {
  return new Intl.DateTimeFormat("en-SG", { dateStyle: "medium", timeZone: "UTC" }).format(
    new Date(`${value}T00:00:00Z`),
  );
}

function evidenceDeadline(check?: PaperExecutionCaseCheck | null): string | null {
  const explicit = validIsoDay(check?.evidence_deadline_at?.slice(0, 10));
  if (explicit) return explicit;
  const embedded = check?.next_evidence_window?.match(ISO_DAY)?.[1];
  return validIsoDay(embedded);
}

function normalizeFalsifiers(check?: PaperExecutionCaseCheck | null): Falsifier[] {
  return (check?.falsifiers ?? []).flatMap((item) => {
    if (!item || typeof item.statement !== "string") return [];
    const status: Falsifier["status"] = ["not_evaluated", "triggered", "not_triggered", "unknown"].includes(item.status)
      ? item.status as Falsifier["status"]
      : "unknown";
    return [{ statement: item.statement, status, evaluated_at: item.evaluated_at }];
  });
}

function holdingLabel(check?: PaperExecutionCaseCheck | null): string {
  const enteredAt = check?.entered_at ? new Date(check.entered_at).getTime() : Number.NaN;
  const serverNow = check?.server_now ? new Date(check.server_now).getTime() : Number.NaN;
  const maximum = check?.maximum_holding_days;
  const heldDays = Number.isFinite(enteredAt) && Number.isFinite(serverNow) && serverNow >= enteredAt
    ? Math.floor((serverNow - enteredAt) / MILLISECONDS_PER_DAY)
    : null;

  if (heldDays == null && maximum == null) return "Holding horizon unknown";
  if (heldDays == null) return `Holding age unknown · ${maximum}-day maximum`;
  if (maximum == null) return `${heldDays} days held · maximum unknown`;
  return `${heldDays} / ${maximum} days`;
}

export function deriveCaseCheckView(execution: PaperExecution): CaseCheckView {
  const check = execution.case_check;
  const unavailable = check?.status === "unassessable";
  const availability = unavailable ? "unavailable" : check ? "available" : "unknown";
  const availabilityLabel = unavailable
    ? "Case check unassessable"
    : check?.review_required
      ? "Automated reassessment pending"
      : check
        ? "Case context current"
      : "Case context unknown";

  const currentPrice = check?.paper_mark_price;
  const downside = check?.downside_value_per_share;
  const base = check?.base_value_per_share;
  const downsideComparison = currentPrice && downside ? compareDecimals(currentPrice, downside) : null;
  const baseComparison = currentPrice && base ? compareDecimals(currentPrice, base) : null;
  const zone = downsideComparison == null || baseComparison == null
    ? "unknown"
    : downsideComparison < 0
      ? "below"
      : baseComparison > 0
        ? "above"
        : "inside";
  const zoneLabel = zone === "below"
    ? "Below recorded downside"
    : zone === "above"
      ? "Above recorded base"
      : zone === "inside"
        ? "Inside recorded range"
        : "Valuation zone unknown";
  const zoneNote = zone === "unknown"
    ? "Not enough valuation data. Thesis status remains unknown."
    : "Price zone only, not thesis confirmation.";

  const deadline = evidenceDeadline(check);
  const serverDay = validIsoDay(check?.server_now?.slice(0, 10));
  const evidenceTone = check?.evidence_overdue === true
    ? "overdue"
    : check?.evidence_overdue === false
      ? "fresh"
      : !deadline || !serverDay
        ? "unknown"
        : deadline < serverDay
          ? "overdue"
          : "fresh";
  const evidenceLabel = !deadline || !serverDay
    ? "Evidence deadline unknown"
    : evidenceTone === "overdue"
      ? `Overdue since ${formatIsoDay(deadline)}`
      : deadline === serverDay
        ? "Evidence refresh due today"
        : `Evidence refresh due ${formatIsoDay(deadline)}`;
  const evidenceDetail = check?.next_evidence_window ?? "No evidence-refresh window is recorded.";

  const falsifiers = normalizeFalsifiers(check);
  const falsifierLabel = falsifiers.length === 0
    ? "Falsifier status not recorded"
    : falsifiers.some((item) => item.status === "triggered")
      ? "Falsifier triggered"
      : falsifiers.every((item) => item.status === "not_triggered")
        ? "Recorded observations not triggered"
        : "Falsifiers not evaluated";

  return {
    availability,
    availabilityLabel,
    zone,
    zoneLabel,
    zoneNote,
    horizonLabel: holdingLabel(check),
    evidenceTone,
    evidenceLabel,
    evidenceDetail,
    falsifierLabel,
    falsifiers,
  };
}

function valueOrUnknown(value?: string | null): string {
  return value ? formatPrice(value) : "Unknown";
}

function readinessLabel(readiness?: string[]): string {
  if (!readiness?.length) return "ready";
  if (readiness.length === 1) return label(readiness[0]);
  return `${readiness.length} readiness flags`;
}

function ApprovalRecord({ execution }: { execution: PaperExecution }) {
  const check = execution.case_check;
  const rows: [string, string][] = [
    ["Submission", label(execution.submission_mode)],
    ["Lineage", check?.lineage.status ? label(check.lineage.status) : "Unknown"],
    ["Frozen at approval", check ? (check.lineage.frozen_at_approval ? "Yes" : "No") : "Unknown"],
    ["Research snapshot", `${check?.lineage.research_snapshot_id ?? "Unknown"}${check?.lineage.research_snapshot_version != null ? ` · v${check.lineage.research_snapshot_version}` : ""}`],
    ["Research as of", check?.lineage.research_as_of ? formatDate(check.lineage.research_as_of) : "Unknown"],
    ["Evidence hash", check?.lineage.research_evidence_hash ?? "Unknown"],
    ["Valuation run", check?.lineage.valuation_run_id ?? "Unknown"],
    ["Risk proposal", check?.lineage.risk_proposal_id ?? "Unknown"],
    ["Approval", check?.lineage.approval_id ?? "Unknown"],
    ["Approval input hash", check?.lineage.approval_input_hash ?? "Unknown"],
    ["Case record", check?.case_id ?? "Unknown"],
    ["Case hash", check?.lineage.case_hash ?? "Unknown"],
    ["Policy reason", execution.policy_reason ? label(execution.policy_reason) : "Unknown"],
    ["Trade intent", execution.trade_intent_id],
  ];
  return (
    <details className="quietDisclosure">
      <summary>Approval record</summary>
      <dl className="recordList">
        {rows.map(([term, value]) => <div key={term}><dt>{term}</dt><dd className="mono">{value}</dd></div>)}
      </dl>
    </details>
  );
}

/** Why the position is still held: price against the recorded range, horizon, evidence and falsifiers. */
export function CaseCheck({ execution }: { execution: PaperExecution }) {
  const check = execution.case_check;
  if (check?.status === "closed") {
    return (
      <div className="caseCheck">
        <p><strong>Position closed.</strong> Entry and exit fills stay in the order history. Nothing is monitored now.</p>
        <ApprovalRecord execution={execution}/>
      </div>
    );
  }
  const view = deriveCaseCheckView(execution);
  const diagnostics = execution.position_diagnostics;

  return (
    <div className="caseCheck">
      <p className={`caseCheckNotice is-${view.availability}`}>
        <strong>{view.availabilityLabel}.</strong> <span>{view.zoneNote}</span>
      </p>
      {check && (check.unavailable_reason || check.reasons.length || check.data_quality.missing_fields.length) ? (
        <p className="caseCheckReasons">
          {check.unavailable_reason ? `${check.unavailable_reason}. ` : ""}
          {check.reasons.length ? `Monitoring signals: ${check.reasons.map(label).join(", ")}. ` : ""}
          {check.data_quality.missing_fields.length ? `Missing fields: ${check.data_quality.missing_fields.map(label).join(", ")}.` : ""}
        </p>
      ) : null}
      <dl className="caseCheckGrid">
        <div>
          <dt>Paper mark</dt>
          <dd>{valueOrUnknown(check?.paper_mark_price ?? diagnostics?.current_price)}</dd>
          <dd className="quiet">{check?.paper_mark_source ?? "Source unknown"} · {check?.paper_mark_as_of ? `as of ${formatDate(check.paper_mark_as_of)}` : "as-of unknown"}</dd>
        </div>
        <div>
          <dt>Average entry</dt>
          <dd>{valueOrUnknown(check?.entry_price)}</dd>
          <dd className="quiet">{check?.entered_at ? `Entered ${formatDate(check.entered_at)}` : "Entry time unknown"}</dd>
        </div>
        <div>
          <dt>Recorded value range</dt>
          <dd>{valueOrUnknown(check?.downside_value_per_share)} to {valueOrUnknown(check?.base_value_per_share)}</dd>
          <dd className="quiet">{view.zoneLabel}</dd>
        </div>
        <div>
          <dt>Current-review price</dt>
          <dd>{valueOrUnknown(check?.current_review_price)}</dd>
          <dd className="quiet">{check?.current_review_as_of ? `Separate case context · as of ${formatDate(check.current_review_as_of)}` : "Separate case context · as-of unknown"}</dd>
        </div>
        <div>
          <dt>Holding horizon</dt>
          <dd>{view.horizonLabel}</dd>
          <dd className="quiet">{check?.case_status ? `Case ${label(check.case_status)} · ${readinessLabel(check.case_readiness)}` : "Case status unknown"}</dd>
        </div>
        <div>
          <dt>Next evidence review</dt>
          <dd className={view.evidenceTone === "overdue" ? "is-alertText" : undefined}>{view.evidenceLabel}</dd>
          <dd className="quiet">{view.evidenceDetail}</dd>
        </div>
      </dl>
      <div className="falsifiers">
        <h3>{view.falsifierLabel}</h3>
        {view.falsifiers.length ? (
          <ul>
            {view.falsifiers.map((item) => (
              <li key={`${item.statement}-${item.evaluated_at ?? "unobserved"}`}>
                <span>{item.statement}</span>
                <span className={item.status === "triggered" ? "is-alertText" : "quiet"}>{label(item.status)}</span>
                {item.evaluated_at ? <time dateTime={item.evaluated_at}>{formatDate(item.evaluated_at)}</time> : null}
              </li>
            ))}
          </ul>
        ) : <p className="quiet">No falsifier observations are recorded.</p>}
      </div>
      <ApprovalRecord execution={execution}/>
    </div>
  );
}
