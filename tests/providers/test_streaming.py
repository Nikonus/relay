import json
from collections.abc import Callable

import httpx
import pytest
from pydantic import SecretStr

from relay.core.errors import ErrorClass, ProviderError
from relay.providers.base import ProviderAdapter
from relay.providers.groq import GroqAdapter
from relay.providers.mock import MockAdapter
from relay.providers.openai_compat import OpenAICompatAdapter
from relay.providers.openrouter import OpenRouterAdapter
from relay.providers.types import CompletionRequest, FinishReason, StreamChunk

MODEL = "llama-test"


def req(**kw: object) -> CompletionRequest:
    return CompletionRequest.model_validate(
        {
            "model": MODEL,
            "stream": True,
            "messages": [{"role": "user", "content": "hi there"}],
            **kw,
        }
    )


def sse(*events: object, done: bool = True) -> str:
    body = "".join(f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events)
    return body + ("data: [DONE]\n\n" if done else "")


def delta(text: str, finish: str | None = None, **extra: object) -> dict[str, object]:
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish}], **extra}


def adapter(
    handler: Callable[[httpx.Request], httpx.Response],
    cls: type[OpenAICompatAdapter] = GroqAdapter,
) -> OpenAICompatAdapter:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return cls(SecretStr("k-secret-123"), allowed_models=[MODEL], client=client)


async def collect(a: ProviderAdapter, request: CompletionRequest) -> list[StreamChunk]:
    return [c async for c in a.stream(request, request_id="r", timeout_s=5)]


def stream_response(text: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, text=text, headers={"content-type": "text/event-stream"})


