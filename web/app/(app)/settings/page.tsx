"use client";

import Link from "next/link";
import { useState } from "react";
import { api } from "@/lib/api";
import { formatDateTime } from "@/lib/format";
import { hasRole, useSession } from "@/lib/session";
import { useApi } from "@/lib/use-api";
import { Badge, Button, DataState, Forbidden, Notice, PageHeader, Panel, useAction } from "@/components/ui";

type Member = { user_id: string; email: string; role: "owner" | "admin" | "viewer"; created_at: string };

function Members() {
  const me = useSession();
  const members = useApi<{ data: Member[] }>("/admin/members");
  const change = useAction();
  const [confirm, setConfirm] = useState<string | null>(null);
  const isOwner = hasRole(me.role, "owner");

  async function setRole(id: string, role: string) {
    await change.run(() => api(`/admin/members/${id}/role`, { method: "PUT", body: { role } }));
    members.reload();
  }
  async function remove(id: string) {
    await change.run(() => api(`/admin/members/${id}`, { method: "DELETE" }));
    setConfirm(null);
    members.reload();
  }

  return (
    <Panel title="Members" flush>
      {change.error ? <div className="panel-body"><Notice tone="danger">{change.error}</Notice></div> : null}
      <DataState state={members} columns={["Email", "Role", "Added"]} onRetry={members.reload}>
        {(m) => (
          <table>
            <caption>{isOwner ? "Owners can change roles and remove members. A workspace always keeps at least one owner." : "Only owners can change roles or remove members."} New members are added by an operator with the CLI.</caption>
            <thead><tr><th>Email</th><th>Role</th><th>Added</th><th>Actions</th></tr></thead>
            <tbody>
              {m.data.map((u) => (
                <tr key={u.user_id}>
                  <td>{u.email}{u.user_id === me.user.id ? <> <Badge tone="info">you</Badge></> : null}</td>
                  <td>
                    {isOwner ? (
                      <select aria-label={`Role for ${u.email}`} value={u.role} disabled={change.pending} onChange={(e) => setRole(u.user_id, e.target.value)} style={{ width: "auto" }}>
                        <option value="owner">owner</option><option value="admin">admin</option><option value="viewer">viewer</option>
                      </select>
                    ) : <Badge>{u.role}</Badge>}
                  </td>
                  <td>{formatDateTime(u.created_at)}</td>
                  <td>
                    {isOwner ? (
                      confirm === u.user_id ? (
                        <span className="actions"><Button small variant="danger" disabled={change.pending} onClick={() => remove(u.user_id)}>Confirm remove</Button><Button small onClick={() => setConfirm(null)}>Cancel</Button></span>
                      ) : <Button small variant="danger" onClick={() => setConfirm(u.user_id)}>Remove</Button>
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </DataState>
    </Panel>
  );
}

export default function SettingsPage() {
  const me = useSession();
  return (
    <div className="stack">
      <PageHeader title="Settings" description="Workspace details, your session and member roles." />
      <Panel title="Workspace">
        <dl className="kv">
          <dt>Name</dt><dd>{me.workspace.name}</dd>
          <dt>ID</dt><dd className="mono">{me.workspace.id}</dd>
          <dt>Data</dt><dd>{me.workspace.is_demo ? "Demo workspace with synthetic usage records" : "Real gateway traffic"}</dd>
        </dl>
      </Panel>
      <Panel title="Your session">
        <dl className="kv">
          <dt>Signed in as</dt><dd>{me.user.email}</dd>
          <dt>Role</dt><dd>{me.role}</dd>
          <dt>Legal</dt><dd><Link href="/terms">Terms of service</Link>, <Link href="/privacy">Privacy notice</Link></dd>
        </dl>
      </Panel>
      {hasRole(me.role, "admin") ? <Members /> : <Panel title="Members"><Forbidden what="the member list" /></Panel>}
    </div>
  );
}
