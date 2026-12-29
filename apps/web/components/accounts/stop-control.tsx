"use client";

import { useActionState, useEffect, useRef } from "react";

import { setControl, type ControlState } from "@/app/positions/actions";

const CONFIRMATION = "ENABLE PAPER EXECUTION";

/**
 * The account's state and its one control. Stop takes a reason and applies at once; Resume
 * also needs the typed confirmation, because nothing resumes a stop automatically.
 */
export function StopControl({ stopped, locked = false, note, research, latestId }: { stopped: boolean; locked?: boolean; note: string; research: boolean | null; latestId?: string }) {
  // A stop reaches only the account this machine trades: the strategy server's, or the Mac's research account.
  const here = research == null ? "the account this machine trades" : research ? "the research account" : "the strategy account";
  const elsewhere = research == null
    ? "The account on the other machine is not stopped from here."
    : research
      ? "The strategy account runs on the server and is not stopped from here: use the Stop on its console."
      : "The research account on the Mac is not stopped from here: it has its own stop.";
  const dialog = useRef<HTMLDialogElement>(null);
  const [state, action, pending] = useActionState<ControlState, FormData>(setControl, { error: null });
  const submitted = useRef(false);
  useEffect(() => {
    if (!submitted.current || pending) return;
    submitted.current = false;
    if (!state.error) dialog.current?.close();
  }, [pending, state]);
  return (
    <div className={`controlBand${stopped || locked ? " is-stopped" : ""}`}>
      <p>
        <strong>{stopped ? "Stopped" : locked ? "Entries off" : "Trading"}</strong>
        <span>{note}</span>
      </p>
      <button type="button" className={stopped ? "controlButton" : "controlButton is-stop"} onClick={() => dialog.current?.showModal()}>
        {stopped ? "Resume" : "Stop"}
      </button>
      <dialog ref={dialog} className="controlSheet" aria-labelledby="control-title">
        <form action={action} onSubmit={() => { submitted.current = true; }}>
          <h2 id="control-title">{stopped ? "Resume new entries?" : "Stop new entries?"}</h2>
          <ul>
            {stopped
              ? <li>New buys start again at the next run, in {here}.</li>
              : <><li>No new buys at the next open, in {here}.</li><li>{elsewhere}</li><li>Buys already sent for today&apos;s open still fill.</li><li>Holdings keep their stop-loss orders and scheduled sell dates.</li>{research ? null : <li>The overlay keeps the funds it holds now, even if its rule says to change them.</li>}</>}
            <li>{stopped ? "Both stop and resume are written to the control log with your reason." : "It stays stopped until you resume it. Nothing resumes it automatically."}</li>
          </ul>
          <input type="hidden" name="action" value={stopped ? "enable" : "disable"} />
          {/* A resume applies only over the stop shown here, never over a newer one. */}
          {stopped && latestId ? <input type="hidden" name="expected_latest_id" value={latestId} /> : null}
          <label>
            Reason
            <input name="reason" required minLength={3} maxLength={500} autoComplete="off" />
          </label>
          {stopped ? (
            <label>
              Type {CONFIRMATION}
              <input name="confirmation" required pattern={CONFIRMATION} autoComplete="off" autoCapitalize="characters" spellCheck={false} />
            </label>
          ) : null}
          {state.error ? <p className="is-alertText" role="alert">{state.error}</p> : null}
          <div className="controlActions">
            <button type="button" className="controlButton" onClick={() => dialog.current?.close()}>Cancel</button>
            <button type="submit" className="controlButton is-confirm" disabled={pending}>{pending ? "Saving" : stopped ? "Resume" : "Stop new entries"}</button>
          </div>
        </form>
      </dialog>
    </div>
  );
}
