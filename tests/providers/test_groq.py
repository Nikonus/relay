import json
from collections.abc import Callable

import httpx
import pytest
from pydantic import SecretStr

from relay.core.errors import ErrorClass, ProviderError
from relay.providers.groq import GroqAdapter, parse_retry_after
from relay.providers.types import CompletionRequest, FinishReason, HealthState

KEY = "gsk_test_SECRET_value_123"
MODEL = "llama-3.3-70b-versatile"
Handler = Callable[[httpx.Request], httpx.Response]


def make_adapter(handler: Handler) -> GroqAdapter:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.groq.com/openai/v1"
    )
    return GroqAdapter(SecretStr(KEY), allowed_models=[MODEL], client=client)


def req(**kw: object) -> CompletionRequest:
    return CompletionRequest.model_validate(
        {"model": MODEL, "messages": [{"role": "user", "content": "hi there"}], **kw}
    )


def ok_body(**over: object) -> dict[str, object]:
    body: dict[str, object] = {
        "model": MODEL,
        "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 7},
    }
    body.update(over)
    return body


async def test_success_maps_response_and_usage() -> None:
    adapter = make_adapter(lambda r: httpx.Response(200, json=ok_body()))
    res = await adapter.complete(req(), request_id="r1", timeout_s=5)
    assert res.output == "hello"
    assert res.usage.input_tokens == 5
    assert res.usage.output_tokens == 7
    assert res.usage.total_tokens == 12
    assert res.finish_reason is FinishReason.STOP
    assert res.provider == "groq"
    assert res.request_id == "r1"


async def test_request_payload_and_auth_header() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=ok_body())

    adapter = make_adapter(handler)
    await adapter.complete(req(temperature=0.2, max_tokens=64), request_id="r", timeout_s=5)
    sent = seen[0]
    body = json.loads(sent.content)
    assert sent.url.path == "/openai/v1/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert body["model"] == MODEL
    assert body["stream"] is False
    assert body["temperature"] == 0.2
    assert body["max_completion_tokens"] == 64
    assert body["messages"] == [{"role": "user", "content": "hi there"}]


async def test_optional_params_omitted_when_unset() -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=ok_body())

    await make_adapter(handler).complete(req(), request_id="r", timeout_s=5)
    assert "temperature" not in seen[0]
    assert "max_completion_tokens" not in seen[0]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("stop", FinishReason.STOP),
        ("length", FinishReason.LENGTH),
        ("content_filter", FinishReason.CONTENT_FILTER),
        ("tool_calls", FinishReason.OTHER),
        (None, FinishReason.OTHER),
    ],
)
async def test_finish_reason_mapping(raw: str | None, expected: FinishReason) -> None:
    body = ok_body(choices=[{"message": {"content": "x"}, "finish_reason": raw}])
    adapter = make_adapter(lambda r: httpx.Response(200, json=body))
    res = await adapter.complete(req(), request_id="r", timeout_s=5)
    assert res.finish_reason is expected


@pytest.mark.parametrize(
    ("status", "expected", "retryable"),
    [
        (401, ErrorClass.AUTHENTICATION, False),
        (403, ErrorClass.PERMISSION, False),
        (400, ErrorClass.INVALID_REQUEST, False),
        (404, ErrorClass.INVALID_REQUEST, False),
        (413, ErrorClass.INVALID_REQUEST, False),
        (422, ErrorClass.INVALID_REQUEST, False),
        (408, ErrorClass.TIMEOUT, True),
        (429, ErrorClass.RATE_LIMIT, True),
        (500, ErrorClass.UNAVAILABLE, True),
        (503, ErrorClass.UNAVAILABLE, True),
        (418, ErrorClass.UNKNOWN, False),
    ],
)
async def test_status_to_error_class(status: int, expected: ErrorClass, retryable: bool) -> None:
    adapter = make_adapter(lambda r: httpx.Response(status, json={"error": {"message": "x"}}))
    with pytest.raises(ProviderError) as exc:
        await adapter.complete(req(), request_id="r", timeout_s=5)
    assert exc.value.error_class is expected
    assert exc.value.retryable is retryable
    assert exc.value.status_code == status


