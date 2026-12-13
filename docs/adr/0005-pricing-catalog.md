# ADR 0005: Versioned pricing catalog, no bundled prices

**Status:** accepted

**Context.** Provider prices change and hard-coded rates become wrong silently.

**Decision.** Prices live in an append-only, per-workspace catalog with source URL, effective date, currency and version.
Each request stores the entry that priced it, or `unpriced`. Costs are always labelled as estimates. Relay ships no prices.

**Consequences.** Cost history stays explainable after a price change. Budgets only count priced models; unpriced usage
is visible in the console. Operators must enter and maintain prices.
