import type { Metadata } from "next";
import { Suspense, type ReactNode } from "react";

import { AccountLead, HalvesSection, PerformanceSection, VerdictSection } from "@/components/accounts/account-sections";
import { AccountViews } from "@/components/accounts/account-views";
import { ComingUpSection, OpenPositionsSection, OrderLogSection, parseAccount, TradesSection } from "@/components/positions/position-sections";
import { SectionLoading } from "@/components/ui/ledger";
import { getPerformance } from "@/lib/api";
import { parsePeriod, parseRange, parseSession, parseUnit, type ViewOptions } from "@/lib/daily";
import type { AccountKey } from "@/lib/trades";
import { parseView, type AccountView } from "@/lib/url";

export const metadata: Metadata = { title: "Account" };

/**
 * One account: profit day by day, each half of the strategy account, and what it holds, with its
 * stop switch on top. Every view is in the one response, so switching never waits on the server.
 */
export default async function AccountPage({ searchParams }: { searchParams: Promise<{ [key: string]: string | string[] | undefined }> }) {
  const params = await searchParams;
  const performance = await getPerformance();
  // The strategy account is always offered; the research account only where it has equity (the Mac).
  const research = performance.state === "loaded" && performance.data.accounts.some((item) => item.account === "research" && item.latest);
  const accounts: AccountKey[] = research ? ["strategy", "research"] : ["strategy"];
  const account = parseAccount(params.account) ?? "strategy";
  const options: ViewOptions = {
    range: parseRange(params.range),
    from: parseSession(params.from),
    to: parseSession(params.to),
    period: parsePeriod(params.period),
    unit: parseUnit(params.unit),
  };
  const views: { view: AccountView; label: string; content: ReactNode }[] = [
    {
      view: "performance",
      label: "Performance",
      content: (
        <>
          <Suspense fallback={<SectionLoading title="Performance" />}><PerformanceSection account={account} options={options} /></Suspense>
          <Suspense fallback={<SectionLoading title="Verdict" />}><VerdictSection account={account} /></Suspense>
        </>
      ),
    },
    // Only the strategy account is split in two.
    ...(account === "strategy" ? [{
      view: "halves" as const,
      label: "By half",
      content: <Suspense fallback={<SectionLoading title="By half" />}><HalvesSection /></Suspense>,
    }] : []),
    {
      view: "holdings",
      label: "Holdings",
      content: (
        <>
          <Suspense fallback={<SectionLoading title="Open positions" />}><OpenPositionsSection account={account} /></Suspense>
          <Suspense fallback={<SectionLoading title="Coming up" />}><ComingUpSection account={account} /></Suspense>
          <Suspense fallback={<SectionLoading title="Trades" />}><TradesSection account={account} showAll={params.trades === "all"} /></Suspense>
          {account === "research" ? <Suspense fallback={<SectionLoading title="Order log" />}><OrderLogSection account={account} showAll={params.orders === "all"} /></Suspense> : null}
        </>
      ),
    },
  ];
  const wanted = parseView(params.view);
  return (
    <div className="page">
      <Suspense fallback={<p className="pageLoading">Loading</p>}><AccountLead account={account} /></Suspense>
      {/* Keyed by account: the other account may not have the view that was showing. */}
      <AccountViews key={account} account={account} accounts={accounts} initialView={views.some((item) => item.view === wanted) ? wanted : "performance"} views={views} />
    </div>
  );
}
