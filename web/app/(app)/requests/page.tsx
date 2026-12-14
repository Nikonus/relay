"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import { formatDateTime, formatInt, formatMicros, formatMs } from "@/lib/format";
import { Badge, Button, EmptyState, ErrorState, Field, PageHeader, Panel, TableSkeleton, statusTone } from "@/components/ui";

type Req = {
  request_id: string; created_at: string; key_id: string; alias: string; status: string; provider: string | null;
  model: string | null; error_code: string | null; input_tokens: number; output_tokens: number; cost_micros: number;
  cost_source: string; fallback_used: boolean; latency_ms: number; routing_policy_version: number | null;
};
type Page = { data: Req[]; next_cursor: string | null };
const COLUMNS = ["Time", "Request", "Status", "Alias", "Provider", "Tokens", "Latency", "Cost"];

export default function RequestsPage() {
  const [filters, setFilters] = useState({ status: "", provider: "", alias: "", key_id: "" });
  const [applied, setApplied] = useState(filters);
  const [rows, setRows] = useState<Req[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "error">("loading");
  const [more, setMore] = useState(false);
  const [moreError, setMoreError] = useState<unknown>(null);
  const [error, setError] = useState<unknown>(null);

  const load = useCallback(async (f: typeof filters, after: string | null) => {
    const q = new URLSearchParams({ limit: "25" });
    for (const [k, v] of Object.entries(f)) if (v) q.set(k, v);
    if (after) q.set("cursor", after);
    return api<Page>(`/admin/requests?${q.toString()}`);
  }, []);

  useEffect(() => {
    let cancelled = false;
    setState("loading");
    load(applied, null)
      .then((p) => {
        if (cancelled) return;
        setRows(p.data);
        setCursor(p.next_cursor);
        setState("ready");
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        setError(e);
        setState("error");
      });
    return () => {
      cancelled = true;
    };
  }, [applied, load]);

  async function loadMore() {
    if (!cursor) return;
    setMore(true);
    try {
      const p = await load(applied, cursor);
      setRows((r) => {
        const existing = new Set(r.map((item) => item.request_id));
        return [...r, ...p.data.filter((item) => !existing.has(item.request_id))];
      });
      setCursor(p.next_cursor);
      setMoreError(null);
    } catch (e) {
      setMoreError(e);
    } finally {
      setMore(false);
    }
  }

  return (
    <div className="stack">
      <PageHeader title="Requests" description="Redacted request metadata. Prompts and completions are never stored or shown." />
      <form className="panel" aria-label="Filter requests" onSubmit={(e) => { e.preventDefault(); setApplied(filters); }}>
        <div className="panel-body stack-sm">
          <div className="form-grid">
            <Field label="Status" htmlFor="f-status">
              <select id="f-status" value={filters.status} onChange={(e) => setFilters({ ...filters, status: e.target.value })}>
                <option value="">Any</option><option value="success">Success</option><option value="error">Error</option><option value="rejected">Rejected</option>
              </select>
            </Field>
            <Field label="Provider" htmlFor="f-prov"><input id="f-prov" type="text" value={filters.provider} onChange={(e) => setFilters({ ...filters, provider: e.target.value })} placeholder="groq" /></Field>
            <Field label="Model alias" htmlFor="f-alias"><input id="f-alias" type="text" value={filters.alias} onChange={(e) => setFilters({ ...filters, alias: e.target.value })} /></Field>
            <Field label="API key id" htmlFor="f-key"><input id="f-key" type="text" value={filters.key_id} onChange={(e) => setFilters({ ...filters, key_id: e.target.value })} /></Field>
          </div>
          <div className="actions">
            <Button type="submit" variant="primary">Apply filters</Button>
            <Button onClick={() => { const cleared = { status: "", provider: "", alias: "", key_id: "" }; setFilters(cleared); setApplied(cleared); }}>Clear</Button>
          </div>
        </div>
      </form>
      <Panel flush>
        {state === "loading" ? <TableSkeleton columns={COLUMNS} /> : null}
        {state === "error" ? <ErrorState error={error} onRetry={() => setApplied({ ...applied })} /> : null}
        {state === "ready" && rows.length === 0 ? <EmptyState title="No requests match" description="Send a request through the gateway or the playground, or clear the filters." /> : null}
        {state === "ready" && rows.length > 0 ? (
          <>
            <table>
              <thead><tr><th>Time (UTC)</th><th>Request</th><th>Status</th><th>Alias</th><th>Provider / model</th><th className="num">Tokens</th><th className="num">Latency</th><th className="num">Est. cost</th></tr></thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.request_id}>
                    <td>{formatDateTime(r.created_at)}</td>
                    <td><Link href={`/requests/${r.request_id}`} className="mono">{r.request_id}</Link></td>
                    <td>
                      <Badge tone={statusTone(r.status)}>{r.status}</Badge>
                      {r.error_code ? <div className="hint mono">{r.error_code}</div> : null}
                      {r.fallback_used ? <div><Badge tone="warning">fallback</Badge></div> : null}
                    </td>
                    <td className="mono">{r.alias}{r.routing_policy_version ? ` v${r.routing_policy_version}` : ""}</td>
                    <td>{r.provider ?? "none"}{r.model ? <div className="hint mono">{r.model}</div> : null}</td>
                    <td className="num">{formatInt(r.input_tokens + r.output_tokens)}</td>
                    <td className="num">{formatMs(r.latency_ms)}</td>
                    <td className="num">{r.cost_source === "unpriced" ? "unpriced" : formatMicros(r.cost_micros)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <div className="panel-body stack-sm">
              {moreError ? <ErrorState error={moreError} onRetry={loadMore} /> : null}
              <div className="actions">
                {cursor ? <Button onClick={loadMore} disabled={more}>{more ? "Loading" : "Load more"}</Button> : <span className="hint">End of results. Showing {rows.length}.</span>}
                {cursor ? <span className="hint">Showing {rows.length} request(s).</span> : null}
              </div>
            </div>
          </>
        ) : null}
      </Panel>
    </div>
  );
}
