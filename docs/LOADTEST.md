# Load test report

Local, single-machine, mock provider. These numbers describe only this setup and must not be generalized.

## Environment

- Machine: 1 vCPU Intel Xeon (virtualized), Linux 6.18 x86_64, Python 3.12.3
- Everything on one machine: load generator, one uvicorn worker, PostgreSQL 16 (shared CPU)
- Provider: built-in mock adapter, effectively zero provider latency
- Path exercised per request: API-key authentication (database lookup), policy checks, routing, one usage-record insert
- Key had an effectively unlimited rate limit; no budget; no Redis (in-memory counters)
- Tool: `scripts/loadtest.py`, closed loop, 20 warm-up requests excluded, 3000 requests per run

## Results (client-observed)

Final run, after the streaming refactor of the request path:

| Concurrency | Throughput | p50 | p95 | p99 | Errors |
| --- | --- | --- | --- | --- | --- |
| 10 | 198 req/s | 47.9 ms | 62.1 ms | 84.8 ms | 0 of 3000 |
| 50 | 162 req/s | 304.5 ms | 404.9 ms | 539.3 ms | 0 of 3000 |

An earlier run of the same test on the same machine gave 159 req/s (p95 81.6 ms) at concurrency 10 and 136 req/s
(p95 483.6 ms) at concurrency 50. Run-to-run variation on this shared single-CPU machine is therefore large (roughly
20 percent in throughput), and single runs should not be read as precise.

## Server-side overhead

Computed from the stored records (request arrival to response construction, minus provider attempt time) over both final
runs combined, 6040 successful requests: mean 115.7 ms, p50 62.5 ms, p95 245.6 ms, p99 346.5 ms. The figure is dominated by
queueing during the concurrency-50 run on one shared CPU.

## Reading the results against the target

The target was p95 under 150 ms for the local mocked-provider path excluding provider latency.

- At concurrency 10 the client-observed p95 was 62.1 ms in the final run (81.6 ms in the earlier run), under the target in
  both. That figure includes the load generator and loopback network, so it overstates the gateway's own overhead.
- At concurrency 50 the single shared CPU was saturated (latency rose from queueing) and the p95 was above the target in
  both runs. This shows the saturation point of this machine, not a property of the design.
- Streaming was not load tested. No claim is made about other hardware, real providers, several workers or a separate
  database.

Reproduce: start the API, create a workspace and key with the CLI, then
`python scripts/loadtest.py --key "$KEY" --requests 3000 --concurrency 10`.
