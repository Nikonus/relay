"""Persistence for benchmark datasets, runs and results (RLS-scoped)."""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from relay.db.engine import Database, storage_guard


class RunAlreadyActiveError(Exception):
    pass


class DatasetInUseError(Exception):
    pass


_RUN_COLS = (
    "id, dataset_id, dataset_name, dataset_version, aliases, repetitions, max_tokens, temperature, "
    "capture_outputs, cost_ceiling_micros, planned_requests, completed_requests, spent_micros, status, "
    "environment, created_by, created_at, finished_at"
)
_RESULT_COLS = (
    "id, run_id, alias, prompt_id, repetition, status, request_id, provider, model, latency_ms, input_tokens, "
    "output_tokens, cost_micros, cost_source, fallback_used, error_code, output, rating, rated_at, created_at"
)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


class BenchmarkStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    # ---- datasets ---------------------------------------------------------------

    async def create_dataset(
        self, ws: str, name: str, prompts: list[dict[str, Any]], actor: str
    ) -> dict[str, Any]:
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"bench/{ws}/{name}"}
                )
                version = (
                    await conn.execute(
                        text(
                            "SELECT coalesce(max(version), 0) + 1 FROM benchmark_datasets WHERE workspace_id = :w AND name = :n"
                        ),
                        {"w": ws, "n": name},
                    )
                ).scalar_one()
                row = (
                    (
                        await conn.execute(
                            text(
                                "INSERT INTO benchmark_datasets (id, workspace_id, name, version, prompts, created_by) "
                                "VALUES (:id, :w, :n, :v, CAST(:p AS jsonb), :by) RETURNING id, name, version, created_by, created_at"
                            ),
                            {
                                "id": _new_id("bds"),
                                "w": ws,
                                "n": name,
                                "v": version,
                                "p": json.dumps(prompts),
                                "by": actor,
                            },
                        )
                    )
                    .mappings()
                    .one()
                )
        return {**dict(row), "prompt_count": len(prompts)}

    async def list_datasets(self, ws: str) -> list[dict[str, Any]]:
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                rows = (
                    (
                        await conn.execute(
                            text(
                                "SELECT id, name, version, jsonb_array_length(prompts) AS prompt_count, created_by, created_at "
                                "FROM benchmark_datasets WHERE workspace_id = :w ORDER BY name, version DESC"
                            ),
                            {"w": ws},
                        )
                    )
                    .mappings()
                    .all()
                )
        return [dict(r) for r in rows]

    async def get_dataset(self, ws: str, dataset_id: str) -> dict[str, Any] | None:
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                row = (
                    (
                        await conn.execute(
                            text(
                                "SELECT id, name, version, prompts, created_by, created_at FROM benchmark_datasets "
                                "WHERE workspace_id = :w AND id = :i"
                            ),
                            {"w": ws, "i": dataset_id},
                        )
                    )
                    .mappings()
                    .first()
                )
        return dict(row) if row else None

    async def delete_dataset(self, ws: str, dataset_id: str) -> bool:
        try:
            with storage_guard():
                async with self._db.tenant(ws) as conn:
                    result = await conn.execute(
                        text(
                            "DELETE FROM benchmark_datasets WHERE workspace_id = :w AND id = :i RETURNING id"
                        ),
                        {"w": ws, "i": dataset_id},
                    )
                    return result.first() is not None
        except IntegrityError:
            raise DatasetInUseError from None

    # ---- runs -------------------------------------------------------------------

    async def create_run(
        self, ws: str, dataset: dict[str, Any], params: dict[str, Any], actor: str
    ) -> dict[str, Any]:
        try:
            with storage_guard():
                async with self._db.tenant(ws) as conn:
                    row = (
                        (
                            await conn.execute(
                                text(
                                    "INSERT INTO benchmark_runs (id, workspace_id, dataset_id, dataset_name, dataset_version, aliases, "
                                    "repetitions, max_tokens, temperature, capture_outputs, cost_ceiling_micros, planned_requests, "
                                    "environment, created_by) VALUES (:id, :w, :d, :dn, :dv, :al, :rep, :mt, :temp, :cap, :ceil, :plan, "
                                    f"CAST(:env AS jsonb), :by) RETURNING {_RUN_COLS}"
                                ),
                                {
                                    "id": _new_id("bnr"),
                                    "w": ws,
                                    "d": dataset["id"],
                                    "dn": dataset["name"],
                                    "dv": dataset["version"],
                                    "al": params["aliases"],
                                    "rep": params["repetitions"],
                                    "mt": params["max_tokens"],
                                    "temp": params["temperature"],
                                    "cap": params["capture_outputs"],
                                    "ceil": params["cost_ceiling_micros"],
                                    "plan": params["planned_requests"],
                                    "env": json.dumps(params["environment"]),
                                    "by": actor,
                                },
                            )
                        )
                        .mappings()
                        .one()
                    )
        except IntegrityError:
            raise RunAlreadyActiveError from None
        return dict(row)

    async def get_run(self, ws: str, run_id: str) -> dict[str, Any] | None:
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                row = (
                    (
                        await conn.execute(
                            text(
                                f"SELECT {_RUN_COLS} FROM benchmark_runs WHERE workspace_id = :w AND id = :i"
                            ),
                            {"w": ws, "i": run_id},
                        )
                    )
                    .mappings()
                    .first()
                )
        return dict(row) if row else None

    async def list_runs(self, ws: str) -> list[dict[str, Any]]:
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                rows = (
                    (
                        await conn.execute(
                            text(
                                f"SELECT {_RUN_COLS} FROM benchmark_runs WHERE workspace_id = :w ORDER BY created_at DESC LIMIT 100"
                            ),
                            {"w": ws},
                        )
                    )
                    .mappings()
                    .all()
                )
        return [dict(r) for r in rows]

    async def update_progress(self, ws: str, run_id: str, completed: int, spent: int) -> None:
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                await conn.execute(
                    text(
                        "UPDATE benchmark_runs SET completed_requests = :c, spent_micros = :s "
                        "WHERE workspace_id = :w AND id = :i AND status = 'running'"
                    ),
                    {"c": completed, "s": spent, "w": ws, "i": run_id},
                )

    async def finish_run(
        self, ws: str, run_id: str, status: str, only_if_running: bool = True
    ) -> None:
        guard = " AND status = 'running'" if only_if_running else ""
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                await conn.execute(
                    text(
                        f"UPDATE benchmark_runs SET status = :s, finished_at = :t WHERE workspace_id = :w AND id = :i{guard}"
                    ),
                    {"s": status, "t": datetime.now(UTC), "w": ws, "i": run_id},
                )

    async def request_cancel(self, ws: str, run_id: str) -> bool:
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                row = (
                    await conn.execute(
                        text(
                            "UPDATE benchmark_runs SET status = 'cancelled', finished_at = :t "
                            "WHERE workspace_id = :w AND id = :i AND status = 'running' RETURNING id"
                        ),
                        {"t": datetime.now(UTC), "w": ws, "i": run_id},
                    )
                ).first()
        return row is not None

    async def is_running(self, ws: str, run_id: str) -> bool:
        run = await self.get_run(ws, run_id)
        return run is not None and run["status"] == "running"

    async def delete_run(self, ws: str, run_id: str) -> bool:
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                result = await conn.execute(
                    text(
                        "DELETE FROM benchmark_runs WHERE workspace_id = :w AND id = :i AND status <> 'running' RETURNING id"
                    ),
                    {"w": ws, "i": run_id},
                )
                return result.first() is not None

    # ---- results ----------------------------------------------------------------

    async def add_result(self, ws: str, run_id: str, r: dict[str, Any]) -> None:
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                await conn.execute(
                    text(
                        "INSERT INTO benchmark_results (id, run_id, workspace_id, alias, prompt_id, repetition, status, request_id, "
                        "provider, model, latency_ms, input_tokens, output_tokens, cost_micros, cost_source, fallback_used, "
                        "error_code, output) VALUES (:id, :run, :w, :alias, :pid, :rep, :status, :req, :prov, :model, :lat, :tin, "
                        ":tout, :cost, :src, :fb, :err, :out)"
                    ),
                    {
                        "id": _new_id("bnx"),
                        "run": run_id,
                        "w": ws,
                        "alias": r["alias"],
                        "pid": r["prompt_id"],
                        "rep": r["repetition"],
                        "status": r["status"],
                        "req": r.get("request_id"),
                        "prov": r.get("provider"),
                        "model": r.get("model"),
                        "lat": r.get("latency_ms", 0.0),
                        "tin": r.get("input_tokens", 0),
                        "tout": r.get("output_tokens", 0),
                        "cost": r.get("cost_micros", 0),
                        "src": r.get("cost_source", "estimate"),
                        "fb": r.get("fallback_used", False),
                        "err": r.get("error_code"),
                        "out": r.get("output"),
                    },
                )

    async def results(
        self, ws: str, run_id: str, alias: str | None = None, prompt_id: str | None = None
    ) -> list[dict[str, Any]]:
        clauses = ["workspace_id = :w", "run_id = :r"]
        params: dict[str, Any] = {"w": ws, "r": run_id}
        if alias:
            clauses.append("alias = :a")
            params["a"] = alias
        if prompt_id:
            clauses.append("prompt_id = :p")
            params["p"] = prompt_id
        sql = f"SELECT {_RESULT_COLS} FROM benchmark_results WHERE {' AND '.join(clauses)} ORDER BY prompt_id, repetition, alias LIMIT 1000"
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                rows = (await conn.execute(text(sql), params)).mappings().all()
        return [dict(r) for r in rows]

    async def rate(self, ws: str, run_id: str, result_id: str, rating: int, user_id: str) -> bool:
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                row = (
                    await conn.execute(
                        text(
                            "UPDATE benchmark_results SET rating = :r, rated_by = :u, rated_at = :t "
                            "WHERE workspace_id = :w AND run_id = :run AND id = :i AND output IS NOT NULL RETURNING id"
                        ),
                        {
                            "r": rating,
                            "u": user_id,
                            "t": datetime.now(UTC),
                            "w": ws,
                            "run": run_id,
                            "i": result_id,
                        },
                    )
                ).first()
        return row is not None

    async def aggregates(self, ws: str, run_id: str) -> list[dict[str, Any]]:
        sql = """
            SELECT alias,
                   count(*) AS requests,
                   count(*) FILTER (WHERE status = 'success') AS successes,
                   count(*) FILTER (WHERE status = 'error') AS errors,
                   count(*) FILTER (WHERE fallback_used) AS fallbacks,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 'success') AS latency_p50,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 'success') AS latency_p95,
                   avg(input_tokens) FILTER (WHERE status = 'success') AS avg_input_tokens,
                   avg(output_tokens) FILTER (WHERE status = 'success') AS avg_output_tokens,
                   coalesce(sum(cost_micros), 0) AS cost_micros,
                   count(*) FILTER (WHERE status = 'success' AND cost_source = 'unpriced') AS unpriced_requests,
                   count(rating) AS rated,
                   avg(rating) AS avg_rating,
                   array_agg(DISTINCT error_code) FILTER (WHERE error_code IS NOT NULL) AS error_codes
            FROM benchmark_results WHERE workspace_id = :w AND run_id = :r GROUP BY alias ORDER BY alias"""
        with storage_guard():
            async with self._db.tenant(ws) as conn:
                rows = (await conn.execute(text(sql), {"w": ws, "r": run_id})).mappings().all()

        def f(v: Any, nd: int = 2) -> float | None:
            return round(float(v), nd) if v is not None else None

        return [
            {
                "alias": r["alias"],
                "requests": int(r["requests"]),
                "successes": int(r["successes"]),
                "errors": int(r["errors"]),
                "fallbacks": int(r["fallbacks"]),
                "latency_p50_ms": f(r["latency_p50"], 1),
                "latency_p95_ms": f(r["latency_p95"], 1),
                "avg_input_tokens": f(r["avg_input_tokens"], 1),
                "avg_output_tokens": f(r["avg_output_tokens"], 1),
                "cost_micros": int(r["cost_micros"]),
                "unpriced_requests": int(r["unpriced_requests"]),
                "rated": int(r["rated"]),
                "avg_rating": f(r["avg_rating"]),
                "error_codes": sorted(r["error_codes"] or []),
            }
            for r in rows
        ]
