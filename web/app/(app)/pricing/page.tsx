"use client";

import { useState, type FormEvent } from "react";
import { api } from "@/lib/api";
import { formatDateTime } from "@/lib/format";
import { useApi } from "@/lib/use-api";
import { Badge, Button, DataState, EmptyState, Field, Notice, PageHeader, Panel, RequireRole, useAction } from "@/components/ui";

type Entry = {
  id: string; provider: string; model: string; version: number; input_micros_per_mtok: number; output_micros_per_mtok: number;
  currency: string; source_url: string | null; effective_from: string; created_at: string;
};

const perMillion = (micros: number) => `$${(micros / 1_000_000).toFixed(micros % 10_000 === 0 ? 2 : 4)}`;

function History({ provider, model }: { provider: string; model: string }) {
  const h = useApi<{ data: Entry[] }>(`/admin/pricing/history?provider=${provider}&model=${encodeURIComponent(model)}`);
  return (
    <DataState state={h} columns={["Version", "Effective"]} onRetry={h.reload}>
      {(d) => (
        <table>
          <thead><tr><th>Version</th><th>Effective from</th><th className="num">Input</th><th className="num">Output</th><th>Source</th></tr></thead>
          <tbody>
            {d.data.map((e) => (
              <tr key={e.id}>
                <td>v{e.version}</td><td>{e.effective_from}</td>
                <td className="num">{perMillion(e.input_micros_per_mtok)}</td><td className="num">{perMillion(e.output_micros_per_mtok)}</td>
                <td>{e.source_url ? <a href={e.source_url} rel="noreferrer noopener" target="_blank">{e.source_url}</a> : "none (mock)"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </DataState>
  );
}

export default function PricingPage() {
  const pricing = useApi<{ data: Entry[] }>("/admin/pricing");
  const add = useAction();
  const today = new Date().toISOString().slice(0, 10);
  const [provider, setProvider] = useState("groq");
  const [model, setModel] = useState("");
  const [input, setInput] = useState("");
  const [output, setOutput] = useState("");
  const [source, setSource] = useState("");
  const [effective, setEffective] = useState(today);
  const [history, setHistory] = useState<{ provider: string; model: string } | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    const ok = await add.run(() =>
      api("/admin/pricing", {
        method: "POST",
        body: {
          provider, model,
          input_micros_per_mtok: Math.round(Number(input) * 1_000_000),
          output_micros_per_mtok: Math.round(Number(output) * 1_000_000),
          ...(source ? { source_url: source } : {}),
          effective_from: effective,
        },
      }),
    );
    if (ok) pricing.reload();
  }

  return (
    <div className="stack">
      <PageHeader title="Pricing" description="Versioned prices used to estimate request cost. Enter rates from the provider's own pricing page and keep the source link. Entries are append-only; a new entry supersedes the old one from its effective date. Relay ships no prices." />
      {add.error ? <Notice tone="danger">{add.error}</Notice> : null}
      <RequireRole minimum="admin" fallback={<Notice tone="info">Your role is read-only. Adding prices needs the admin role.</Notice>}>
        <form className="panel" onSubmit={submit} aria-label="Add price">
          <header><h2>Add price</h2></header>
          <div className="panel-body stack-sm">
            <div className="form-grid">
              <Field label="Provider" htmlFor="pr-prov"><select id="pr-prov" value={provider} onChange={(e) => setProvider(e.target.value)}><option value="groq">Groq</option><option value="openrouter">OpenRouter</option><option value="mock">Mock</option></select></Field>
              <Field label="Model id" htmlFor="pr-model"><input id="pr-model" type="text" required value={model} onChange={(e) => setModel(e.target.value)} /></Field>
              <Field label="Input, USD per million tokens" htmlFor="pr-in"><input id="pr-in" type="number" min={0} step="any" required value={input} onChange={(e) => setInput(e.target.value)} /></Field>
              <Field label="Output, USD per million tokens" htmlFor="pr-out"><input id="pr-out" type="number" min={0} step="any" required value={output} onChange={(e) => setOutput(e.target.value)} /></Field>
              <Field label="Source URL" htmlFor="pr-src" hint={provider === "mock" ? "Optional for mock" : "Required. Must start with https://"}><input id="pr-src" type="text" inputMode="url" required={provider !== "mock"} value={source} onChange={(e) => setSource(e.target.value)} /></Field>
              <Field label="Effective from" htmlFor="pr-eff"><input id="pr-eff" type="text" required pattern="\d{4}-\d{2}-\d{2}" placeholder="YYYY-MM-DD" value={effective} onChange={(e) => setEffective(e.target.value)} /></Field>
            </div>
            <div className="actions"><Button type="submit" variant="primary" disabled={add.pending || !model.trim() || input === "" || output === ""}>{add.pending ? "Saving" : "Add price"}</Button></div>
          </div>
        </form>
      </RequireRole>
      <Panel title="Current prices" flush>
        <DataState state={pricing} columns={["Provider", "Model", "Input", "Output", "Version"]} onRetry={pricing.reload} isEmpty={(p) => p.data.length === 0} empty={<EmptyState title="No prices yet" description="Until a price exists, successful requests are recorded as unpriced and counted as zero cost." />}>
          {(p) => (
            <table>
              <thead><tr><th>Provider</th><th>Model</th><th className="num">Input / 1M tokens</th><th className="num">Output / 1M tokens</th><th>Version</th><th>Effective</th><th>Source</th><th>History</th></tr></thead>
              <tbody>
                {p.data.map((e) => (
                  <tr key={e.id}>
                    <td>{e.provider}</td><td className="mono">{e.model}</td>
                    <td className="num">{perMillion(e.input_micros_per_mtok)}</td><td className="num">{perMillion(e.output_micros_per_mtok)}</td>
                    <td><Badge tone="info">v{e.version}</Badge></td><td>{e.effective_from}</td>
                    <td>{e.source_url ? <a href={e.source_url} rel="noreferrer noopener" target="_blank">source</a> : "none"}</td>
                    <td><Button small onClick={() => setHistory({ provider: e.provider, model: e.model })}>Versions</Button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </DataState>
      </Panel>
      {history ? <Panel title={`History of ${history.provider}/${history.model}`} flush><History provider={history.provider} model={history.model} /></Panel> : null}
      <p className="hint">Last refreshed {formatDateTime(new Date().toISOString())}. Costs elsewhere in the console are estimates from this catalog, not invoices.</p>
    </div>
  );
}
