# Metrics definitions

## Console overview (`GET /admin/overview`)

| Metric | Definition |
| --- | --- |
| requests | Gateway requests recorded in the range, including those rejected before any provider call |
| success_rate | Successful requests / all requests |
| error_rate | Requests that reached routing and failed / all requests |
| rejected | Requests stopped by policy, rate limit, budget or concurrency before any provider call |
| fallback_rate | Requests where a route other than the first tried served the response; skipped routes (open circuit, saturated provider) are not counted as tried |
| latency_ms | Total request duration from request arrival to response construction, including authentication and provider time |
| gateway_overhead_ms | latency_ms minus the sum of provider attempt durations |
| cost_micros | Estimated cost in micro-USD from the pricing catalog. An estimate, not an invoice |
| unpriced_requests | Requests with no matching catalog price; counted as zero cost |
| attempt_failures_by_class | Failed provider attempts by normalized error class |

Outcome codes you may see besides provider error classes: `stream_interrupted` (provider failed after output began) and
`client_disconnected` (the client left mid-stream; recorded as a success). For streams, latency covers the whole stream and
provider time includes the streaming duration.

Percentiles use PostgreSQL `percentile_cont` over the records in the selected range.

## Prometheus (`GET /metrics`, enabled by `RELAY_METRICS_TOKEN`)

| Metric | Type | Labels |
| --- | --- | --- |
| `relay_requests_total` | counter | `status`, `provider` |
| `relay_request_errors_total` | counter | `code` |
| `relay_fallbacks_total` | counter | none |
| `relay_attempt_failures_total` | counter | `error_class` |
| `relay_request_duration_seconds` | histogram | none |
| `relay_gateway_overhead_seconds` | histogram | none |

Labels are low-cardinality on purpose: no workspace, key or prompt data appears in any label. Metrics are per process.
