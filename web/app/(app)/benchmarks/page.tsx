"use client";

import { useEffect, useMemo, useState, type FormEvent } from "react";
import { api } from "@/lib/api";
import { formatDateTime, formatInt, formatMicros, formatMs, formatPct } from "@/lib/format";
import { useApi } from "@/lib/use-api";
import { Badge, Button, DataState, EmptyState, Field, Notice, PageHeader, Panel, RequireRole, statusTone, useAction } from "@/components/ui";

type Dataset = { id: string; name: string; version: number; prompt_count: number; created_at: string };
type DatasetDetail = { id: string; name: string; version: number; prompts: { id: string; prompt: string; system?: string }[] };
type Run = {
  id: string; dataset_name: string; dataset_version: number; dataset_id: string; aliases: string[]; repetitions: number; max_tokens: number;
  capture_outputs: boolean; cost_ceiling_micros: number; planned_requests: number; completed_requests: number; spent_micros: number;
  status: string; created_at: string; finished_at: string | null;
  environment: { relay_version: string; python: string; platform: string; started_at: string; aliases: { alias: string; policy_version: number | null; routes: { provider: string; model: string }[] }[] };
};
type Aggregate = {
  alias: string; requests: number; successes: number; errors: number; fallbacks: number; latency_p50_ms: number | null; latency_p95_ms: number | null;
  avg_input_tokens: number | null; avg_output_tokens: number | null; cost_micros: number; unpriced_requests: number; rated: number; avg_rating: number | null; error_codes: string[];
};
type Result = { id: string; alias: string; prompt_id: string; repetition: number; status: string; output: string | null; rating: number | null; error_code: string | null };

const STATUS_LABEL: Record<string, string> = { running: "running", completed: "completed", cancelled: "cancelled", stopped_cost: "stopped at cost ceiling", interrupted: "interrupted", failed: "failed" };

function hash(s: string): number {
  let h = 0;
  for (const ch of s) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return h;
}

