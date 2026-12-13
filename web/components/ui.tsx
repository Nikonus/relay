"use client";

import { useState, type ButtonHTMLAttributes, type ReactNode } from "react";
import { ApiError, describeError } from "@/lib/api";
import type { ApiState } from "@/lib/use-api";
import { hasRole, useSession } from "@/lib/session";
import type { Me } from "@/lib/api";

export function PageHeader({ title, description, actions }: { title: string; description?: string; actions?: ReactNode }) {
  return (
    <div className="page-header">
      <div>
        <h1>{title}</h1>
        {description ? <p>{description}</p> : null}
      </div>
      {actions ? <div className="actions">{actions}</div> : null}
    </div>
  );
}

export function Panel({ title, actions, children, flush }: { title?: string; actions?: ReactNode; children: ReactNode; flush?: boolean }) {
  return (
    <section className="panel">
      {title || actions ? (
        <header>
          {title ? <h2>{title}</h2> : <span />}
          {actions}
        </header>
      ) : null}
      <div className={flush ? "panel-flush" : "panel-body"}>{children}</div>
    </section>
  );
}

type ButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "primary" | "secondary" | "danger"; small?: boolean };

export function Button({ variant = "secondary", small, className = "", type = "button", ...rest }: ButtonProps) {
  const cls = ["btn", variant === "primary" ? "btn-primary" : variant === "danger" ? "btn-danger" : "", small ? "btn-small" : "", className]
    .filter(Boolean)
    .join(" ");
  return <button type={type} className={cls} {...rest} />;
}

export function Field({ label, htmlFor, hint, error, children }: { label: string; htmlFor?: string; hint?: string; error?: string | null; children: ReactNode }) {
  return (
    <div className="field">
      <label htmlFor={htmlFor}>{label}</label>
      {children}
      {hint ? <span className="hint">{hint}</span> : null}
      {error ? (
        <span className="error" role="alert">
          {error}
        </span>
      ) : null}
    </div>
  );
}

export type Tone = "success" | "warning" | "danger" | "info" | "neutral";

export function Badge({ tone = "neutral", children }: { tone?: Tone; children: ReactNode }) {
  return <span className={`badge badge-${tone}`}>{children}</span>;
}

export function statusTone(status: string): Tone {
  if (["success", "active", "healthy", "closed", "ok", "updated"].includes(status)) return "success";
  if (["error", "revoked", "unhealthy", "open", "failure", "denied", "disabled"].includes(status)) return "danger";
  if (["rejected", "half_open", "unavailable", "unpriced"].includes(status)) return "warning";
  return "neutral";
}

export function Notice({ tone = "info", children }: { tone?: "info" | "warning" | "danger" | "success"; children: ReactNode }) {
  return (
    <div className={`notice notice-${tone}`} role={tone === "danger" ? "alert" : "status"}>
      {children}
    </div>
  );
}

export function Stat({ label, value, note }: { label: string; value: ReactNode; note?: ReactNode }) {
  return (
    <div className="stat">
      <div className="stat-label">{label}</div>
      <div className="stat-value">{value}</div>
      {note ? <div className="stat-note">{note}</div> : null}
    </div>
  );
}

export function Skeleton({ lines = 3, label = "Loading" }: { lines?: number; label?: string }) {
  return (
    <div className="stack-sm" role="status" aria-label={label} aria-busy="true">
      {Array.from({ length: lines }, (_, i) => (
        <div key={i} className="skeleton" style={{ width: `${95 - ((i * 13) % 40)}%` }} />
      ))}
    </div>
  );
}

export function TableSkeleton({ columns, rows = 4 }: { columns: string[]; rows?: number }) {
  return (
    <table aria-busy="true" aria-label="Loading table">
      <thead>
        <tr>
          {columns.map((c) => (
            <th key={c}>{c}</th>
          ))}
        </tr>
      </thead>
      <tbody>
        {Array.from({ length: rows }, (_, r) => (
          <tr key={r}>
            {columns.map((c) => (
              <td key={c}>
                <div className="skeleton" style={{ width: "70%" }} />
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export function StatsSkeleton({ count = 6 }: { count?: number }) {
  return (
    <div className="stats" role="status" aria-label="Loading metrics" aria-busy="true">
      {Array.from({ length: count }, (_, i) => (
        <div className="stat" key={i}>
          <div className="skeleton" style={{ width: "50%" }} />
          <div className="skeleton" style={{ width: "70%", height: "1.6em", marginTop: 8 }} />
        </div>
      ))}
    </div>
  );
}

export function EmptyState({ title, description, action }: { title: string; description?: string; action?: ReactNode }) {
  return (
    <div className="empty">
      <h3>{title}</h3>
      {description ? <p>{description}</p> : null}
      {action}
    </div>
  );
}

export function Forbidden({ what = "this page" }: { what?: string }) {
  return (
    <div className="error-state" role="alert">
      <h3>Permission required</h3>
      <p>Your role does not allow access to {what}. Ask a workspace owner to change your role.</p>
    </div>
  );
}

export function ErrorState({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  if (error instanceof ApiError && error.status === 403) return <Forbidden />;
  return (
    <div className="error-state" role="alert">
      <h3>Could not load this data</h3>
      <p>{describeError(error)}</p>
      {error instanceof ApiError && error.requestId ? <p className="mono">Request ID: {error.requestId}</p> : null}
      {onRetry ? <Button onClick={onRetry}>Try again</Button> : null}
    </div>
  );
}

type SkeletonKind = "table" | "stats" | "lines";

export function DataState<T>({
  state,
  columns = ["Loading"],
  skeleton = "table",
  isEmpty,
  empty,
  onRetry,
  children,
}: {
  state: ApiState<T>;
  columns?: string[];
  skeleton?: SkeletonKind;
  isEmpty?: (data: T) => boolean;
  empty?: ReactNode;
  onRetry?: () => void;
  children: (data: T) => ReactNode;
}) {
  if (state.status === "loading") {
    return skeleton === "table" ? <TableSkeleton columns={columns} /> : skeleton === "stats" ? <StatsSkeleton /> : <Skeleton />;
  }
  if (state.status === "error") return <ErrorState error={state.error} onRetry={onRetry} />;
  if (isEmpty?.(state.data)) return <>{empty}</>;
  return <>{children(state.data)}</>;
}

export function RequireRole({ minimum, children, fallback }: { minimum: Me["role"]; children: ReactNode; fallback?: ReactNode }) {
  const { role } = useSession();
  return <>{hasRole(role, minimum) ? children : (fallback ?? null)}</>;
}

export function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <Button
      small
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setCopied(true);
        } catch {
          setCopied(false);
        }
      }}
    >
      {copied ? "Copied" : label}
    </Button>
  );
}

/** Shows a secret exactly once. After dismissal it cannot be shown again. */
export function SecretReveal({ secret, onDismiss }: { secret: string; onDismiss: () => void }) {
  return (
    <div className="notice notice-warning" role="alert">
      <strong>Copy this API key now. It will not be shown again.</strong>
      <div className="secret" data-testid="secret">
        {secret}
      </div>
      <div className="actions">
        <CopyButton text={secret} label="Copy key" />
        <Button variant="primary" small onClick={onDismiss}>
          I have stored it
        </Button>
      </div>
    </div>
  );
}

export function useAction() {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function run<T>(fn: () => Promise<T>): Promise<T | undefined> {
    setPending(true);
    setError(null);
    try {
      return await fn();
    } catch (e) {
      setError(describeError(e));
      return undefined;
    } finally {
      setPending(false);
    }
  }
  return { pending, error, run, clearError: () => setError(null) };
}
