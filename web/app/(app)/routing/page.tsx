"use client";

import { useState, type FormEvent } from "react";
import { api } from "@/lib/api";
import { formatDateTime } from "@/lib/format";
import { useApi } from "@/lib/use-api";
import { Badge, Button, DataState, EmptyState, Field, Notice, PageHeader, Panel, RequireRole, useAction } from "@/components/ui";
import type { Provider } from "@/lib/types";

type Policy = {
  id: string; alias: string; version: number; is_active: boolean; routes: { provider_config_id: string; model: string }[];
  max_attempts: number; max_retries_per_target: number; total_deadline_s: number; per_attempt_timeout_s: number;
  fallback_on_auth_failure: boolean; created_by: string | null; created_at: string;
};
type Route = { provider_config_id: string; model: string };

function Versions({ alias }: { alias: string }) {
  const versions = useApi<{ data: Policy[] }>(`/admin/routing-policies/${encodeURIComponent(alias)}/versions`);
  return (
    <DataState state={versions} columns={["Version", "Created"]} onRetry={versions.reload}>
      {(v) => (
        <table>
          <thead><tr><th>Version</th><th>Active</th><th>Routes</th><th>Attempts</th><th>Deadline</th><th>Created</th></tr></thead>
          <tbody>
            {v.data.map((p) => (
              <tr key={p.id}>
                <td>v{p.version}</td>
                <td>{p.is_active ? <Badge tone="success">active</Badge> : <Badge>superseded</Badge>}</td>
                <td className="mono">{p.routes.map((r) => r.model).join(" > ")}</td>
                <td>{p.max_attempts} (retries {p.max_retries_per_target})</td>
                <td>{p.total_deadline_s}s total, {p.per_attempt_timeout_s}s per attempt</td>
                <td>{formatDateTime(p.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </DataState>
  );
}

export default function RoutingPage() {
  const policies = useApi<{ data: Policy[] }>("/admin/routing-policies");
  const providers = useApi<{ data: Provider[] }>("/admin/providers");
  const save = useAction();
  const [alias, setAlias] = useState("");
  const [routes, setRoutes] = useState<Route[]>([{ provider_config_id: "", model: "" }]);
  const [attempts, setAttempts] = useState("3");
  const [retries, setRetries] = useState("1");
  const [deadline, setDeadline] = useState("30");
  const [perAttempt, setPerAttempt] = useState("10");
  const [authFallback, setAuthFallback] = useState(false);
  const [open, setOpen] = useState<string | null>(null);

  const active = providers.status === "ready" ? providers.data.data.filter((p) => p.status === "active") : [];

  function update(i: number, patch: Partial<Route>) {
    setRoutes((rs) => rs.map((r, idx) => (idx === i ? { ...r, ...patch } : r)));
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    const ok = await save.run(() =>
      api(`/admin/routing-policies/${encodeURIComponent(alias)}`, {
        method: "PUT",
        body: {
          routes,
          max_attempts: Number(attempts),
          max_retries_per_target: Number(retries),
          total_deadline_s: Number(deadline),
          per_attempt_timeout_s: Number(perAttempt),
          fallback_on_auth_failure: authFallback,
        },
      }),
    );
    if (ok) policies.reload();
  }

  const valid = alias.trim() !== "" && routes.every((r) => r.provider_config_id && r.model);

  return (
    <div className="stack">
      <PageHeader title="Routing" description="A model alias is the name applications request. Its policy lists routes in priority order; later routes are used only after a retryable failure on the earlier ones. Saving creates a new version and activates it immediately." />
      {save.error ? <Notice tone="danger">{save.error}</Notice> : null}
      <RequireRole minimum="admin" fallback={<Notice tone="info">Your role is read-only. Editing routing needs the admin role.</Notice>}>
        {providers.status === "ready" && active.length === 0 ? (
          <Notice tone="info">Add an active provider first. Routes can only use providers configured for this workspace.</Notice>
        ) : (
          <form className="panel" onSubmit={submit} aria-label="Create or update routing policy">
            <header><h2>Create or update alias</h2></header>
            <div className="panel-body stack-sm">
              <Field label="Alias" htmlFor="r-alias" hint="Letters, digits, dot, colon, underscore and hyphen. Reusing an alias creates a new version.">
                <input id="r-alias" type="text" required maxLength={64} pattern="[A-Za-z0-9._:\-]{1,64}" value={alias} onChange={(e) => setAlias(e.target.value)} />
              </Field>
              <div className="stack-sm">
                <div className="label" style={{ fontWeight: 600, fontSize: "0.875rem" }}>Routes in priority order</div>
                {routes.map((r, i) => {
                  const cfg = active.find((p) => p.id === r.provider_config_id);
                  return (
                    <div className="form-grid" key={i}>
                      <Field label={`Route ${i + 1} provider`} htmlFor={`r-prov-${i}`}>
                        <select id={`r-prov-${i}`} value={r.provider_config_id} onChange={(e) => update(i, { provider_config_id: e.target.value, model: "" })} required>
                          <option value="">Select provider</option>
                          {active.map((p) => <option key={p.id} value={p.id}>{p.name} ({p.provider})</option>)}
                        </select>
                      </Field>
                      <Field label={`Route ${i + 1} model`} htmlFor={`r-model-${i}`}>
                        <select id={`r-model-${i}`} value={r.model} onChange={(e) => update(i, { model: e.target.value })} required disabled={!cfg}>
                          <option value="">Select model</option>
                          {cfg?.allowed_models.map((m) => <option key={m} value={m}>{m}</option>)}
                        </select>
                      </Field>
                      <div className="actions" style={{ alignSelf: "end" }}>
                        <Button small disabled={routes.length === 1} onClick={() => setRoutes((rs) => rs.filter((_, idx) => idx !== i))}>Remove route</Button>
                      </div>
                    </div>
                  );
                })}
                <div><Button small disabled={routes.length >= 8} onClick={() => setRoutes((rs) => [...rs, { provider_config_id: "", model: "" }])}>Add fallback route</Button></div>
              </div>
              <div className="form-grid">
                <Field label="Max attempts" htmlFor="r-att" hint="1 to 10 across all routes"><input id="r-att" type="number" min={1} max={10} value={attempts} onChange={(e) => setAttempts(e.target.value)} /></Field>
                <Field label="Retries per route" htmlFor="r-ret" hint="0 to 5, with jittered backoff"><input id="r-ret" type="number" min={0} max={5} value={retries} onChange={(e) => setRetries(e.target.value)} /></Field>
                <Field label="Total deadline (s)" htmlFor="r-dead" hint="Up to 120"><input id="r-dead" type="number" min={1} max={120} step="any" value={deadline} onChange={(e) => setDeadline(e.target.value)} /></Field>
                <Field label="Per attempt timeout (s)" htmlFor="r-per" hint="Up to 60"><input id="r-per" type="number" min={1} max={60} step="any" value={perAttempt} onChange={(e) => setPerAttempt(e.target.value)} /></Field>
              </div>
              <div className="check-row">
                <label><input type="checkbox" checked={authFallback} onChange={(e) => setAuthFallback(e.target.checked)} /> Allow fallback when a provider rejects our credentials</label>
              </div>
              <div className="actions"><Button type="submit" variant="primary" disabled={save.pending || !valid}>{save.pending ? "Saving" : "Save new version"}</Button></div>
            </div>
          </form>
        )}
      </RequireRole>

      <Panel title="Active policies" flush>
        <DataState state={policies} columns={["Alias", "Version", "Routes"]} onRetry={policies.reload} isEmpty={(p) => p.data.length === 0} empty={<EmptyState title="No routing policies" description="Without a policy only the built-in demo aliases (when enabled) are served." />}>
          {(p) => (
            <table>
              <thead><tr><th>Alias</th><th>Version</th><th>Routes (priority order)</th><th>Limits</th><th>Created</th><th>History</th></tr></thead>
              <tbody>
                {p.data.map((pol) => {
                  const names = providers.status === "ready" ? new Map(providers.data.data.map((c) => [c.id, c.name])) : new Map<string, string>();
                  return (
                    <tr key={pol.id}>
                      <td className="mono">{pol.alias}</td>
                      <td>v{pol.version}</td>
                      <td>{pol.routes.map((r, i) => <div key={i}>{i + 1}. {names.get(r.provider_config_id) ?? r.provider_config_id} <span className="mono">{r.model}</span></div>)}</td>
                      <td>{pol.max_attempts} attempts, {pol.max_retries_per_target} retries, {pol.total_deadline_s}s deadline</td>
                      <td>{formatDateTime(pol.created_at)}</td>
                      <td><Button small onClick={() => setOpen(open === pol.alias ? null : pol.alias)}>{open === pol.alias ? "Hide" : "Versions"}</Button></td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </DataState>
      </Panel>
      {open ? <Panel title={`Versions of ${open}`} flush><Versions alias={open} /></Panel> : null}
    </div>
  );
}
