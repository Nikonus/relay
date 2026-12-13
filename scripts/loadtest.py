"""Closed-loop load test against a running gateway.

    python scripts/loadtest.py --url http://127.0.0.1:8000 --key rl_... --model mock-small \
        --requests 3000 --concurrency 10

Reports client-observed latency percentiles, throughput and error rate. Gateway overhead
(server-side, excluding provider time) is read from the admin overview, not from here.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import statistics
import time

import httpx


def pct(sorted_values: list[float], q: float) -> float:
    if not sorted_values:
        return float("nan")
    return sorted_values[
        min(len(sorted_values) - 1, max(0, int(round(q * len(sorted_values))) - 1))
    ]


async def run(url: str, key: str, model: str, total: int, concurrency: int) -> dict[str, object]:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "load test"}],
        "max_tokens": 16,
    }
    latencies: list[float] = []
    statuses: dict[int, int] = {}
    sem = asyncio.Semaphore(concurrency)
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {key}"}, limits=limits, timeout=30
    ) as client:
        for _ in range(20):  # warm-up, excluded from results
            await client.post("/v1/chat/completions", json=body)

        async def one() -> None:
            async with sem:
                t0 = time.perf_counter()
                try:
                    r = await client.post("/v1/chat/completions", json=body)
                    code = r.status_code
                except httpx.HTTPError:
                    code = 0
                latencies.append((time.perf_counter() - t0) * 1000)
                statuses[code] = statuses.get(code, 0) + 1

        start = time.perf_counter()
        await asyncio.gather(*(one() for _ in range(total)))
        elapsed = time.perf_counter() - start
    latencies.sort()
    ok = statuses.get(200, 0)
    return {
        "requests": total,
        "concurrency": concurrency,
        "duration_s": round(elapsed, 2),
        "throughput_rps": round(total / elapsed, 1),
        "status_counts": statuses,
        "error_rate": round(1 - ok / total, 4),
        "latency_ms": {
            "p50": round(pct(latencies, 0.5), 1),
            "p95": round(pct(latencies, 0.95), 1),
            "p99": round(pct(latencies, 0.99), 1),
            "mean": round(statistics.fmean(latencies), 1),
        },
        "machine": platform.platform(),
        "python": platform.python_version(),
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--key", required=True)
    ap.add_argument("--model", default="mock-small")
    ap.add_argument("--requests", type=int, default=3000)
    ap.add_argument("--concurrency", type=int, default=10)
    a = ap.parse_args()
    print(json.dumps(asyncio.run(run(a.url, a.key, a.model, a.requests, a.concurrency)), indent=2))
