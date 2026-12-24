"""SQL access for the admin API. Every query runs under RLS context; filters are bound."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from relay.db.engine import Database, storage_guard

GROUP_COLUMNS = {"none": None, "provider": "provider", "model": "model", "key": "key_id"}


@dataclass(frozen=True, slots=True)
class UserRow:
    id: str
    email: str
    password_hash: str
    status: str


@dataclass(frozen=True, slots=True)
class SessionRow:
    user_id: str
    workspace_id: str
    csrf_hash: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class AuditEvent:
    action: str
    outcome: str
    workspace_id: str | None = None
    actor_id: str | None = None
    target: str | None = None
    correlation_id: str | None = None


def encode_cursor(created_at: datetime, request_id: str) -> str:
    raw = json.dumps({"t": created_at.isoformat(), "r": request_id}).encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_cursor(cursor: str) -> tuple[datetime, str] | None:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return datetime.fromisoformat(data["t"]), str(data["r"])
    except (ValueError, KeyError, TypeError):
        return None


_REQUEST_COLUMNS = (
    "request_id, created_at, key_id, alias, status, provider, model, error_code, input_tokens, "
    "output_tokens, cost_micros, cost_source, fallback_used, latency_ms, attempts, routing_policy_version, pricing_entry_id, usage_source"
)


class AdminStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def register_workspace_user(
        self, user_id: str, email: str, password_hash: str, workspace_id: str, workspace_name: str
    ) -> None:
        """Atomically create a user, private workspace, and its first owner membership."""
        with storage_guard():
            async with self._db.scoped(login_email=email) as conn:
                await conn.execute(
                    text("SELECT relay_register_workspace(:u, :e, :p, :w, :n)"),
                    {
                        "u": user_id,
                        "e": email.strip().lower(),
                        "p": password_hash,
                        "w": workspace_id,
                        "n": workspace_name,
                    },
                )

    # ---- identity ---------------------------------------------------------

    async def find_user_by_email(self, email: str) -> UserRow | None:
        with storage_guard():
            async with self._db.scoped(login_email=email) as conn:
                row = (
                    await conn.execute(
                        text("SELECT id, email, password_hash, status FROM users WHERE email = :e"),
                        {"e": email},
                    )
                ).first()
        return UserRow(*row) if row else None

    async def find_user_by_google_subject(self, subject: str, email: str) -> UserRow | None:
        with storage_guard():
            async with self._db.scoped(login_email=email) as conn:
                row = (
                    await conn.execute(
                        text(
                            "SELECT u.id, u.email, u.password_hash, u.status "
                            "FROM users u JOIN user_identities i ON i.user_id = u.id "
                            "WHERE i.provider = 'google' AND i.subject = :s"
                        ),
                        {"s": subject},
                    )
                ).first()
        return UserRow(*row) if row else None

    async def link_google_identity(self, user_id: str, subject: str, email: str) -> None:
        with storage_guard():
            async with self._db.scoped(login_email=email) as conn:
                await conn.execute(
                    text(
                        "INSERT INTO user_identities (provider, subject, user_id) "
                        "VALUES ('google', :s, :u) ON CONFLICT (provider, subject) DO NOTHING"
                    ),
                    {"s": subject, "u": user_id},
                )
                row = (
                    await conn.execute(
                        text(
                            "SELECT user_id FROM user_identities "
                            "WHERE provider = 'google' AND subject = :s"
                        ),
                        {"s": subject},
                    )
                ).first()
                if row is None or row[0] != user_id:
                    raise IntegrityError(
                        "Google identity is already linked", {}, Exception("identity conflict")
                    )

    async def get_user(self, user_id: str) -> UserRow | None:
        with storage_guard():
            async with self._db.scoped(user_id=user_id) as conn:
                row = (
                    await conn.execute(
                        text("SELECT id, email, password_hash, status FROM users WHERE id = :u"),
                        {"u": user_id},
                    )
                ).first()
        return UserRow(*row) if row else None

    async def memberships(self, user_id: str) -> list[tuple[str, str]]:
        with storage_guard():
            async with self._db.scoped(user_id=user_id) as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT workspace_id, role FROM workspace_members "
                            "WHERE user_id = :u ORDER BY created_at, workspace_id"
                        ),
                        {"u": user_id},
                    )
                ).all()
        return [(r[0], r[1]) for r in rows]

    async def role_in_workspace(self, workspace_id: str, user_id: str) -> str | None:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                row = (
                    await conn.execute(
                        text(
                            "SELECT role FROM workspace_members "
                            "WHERE workspace_id = :w AND user_id = :u"
                        ),
                        {"w": workspace_id, "u": user_id},
                    )
                ).first()
        return str(row[0]) if row else None

    # ---- sessions ---------------------------------------------------------

    async def create_session(
        self,
        token_hash: str,
        user_id: str,
        workspace_id: str,
        csrf_hash: str,
        expires_at: datetime,
    ) -> None:
        with storage_guard():
            async with self._db.scoped(user_id=user_id, workspace_id=workspace_id) as conn:
                await conn.execute(
                    text(
                        "INSERT INTO sessions (token_hash, user_id, workspace_id, csrf_hash, expires_at) "
                        "VALUES (:t, :u, :w, :c, :e)"
                    ),
                    {
                        "t": token_hash,
                        "u": user_id,
                        "w": workspace_id,
                        "c": csrf_hash,
                        "e": expires_at,
                    },
                )

    async def get_session(self, token_hash: str) -> SessionRow | None:
        with storage_guard():
            async with self._db.scoped(session_hash=token_hash) as conn:
                row = (
                    await conn.execute(
                        text(
                            "SELECT user_id, workspace_id, csrf_hash, expires_at FROM sessions "
                            "WHERE token_hash = :t"
                        ),
                        {"t": token_hash},
                    )
                ).first()
        return SessionRow(*row) if row else None

    async def delete_session(self, token_hash: str) -> None:
        with storage_guard():
            async with self._db.scoped(session_hash=token_hash) as conn:
                await conn.execute(
                    text("DELETE FROM sessions WHERE token_hash = :t"), {"t": token_hash}
                )

    # ---- audit ------------------------------------------------------------

    async def audit(self, event: AuditEvent) -> None:
        import secrets

        params = {
            "id": f"aud_{secrets.token_hex(10)}",
            "ws": event.workspace_id,
            "actor": event.actor_id,
            "action": event.action,
            "target": event.target,
            "outcome": event.outcome,
            "corr": event.correlation_id,
        }
        sql = text(
            "INSERT INTO audit_events (id, workspace_id, actor_id, action, target, outcome, correlation_id) "
            "VALUES (:id, :ws, :actor, :action, :target, :outcome, :corr)"
        )
        with storage_guard():
            if event.workspace_id is None:
                # auth.* events before a workspace is known: RLS permits only NULL-workspace inserts
                async with self._db.scoped(login_email="-") as conn:
                    await conn.execute(sql, params)
            else:
                async with self._db.tenant(event.workspace_id) as conn:
                    await conn.execute(sql, params)

    async def audit_events(self, workspace_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                rows = (
                    (
                        await conn.execute(
                            text(
                                "SELECT id, actor_id, action, target, outcome, correlation_id, created_at "
                                "FROM audit_events WHERE workspace_id = :w "
                                "ORDER BY created_at DESC, id DESC LIMIT :n"
                            ),
                            {"w": workspace_id, "n": min(max(limit, 1), 500)},
                        )
                    )
                    .mappings()
                    .all()
                )
        return [dict(r) for r in rows]

    # ---- idempotency ------------------------------------------------------

    async def get_idempotent_key(self, workspace_id: str, idem_key: str) -> str | None:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                row = (
                    await conn.execute(
                        text(
                            "SELECT api_key_id FROM idempotency_keys "
                            "WHERE workspace_id = :w AND idem_key = :k"
                        ),
                        {"w": workspace_id, "k": idem_key},
                    )
                ).first()
        return str(row[0]) if row else None

    async def put_idempotent_key(self, workspace_id: str, idem_key: str, api_key_id: str) -> bool:
        """False if another request already claimed this idempotency key."""
        try:
            with storage_guard():
                async with self._db.tenant(workspace_id) as conn:
                    await conn.execute(
                        text(
                            "INSERT INTO idempotency_keys (workspace_id, idem_key, api_key_id) "
                            "VALUES (:w, :k, :a)"
                        ),
                        {"w": workspace_id, "k": idem_key, "a": api_key_id},
                    )
        except IntegrityError:
            return False
        return True

    # ---- usage & requests -------------------------------------------------

    async def usage_summary(
        self, workspace_id: str, start: datetime, end: datetime, bucket: str, group_by: str
    ) -> list[dict[str, Any]]:
        column = GROUP_COLUMNS[group_by]  # allow-listed identifier, never user text
        dim_select = f", {column} AS dimension" if column else ", NULL::text AS dimension"
        dim_group = f", {column}" if column else ""
        sql = f"""
            SELECT date_trunc(:bucket, created_at) AS bucket{dim_select},
                   count(*) AS requests,
                   count(*) FILTER (WHERE status = 'success') AS successes,
                   count(*) FILTER (WHERE status = 'error') AS errors,
                   count(*) FILTER (WHERE status = 'rejected') AS rejected,
                   count(*) FILTER (WHERE fallback_used) AS fallbacks,
                   count(*) FILTER (WHERE cost_source = 'unpriced') AS unpriced_requests,
                   coalesce(sum(input_tokens), 0) AS input_tokens,
                   coalesce(sum(output_tokens), 0) AS output_tokens,
                   coalesce(sum(cost_micros), 0) AS cost_micros,
                   avg(latency_ms) AS avg_latency_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_latency_ms
            FROM usage_records
            WHERE workspace_id = :w AND created_at >= :s AND created_at < :e
            GROUP BY 1{dim_group}
            ORDER BY 1{dim_group}"""
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                rows = (
                    (
                        await conn.execute(
                            text(sql), {"bucket": bucket, "w": workspace_id, "s": start, "e": end}
                        )
                    )
                    .mappings()
                    .all()
                )
        out = []
        for r in rows:
            d = dict(r)
            for k in ("input_tokens", "output_tokens", "cost_micros"):
                d[k] = int(d[k])
            for k in ("avg_latency_ms", "p95_latency_ms"):
                d[k] = round(float(d[k]), 3) if d[k] is not None else None
            out.append(d)
        return out

    async def list_requests(
        self,
        workspace_id: str,
        *,
        limit: int,
        cursor: tuple[datetime, str] | None,
        status: str | None,
        provider: str | None,
        alias: str | None,
        key_id: str | None,
        start: datetime | None,
        end: datetime | None,
    ) -> tuple[list[dict[str, Any]], tuple[datetime, str] | None]:
        clauses = ["workspace_id = :w"]
        params: dict[str, Any] = {"w": workspace_id, "n": limit + 1}
        if cursor:
            clauses.append("(created_at, request_id) < (:ct, :cr)")
            params.update(ct=cursor[0], cr=cursor[1])
        for name, value in (
            ("status", status),
            ("provider", provider),
            ("alias", alias),
            ("key_id", key_id),
        ):
            if value is not None:
                clauses.append(f"{name} = :{name}")  # name comes from the fixed tuple above
                params[name] = value
        if start:
            clauses.append("created_at >= :s")
            params["s"] = start
        if end:
            clauses.append("created_at < :e")
            params["e"] = end
        sql = (
            f"SELECT {_REQUEST_COLUMNS} FROM usage_records WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC, request_id DESC LIMIT :n"
        )
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                rows = [dict(r) for r in (await conn.execute(text(sql), params)).mappings().all()]
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = (last["created_at"], last["request_id"])
        return rows, next_cursor

    async def get_request(self, workspace_id: str, request_id: str) -> dict[str, Any] | None:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                row = (
                    (
                        await conn.execute(
                            text(
                                f"SELECT {_REQUEST_COLUMNS} FROM usage_records "
                                "WHERE workspace_id = :w AND request_id = :r"
                            ),
                            {"w": workspace_id, "r": request_id},
                        )
                    )
                    .mappings()
                    .first()
                )
        return dict(row) if row else None

    # ---- overview ---------------------------------------------------------------

    async def overview(self, workspace_id: str, start: datetime, end: datetime) -> dict[str, Any]:
        base = """
            WITH base AS (
              SELECT status, error_code, fallback_used, cost_source, input_tokens, output_tokens,
                     cost_micros, latency_ms,
                     greatest(0, latency_ms - coalesce((
                       SELECT sum((a->>'latency_ms')::double precision)
                       FROM jsonb_array_elements(attempts) AS a), 0)) AS overhead_ms
              FROM usage_records
              WHERE workspace_id = :w AND created_at >= :s AND created_at < :e)"""
        params = {"w": workspace_id, "s": start, "e": end}
        totals_sql = (
            base
            + """
            SELECT count(*) AS requests,
                   count(*) FILTER (WHERE status = 'success') AS successes,
                   count(*) FILTER (WHERE status = 'error') AS errors,
                   count(*) FILTER (WHERE status = 'rejected') AS rejected,
                   count(*) FILTER (WHERE fallback_used) AS fallbacks,
                   count(*) FILTER (WHERE cost_source = 'unpriced') AS unpriced_requests,
                   coalesce(sum(input_tokens), 0) AS input_tokens,
                   coalesce(sum(output_tokens), 0) AS output_tokens,
                   coalesce(sum(cost_micros), 0) AS cost_micros,
                   avg(latency_ms) AS lat_avg,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS lat_p50,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS lat_p95,
                   percentile_cont(0.99) WITHIN GROUP (ORDER BY latency_ms) AS lat_p99,
                   avg(overhead_ms) AS oh_avg,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY overhead_ms) AS oh_p95
            FROM base"""
        )
        codes_sql = """
            SELECT error_code, count(*) AS n FROM usage_records
            WHERE workspace_id = :w AND created_at >= :s AND created_at < :e AND error_code IS NOT NULL
            GROUP BY error_code ORDER BY n DESC, error_code LIMIT 10"""
        attempts_sql = """
            SELECT a->>'error_class' AS cls, count(*) AS n
            FROM usage_records u, jsonb_array_elements(u.attempts) AS a
            WHERE u.workspace_id = :w AND u.created_at >= :s AND u.created_at < :e
              AND a->>'status' = 'error' GROUP BY 1 ORDER BY n DESC"""
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                t = (await conn.execute(text(totals_sql), params)).mappings().one()
                codes = (await conn.execute(text(codes_sql), params)).all()
                cls = (await conn.execute(text(attempts_sql), params)).all()

        def f(v: Any) -> float | None:
            return round(float(v), 3) if v is not None else None

        n = int(t["requests"])

        def rate(x: Any) -> float | None:
            return round(int(x) / n, 4) if n else None

        return {
            "totals": {
                "requests": n,
                "successes": int(t["successes"]),
                "errors": int(t["errors"]),
                "rejected": int(t["rejected"]),
                "success_rate": rate(t["successes"]),
                "error_rate": rate(t["errors"]),
                "fallbacks": int(t["fallbacks"]),
                "fallback_rate": rate(t["fallbacks"]),
                "unpriced_requests": int(t["unpriced_requests"]),
                "input_tokens": int(t["input_tokens"]),
                "output_tokens": int(t["output_tokens"]),
                "cost_micros": int(t["cost_micros"]),
            },
            "latency_ms": {
                "avg": f(t["lat_avg"]),
                "p50": f(t["lat_p50"]),
                "p95": f(t["lat_p95"]),
                "p99": f(t["lat_p99"]),
            },
            "gateway_overhead_ms": {"avg": f(t["oh_avg"]), "p95": f(t["oh_p95"])},
            "errors_by_code": [{"code": r[0], "count": int(r[1])} for r in codes],
            "attempt_failures_by_class": {r[0]: int(r[1]) for r in cls if r[0]},
        }

    # ---- workspace & members ----------------------------------------------------

    async def workspace_info(self, workspace_id: str) -> dict[str, Any]:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                row = (
                    await conn.execute(
                        text("SELECT id, name, is_demo FROM workspaces WHERE id = :w"),
                        {"w": workspace_id},
                    )
                ).first()
        return (
            {"id": row[0], "name": row[1], "is_demo": bool(row[2])}
            if row
            else {"id": workspace_id, "name": workspace_id, "is_demo": False}
        )

    async def list_members(self, workspace_id: str) -> list[dict[str, Any]]:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT m.user_id, u.email, m.role, m.created_at FROM workspace_members m "
                            "JOIN users u ON u.id = m.user_id WHERE m.workspace_id = :w "
                            "ORDER BY m.created_at, m.user_id"
                        ),
                        {"w": workspace_id},
                    )
                ).all()
        return [{"user_id": r[0], "email": r[1], "role": r[2], "created_at": r[3]} for r in rows]

    async def change_member(self, workspace_id: str, user_id: str, new_role: str | None) -> str:
        """new_role None removes the member. Returns ok | not_found | last_owner."""
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                    {"k": f"members/{workspace_id}"},
                )
                row = (
                    await conn.execute(
                        text(
                            "SELECT role FROM workspace_members WHERE workspace_id = :w AND user_id = :u"
                        ),
                        {"w": workspace_id, "u": user_id},
                    )
                ).first()
                if row is None:
                    return "not_found"
                if row[0] == "owner" and new_role != "owner":
                    owners = (
                        await conn.execute(
                            text(
                                "SELECT count(*) FROM workspace_members WHERE workspace_id = :w AND role = 'owner'"
                            ),
                            {"w": workspace_id},
                        )
                    ).scalar_one()
                    if owners <= 1:
                        return "last_owner"
                if new_role is None:
                    await conn.execute(
                        text(
                            "DELETE FROM workspace_members WHERE workspace_id = :w AND user_id = :u"
                        ),
                        {"w": workspace_id, "u": user_id},
                    )
                else:
                    await conn.execute(
                        text(
                            "UPDATE workspace_members SET role = :r WHERE workspace_id = :w AND user_id = :u"
                        ),
                        {"r": new_role, "w": workspace_id, "u": user_id},
                    )
        return "ok"

    async def rotate_csrf(self, session_hash: str, new_csrf_hash: str) -> None:
        with storage_guard():
            async with self._db.scoped(session_hash=session_hash) as conn:
                await conn.execute(
                    text("UPDATE sessions SET csrf_hash = :c WHERE token_hash = :t"),
                    {"c": new_csrf_hash, "t": session_hash},
                )
