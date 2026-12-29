"use client";

import { useRouter } from "next/navigation";

import type { ReadFailureKind } from "@/lib/types";

const COPY: Record<ReadFailureKind, { title: string; body: string }> = {
  denied: {
    title: "Access denied",
    body: "This session is not allowed to read it. Nothing older is shown in its place.",
  },
  not_found: {
    title: "Record not found",
    body: "The service has no such record. Nothing older is shown in its place.",
  },
  timed_out: {
    title: "Current data timed out",
    body: "The service did not answer in time. Nothing older is shown in its place.",
  },
  invalid_response: {
    title: "Invalid service response",
    body: "The answer could not be checked, so no values are shown.",
  },
  unavailable: {
    title: "Current data unavailable",
    body: "The service could not be reached. Nothing older is shown in its place.",
  },
};

export function ReadStateNotice({ kind, subject = "data" }: { kind: ReadFailureKind; subject?: string }) {
  const router = useRouter();
  const copy = COPY[kind];
  return (
    <div className="readStateNotice" role="alert">
      <p><strong>{copy.title}: {subject}.</strong> {copy.body}</p>
      <button type="button" onClick={() => router.refresh()}>Try again</button>
    </div>
  );
}
