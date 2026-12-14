"use client";

import { useState, type FormEvent } from "react";
import { api } from "@/lib/api";
import { formatDateTime, parseCsv } from "@/lib/format";
import type { Provider } from "@/lib/types";
import { useApi } from "@/lib/use-api";
import { Badge, Button, DataState, EmptyState, Field, Notice, PageHeader, Panel, RequireRole, statusTone, useAction } from "@/components/ui";

export default function ProvidersPage() {
  const providers = useApi<{ data: Provider[] }>("/admin/providers");
  const create = useAction();
  const toggle = useAction();
  const test = useAction();
  const replace = useAction();
  const remove = useAction();
  const [replacementKeys, setReplacementKeys] = useState<Record<string, string>>({});
  const [testResults, setTestResults] = useState<Record<string, string>>({});
  const [name, setName] = useState("");
  const [kind, setKind] = useState("groq");
  const [apiKey, setApiKey] = useState("");
  const [models, setModels] = useState("");

  async function submit(e: FormEvent) {
    e.preventDefault();
    const ok = await create.run(() =>
      api("/admin/providers", {
        method: "POST",
        body: { name, provider: kind, ...(kind === "mock" ? {} : { api_key: apiKey }), allowed_models: parseCsv(models) },
      }),
    );
    if (ok) {
      setName("");
      setModels("");
      setApiKey("");
      providers.reload();
    }
  }

  async function setStatus(id: string, action: "enable" | "disable") {
    await toggle.run(() => api(`/admin/providers/${id}/${action}`, { method: "POST" }));
    providers.reload();
  }

  async function testProvider(id: string) {
    const ok = await test.run(async () => {
      const result = await api<{ health: string; reason?: string }>(`/admin/providers/${id}/test`, { method: "POST" });
      setTestResults((current) => ({ ...current, [id]: result.reason ?? result.health }));
    });
    if (ok) providers.reload();
  }

  async function replaceProviderKey(id: string) {
    const apiKey = replacementKeys[id]?.trim();
    if (!apiKey) return;
    const ok = await replace.run(() => api(`/admin/providers/${id}/credential`, { method: "PUT", body: { api_key: apiKey } }));
    if (ok) {
      setReplacementKeys((current) => ({ ...current, [id]: "" }));
      providers.reload();
    }
  }

  async function deleteProvider(id: string, name: string) {
    if (!window.confirm(`Delete provider "${name}"? It must not be used by an active routing policy.`)) return;
    const ok = await remove.run(() => api(`/admin/providers/${id}`, { method: "DELETE" }));
    if (ok) providers.reload();
  }

  return (
    <div className="stack">
      <PageHeader title="Providers" description="Upstream model providers for this workspace. Add your own provider API key. Relay encrypts credentials before storing them and never returns the key to the browser." />
      {create.error ? <Notice tone="danger">{create.error}</Notice> : null}
      {toggle.error ? <Notice tone="danger">{toggle.error}</Notice> : null}
      {test.error ? <Notice tone="danger">{test.error}</Notice> : null}
      {replace.error ? <Notice tone="danger">{replace.error}</Notice> : null}
      {remove.error ? <Notice tone="danger">{remove.error}</Notice> : null}
      <RequireRole minimum="admin" fallback={<Notice tone="info">Your role is read-only. Adding providers needs the admin role.</Notice>}>
        <form className="panel" onSubmit={submit} aria-label="Add provider">
          <header><h2>Add provider</h2></header>
          <div className="panel-body stack-sm">
            <div className="form-grid">
              <Field label="Name" htmlFor="p-name"><input id="p-name" type="text" required maxLength={64} value={name} onChange={(e) => setName(e.target.value)} /></Field>
              <Field label="Provider" htmlFor="p-kind">
                <select id="p-kind" value={kind} onChange={(e) => setKind(e.target.value)}>
                  <option value="groq">Groq</option>
                  <option value="openrouter">OpenRouter</option>
                  <option value="openai">OpenAI</option>
                  <option value="gemini">Google Gemini</option>
                  <option value="deepseek">DeepSeek</option>
                  <option value="xai">xAI (Grok)</option>
                  <option value="mistral">Mistral AI</option>
                  <option value="together">Together AI</option>
                  <option value="fireworks">Fireworks AI</option>
                  <option value="cerebras">Cerebras</option>
                  <option value="mock">Mock (deterministic, no network)</option>
                </select>
              </Field>
              {kind !== "mock" ? (
                <Field label="Provider API key" htmlFor="p-api-key" hint="Stored encrypted. It is never displayed again after saving.">
                  <input id="p-api-key" type="password" required autoComplete="off" value={apiKey} onChange={(e) => setApiKey(e.target.value)} />
                </Field>
              ) : null}
              <Field label="Allowed models" htmlFor="p-models" hint="Comma separated provider model ids"><input id="p-models" type="text" required value={models} onChange={(e) => setModels(e.target.value)} /></Field>
            </div>
            <div className="actions"><Button type="submit" variant="primary" disabled={create.pending || !name.trim() || !models.trim() || (kind !== "mock" && !apiKey.trim())}>{create.pending ? "Adding" : "Add provider"}</Button></div>
          </div>
        </form>
      </RequireRole>
      <Panel title="Configured providers" flush>
        <DataState state={providers} columns={["Name", "Type", "Status", "Health", "Models"]} onRetry={providers.reload} isEmpty={(p) => p.data.length === 0} empty={<EmptyState title="No providers configured" description="Add a provider, then create a routing policy that uses it." />}>
          {(p) => (
            <table>
              <thead><tr><th>Name</th><th>Type</th><th>Status</th><th>Health</th><th>Secret</th><th>Models</th><th>Added</th><th>Actions</th></tr></thead>
              <tbody>
                {p.data.map((c) => (
                  <tr key={c.id}>
                    <td>{c.name}<div className="hint mono">{c.id}</div></td>
                    <td>{c.provider}</td>
                    <td><Badge tone={statusTone(c.status)}>{c.status}</Badge></td>
                    <td>
                      <Badge tone={statusTone(c.health)}>{c.reason ? c.reason.replaceAll("_", " ") : c.health}</Badge>
                      {c.circuit ? <div className="hint">circuit {c.circuit.replace("_", " ")}</div> : null}
                    </td>
                    <td>{c.secret_configured ? "Configured (hidden)" : c.provider === "mock" ? "Not required" : "Missing"}</td>
                    <td className="mono">{c.allowed_models.join(", ")}</td>
                    <td>{formatDateTime(c.created_at)}</td>
                    <td>
                      <RequireRole minimum="admin">
                        <div className="stack-sm">
                          <div className="actions">
                            <Button small onClick={() => testProvider(c.id)} disabled={test.pending || c.status !== "active"}>Test connection</Button>
                            {c.status === "active" ? (
                              <Button small onClick={() => setStatus(c.id, "disable")} disabled={toggle.pending}>Disable</Button>
                            ) : (
                              <Button small onClick={() => setStatus(c.id, "enable")} disabled={toggle.pending}>Enable</Button>
                            )}
                          </div>
                          {c.provider !== "mock" ? (
                            <div className="actions">
                              <input
                                aria-label={`Replacement API key for ${c.name}`}
                                type="password"
                                autoComplete="off"
                                placeholder="New API key"
                                value={replacementKeys[c.id] ?? ""}
                                onChange={(e) => setReplacementKeys((current) => ({ ...current, [c.id]: e.target.value }))}
                              />
                              <Button small onClick={() => replaceProviderKey(c.id)} disabled={replace.pending || !(replacementKeys[c.id] ?? "").trim()}>Replace key</Button>
                            </div>
                          ) : null}
                          <Button small onClick={() => deleteProvider(c.id, c.name)} disabled={remove.pending}>Delete provider</Button>
                          {testResults[c.id] ? <div className="hint">Last test: {testResults[c.id]}</div> : null}
                        </div>
                      </RequireRole>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </DataState>
      </Panel>
    </div>
  );
}
