"use client";

import Link from "next/link";
import { useState, type MouseEvent, type ReactNode } from "react";

import { ACCOUNT_NAMES } from "@/lib/performance";
import type { AccountKey } from "@/lib/trades";
import { accountHref, replaceParams, type AccountView } from "@/lib/url";

/**
 * Which account, then its views: Performance, By half (the strategy account's) and Holdings.
 * They all arrive in the one response, so the switch shows one without a request, and keeps the
 * address in step for a reload or a shared link.
 */
export function AccountViews({ account, accounts, initialView, views }: {
  account: AccountKey;
  accounts: AccountKey[];
  initialView: AccountView;
  /** Each view the account has, in tab order. */
  views: { view: AccountView; label: string; content: ReactNode }[];
}) {
  const [view, setView] = useState(initialView);
  // A view is drawn the first time it is shown and kept from then on, so the page arrives without
  // the other views' markup and a view keeps its sorting, range and opened rows across a switch.
  const [drawn, setDrawn] = useState<AccountView[]>([initialView]);
  const show = (next: AccountView) => (event: MouseEvent) => {
    // A modified click opens the link's own address in a new tab or window.
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    setView(next);
    setDrawn((shown) => (shown.includes(next) ? shown : [...shown, next]));
    replaceParams({ view: next === "performance" ? null : next });
  };
  return (
    <>
      <div className="pageTabs">
        {accounts.length > 1 ? (
          <nav className="accountSwitch" aria-label="Account">
            {accounts.map((key) => (
              <Link key={key} href={accountHref(key, { view })} aria-current={key === account ? "page" : undefined}>{ACCOUNT_NAMES[key]}</Link>
            ))}
          </nav>
        ) : null}
        <nav className="accountSwitch" aria-label="View">
          {views.map((item) => (
            <a key={item.view} href={accountHref(account, { view: item.view })} aria-current={view === item.view ? "page" : undefined} onClick={show(item.view)}>{item.label}</a>
          ))}
        </nav>
      </div>
      {views.map((item) => <div key={item.view} className="viewPanel" hidden={view !== item.view}>{drawn.includes(item.view) ? item.content : null}</div>)}
    </>
  );
}
