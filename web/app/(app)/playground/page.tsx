"use client";

import Link from "next/link";
import { useState, type FormEvent } from "react";
import { ApiError, api, describeError } from "@/lib/api";
import { formatInt, formatMicros, formatMs } from "@/lib/format";
import { useApi } from "@/lib/use-api";
import { Badge, Button, DataState, EmptyState, Field, Notice, PageHeader, Panel, RequireRole, Stat, statusTone, useAction } from "@/components/ui";

type Models = { data: { alias: string; policy_version: number | null }[] };
type Run = {
  request_id: string; output: string; finish_reason: string; provider: string; provider_model: string;
  usage: { input_tokens: number; output_tokens: number; total_tokens: number };
  duration_ms: number; gateway_overhead_ms: number; estimated_cost_micros: number; cost_source: string;
  routing_policy_version: number | null; fallback_used: boolean;
  trace: { provider: string; model: string; retry_index: number; status: string; error_class: string | null; latency_ms: number; backoff_s: number }[];
};

const SAMPLES = [
  { label: "Summarize", prompt: "Summarize the purpose of an API gateway in two sentences." },
  { label: "Explain a retry", prompt: "Explain exponential backoff with jitter to a new engineer." },
  { label: "Short answer", prompt: "Reply with one word: ready." },
];

export default function PlaygroundPage() {
  const models = useApi<Models>("/admin/models");
  const [model, setModel] = useState("");
  const [prompt, setPrompt] = useState(SAMPLES[0].prompt);
  const [system, setSystem] = useState("");
  const [temperature, setTemperature] = useState("");
  const [maxTokens, setMaxTokens] = useState("256");
  const [result, setResult] = useState<Run | null>(null);
  const action = useAction();
  const [rateLimited, setRateLimited] = useState<number | null>(null);

  const selected = model || (models.status === "ready" ? (models.data.data[0]?.alias ?? "") : "");

  async function run(e: FormEvent) {
    e.preventDefault();
    setResult(null);
    setRateLimited(null);
    const out = await action.run(async () => {
      try {
        return await api<Run>("/admin/playground/run", {
          method: "POST",
          body: {
            model: selected,
            prompt,
            ...(system ? { system } : {}),
            ...(temperature ? { temperature: Number(temperature) } : {}),
            max_tokens: Number(maxTokens),
          },
        });
      } catch (err) {
        if (err instanceof ApiError && err.status === 429) setRateLimited(err.retryAfter ?? 1);
        throw err;
      }
    });
    if (out) setResult(out);
  }

  return (
    <div className="stack">
      <PageHeader
        title="Playground"
        description="Send a test request through the same gateway path your applications use. Requests appear in the request log with a dedicated playground key."
      />
      <RequireRole minimum="admin" fallback={<Notice tone="info">Your role is read-only. Running requests needs the admin role.</Notice>}>
        <DataState
          state={models}
          skeleton="lines"
          onRetry={models.reload}
          isEmpty={(m) => m.data.length === 0}
          empty={<EmptyState title="No model aliases yet" description="Configure a provider and a routing policy, or enable the built-in demo aliases on the server." />}
        >
          {(m) => (
            <form className="panel" onSubmit={run} aria-label="Run a request">
              <div className="panel-body stack-sm">
                <div className="form-grid">
                  <Field label="Model alias" htmlFor="pg-model">
                    <select id="pg-model" value={selected} onChange={(e) => setModel(e.target.value)}>
                      {m.data.map((a) => (
                        <option key={a.alias} value={a.alias}>
                          {a.alias}
                          {a.policy_version ? ` (policy v${a.policy_version})` : " (built-in demo)"}
                        </option>
                      ))}
                    </select>
                  </Field>
                  <Field label="Max output tokens" htmlFor="pg-max" hint="1 to 2048">
                    <input id="pg-max" type="number" min={1} max={2048} value={maxTokens} onChange={(e) => setMaxTokens(e.target.value)} required />
                  </Field>
                  <Field label="Temperature" htmlFor="pg-temp" hint="Optional, 0 to 2">
                    <input id="pg-temp" type="number" min={0} max={2} step={0.1} value={temperature} onChange={(e) => setTemperature(e.target.value)} />
                  </Field>
                </div>
                <Field label="System message" htmlFor="pg-system" hint="Optional">
                  <input id="pg-system" type="text" value={system} onChange={(e) => setSystem(e.target.value)} maxLength={4000} />
                </Field>
                <Field label="Prompt" htmlFor="pg-prompt">
                  <textarea id="pg-prompt" value={prompt} onChange={(e) => setPrompt(e.target.value)} required maxLength={20000} />
                </Field>
                <div className="actions">
                  <span className="hint">Sample prompts:</span>
                  {SAMPLES.map((s) => (
                    <Button key={s.label} small onClick={() => setPrompt(s.prompt)}>
                      {s.label}
                    </Button>
                  ))}
                </div>
                <div className="actions">
                  <Button type="submit" variant="primary" disabled={action.pending || !selected || !prompt.trim()}>
                    {action.pending ? "Running" : "Run request"}
                  </Button>
                </div>
              </div>
            </form>
          )}
        </DataState>
      </RequireRole>

      {action.pending ? <Notice tone="info">Waiting for the gateway response.</Notice> : null}
      {rateLimited !== null ? <Notice tone="warning">Rate limited. Try again in {rateLimited} seconds.</Notice> : null}
      {action.error && rateLimited === null ? <Notice tone="danger">{action.error}</Notice> : null}

      {result ? (
        <div className="stack" aria-live="polite">
          <Panel title="Response" actions={<Badge tone="success">{result.finish_reason}</Badge>}>
            <p style={{ whiteSpace: "pre-wrap", margin: 0 }}>{result.output || "(empty response)"}</p>
          </Panel>
          <div className="stats">
            <Stat label="Provider" value={result.provider} note={result.provider_model} />
            <Stat label="Duration" value={formatMs(result.duration_ms)} note={`gateway overhead ${formatMs(result.gateway_overhead_ms)}`} />
            <Stat label="Tokens" value={formatInt(result.usage.total_tokens)} note={`${result.usage.input_tokens} in, ${result.usage.output_tokens} out`} />
            <Stat label="Estimated cost" value={formatMicros(result.estimated_cost_micros)} note={result.cost_source === "unpriced" ? "No catalog price for this model" : "Estimate from the pricing catalog"} />
          </div>
          <Panel title="Attempt trace" flush>
            <table>
              <caption>
                Request <Link href={`/requests/${result.request_id}`} className="mono">{result.request_id}</Link>
                {result.routing_policy_version ? `, routing policy v${result.routing_policy_version}` : ", built-in demo alias"}
                {result.fallback_used ? ", served by a fallback route" : ""}
              </caption>
              <thead>
                <tr><th>#</th><th>Provider</th><th>Model</th><th>Outcome</th><th className="num">Time</th><th className="num">Backoff</th></tr>
              </thead>
              <tbody>
                {result.trace.map((t, i) => (
                  <tr key={i}>
                    <td>{i + 1}</td>
                    <td>{t.provider}</td>
                    <td className="mono">{t.model}</td>
                    <td><Badge tone={statusTone(t.status)}>{t.status.replaceAll("_", " ")}</Badge> {t.error_class ? <span className="mono">{t.error_class}</span> : null}</td>
                    <td className="num">{formatMs(t.latency_ms)}</td>
                    <td className="num">{t.backoff_s ? `${t.backoff_s}s` : "none"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </Panel>
        </div>
      ) : null}
      {!result && !action.pending && !action.error && rateLimited === null ? null : null}
    </div>
  );
}
