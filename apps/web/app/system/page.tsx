import type { Metadata } from "next";
import Link from "next/link";
import { Fragment } from "react";

import { getHealth } from "@/lib/api";
import { costToDate, monthlyCost, RUNNING_COSTS } from "@/lib/costs";
import { formatDate, formatSession, formatUsd, label, plural, sentenceCase } from "@/lib/format";
import { researchRuns, strategyStopped } from "@/lib/summary";
import { attentionText, groupJobs, runResult, type JobRow } from "@/lib/system";
import type { Health } from "@/lib/types";

import { LedgerSection, PageLead, TableScroll } from "@/components/ui/ledger";
import { ReadStateNotice } from "@/components/ui/read-state";

export const metadata: Metadata = { title: "System" };

function heartbeatSummary(orchestrator: Health["orchestrator"]) {
  if (orchestrator.status === "unavailable") return "The scheduler heartbeat could not be read.";
  if (orchestrator.scheduler_heartbeat_age_seconds == null) return "No scheduler heartbeat has been recorded.";
  const age = Math.round(orchestrator.scheduler_heartbeat_age_seconds);
  return `Last beat ${age}s ago · limit ${orchestrator.scheduler_heartbeat_max_age_seconds}s`;
}

/** How long a run took, since the finish time on the same day says little on its own. */
function duration(run: NonNullable<JobRow["run"]>) {
  if (!run.started_at || !run.finished_at) return null;
  const minutes = Math.round((Date.parse(run.finished_at) - Date.parse(run.started_at)) / 60_000);
  return minutes < 1 ? "took under a minute" : `took ${plural(minutes, "minute")}`;
}

