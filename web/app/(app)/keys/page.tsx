"use client";

import { useState, type FormEvent } from "react";
import { api } from "@/lib/api";
import { formatDateTime, parseCsv } from "@/lib/format";
import { useApi } from "@/lib/use-api";
import { Badge, Button, DataState, EmptyState, Field, Notice, PageHeader, Panel, RequireRole, SecretReveal, statusTone, useAction } from "@/components/ui";

type Key = {
  id: string; name: string | null; prefix: string; scopes: string[]; status: string; created_at: string;
  expires_at: string | null; last_used_at: string | null; allowed_aliases: string[] | null; max_concurrency: number | null;
  rate_limit: { requests: number; window_s: number } | null;
  token_limits: { max_input_tokens: number | null; max_output_tokens: number | null };
  budget: { ceiling_micros: number; period: string; mode: string } | null;
};
type Created = Key & { plaintext: string | null };

function limitsSummary(k: Key): string {
  const parts: string[] = [];
  if (k.rate_limit) parts.push(`${k.rate_limit.requests} req / ${k.rate_limit.window_s}s`);
  if (k.max_concurrency) parts.push(`${k.max_concurrency} concurrent`);
  if (k.budget) parts.push(`budget ${k.budget.ceiling_micros} micro-USD ${k.budget.period} (${k.budget.mode})`);
  if (k.token_limits.max_output_tokens) parts.push(`max ${k.token_limits.max_output_tokens} output tokens`);
  if (k.allowed_aliases) parts.push(`models: ${k.allowed_aliases.join(", ")}`);
  return parts.length ? parts.join("; ") : "none";
}

