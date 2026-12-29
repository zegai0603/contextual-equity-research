import type { Metadata } from "next";
import { Suspense } from "react";

import { StrategiesContent } from "@/components/strategies/strategy-sections";

export const metadata: Metadata = { title: "Strategies" };

export default function StrategiesPage() {
  return (
    <div className="page">
      <Suspense fallback={<p className="pageLoading">Loading</p>}><StrategiesContent /></Suspense>
    </div>
  );
}