function JobTable({ jobs, caption, withSchedule }: { jobs: JobRow[]; caption: string; withSchedule: boolean }) {
  return (
    <TableScroll label={caption}>
      <table className="ledgerTable jobTable">
        <caption className="srOnly">{caption}</caption>
        <thead>
          <tr>
            <th scope="col">Job</th>
            {withSchedule ? <th scope="col" className="is-wide">Schedule</th> : null}
            <th scope="col" className="is-wide">Last started</th>
            <th scope="col">Result</th>
          </tr>
        </thead>
        <tbody>
          {jobs.map((job) => {
            const result = job.known ? runResult(job.run) : { text: "Not reported", alert: false };
            const started = job.run ? formatDate(job.run.started_at) : null;
            const took = job.run ? duration(job.run) : null;
            const note = [started, took, withSchedule ? job.schedule : null].filter(Boolean).join(" · ");
            return (
              <Fragment key={job.name}>
                <tr className={result.alert ? "is-flagged" : undefined}>
                  <th scope="row">{job.title}</th>
                  {withSchedule ? <td className="is-wide">{job.schedule}</td> : null}
                  <td className="is-wide">
                    {started ?? (job.known ? "Never" : "Not reported")}
                    {took ? <small>{took}</small> : null}
                  </td>
                  <td>
                    <span className={result.alert ? "is-alertText" : undefined}>{result.text}</span>
                    {job.run?.error ? <small className="errorText is-wide">{job.run.error}</small> : null}
                  </td>
                </tr>
                {/* A phone keeps the job and its result; this line under them carries the hidden columns, then the error. */}
                {note || job.run?.error ? (
                  <tr className="narrowRow">
                    <td colSpan={2}>
                      {note}
                      {job.run?.error ? <small className="errorText">{job.run.error}</small> : null}
                    </td>
                  </tr>
                ) : null}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </TableScroll>
  );
}

export default async function SystemPage() {
  const result = await getHealth();
  const health = result.state === "loaded" ? result.data : null;
  const control = health?.paper_control;
  const lastEvent = control?.last_control_event;
  const jobs = health ? groupJobs(health.workflows) : null;
  // The strategy server runs no research cycle, scheduler or Dagster: its stop is a person's stop
  // alone, and the research flag, jobs that never run there and empty counts are left out.
  const server = researchRuns(health) === false;
  const stopped = control ? (server ? strategyStopped(control) : control.kill_switch === "locked") : false;
  const trading = jobs?.trading.filter((job) => !server || job.name !== "paper_lifecycle") ?? [];
  const feeding = jobs?.feeding.filter((job) => !server || job.run !== null) ?? [];
  // Feeding jobs that last succeeded fold away so the ones worth a look stand out.
  const feedingOk = feeding.filter((job) => job.run?.status === "succeeded");
  const feedingOther = feeding.filter((job) => job.run?.status !== "succeeded");
  // The kill switch has its own line, so it is not repeated as a blocker.
  const blocking = control?.blocking_failures.filter((failure) => failure !== "kill_switch_locked") ?? [];

  const lead = !health
    ? "System health could not be read, so nothing here says whether jobs ran."
    : health.status === "ok"
      ? "No scheduled job has failed and nothing needs attention."
      : `${plural(health.attention.length, "thing needs", "things need")} attention.`;

  return (
    <div className="page">
      <PageLead title="System" sentences={health ? [lead] : []} notice={health ? undefined : lead}>
        <dl className="statusLine" aria-label="System status">
          <div className={health?.status === "ok" ? undefined : "is-alert"}>
            <dt>Health</dt>
            <dd>{health ? (health.status === "ok" ? "OK" : "Degraded") : "Unknown"}</dd>
          </div>
          {health ? (
            <>
              {server ? null : <div className={health.orchestrator.status === "ok" ? undefined : "is-alert"}><dt>Scheduler</dt><dd>{health.orchestrator.status === "ok" ? "OK" : sentenceCase(health.orchestrator.status)}</dd></div>}
              {server
                ? <div className={stopped ? "is-alert" : undefined}><dt>Entries</dt><dd>{stopped ? "Stopped" : "On"}</dd></div>
                : <div className={stopped ? "is-alert" : undefined}><dt>Kill switch</dt><dd>{stopped ? "Locked" : "Not engaged"}</dd></div>}
            </>
          ) : null}
        </dl>
      </PageLead>

      {result.state === "unavailable" ? (
        <LedgerSection title="Health"><ReadStateNotice kind={result.kind} subject="system health" /></LedgerSection>
      ) : !health || !control || !jobs ? null : (
        <>
          {health.attention.length ? (
            <LedgerSection title="Attention">
              <ul className="attentionList">
                {health.attention.map((item) => <li key={item}>{attentionText(item)}</li>)}
              </ul>
            </LedgerSection>
          ) : null}

          <LedgerSection half title="Trading jobs" note="These place, manage and exit paper trades. Times are Singapore unless a schedule says New York.">
            <JobTable jobs={trading} caption="Trading jobs" withSchedule />
          </LedgerSection>

          <LedgerSection half title="Stopping trading" note="Stop from the account page, or from a terminal in the repository.">
            {server ? (
              <dl className="factLines">
                <div className={stopped ? "is-alert" : undefined}>
                  <dt>Entries</dt>
                  <dd>
                    {stopped ? "Stopped by a person, so no new entries are sent" : "On, so entries can be sent"}
                    <small>Stopping never cancels orders already at the broker. They stay live until they fill, expire or are cancelled.</small>
                  </dd>
                </div>
                <div>
                  <dt>Last change</dt>
                  <dd>
                    {lastEvent && lastEvent.reviewer !== "system" ? `${lastEvent.action === "disable" ? "Stopped" : "Resumed"} by ${lastEvent.reviewer}, ${formatDate(lastEvent.created_at)}` : "No stop or resume by a person is recorded"}
                    {lastEvent && lastEvent.reviewer !== "system" ? <small>{lastEvent.reason}</small> : null}
                  </dd>
                </div>
                <div>
                  <dt>What it does</dt>
                  <dd>
                    A stop halts new entries and holds the overlay&apos;s funds where they are; exits keep running
                    <small>It does not reach the research account on the Mac, which has its own stop there.</small>
                  </dd>
                </div>
                <div><dt>Stop</dt><dd><code>make server-stop REASON=&quot;...&quot;</code><small>Or the Stop button on the account page.</small></dd></div>
                <div>
                  <dt>Resume</dt>
                  <dd>
                    <Link href="/positions">Resume from the account page</Link>
                    <small>A stop stays until someone resumes it. Nothing resumes it automatically.</small>
                  </dd>
                </div>
              </dl>
            ) : (
              <dl className="factLines">
                <div className={control.kill_switch === "locked" || !control.transmission_ready ? "is-alert" : undefined}>
                  <dt>Kill switch</dt>
                  <dd>
                    {control.kill_switch === "locked"
                      ? "Locked, so no new entries are sent"
                      : control.transmission_ready ? "Not engaged, so entries can be sent" : "Not engaged, but entries are blocked by the item below"}
                    <small>Stopping never cancels orders already at the broker. They stay live until they fill, expire or are cancelled.</small>
                  </dd>
                </div>
                <div>
                  <dt>Last change</dt>
                  <dd>
                    {lastEvent ? `${lastEvent.action === "disable" ? "Stopped" : "Resumed"} by ${lastEvent.reviewer}, ${formatDate(lastEvent.created_at)}` : "No control event recorded"}
                    {lastEvent ? <small>{lastEvent.reason}</small> : null}
                  </dd>
                </div>
                <div className={blocking.length ? "is-alert" : undefined}>
                  <dt>Also blocking</dt>
                  <dd>{blocking.length ? blocking.map(label).join(", ") : "Nothing else"}</dd>
                </div>
                <div>
                  <dt>Strategy account</dt>
                  <dd>
                    A person&apos;s stop also halts new strategy entries and holds the overlay&apos;s funds where they are; exits keep running
                    <small>Automatic locks guard the research account only, so they do not stop the layers.</small>
                  </dd>
                </div>
                <div><dt>Stop</dt><dd><code>make paper-stop REASON=&quot;...&quot;</code></dd></div>
                <div>
                  <dt>Resume</dt>
                  <dd>
                    <code>make paper-resume REASON=&quot;...&quot;</code>
                    <small>Connectivity locks release on their own. A person&apos;s stop stays until someone resumes it.</small>
                  </dd>
                </div>
              </dl>
            )}
          </LedgerSection>

          <LedgerSection
            title="Feeding jobs"
            note={server
              ? "The earnings calendar, account value and housekeeping, run by cron."
              : <>Filings, prices and queues the trading jobs read. <a href="http://127.0.0.1:3000" rel="noreferrer" target="_blank">Open Dagster<span className="srOnly"> (opens in a new tab)</span></a></>}
          >
            {feedingOther.length ? <JobTable jobs={feedingOther} caption="Feeding jobs that did not succeed" withSchedule={false} /> : null}
            {feedingOk.length ? (
              <details className="quietDisclosure">
                <summary>{feedingOther.length ? `The other ${plural(feedingOk.length, "job")} succeeded` : `All ${plural(feedingOk.length, "job")} succeeded`} on their last run</summary>
                <JobTable jobs={feedingOk} caption="Feeding jobs that succeeded" withSchedule={false} />
              </details>
            ) : null}
          </LedgerSection>

          <LedgerSection half title={server ? "Release" : "Scheduler"}>
            <dl className="factLines">
              {server ? null : (
                <>
                  <div className={health.orchestrator.status === "ok" ? undefined : "is-alert"}><dt>Heartbeat</dt><dd>{heartbeatSummary(health.orchestrator)}</dd></div>
                  <div>
                    <dt>Dead letters</dt>
                    <dd>
                      {health.unresolved_dead_letters ? `${health.unresolved_dead_letters.toLocaleString("en")} unresolved` : "None unresolved"}
                      <small>Items a feeding job gave up on after its retries. They never stop the trading jobs.</small>
                    </dd>
                  </div>
                </>
              )}
              <div><dt>Revision</dt><dd className="mono" title={health.source_revision}>{health.source_revision.slice(0, 7)}</dd></div>
              <div><dt>Observed</dt><dd>{formatDate(health.generated_at)}</dd></div>
            </dl>
          </LedgerSection>


          <LedgerSection half title="Running costs" note={`${RUNNING_COSTS.provider}, billed monthly.`}>
            <dl className="factLines">
              {RUNNING_COSTS.items.map((item) => (
                <div key={item.name}><dt>{item.name}</dt><dd className="num">{formatUsd(item.monthly.toFixed(2))}</dd></div>
              ))}
              <div><dt>Per month</dt><dd className="num">{formatUsd(monthlyCost().toFixed(2))}</dd></div>
              <div>
                <dt>So far</dt>
                <dd className="num">{formatUsd(costToDate(health.generated_at.slice(0, 10)).amount.toFixed(2))} <small>since {formatSession(RUNNING_COSTS.since)}</small></dd>
              </div>
            </dl>
          </LedgerSection>

          {server && Object.values(health.data_counts).every((count) => count === 0) ? null : (
            <LedgerSection title="Records">
              <dl className="factLines is-compact">
                {Object.entries(health.data_counts).map(([name, count]) => (
                  <div key={name}><dt>{sentenceCase(name)}</dt><dd className="num">{count.toLocaleString("en")}</dd></div>
                ))}
              </dl>
            </LedgerSection>
          )}
        </>
      )}
    </div>
  );
}
