"use client";

import { useMemo, useState } from "react";
import { BarChart, type Bar } from "@/components/bar-chart";
import { Button, DataState, EmptyState, Field, Notice, PageHeader, Panel } from "@/components/ui";
import { formatInt, formatMicros, formatMs, rangeToQuery } from "@/lib/format";
import { useApi } from "@/lib/use-api";

type Row = {
  bucket: string; dimension: string | null; requests: number; successes: number; errors: number; rejected: number;
  fallbacks: number; unpriced_requests: number; input_tokens: number; output_tokens: number; cost_micros: number;
  avg_latency_ms: number | null; p95_latency_ms: number | null;
};
type Usage = { from: string; to: string; bucket: string; group_by: string; data: Row[] };

const RANGES = [
  { label: "Last 24 hours", hours: 24 },
  { label: "Last 7 days", hours: 168 },
  { label: "Last 30 days", hours: 720 },
  { label: "Last 90 days", hours: 2160 },
];

export default function UsagePage() {
  const [hours, setHours] = useState(168);
  const [bucket, setBucket] = useState("day");
  const [groupBy, setGroupBy] = useState("none");
  const [nonce, setNonce] = useState(0);
  const query = useMemo(() => {
    const { from, to } = rangeToQuery(hours);
    return new URLSearchParams({ from, to, bucket, group_by: groupBy }).toString();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hours, bucket, groupBy, nonce]);
  const usage = useApi<Usage>(`/admin/usage?${query}`);
  const label = RANGES.find((r) => r.hours === hours)?.label.toLowerCase() ?? "";

  return (
    <div className="stack">
      <PageHeader title="Usage and cost" description="Aggregates from persisted request records. Cost is an estimate from the pricing catalog; requests without a catalog price count as zero." />
      <Panel>
        <div className="form-grid">
          <Field label="Time range" htmlFor="u-range"><select id="u-range" value={hours} onChange={(e) => setHours(Number(e.target.value))}>{RANGES.map((r) => <option key={r.hours} value={r.hours}>{r.label}</option>)}</select></Field>
          <Field label="Bucket" htmlFor="u-bucket"><select id="u-bucket" value={bucket} onChange={(e) => setBucket(e.target.value)}><option value="day">Day</option><option value="hour">Hour</option></select></Field>
          <Field label="Group by" htmlFor="u-group"><select id="u-group" value={groupBy} onChange={(e) => setGroupBy(e.target.value)}><option value="none">Nothing</option><option value="provider">Provider</option><option value="model">Model</option><option value="key">API key</option></select></Field>
          <div className="actions" style={{ alignSelf: "end" }}><Button onClick={() => setNonce((n) => n + 1)}>Refresh</Button></div>
        </div>
      </Panel>
      {bucket === "hour" && hours > 168 ? <Notice tone="warning">Hourly buckets over long ranges produce many rows. Use daily buckets for ranges beyond 7 days.</Notice> : null}
      <DataState state={usage} columns={["Bucket", "Requests", "Tokens", "Cost"]} onRetry={usage.reload} isEmpty={(u) => u.data.length === 0} empty={<Panel><EmptyState title="No usage in this range" description="Send a request through the gateway or the playground, or widen the time range." /></Panel>}>
        {(u) => {
          const byBucket = new Map<string, Bar>();
          for (const r of u.data) {
            const label = bucket === "hour" ? r.bucket.slice(11, 16) : r.bucket.slice(5, 10);
            const bar = byBucket.get(r.bucket) ?? { label, segments: [{ key: "success" as const, label: "success", value: 0 }, { key: "error" as const, label: "error", value: 0 }, { key: "rejected" as const, label: "rejected", value: 0 }] };
            bar.segments[0].value += r.successes; bar.segments[1].value += r.errors; bar.segments[2].value += r.rejected;
            byBucket.set(r.bucket, bar);
          }
          const unpriced = u.data.reduce((s, r) => s + r.unpriced_requests, 0);
          return (
            <>
              <Panel title="Requests over time"><BarChart title="Requests over time" unit="Requests per bucket" range={label} bars={[...byBucket.values()]} /></Panel>
              {unpriced > 0 ? <Notice tone="warning">{formatInt(unpriced)} successful requests had no catalog price and are counted as zero cost.</Notice> : null}
              <Panel title="Details" flush>
                <table>
                  <caption>Costs are estimates in USD. Latency is total gateway time per request.</caption>
                  <thead><tr><th>Bucket (UTC)</th><th>{groupBy === "none" ? "Group" : groupBy}</th><th className="num">Requests</th><th className="num">Success</th><th className="num">Error</th><th className="num">Rejected</th><th className="num">Fallbacks</th><th className="num">Tokens in</th><th className="num">Tokens out</th><th className="num">Est. cost</th><th className="num">Avg latency</th><th className="num">p95 latency</th></tr></thead>
                  <tbody>
                    {u.data.map((r, i) => (
                      <tr key={i}>
                        <td className="mono">{r.bucket.slice(0, bucket === "hour" ? 16 : 10).replace("T", " ")}</td>
                        <td className="mono">{r.dimension ?? "all"}</td>
                        <td className="num">{formatInt(r.requests)}</td><td className="num">{formatInt(r.successes)}</td><td className="num">{formatInt(r.errors)}</td>
                        <td className="num">{formatInt(r.rejected)}</td><td className="num">{formatInt(r.fallbacks)}</td>
                        <td className="num">{formatInt(r.input_tokens)}</td><td className="num">{formatInt(r.output_tokens)}</td>
                        <td className="num">{formatMicros(r.cost_micros)}</td><td className="num">{formatMs(r.avg_latency_ms)}</td><td className="num">{formatMs(r.p95_latency_ms)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </Panel>
            </>
          );
        }}
      </DataState>
    </div>
  );
}
