"use client";

import { useMemo, useState } from "react";
import { BarChart, type Bar } from "@/components/bar-chart";
import { Badge, DataState, PageHeader, Panel, Stat, statusTone, Button } from "@/components/ui";
import { formatInt, formatMicros, formatMs, formatPct, rangeToQuery } from "@/lib/format";
import { useApi } from "@/lib/use-api";

type Overview = {
  totals: {
    requests: number; successes: number; errors: number; rejected: number; success_rate: number | null;
    error_rate: number | null; fallbacks: number; fallback_rate: number | null; unpriced_requests: number;
    input_tokens: number; output_tokens: number; cost_micros: number;
  };
  latency_ms: { avg: number | null; p50: number | null; p95: number | null; p99: number | null };
  gateway_overhead_ms: { avg: number | null; p95: number | null };
  errors_by_code: { code: string; count: number }[];
  attempt_failures_by_class: Record<string, number>;
  providers: { id: string; name: string; provider: string; status: string; health: string; circuit?: string; reason?: string }[];
  definitions: Record<string, string>;
};
type UsageRow = { bucket: string; requests: number; successes: number; errors: number; rejected: number };
type Usage = { data: UsageRow[] };

const RANGES = [
  { label: "Last 24 hours", hours: 24, bucket: "hour" },
  { label: "Last 7 days", hours: 24 * 7, bucket: "day" },
  { label: "Last 30 days", hours: 24 * 30, bucket: "day" },
] as const;

export default function OverviewPage() {
  const [rangeIdx, setRangeIdx] = useState(1);
  const [nonce, setNonce] = useState(0);
  const range = RANGES[rangeIdx];
  const q = useMemo(() => {
    const { from, to } = rangeToQuery(range.hours);
    return new URLSearchParams({ from, to }).toString();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [range.hours, nonce]);
  const overview = useApi<Overview>(`/admin/overview?${q}`);
  const usage = useApi<Usage>(`/admin/usage?${q}&bucket=${range.bucket}`);

  const bars: Bar[] =
    usage.status === "ready"
      ? usage.data.data.map((r) => ({
          label: range.bucket === "hour" ? r.bucket.slice(11, 16) : r.bucket.slice(5, 10),
          segments: [
            { key: "success", label: "success", value: r.successes },
            { key: "error", label: "error", value: r.errors },
            { key: "rejected", label: "rejected", value: r.rejected },
          ],
        }))
      : [];

  return (
    <div className="stack">
      <PageHeader
        title="Overview"
        description="Request volume, reliability, latency and estimated cost from persisted gateway records."
        actions={
          <>
            <label htmlFor="range" className="mono" style={{ fontFamily: "inherit" }}>
              Time range
            </label>
            <select id="range" value={rangeIdx} onChange={(e) => setRangeIdx(Number(e.target.value))} style={{ width: "auto" }}>
              {RANGES.map((r, i) => (
                <option key={r.label} value={i}>
                  {r.label}
                </option>
              ))}
            </select>
            <Button onClick={() => setNonce((n) => n + 1)}>Refresh</Button>
          </>
        }
      />

      <DataState state={overview} skeleton="stats" onRetry={overview.reload}>
        {(o) => (
          <>
            <div className="stats">
              <Stat label="Requests" value={formatInt(o.totals.requests)} note={`${formatInt(o.totals.rejected)} rejected before any provider call`} />
              <Stat label="Success rate" value={formatPct(o.totals.success_rate)} note={`${formatInt(o.totals.successes)} successful`} />
              <Stat label="Error rate" value={formatPct(o.totals.error_rate)} note={`${formatInt(o.totals.errors)} failed`} />
              <Stat label="Fallback rate" value={formatPct(o.totals.fallback_rate)} note={`${formatInt(o.totals.fallbacks)} requests`} />
              <Stat label="Latency p50 / p95" value={`${formatMs(o.latency_ms.p50)} / ${formatMs(o.latency_ms.p95)}`} note={`p99 ${formatMs(o.latency_ms.p99)}`} />
              <Stat label="Gateway overhead p95" value={formatMs(o.gateway_overhead_ms.p95)} note="Total time minus provider time" />
              <Stat label="Tokens" value={formatInt(o.totals.input_tokens + o.totals.output_tokens)} note={`${formatInt(o.totals.input_tokens)} in, ${formatInt(o.totals.output_tokens)} out`} />
              <Stat
                label="Estimated cost"
                value={formatMicros(o.totals.cost_micros)}
                note={o.totals.unpriced_requests > 0 ? `Estimate. ${formatInt(o.totals.unpriced_requests)} requests have no catalog price.` : "Estimate from the pricing catalog"}
              />
            </div>

            <Panel title="Requests over time">
              <DataState state={usage} skeleton="lines" onRetry={usage.reload}>
                {() => <BarChart title="Requests over time" unit="Requests per bucket" range={range.label.toLowerCase()} bars={bars} />}
              </DataState>
            </Panel>

            <div className="form-grid" style={{ alignItems: "start" }}>
              <Panel title="Provider health" flush>
                {o.providers.length === 0 ? (
                  <p className="empty">No providers configured. Built-in demo aliases do not appear here.</p>
                ) : (
                  <table>
                    <thead>
                      <tr><th>Provider</th><th>Health</th><th>Circuit</th></tr>
                    </thead>
                    <tbody>
                      {o.providers.map((p) => (
                        <tr key={p.id}>
                          <td>{p.name} <span style={{ color: "var(--text-muted)" }}>({p.provider})</span></td>
                          <td><Badge tone={statusTone(p.health)}>{p.reason ? `${p.health}: ${p.reason.replaceAll("_", " ")}` : p.health}</Badge></td>
                          <td>{p.circuit ? <Badge tone={statusTone(p.circuit)}>{p.circuit.replace("_", " ")}</Badge> : "n/a"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </Panel>
              <Panel title="Failures" flush>
                {o.errors_by_code.length === 0 && Object.keys(o.attempt_failures_by_class).length === 0 ? (
                  <p className="empty">No failures in this range.</p>
                ) : (
                  <table>
                    <thead>
                      <tr><th>Outcome code</th><th className="num">Requests</th></tr>
                    </thead>
                    <tbody>
                      {o.errors_by_code.map((e) => (
                        <tr key={e.code}><td className="mono">{e.code}</td><td className="num">{formatInt(e.count)}</td></tr>
                      ))}
                      {Object.entries(o.attempt_failures_by_class).map(([k, v]) => (
                        <tr key={`a-${k}`}><td>Provider attempt: <span className="mono">{k}</span></td><td className="num">{formatInt(v)}</td></tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </Panel>
            </div>

            <details className="panel">
              <summary style={{ padding: "12px 16px" }}>Metric definitions</summary>
              <div className="panel-body">
                <dl className="kv">
                  {Object.entries(o.definitions).map(([k, v]) => (
                    <div key={k} style={{ display: "contents" }}>
                      <dt className="mono">{k}</dt>
                      <dd>{v}</dd>
                    </div>
                  ))}
                </dl>
              </div>
            </details>
          </>
        )}
      </DataState>
    </div>
  );
}
