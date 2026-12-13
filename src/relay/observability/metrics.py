"""Prometheus metrics. Labels are deliberately low-cardinality: no workspace, key or
prompt data ever becomes a label."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest

_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "relay_requests_total",
            "Gateway requests by outcome.",
            ["status", "provider"],
            registry=self.registry,
        )
        self.errors = Counter(
            "relay_request_errors_total",
            "Failed or rejected requests by normalized code.",
            ["code"],
            registry=self.registry,
        )
        self.fallbacks = Counter(
            "relay_fallbacks_total", "Requests served by a fallback route.", registry=self.registry
        )
        self.retries = Counter(
            "relay_attempt_failures_total",
            "Failed provider attempts by normalized error class.",
            ["error_class"],
            registry=self.registry,
        )
        self.duration = Histogram(
            "relay_request_duration_seconds",
            "Total request duration (gateway + provider).",
            buckets=_LATENCY_BUCKETS,
            registry=self.registry,
        )
        self.overhead = Histogram(
            "relay_gateway_overhead_seconds",
            "Request duration minus time spent in provider attempts.",
            buckets=_LATENCY_BUCKETS,
            registry=self.registry,
        )

    def observe(
        self,
        *,
        status: str,
        provider: str | None,
        total_s: float,
        overhead_s: float,
        error_code: str | None,
        fallback_used: bool,
        failed_attempt_classes: list[str],
    ) -> None:
        self.requests.labels(status=status, provider=provider or "none").inc()
        if error_code:
            self.errors.labels(code=error_code).inc()
        if fallback_used:
            self.fallbacks.inc()
        for cls in failed_attempt_classes:
            self.retries.labels(error_class=cls).inc()
        self.duration.observe(total_s)
        self.overhead.observe(max(0.0, overhead_s))

    def render(self) -> bytes:
        return generate_latest(self.registry)
