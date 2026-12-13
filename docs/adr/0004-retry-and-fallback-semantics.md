# ADR 0004: Bounded retry and fallback semantics

**Status:** accepted

**Context.** Blind retries amplify outages and can bypass provider safeguards.

**Decision.** Only rate-limit, timeout and unavailable errors are retried or routed to the next route. Invalid requests,
content rejections and unknown errors are returned immediately. Provider credential failures trip the circuit breaker and
fall back only if the policy flag is set. Every call has a total deadline, an attempt cap, jittered backoff capped by the
remaining deadline, and honors `Retry-After` only when it fits the deadline. Skipped routes (open circuit, saturated
provider) are recorded as attempts but do not count as tried routes.

**Consequences.** Behavior is deterministic and explainable per request. Attempts are stored with each usage record.
Latency-aware routing is deferred until measurements are trustworthy.
