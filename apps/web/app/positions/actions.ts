"use server";

import { refresh } from "next/cache";

import { postControl } from "@/lib/api";

export type ControlState = { error: string | null };

/** Stop or resume new entries from the console; the API enforces the typed confirmation. */
export async function setControl(_previous: ControlState, form: FormData): Promise<ControlState> {
  const action = form.get("action");
  const reason = String(form.get("reason") ?? "").trim();
  if (action !== "disable" && action !== "enable") return { error: "Unknown action." };
  if (reason.length < 3) return { error: "Give a reason of at least three characters." };
  const expected = form.get("expected_latest_id");
  const error = await postControl({
    action,
    reason,
    confirmation: String(form.get("confirmation") ?? ""),
    ...(typeof expected === "string" && expected ? { expected_latest_id: expected } : {}),
  });
  if (!error) refresh();
  return { error };
}
