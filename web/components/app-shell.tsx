"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";
import { api, logout, type Me } from "@/lib/api";
import { SessionContext, hasRole } from "@/lib/session";
import { isUnauthenticated } from "@/lib/use-api";
import { Button, ErrorState, Notice, Skeleton } from "@/components/ui";

const NAV: { href: string; label: string; minimum?: Me["role"] }[] = [
  { href: "/", label: "Overview" },
  { href: "/playground", label: "Playground" },
  { href: "/keys", label: "API keys" },
  { href: "/providers", label: "Providers" },
  { href: "/routing", label: "Routing" },
  { href: "/pricing", label: "Pricing" },
  { href: "/usage", label: "Usage" },
  { href: "/requests", label: "Requests" },
  { href: "/benchmarks", label: "Benchmarks" },
  { href: "/audit", label: "Audit log", minimum: "admin" },
  { href: "/settings", label: "Settings" },
];

export function AppShell({ children }: { children: ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const [me, setMe] = useState<Me | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api<Me>("/admin/me")
      .then((m) => !cancelled && setMe(m))
      .catch((e: unknown) => {
        if (cancelled) return;
        if (isUnauthenticated(e)) router.replace("/login");
        else setError(e);
      });
    return () => {
      cancelled = true;
    };
  }, [router]);

  useEffect(() => setOpen(false), [pathname]);

  if (error) {
    return (
      <div className="main">
        <ErrorState error={error} onRetry={() => window.location.reload()} />
      </div>
    );
  }
  if (!me) {
    return (
      <div className="main" id="main">
        <Skeleton lines={5} label="Loading console" />
      </div>
    );
  }

  const items = NAV.filter((n) => !n.minimum || hasRole(me.role, n.minimum));
  return (
    <SessionContext.Provider value={me}>
      <div className="shell">
        <aside className={`sidebar${open ? " open" : ""}`}>
          <div className="sidebar-header">
            <div>
              <div className="brand">Relay</div>
              <div className="workspace-name">{me.workspace.name}</div>
            </div>
            <Button
            className="menu-toggle"
            small
            aria-label={open ? "Close navigation menu" : "Open navigation menu"}
            aria-expanded={open}
            aria-controls="primary-nav"
            onClick={() => setOpen((v) => !v)}
          >
            <span className="menu-toggle-icon" aria-hidden="true">{open ? "×" : "☰"}</span>
            </Button>
          </div>
          <nav className="nav" id="primary-nav" aria-label="Primary">
            {items.map((item) => {
              const current = item.href === "/" ? pathname === "/" : pathname.startsWith(item.href);
              return (
                <Link key={item.href} href={item.href} aria-current={current ? "page" : undefined}>
                  {item.label}
                </Link>
              );
            })}
          </nav>
          <div className="sidebar-footer">
            <div>
              {me.user.email}
              <br />
              Role: {me.role}
            </div>
            <div>
              <Link href="/terms">Terms</Link> · <Link href="/privacy">Privacy</Link>
            </div>
            <Button
              small
              onClick={async () => {
                await logout().catch(() => undefined);
                router.replace("/login");
              }}
            >
              Sign out
            </Button>
          </div>
        </aside>
        <main className="main" id="main">
          {me.workspace.is_demo ? (
            <div className="demo-notice">
              <Notice tone="warning">
                This is a demo workspace. Usage records here are synthetic sample data, not real traffic.
              </Notice>
            </div>
          ) : null}
          {children}
        </main>
      </div>
    </SessionContext.Provider>
  );
}
