# ADR 0001: Modular monolith

**Status:** accepted

**Context.** The product needs a gateway, policy, routing, admin and usage modules. The team is one developer, and
the value is correctness under failure, not distribution.

**Decision.** One FastAPI process with narrow internal interfaces (`ProviderAdapter`, repositories, `RoutingSource`,
`PricingSource`, `UsageSink`). PostgreSQL is the source of truth; Redis only holds short-lived counters.

**Consequences.** Simple deployment and testing; in-process state (circuit breaker, concurrency counters) is per instance.
Extraction later is possible along the existing interfaces. No Kafka, Kubernetes or microservices.
