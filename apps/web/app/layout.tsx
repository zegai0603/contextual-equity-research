import type { Metadata } from "next";
import { Suspense } from "react";

import AppShell from "@/components/app-shell";
import "./globals.css";

export const metadata: Metadata = {
  title: { default: "Contextual", template: "%s · Contextual" },
  description: "Read-only view of Contextual's autonomous Alpaca Paper trading",
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <head>
        {/* Turbopack drops remote CSS @imports, so the type faces load here. DESIGN.md names the fallbacks. */}
        <link rel="preconnect" href="https://fonts.googleapis.com" />
        <link rel="preconnect" href="https://fonts.gstatic.com" crossOrigin="" />
        {/* The rule targets pages/_document; the root layout already covers every route. */}
        {/* eslint-disable-next-line @next/next/no-page-custom-font */}
        <link
          rel="stylesheet"
          href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@300;400;500&family=Sora:wght@200;300;400&display=swap"
        />
      </head>
      <body>
        <Suspense fallback={<p className="pageLoading">Loading</p>}>
          <AppShell>{children}</AppShell>
        </Suspense>
      </body>
    </html>
  );
}
