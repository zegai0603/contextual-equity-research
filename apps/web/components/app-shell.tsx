"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

import { monthlyCost } from "@/lib/costs";
import { formatUsd } from "@/lib/format";

const destinations = [
  { href: "/", label: "Accounts" },
  { href: "/positions", label: "Performance" },
  { href: "/strategies", label: "Strategies" },
  { href: "/system", label: "System" },
];

export default function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const navigation = (className: string, label: string) => (
    <nav className={className} aria-label={label}>
      {destinations.map((item) => (
        <Link href={item.href} key={item.href} aria-current={pathname === item.href ? "page" : undefined}>{item.label}</Link>
      ))}
    </nav>
  );
  return (
    <div className="frame">
      <a className="skipLink" href="#main">Skip to content</a>
      <header className="sideBar">
        <Link className="wordmark" href="/">Contextual</Link>
        {navigation("navDesktop", "Primary")}
        <p className="environment" title="Every order goes to Alpaca Paper. Live trading is not connected.">
          <strong>Paper</strong>
          <span>Server {formatUsd(monthlyCost().toFixed(2))} a month</span>
        </p>
      </header>
      <main id="main" tabIndex={-1}>{children}</main>
      {navigation("navMobile", "Primary mobile")}
    </div>
  );
}
