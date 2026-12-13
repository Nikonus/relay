# ADR 0008: Benchmark lab

**Status:** accepted

**Context.** The spec lists benchmarking as an evidence-based way to compare models, but warns that latency and cost alone
do not show quality, and that expensive batch runs need protection. Benchmarks are also the one feature that must store
prompt text.

**Decision.**

- A benchmark compares **aliases** (not raw provider models), so it measures what an application would actually get, including
  routing, fallback and the recorded policy version. Each run stores an environment snapshot (Relay and Python versions, each
  alias's policy version and routes).
- Requests run through the same `ChatService` path as real traffic, using a dedicated internal `benchmark` key with its own rate
  and concurrency limits, so they are visible in the request log and counted in usage.
- **Spend protection:** admin only; at most 200 requests per run; the caller must type the exact planned request count; a
  required cost ceiling stops the run; a cancel flag is checked before every call; only one run may be active per workspace
  (partial unique index). Concurrency is 2, so a few in-flight requests can overshoot the ceiling.
- **Quality** is measured only by human ratings (1 to 5) of outputs the user chose to capture, with a blind mode in the console.
  The API response and the console state that latency, errors and cost do not show that one model is better.
- **Privacy:** datasets and captured outputs are the only places prompt or response text is stored. Capture is off by default,
  everything is deletable by admins, and the privacy notice says so. Results rows allow updating only the rating columns.
- Runs execute in the API process. A restart cannot resume them; a run left `running` with no live task is reported as
  `interrupted`.

**Consequences.** Simple operation with no job queue, at the cost of non-resumable runs. No automatic quality scoring. Statistical
comparison (confidence intervals) is deliberately not claimed; results are descriptive for the chosen dataset.
