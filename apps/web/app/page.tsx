import type { Metadata } from "next";
import { Suspense } from "react";

import { OverviewLead } from "@/components/overview/overview-lead";
import { AccountsSection, ActivitySection } from "@/components/overview/overview-sections";
import { SectionLoading } from "@/components/ui/ledger";

// The root segment shares the layout, so the layout title template does not apply here.
export const metadata: Metadata = { title: { absolute: "Accounts · Contextual" } };

export default function OverviewPage() {
  return (
    <div className="page">
      <Suspense fallback={<p className="pageLoading">Loading</p>}><OverviewLead /></Suspense>
      <Suspense fallback={<SectionLoading title="Accounts" />}><AccountsSection /></Suspense>
      <Suspense fallback={<SectionLoading title="Since yesterday" />}><ActivitySection /></Suspense>
    </div>
  );
}