async def test_rate_limit_carries_retry_after() -> None:
    adapter = make_adapter(lambda r: httpx.Response(429, headers={"retry-after": "7"}, json={}))
    with pytest.raises(ProviderError) as exc:
        await adapter.complete(req(), request_id="r", timeout_s=5)
    assert exc.value.retry_after_s == 7.0


async def test_content_policy_is_not_retryable() -> None:
    body = {"error": {"code": "content_policy_violation", "message": "blocked"}}
    adapter = make_adapter(lambda r: httpx.Response(400, json=body))
    with pytest.raises(ProviderError) as exc:
        await adapter.complete(req(), request_id="r", timeout_s=5)
    assert exc.value.error_class is ErrorClass.POLICY_REJECTION
    assert exc.value.retryable is False
    assert exc.value.provider_code == "content_policy_violation"


async def test_timeout_maps_to_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ProviderError) as exc:
        await make_adapter(handler).complete(req(), request_id="r", timeout_s=1)
    assert exc.value.error_class is ErrorClass.TIMEOUT


async def test_connection_failure_maps_to_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(ProviderError) as exc:
        await make_adapter(handler).complete(req(), request_id="r", timeout_s=1)
    assert exc.value.error_class is ErrorClass.UNAVAILABLE


@pytest.mark.parametrize(
    "body",
    [{}, {"choices": []}, {"choices": [{"message": {}}]}, ok_body(usage={"prompt_tokens": "x"})],
)
async def test_malformed_success_body_is_unknown(body: dict[str, object]) -> None:
    adapter = make_adapter(lambda r: httpx.Response(200, json=body))
    with pytest.raises(ProviderError) as exc:
        await adapter.complete(req(), request_id="r", timeout_s=5)
    assert exc.value.error_class is ErrorClass.UNKNOWN


async def test_non_json_success_body_is_unknown() -> None:
    adapter = make_adapter(lambda r: httpx.Response(200, text="<html>"))
    with pytest.raises(ProviderError) as exc:
        await adapter.complete(req(), request_id="r", timeout_s=5)
    assert exc.value.error_class is ErrorClass.UNKNOWN


async def test_null_content_becomes_empty_output() -> None:
    body = ok_body(choices=[{"message": {"content": None}, "finish_reason": "stop"}])
    adapter = make_adapter(lambda r: httpx.Response(200, json=body))
    res = await adapter.complete(req(), request_id="r", timeout_s=5)
    assert res.output == ""


async def test_streaming_and_unknown_model_make_no_http_call() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=ok_body())

    adapter = make_adapter(handler)
    with pytest.raises(ProviderError):
        await adapter.complete(req(stream=True), request_id="r", timeout_s=5)
    other = CompletionRequest.model_validate(
        {"model": "not-allowed", "messages": [{"role": "user", "content": "x"}]}
    )
    with pytest.raises(ProviderError):
        await adapter.complete(other, request_id="r", timeout_s=5)
    assert calls == []


async def test_secret_never_appears_in_errors_or_repr() -> None:
    adapter = make_adapter(lambda r: httpx.Response(401, json={"error": {"message": KEY}}))
    with pytest.raises(ProviderError) as exc:
        await adapter.complete(req(), request_id="r", timeout_s=5)
    assert KEY not in str(exc.value)
    assert KEY not in repr(exc.value)
    assert KEY not in repr(adapter._api_key)  # noqa: SLF001


async def test_health_healthy() -> None:
    adapter = make_adapter(lambda r: httpx.Response(200, json={"data": []}))
    status = await adapter.health()
    assert status.state is HealthState.HEALTHY
    assert status.latency_ms is not None


async def test_health_bad_credentials() -> None:
    adapter = make_adapter(lambda r: httpx.Response(401, json={}))
    status = await adapter.health()
    assert status.state is HealthState.UNHEALTHY
    assert status.error_class is ErrorClass.AUTHENTICATION


async def test_health_never_raises_on_transport_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    status = await make_adapter(handler).health()
    assert status.state is HealthState.UNHEALTHY
    assert status.error_class is ErrorClass.UNAVAILABLE


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3", 3.0),
        ("0", 0.0),
        ("999", 60.0),
        ("-1", None),
        ("nan", None),
        ("inf", None),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        (None, None),
    ],
)
def test_parse_retry_after(raw: str | None, expected: float | None) -> None:
    assert parse_retry_after(raw) == expected
