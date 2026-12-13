"use client";

import { formatDateTime } from "@/lib/format";
import { useApi } from "@/lib/use-api";
import { Badge, DataState, EmptyState, PageHeader, Panel, RequireRole, Forbidden, statusTone } from "@/components/ui";

type Event = { id: string; actor_id: string | null; action: string; target: string | null; outcome: string; correlation_id: string | null; created_at: string };

function AuditTable() {
  const audit = useApi<{ data: Event[] }>("/admin/audit?limit=200");
  return (
    <Panel flush>
      <DataState state={audit} columns={["Time", "Action", "Target", "Outcome", "Actor"]} onRetry={audit.reload} isEmpty={(a) => a.data.length === 0} empty={<EmptyState title="No audit events yet" description="Sign-ins and configuration changes are recorded here." />}>
        {(a) => (
          <table>
            <caption>Most recent 200 events for this workspace. Events cannot be edited or deleted by the application.</caption>
            <thead><tr><th>Time (UTC)</th><th>Action</th><th>Target</th><th>Outcome</th><th>Actor</th><th>Correlation ID</th></tr></thead>
            <tbody>
              {a.data.map((e) => (
                <tr key={e.id}>
                  <td>{formatDateTime(e.created_at)}</td><td className="mono">{e.action}</td><td className="mono">{e.target ?? "none"}</td>
                  <td><Badge tone={statusTone(e.outcome)}>{e.outcome}</Badge></td><td className="mono">{e.actor_id ?? "system"}</td><td className="mono">{e.correlation_id ?? "none"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </DataState>
    </Panel>
  );
}

export default function AuditPage() {
  return (
    <div className="stack">
      <PageHeader title="Audit log" description="Who changed what, and whether it succeeded. Passwords, keys and prompts are never recorded." />
      <RequireRole minimum="admin" fallback={<Panel><Forbidden what="the audit log" /></Panel>}>
        <AuditTable />
      </RequireRole>
    </div>
  );
}
