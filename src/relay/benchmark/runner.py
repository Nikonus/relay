"""Runs a benchmark through the same ChatService path as real traffic.

Safety rails: one active run per workspace (database-enforced), a hard cap on planned requests, an explicit
confirmation of that count, a cost ceiling that stops the run, and a cancel flag checked before every call.
Runs execute in-process, so a restart marks them `interrupted` rather than resuming them."""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass
from typing import Any

from relay.auth.keys import SCOPE_CHAT, ApiKeyRecord, ApiKeyService
from relay.benchmark.store import BenchmarkStore
from relay.gateway.chat import ChatService
from relay.policy.engine import PolicyViolation
from relay.policy.models import RateLimitPolicy
from relay.providers.types import CompletionRequest, Message, Role
from relay.routing.models import AliasNotFoundError, RoutingError

logger = logging.getLogger("relay.benchmark")
KEY_NAME = "benchmark"
DEFAULT_CONCURRENCY = 2


@dataclass
class _State:
    done: int = 0
    spent: int = 0
    stop: str = ""


class BenchmarkRunner:
    def __init__(
        self,
        chat: ChatService,
        keys: ApiKeyService,
        store: BenchmarkStore,
        *,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        self._chat = chat
        self._keys = keys
        self._store = store
        self._concurrency = concurrency
        self.active: dict[str, asyncio.Task[None]] = {}

    def is_active(self, run_id: str) -> bool:
        return run_id in self.active

    async def _key(self, workspace_id: str) -> ApiKeyRecord:
        for k in await self._keys.list_keys(workspace_id):
            if k.name == KEY_NAME and k.status.value == "active":
                return k
        created = await self._keys.create_key(
            workspace_id=workspace_id,
            name=KEY_NAME,
            scopes=frozenset({SCOPE_CHAT}),
            rate_limit=RateLimitPolicy(600, 60),
            max_concurrency=self._concurrency + 2,
        )  # plaintext discarded: the key is only used in-process
        return created.record

    def launch(self, run: dict[str, Any], prompts: list[dict[str, Any]], workspace_id: str) -> None:
        task = asyncio.create_task(self._execute(run, prompts, workspace_id))
        self.active[run["id"]] = task
        task.add_done_callback(lambda _t: self.active.pop(run["id"], None))

    async def shutdown(self) -> None:
        for task in list(self.active.values()):
            task.cancel()
        await asyncio.gather(*self.active.values(), return_exceptions=True)

    async def _execute(self, run: dict[str, Any], prompts: list[dict[str, Any]], ws: str) -> None:
        run_id = run["id"]
        final = "completed"
        try:
            key = await self._key(ws)
            jobs = [
                (rep, p, alias)
                for rep in range(1, run["repetitions"] + 1)
                for p in prompts
                for alias in run["aliases"]
            ]
            sem = asyncio.Semaphore(self._concurrency)
            lock = asyncio.Lock()
            state = _State()

            async def one(job: tuple[int, dict[str, Any], str]) -> None:
                rep, p, alias = job
                async with sem:
                    if state.stop:
                        return
                    if state.spent >= run["cost_ceiling_micros"]:
                        state.stop = "stopped_cost"
                        return
                    if not await self._store.is_running(ws, run_id):
                        state.stop = "cancelled"
                        return
                    result = await self._call(key, run, p, alias, rep)
                    async with lock:
                        state.done += 1
                        state.spent += result.get("cost_micros", 0)
                        await self._store.add_result(ws, run_id, result)
                        await self._store.update_progress(ws, run_id, state.done, state.spent)

            await asyncio.gather(*(one(j) for j in jobs))
            final = state.stop or "completed"
        except asyncio.CancelledError:
            final = "interrupted"
            raise
        except Exception:
            logger.error("benchmark_failed run_id=%s", run_id)
            final = "failed"
        finally:
            # a user cancellation already set the final status; only close runs that are still running
            await asyncio.shield(self._store.finish_run(ws, run_id, final))

    async def _call(
        self,
        key: ApiKeyRecord,
        run: dict[str, Any],
        prompt: dict[str, Any],
        alias: str,
        repetition: int,
    ) -> dict[str, Any]:
        messages = (
            [Message(role=Role.SYSTEM, content=prompt["system"])] if prompt.get("system") else []
        ) + [Message(role=Role.USER, content=prompt["prompt"])]
        request = CompletionRequest(
            model=alias,
            messages=messages,
            max_tokens=run["max_tokens"],
            temperature=run["temperature"],
        )
        base = {"alias": alias, "prompt_id": prompt["id"], "repetition": repetition}
        request_id = f"req_{secrets.token_hex(12)}"
        try:
            out = await self._chat.run(key, request, request_id)
        except PolicyViolation as e:
            return {**base, "status": "error", "request_id": request_id, "error_code": e.code}
        except RoutingError as e:
            return {
                **base,
                "status": "error",
                "request_id": request_id,
                "error_code": e.error.error_class.value,
            }
        except AliasNotFoundError:
            return {
                **base,
                "status": "error",
                "request_id": request_id,
                "error_code": "model_not_found",
            }
        except Exception:  # noqa: BLE001 - one bad call must not stop the run
            return {
                **base,
                "status": "error",
                "request_id": request_id,
                "error_code": "internal_error",
            }
        winner = out.result.attempts[-1]
        return {
            **base,
            "status": "success",
            "request_id": request_id,
            "provider": out.response.provider,
            "model": winner.model,
            "latency_ms": out.total_ms,
            "input_tokens": out.response.usage.input_tokens,
            "output_tokens": out.response.usage.output_tokens,
            "cost_micros": out.cost_micros,
            "cost_source": out.cost_source,
            "fallback_used": out.result.fallback_used,
            "output": out.response.output if run["capture_outputs"] else None,
        }