export default function KeysPage() {
  const keys = useApi<{ data: Key[] }>("/admin/api-keys");
  const [secret, setSecret] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<string | null>(null);
  const create = useAction();
  const revoke = useAction();
  const [name, setName] = useState("");
  const [chat, setChat] = useState(true);
  const [models, setModels] = useState(true);
  const [expires, setExpires] = useState("");
  const [rlReq, setRlReq] = useState("");
  const [rlWin, setRlWin] = useState("60");
  const [budget, setBudget] = useState("");
  const [period, setPeriod] = useState("monthly");
  const [conc, setConc] = useState("");
  const [aliases, setAliases] = useState("");

  async function submit(e: FormEvent) {
    e.preventDefault();
    const scopes = [chat ? "chat:completions" : "", models ? "models:read" : ""].filter(Boolean);
    const body = {
      name,
      scopes,
      ...(expires ? { expires_in_days: Number(expires) } : {}),
      ...(rlReq ? { rate_limit: { requests: Number(rlReq), window_s: Number(rlWin) } } : {}),
      ...(budget ? { budget: { ceiling_micros: Number(budget), period, mode: "hard" } } : {}),
      ...(conc ? { max_concurrency: Number(conc) } : {}),
      ...(aliases.trim() ? { allowed_aliases: parseCsv(aliases) } : {}),
    };
    const out = await create.run(() => api<Created>("/admin/api-keys", { method: "POST", body }));
    if (out?.plaintext) {
      setSecret(out.plaintext);
      setName("");
      keys.reload();
    }
  }

  async function rotate(k: Key) {
    const out = await create.run(() =>
      api<Created>("/admin/api-keys", {
        method: "POST",
        body: {
          name: `${k.name ?? "key"} (rotated)`,
          scopes: k.scopes,
          ...(k.allowed_aliases ? { allowed_aliases: k.allowed_aliases } : {}),
          ...(k.rate_limit ? { rate_limit: k.rate_limit } : {}),
          ...(k.max_concurrency ? { max_concurrency: k.max_concurrency } : {}),
          ...(k.budget ? { budget: k.budget } : {}),
        },
      }),
    );
    if (out?.plaintext) {
      setSecret(out.plaintext);
      keys.reload();
    }
  }

  async function doRevoke(id: string) {
    await revoke.run(() => api(`/admin/api-keys/${id}/revoke`, { method: "POST" }));
    setConfirm(null);
    keys.reload();
  }

  return (
    <div className="stack">
      <PageHeader title="API keys" description="Keys authenticate applications to the gateway. The secret is shown once at creation and cannot be retrieved later." />
      {secret ? <SecretReveal secret={secret} onDismiss={() => setSecret(null)} /> : null}
      {create.error ? <Notice tone="danger">{create.error}</Notice> : null}
      {revoke.error ? <Notice tone="danger">{revoke.error}</Notice> : null}

      <RequireRole minimum="admin" fallback={<Notice tone="info">Your role is read-only. Creating and revoking keys needs the admin role.</Notice>}>
        <form className="panel" onSubmit={submit} aria-label="Create API key">
          <header><h2>Create key</h2></header>
          <div className="panel-body stack-sm">
            <div className="form-grid">
              <Field label="Name" htmlFor="k-name"><input id="k-name" type="text" required maxLength={100} value={name} onChange={(e) => setName(e.target.value)} /></Field>
              <Field label="Expires in (days)" htmlFor="k-exp" hint="Optional, 1 to 365"><input id="k-exp" type="number" min={1} max={365} value={expires} onChange={(e) => setExpires(e.target.value)} /></Field>
              <Field label="Max concurrent requests" htmlFor="k-conc" hint="Optional, 1 to 1000"><input id="k-conc" type="number" min={1} max={1000} value={conc} onChange={(e) => setConc(e.target.value)} /></Field>
              <Field label="Requests per window" htmlFor="k-rl" hint="Optional"><input id="k-rl" type="number" min={1} value={rlReq} onChange={(e) => setRlReq(e.target.value)} /></Field>
              <Field label="Window (seconds)" htmlFor="k-win"><input id="k-win" type="number" min={1} max={86400} value={rlWin} onChange={(e) => setRlWin(e.target.value)} /></Field>
              <Field label="Budget ceiling (micro-USD)" htmlFor="k-budget" hint="Optional. Counts priced models only."><input id="k-budget" type="number" min={0} value={budget} onChange={(e) => setBudget(e.target.value)} /></Field>
              <Field label="Budget period" htmlFor="k-period"><select id="k-period" value={period} onChange={(e) => setPeriod(e.target.value)}><option value="monthly">Monthly</option><option value="daily">Daily</option></select></Field>
              <Field label="Allowed model aliases" htmlFor="k-alias" hint="Comma separated. Empty means all."><input id="k-alias" type="text" value={aliases} onChange={(e) => setAliases(e.target.value)} /></Field>
            </div>
            <fieldset style={{ border: 0, padding: 0, margin: 0 }}>
              <legend className="label" style={{ fontWeight: 600, fontSize: "0.875rem" }}>Scopes</legend>
              <div className="check-row">
                <label><input type="checkbox" checked={chat} onChange={(e) => setChat(e.target.checked)} /> chat:completions</label>
                <label><input type="checkbox" checked={models} onChange={(e) => setModels(e.target.checked)} /> models:read</label>
              </div>
            </fieldset>
            <div className="actions"><Button type="submit" variant="primary" disabled={create.pending || (!chat && !models) || !name.trim()}>{create.pending ? "Creating" : "Create key"}</Button></div>
          </div>
        </form>
      </RequireRole>

      <Panel title="Keys" flush>
        <DataState state={keys} columns={["Name", "Key", "Status", "Last used", "Limits", "Actions"]} onRetry={keys.reload} isEmpty={(k) => k.data.length === 0} empty={<EmptyState title="No API keys yet" description="Create a key to call the gateway from your application." />}>
          {(k) => (
            <table>
              <thead><tr><th>Name</th><th>Key</th><th>Status</th><th>Expires</th><th>Last used</th><th>Limits</th><th>Actions</th></tr></thead>
              <tbody>
                {k.data.map((key) => (
                  <tr key={key.id}>
                    <td>{key.name ?? "unnamed"}<div className="hint mono">{key.scopes.join(", ")}</div></td>
                    <td className="mono">rl_{key.prefix}_…</td>
                    <td><Badge tone={statusTone(key.status)}>{key.status}</Badge></td>
                    <td>{key.expires_at ? formatDateTime(key.expires_at) : "never"}</td>
                    <td>{formatDateTime(key.last_used_at)}</td>
                    <td>{limitsSummary(key)}</td>
                    <td>
                      <RequireRole minimum="admin">
                        {key.status === "active" ? (
                          confirm === key.id ? (
                            <span className="actions">
                              <Button small variant="danger" disabled={revoke.pending} onClick={() => doRevoke(key.id)}>Confirm revoke</Button>
                              <Button small onClick={() => setConfirm(null)}>Cancel</Button>
                            </span>
                          ) : (
                            <span className="actions">
                              <Button small onClick={() => rotate(key)} disabled={create.pending}>Rotate</Button>
                              <Button small variant="danger" onClick={() => setConfirm(key.id)}>Revoke</Button>
                            </span>
                          )
                        ) : null}
                      </RequireRole>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </DataState>
      </Panel>
      <p className="hint">Rotate creates a new key with the same limits and shows its secret once. Revoke the old key when your application has switched.</p>
    </div>
  );
}
