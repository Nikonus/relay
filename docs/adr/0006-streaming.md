# ADR 0006: Streaming with commit-after-first-chunk semantics

**Status:** accepted and implemented (it was deferred until the non-streaming contract was stable)

**Context.** After response bytes reach the client, silently replaying a request on another route would duplicate or
splice output, so streaming needs explicit failure semantics.

**Decision.**

- `stream: true` returns OpenAI-style server-sent events (`chat.completion.chunk`, then `data: [DONE]`).
  `stream_options.include_usage` adds a final usage chunk. `stream_options` without `stream` is rejected.
- **Before the first chunk** the normal rules apply: bounded retry, fallback, circuit breaker, deadline. Errors at this
  stage are ordinary JSON error responses with the usual status codes. Routes whose adapter cannot stream are skipped
  (recorded as `skipped_capability`); if no route can stream, the request is rejected with `invalid_request`.
- **After the first chunk** the stream is committed. There is no retry or fallback. A provider failure is sent as one
  error event (`stream_interrupted`) followed by `[DONE]`, recorded as an error, and counted against the circuit breaker.
- Time to first chunk uses the per-attempt timeout and the total deadline. Between chunks the per-attempt timeout acts as an
  idle timeout. A hard cap (`RELAY_STREAM_MAX_S`, default 300 s) ends any stream.
- **Accounting.** The budget reserves the worst case up front and is settled when the stream ends, using provider-reported
  usage when present. If the provider reports none, usage is estimated (about four characters per token), and the record is
  marked `usage_source = estimated` so it is never confused with confirmed usage.
- **Client disconnect.** Settlement, the usage record and every concurrency slot are released exactly once however the stream
  ends, including a disconnect before the first byte is read. A disconnect is recorded as a success with
  `error_code = client_disconnected` (tokens already produced are still charged to the estimate).
- Concurrency slots (key, workspace and provider) are held for the whole stream.

**Consequences.** Streaming clients can see partial output followed by an error, and must handle that. Not covered: tool or
function calls, multiple choices, and streaming in the console playground. Streams are not resumable.