async def test_parses_deltas_finish_and_usage() -> None:
    body = sse(
        {"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]},
        delta("Hel"),
        delta("lo"),
        delta("", "stop"),
        {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
    )
    chunks = await collect(adapter(lambda r: stream_response(body)), req())
    assert "".join(c.delta for c in chunks) == "Hello"
    assert chunks[-1].finish_reason is FinishReason.STOP
    assert (chunks[-1].usage.input_tokens, chunks[-1].usage.output_tokens) == (5, 2)  # type: ignore[union-attr]


async def test_groq_style_usage_and_length_finish() -> None:
    body = sse(
        delta("a"),
        delta("", "length", x_groq={"usage": {"prompt_tokens": 3, "completion_tokens": 1}}),
    )
    chunks = await collect(adapter(lambda r: stream_response(body)), req())
    assert chunks[-1].finish_reason is FinishReason.LENGTH and chunks[-1].usage is not None


async def test_missing_usage_is_reported_as_none_not_invented() -> None:
    chunks = await collect(
        adapter(lambda r: stream_response(sse(delta("x"), delta("", "stop")))), req()
    )
    assert chunks[-1].usage is None


async def test_request_payload_asks_for_streaming_and_usage() -> None:
    seen: list[dict[str, object]] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(json.loads(r.content))
        assert r.headers["authorization"] == "Bearer k-secret-123"
        return stream_response(sse(delta("", "stop")))

    await collect(adapter(handler), req(max_tokens=7))
    assert seen[0]["stream"] is True and seen[0]["stream_options"] == {"include_usage": True}
    assert seen[0]["max_completion_tokens"] == 7


async def test_openrouter_uses_max_tokens_field() -> None:
    seen: list[dict[str, object]] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(json.loads(r.content))
        return stream_response(sse(delta("", "stop")))

    await collect(adapter(handler, OpenRouterAdapter), req(max_tokens=9))
    assert seen[0]["max_tokens"] == 9 and "max_completion_tokens" not in seen[0]


async def test_ignores_comments_and_blank_lines() -> None:
    body = ": keep-alive\n\nevent: message\n" + sse(delta("ok"), delta("", "stop"))
    chunks = await collect(adapter(lambda r: stream_response(body)), req())
    assert "".join(c.delta for c in chunks) == "ok"


@pytest.mark.parametrize(
    ("status", "cls"),
    [
        (401, ErrorClass.AUTHENTICATION),
        (429, ErrorClass.RATE_LIMIT),
        (400, ErrorClass.INVALID_REQUEST),
        (503, ErrorClass.UNAVAILABLE),
    ],
)
async def test_http_errors_before_the_stream_are_classified(status: int, cls: ErrorClass) -> None:
    a = adapter(
        lambda r: httpx.Response(
            status, json={"error": {"message": "k-secret-123"}}, headers={"retry-after": "2"}
        )
    )
    with pytest.raises(ProviderError) as exc:
        await collect(a, req())
    assert exc.value.error_class is cls and "k-secret-123" not in str(exc.value)
    if status == 429:
        assert exc.value.retry_after_s == 2.0


async def test_midstream_error_object_raises_after_partial_output() -> None:
    body = sse(delta("par"), {"error": {"message": "overloaded", "code": "x"}}, done=False)
    got: list[str] = []
    with pytest.raises(ProviderError) as exc:
        async for c in adapter(lambda r: stream_response(body)).stream(
            req(), request_id="r", timeout_s=5
        ):
            got.append(c.delta)
    assert got == ["par"] and exc.value.error_class is ErrorClass.UNAVAILABLE


async def test_truncated_stream_is_an_error_not_a_clean_finish() -> None:
    with pytest.raises(ProviderError) as exc:
        await collect(adapter(lambda r: stream_response(sse(delta("cut"), done=False))), req())
    assert exc.value.error_class is ErrorClass.UNAVAILABLE


async def test_malformed_chunk_is_unknown_error() -> None:
    with pytest.raises(ProviderError) as exc:
        await collect(adapter(lambda r: stream_response("data: {not json}\n\n")), req())
    assert exc.value.error_class is ErrorClass.UNKNOWN


async def test_timeouts_and_connection_errors_map_to_classes() -> None:
    def slow(r: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=r)

    def down(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=r)

    with pytest.raises(ProviderError) as t:
        await collect(adapter(slow), req())
    with pytest.raises(ProviderError) as u:
        await collect(adapter(down), req())
    assert (t.value.error_class, u.value.error_class) == (
        ErrorClass.TIMEOUT,
        ErrorClass.UNAVAILABLE,
    )


async def test_complete_rejects_stream_requests_and_stream_rejects_unknown_models() -> None:
    a = adapter(lambda r: stream_response(sse(delta("", "stop"))))
    with pytest.raises(ProviderError):
        await a.complete(req(), request_id="r", timeout_s=5)
    other = CompletionRequest.model_validate(
        {"model": "nope", "stream": True, "messages": [{"role": "user", "content": "x"}]}
    )
    with pytest.raises(ProviderError):
        await collect(a, other)


# ---- mock adapter ---------------------------------------------------------------


def mock_req(text: str = "hello big world", **kw: object) -> CompletionRequest:
    return CompletionRequest.model_validate(
        {
            "model": "mock-small",
            "stream": True,
            "messages": [{"role": "user", "content": text}],
            **kw,
        }
    )


async def test_mock_stream_concatenates_to_the_non_streaming_output() -> None:
    m = MockAdapter()
    chunks = [c async for c in m.stream(mock_req(), request_id="r", timeout_s=5)]
    plain = await m.complete(mock_req(stream=False), request_id="r2", timeout_s=5)
    assert "".join(c.delta for c in chunks) == plain.output == "mock:hello big world"
    assert chunks[-1].usage == plain.usage and chunks[-1].finish_reason is FinishReason.STOP


async def test_mock_stream_failure_hooks() -> None:
    m = MockAdapter(script=[ProviderError(ErrorClass.UNAVAILABLE, "mock")])
    with pytest.raises(ProviderError):
        _ = [c async for c in m.stream(mock_req(), request_id="r", timeout_s=5)]
    m.fail_stream_after = 1
    got: list[str] = []
    with pytest.raises(ProviderError):
        async for c in m.stream(mock_req(), request_id="r", timeout_s=5):
            got.append(c.delta)
    assert got == ["mock:hello"]
    m.fail_stream_after = None
    m.omit_stream_usage = True
    assert [c async for c in m.stream(mock_req(), request_id="r", timeout_s=5)][-1].usage is None
