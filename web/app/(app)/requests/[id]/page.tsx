"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { ApiError } from "@/lib/api";
import { formatDateTime, formatInt, formatMicros, formatMs } from "@/lib/format";
import { useApi } from "@/lib/use-api";
import { Badge, DataState, EmptyState, PageHeader, Panel, statusTone } from "@/components/ui";

type Attempt = { provider: string; model: string; retry_index: number; status: string; error_class: string | null; latency_ms: number; backoff_s: number };
type Detail = {
  request_id: string; created_at: string; key_id: string; alias: string; status: string; provider: string | null; model: string | null;
  error_code: string | null; input_tokens: number; output_tokens: number; cost_micros: number; cost_source: string; fallback_used: boolean;
  latency_ms: number; attempts: Attempt[]; routing_policy_version: number | null; pricing_entry_id: string | null; usage_source?: string;
};

export default function RequestDetailPage() {
  const { id } = useParams<{ id: string }>();
  const detail = useApi<Detail>(`/admin/requests/${encodeURIComponent(id)}`);
  return (
    <div className="stack">
      <PageHeader title="Request detail" description="Redacted metadata only. The prompt and the response are not stored." actions={<Link href="/requests">Back to requests</Link>} />
      {detail.status === "error" && detail.error instanceof ApiError && detail.error.status === 404 ? (
        <Panel><EmptyState title="Request not found" description="It may belong to another workspace or the ID is wrong." /></Panel>
      ) : (
        <DataState state={detail} skeleton="lines" onRetry={detail.reload}>
          {(d) => {
            const provider = d.attempts.reduce((s, a) => s + a.latency_ms, 0);
            return (
              <>
                <Panel title={d.request_id}>
                  <dl className="kv">
                    <dt>Status</dt><dd><Badge tone={statusTone(d.status)}>{d.status}</Badge> {d.error_code ? <span className="mono">{d.error_code}</span> : null}</dd>
                    <dt>Time</dt><dd>{formatDateTime(d.created_at)}</dd>
                    <dt>Alias</dt><dd className="mono">{d.alias}{d.routing_policy_version ? ` (policy v${d.routing_policy_version})` : " (built-in demo)"}</dd>
                    <dt>Served by</dt><dd>{d.provider ?? "no provider"} {d.model ? <span className="mono">{d.model}</span> : null}</dd>
                    <dt>Fallback</dt><dd>{d.fallback_used ? "Yes, a later route served this request" : "No"}</dd>
                    <dt>API key</dt><dd className="mono">{d.key_id}</dd>
                    <dt>Tokens</dt><dd>{formatInt(d.input_tokens)} in, {formatInt(d.output_tokens)} out{d.usage_source === "estimated" ? " (estimated: the provider did not report usage for this stream)" : ""}</dd>
                    <dt>Estimated cost</dt><dd>{d.cost_source === "unpriced" ? "Unpriced (no catalog price)" : `${formatMicros(d.cost_micros)} (estimate${d.pricing_entry_id ? `, price ${d.pricing_entry_id}` : ""})`}</dd>
                    <dt>Total time</dt><dd>{formatMs(d.latency_ms)} (provider {formatMs(provider)}, gateway overhead {formatMs(Math.max(0, d.latency_ms - provider))})</dd>
                  </dl>
                </Panel>
                <Panel title="Attempts" flush>
                  {d.attempts.length === 0 ? (
                    <EmptyState title="No provider attempts" description="The request was stopped before any provider call." />
                  ) : (
                    <table>
                      <thead><tr><th>#</th><th>Provider</th><th>Model</th><th>Retry</th><th>Outcome</th><th className="num">Time</th><th className="num">Backoff</th></tr></thead>
                      <tbody>
                        {d.attempts.map((a, i) => (
                          <tr key={i}>
                            <td>{i + 1}</td><td className="mono">{a.provider}</td><td className="mono">{a.model}</td><td>{a.retry_index}</td>
                            <td><Badge tone={statusTone(a.status)}>{a.status.replaceAll("_", " ")}</Badge> {a.error_class ? <span className="mono">{a.error_class}</span> : null}</td>
                            <td className="num">{formatMs(a.latency_ms)}</td><td className="num">{a.backoff_s ? `${a.backoff_s}s` : "none"}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </Panel>
              </>
            );
          }}
        </DataState>
      )}
    </div>
  );
}