function RunDetail({ runId, onChanged }: { runId: string; onChanged: () => void }) {
  const detail = useApi<{ run: Run; aggregates: Aggregate[]; note: string }>(`/admin/benchmarks/${runId}`);
  const results = useApi<{ data: Result[] }>(`/admin/benchmarks/${runId}/results`);
  const dataset = useApi<DatasetDetail>(detail.status === "ready" ? `/admin/benchmarks/datasets/${detail.data.run.dataset_id}` : null);
  const action = useAction();
  const [blind, setBlind] = useState(true);
  const running = detail.status === "ready" && detail.data.run.status === "running";

  useEffect(() => {
    if (!running) return;
    const t = setInterval(() => {
      detail.reload();
      results.reload();
    }, 2000);
    return () => clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running]);

  async function cancel() {
    await action.run(() => api(`/admin/benchmarks/${runId}/cancel`, { method: "POST" }));
    detail.reload();
    onChanged();
  }
  async function remove() {
    const ok = await action.run(() => api(`/admin/benchmarks/${runId}`, { method: "DELETE" }));
    if (ok) onChanged();
  }
  async function rate(resultId: string, rating: number) {
    await action.run(() => api(`/admin/benchmarks/${runId}/results/${resultId}/rating`, { method: "PUT", body: { rating } }));
    results.reload();
    detail.reload();
  }

  return (
    <DataState state={detail} skeleton="lines" onRetry={detail.reload}>
      {({ run, aggregates, note }) => {
        const prompts = dataset.status === "ready" ? new Map(dataset.data.prompts.map((p) => [p.id, p])) : new Map<string, { prompt: string }>();
        const byPrompt = new Map<string, Result[]>();
        if (results.status === "ready") for (const r of results.data.data) if (r.output !== null) byPrompt.set(r.prompt_id, [...(byPrompt.get(r.prompt_id) ?? []), r]);
        return (
          <div className="stack">
            {action.error ? <Notice tone="danger">{action.error}</Notice> : null}
            <Panel
              title={`${run.dataset_name} v${run.dataset_version}`}
              actions={
                <span className="actions">
                  <Badge tone={run.status === "running" ? "info" : statusTone(run.status === "completed" ? "success" : run.status === "failed" ? "error" : "rejected")}>{STATUS_LABEL[run.status] ?? run.status}</Badge>
                  <RequireRole minimum="admin">
                    {run.status === "running" ? <Button small variant="danger" onClick={cancel} disabled={action.pending}>Cancel run</Button> : <Button small variant="danger" onClick={remove} disabled={action.pending}>Delete run</Button>}
                  </RequireRole>
                </span>
              }
            >
              <dl className="kv">
                <dt>Progress</dt><dd role="status">{run.completed_requests} of {run.planned_requests} requests{run.status === "running" ? " (updating)" : ""}</dd>
                <dt>Estimated spend</dt><dd>{formatMicros(run.spent_micros)} of {formatMicros(run.cost_ceiling_micros)} ceiling (estimate)</dd>
                <dt>Settings</dt><dd>{run.repetitions} repetition(s), max {run.max_tokens} output tokens, outputs {run.capture_outputs ? "captured" : "not captured"}</dd>
                <dt>Started</dt><dd>{formatDateTime(run.created_at)}{run.finished_at ? `, finished ${formatDateTime(run.finished_at)}` : ""}</dd>
              </dl>
              <details style={{ marginTop: 12 }}>
                <summary>Environment and routes</summary>
                <p className="hint">Relay {run.environment.relay_version}, Python {run.environment.python}, {run.environment.platform}.</p>
                <ul>
                  {run.environment.aliases.map((a) => (
                    <li key={a.alias}><span className="mono">{a.alias}</span> (policy {a.policy_version ? `v${a.policy_version}` : "built-in"}): {a.routes.map((r) => `${r.provider}/${r.model}`).join(", then ")}</li>
                  ))}
                </ul>
              </details>
            </Panel>

            <Notice tone="info">{note}</Notice>
            <Panel title="Comparison" flush>
              <table>
                <caption>Measured on this dataset only. Costs are estimates and unpriced requests count as zero.</caption>
                <thead><tr><th>Alias</th><th className="num">Requests</th><th className="num">Success</th><th className="num">Fallbacks</th><th className="num">Latency p50</th><th className="num">Latency p95</th><th className="num">Avg tokens out</th><th className="num">Est. cost</th><th className="num">Human rating</th></tr></thead>
                <tbody>
                  {aggregates.map((a) => (
                    <tr key={a.alias}>
                      <td className="mono">{a.alias}{a.error_codes.length ? <div className="hint">{a.error_codes.join(", ")}</div> : null}</td>
                      <td className="num">{formatInt(a.requests)}</td>
                      <td className="num">{formatPct(a.requests ? a.successes / a.requests : null)}</td>
                      <td className="num">{formatInt(a.fallbacks)}</td>
                      <td className="num">{formatMs(a.latency_p50_ms)}</td><td className="num">{formatMs(a.latency_p95_ms)}</td>
                      <td className="num">{a.avg_output_tokens === null ? "n/a" : a.avg_output_tokens.toFixed(0)}</td>
                      <td className="num">{formatMicros(a.cost_micros)}{a.unpriced_requests ? ` (+${a.unpriced_requests} unpriced)` : ""}</td>
                      <td className="num">{a.rated ? `${a.avg_rating} (${a.rated} rated)` : "not rated"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </Panel>

            {run.capture_outputs ? (
              <Panel title="Rate outputs" actions={<label><input type="checkbox" checked={blind} onChange={(e) => setBlind(e.target.checked)} /> Blind mode (hide alias names)</label>}>
                {byPrompt.size === 0 ? <EmptyState title="No captured outputs yet" description="Outputs appear here as the run progresses." /> : (
                  <div className="stack">
                    {[...byPrompt.entries()].map(([pid, rs]) => (
                      <section key={pid} aria-label={`Prompt ${pid}`}>
                        <h3>{pid}: <span style={{ fontWeight: 400 }}>{prompts.get(pid)?.prompt ?? ""}</span></h3>
                        <div className="stack-sm">
                          {[...rs].sort((a, b) => (blind ? hash(`${pid}:${a.alias}`) - hash(`${pid}:${b.alias}`) : a.alias.localeCompare(b.alias))).map((r, i) => (
                            <div className="panel" key={r.id}>
                              <div className="panel-body stack-sm">
                                <div className="hint">{blind ? `Response ${String.fromCharCode(65 + i)}` : `${r.alias} (repetition ${r.repetition})`}</div>
                                <p style={{ whiteSpace: "pre-wrap", margin: 0 }}>{r.output}</p>
                                <RequireRole minimum="admin">
                                  <div className="actions" role="group" aria-label="Rating">
                                    {[1, 2, 3, 4, 5].map((n) => (
                                      <Button key={n} small variant={r.rating === n ? "primary" : "secondary"} aria-pressed={r.rating === n} onClick={() => rate(r.id, n)} disabled={action.pending}>{n}</Button>
                                    ))}
                                    <span className="hint">1 poor, 5 excellent</span>
                                  </div>
                                </RequireRole>
                              </div>
                            </div>
                          ))}
                        </div>
                      </section>
                    ))}
                  </div>
                )}
              </Panel>
            ) : (
              <Notice tone="info">Outputs were not captured for this run, so quality cannot be rated. Start a run with "Capture outputs" to compare quality.</Notice>
            )}
          </div>
        );
      }}
    </DataState>
  );
}

export default function BenchmarksPage() {
  const datasets = useApi<{ data: Dataset[] }>("/admin/benchmarks/datasets");
  const runs = useApi<{ data: Run[] }>("/admin/benchmarks");
  const models = useApi<{ data: { alias: string }[] }>("/admin/models");
  const [selected, setSelected] = useState<string | null>(null);
  const create = useAction();
  const start = useAction();
  const remove = useAction();
  const [name, setName] = useState("");
  const [lines, setLines] = useState("");
  const [datasetId, setDatasetId] = useState("");
  const [aliases, setAliases] = useState<string[]>([]);
  const [reps, setReps] = useState("1");
  const [maxTokens, setMaxTokens] = useState("128");
  const [ceiling, setCeiling] = useState("");
  const [capture, setCapture] = useState(false);
  const [confirm, setConfirm] = useState("");

  const prompts = useMemo(() => lines.split("\n").map((l) => l.trim()).filter(Boolean), [lines]);
  const chosen = datasets.status === "ready" ? datasets.data.data.find((d) => d.id === datasetId) : undefined;
  const planned = chosen ? chosen.prompt_count * aliases.length * (Number(reps) || 0) : 0;

  async function createDataset(e: FormEvent) {
    e.preventDefault();
    const ok = await create.run(() => api("/admin/benchmarks/datasets", { method: "POST", body: { name, prompts: prompts.map((prompt) => ({ prompt })) } }));
    if (ok) {
      setName("");
      setLines("");
      datasets.reload();
    }
  }
  async function startRun(e: FormEvent) {
    e.preventDefault();
    const out = await start.run(() =>
      api<Run>("/admin/benchmarks", { method: "POST", body: { dataset_id: datasetId, aliases, repetitions: Number(reps), max_tokens: Number(maxTokens), capture_outputs: capture, cost_ceiling_micros: Number(ceiling), confirm_requests: Number(confirm) } }),
    );
    if (out) {
      setSelected(out.id);
      setConfirm("");
      runs.reload();
    }
  }
  async function deleteDataset(id: string) {
    await remove.run(() => api(`/admin/benchmarks/datasets/${id}`, { method: "DELETE" }));
    datasets.reload();
  }
  const toggle = (a: string) => setAliases((cur) => (cur.includes(a) ? cur.filter((x) => x !== a) : cur.length < 6 ? [...cur, a] : cur));
  const canStart = !!chosen && aliases.length >= 2 && planned >= 1 && planned <= 200 && confirm === String(planned) && ceiling !== "" && !start.pending;

  return (
    <div className="stack">
      <PageHeader title="Benchmarks" description="Run one fixed set of prompts through several model aliases and compare latency, errors, tokens and estimated cost. Quality is compared only through human ratings of captured outputs." />
      <Notice tone="warning">
        Prompt datasets are stored in plaintext in this workspace until you delete them, and outputs are stored only when you choose "Capture outputs" for a run. Do not put confidential or personal data in a dataset. Benchmark requests are real requests: they use your providers, count against provider limits and incur real cost.
      </Notice>
      {create.error ? <Notice tone="danger">{create.error}</Notice> : null}
      {start.error ? <Notice tone="danger">{start.error}</Notice> : null}
      {remove.error ? <Notice tone="danger">{remove.error}</Notice> : null}

      <RequireRole minimum="admin" fallback={<Notice tone="info">Your role is read-only. Creating datasets and starting runs needs the admin role.</Notice>}>
        <form className="panel" onSubmit={createDataset} aria-label="Create dataset">
          <header><h2>Create dataset</h2></header>
          <div className="panel-body stack-sm">
            <Field label="Dataset name" htmlFor="bd-name" hint="Saving an existing name creates a new version."><input id="bd-name" type="text" required maxLength={100} value={name} onChange={(e) => setName(e.target.value)} /></Field>
            <Field label="Prompts" htmlFor="bd-prompts" hint={`One prompt per line, up to 50 prompts of 4000 characters. ${prompts.length} entered.`}><textarea id="bd-prompts" value={lines} onChange={(e) => setLines(e.target.value)} /></Field>
            <div className="actions"><Button type="submit" variant="primary" disabled={create.pending || !name.trim() || prompts.length === 0 || prompts.length > 50}>{create.pending ? "Saving" : "Save dataset"}</Button></div>
          </div>
        </form>
      </RequireRole>

      <Panel title="Datasets" flush>
        <DataState state={datasets} columns={["Name", "Version", "Prompts"]} onRetry={datasets.reload} isEmpty={(d) => d.data.length === 0} empty={<EmptyState title="No datasets yet" description="Create a dataset of prompts to benchmark against." />}>
          {(d) => (
            <table>
              <thead><tr><th>Name</th><th>Version</th><th className="num">Prompts</th><th>Created</th><th>Actions</th></tr></thead>
              <tbody>
                {d.data.map((x) => (
                  <tr key={x.id}>
                    <td>{x.name}</td><td>v{x.version}</td><td className="num">{x.prompt_count}</td><td>{formatDateTime(x.created_at)}</td>
                    <td><RequireRole minimum="admin"><Button small variant="danger" onClick={() => deleteDataset(x.id)} disabled={remove.pending}>Delete</Button></RequireRole></td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </DataState>
      </Panel>

      <RequireRole minimum="admin">
        <form className="panel" onSubmit={startRun} aria-label="Start benchmark">
          <header><h2>Start a run</h2></header>
          <div className="panel-body stack-sm">
            <div className="form-grid">
              <Field label="Dataset" htmlFor="br-ds">
                <select id="br-ds" value={datasetId} onChange={(e) => setDatasetId(e.target.value)} required>
                  <option value="">Select dataset</option>
                  {datasets.status === "ready" ? datasets.data.data.map((d) => <option key={d.id} value={d.id}>{d.name} v{d.version} ({d.prompt_count} prompts)</option>) : null}
                </select>
              </Field>
              <Field label="Repetitions" htmlFor="br-reps" hint="1 to 5"><input id="br-reps" type="number" min={1} max={5} value={reps} onChange={(e) => setReps(e.target.value)} /></Field>
              <Field label="Max output tokens" htmlFor="br-max" hint="1 to 512"><input id="br-max" type="number" min={1} max={512} value={maxTokens} onChange={(e) => setMaxTokens(e.target.value)} /></Field>
              <Field label="Cost ceiling (micro-USD)" htmlFor="br-ceil" hint="Required. The run stops once estimated spend reaches it. Unpriced models count as zero."><input id="br-ceil" type="number" min={0} required value={ceiling} onChange={(e) => setCeiling(e.target.value)} /></Field>
            </div>
            <fieldset style={{ border: 0, padding: 0, margin: 0 }}>
              <legend className="label" style={{ fontWeight: 600, fontSize: "0.875rem" }}>Model aliases to compare (2 to 6)</legend>
              <div className="check-row">
                {models.status === "ready" ? models.data.data.map((m) => (
                  <label key={m.alias}><input type="checkbox" checked={aliases.includes(m.alias)} onChange={() => toggle(m.alias)} /> {m.alias}</label>
                )) : <span className="hint">Loading aliases</span>}
              </div>
            </fieldset>
            <div className="check-row"><label><input type="checkbox" checked={capture} onChange={(e) => setCapture(e.target.checked)} /> Capture outputs so they can be rated (stores response text until you delete the run)</label></div>
            <Field label={`Type ${planned || "the number of requests"} to confirm`} htmlFor="br-confirm" hint={planned > 200 ? "This is more than the 200 request limit." : planned ? `This run will send ${planned} real requests (${chosen?.prompt_count} prompts x ${aliases.length} aliases x ${reps} repetitions).` : "Choose a dataset and at least two aliases."}>
              <input id="br-confirm" type="text" inputMode="numeric" value={confirm} onChange={(e) => setConfirm(e.target.value)} />
            </Field>
            <div className="actions"><Button type="submit" variant="primary" disabled={!canStart}>{start.pending ? "Starting" : "Start benchmark"}</Button></div>
          </div>
        </form>
      </RequireRole>

      <Panel title="Runs" flush>
        <DataState state={runs} columns={["Dataset", "Aliases", "Status", "Progress"]} onRetry={runs.reload} isEmpty={(r) => r.data.length === 0} empty={<EmptyState title="No benchmark runs yet" />}>
          {(r) => (
            <table>
              <thead><tr><th>Started</th><th>Dataset</th><th>Aliases</th><th>Status</th><th className="num">Progress</th><th>Open</th></tr></thead>
              <tbody>
                {r.data.map((x) => (
                  <tr key={x.id}>
                    <td>{formatDateTime(x.created_at)}</td><td>{x.dataset_name} v{x.dataset_version}</td><td className="mono">{x.aliases.join(", ")}</td>
                    <td><Badge tone={x.status === "running" ? "info" : statusTone(x.status === "completed" ? "success" : x.status === "failed" ? "error" : "rejected")}>{STATUS_LABEL[x.status] ?? x.status}</Badge></td>
                    <td className="num">{x.completed_requests}/{x.planned_requests}</td>
                    <td><Button small onClick={() => setSelected(selected === x.id ? null : x.id)}>{selected === x.id ? "Close" : "Open"}</Button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </DataState>
      </Panel>

      {selected ? <RunDetail key={selected} runId={selected} onChanged={() => { setSelected(null); runs.reload(); }} /> : null}
    </div>
  );
}
