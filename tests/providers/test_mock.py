import pytest

from relay.core.errors import ErrorClass, ProviderError
from relay.providers.mock import MockAdapter
from relay.providers.types import CompletionRequest, FinishReason, HealthState, Message, Role


def _req(content: str = "hello world", **kw: object) -> CompletionRequest:
    return CompletionRequest.model_validate(
        {"model": "mock-small", "messages": [{"role": "user", "content": content}], **kw}
    )


async def test_echo_and_usage_are_deterministic() -> None:
    mock = MockAdapter()
    res = await mock.complete(_req(), request_id="r1", timeout_s=5)
    assert res.output == "mock:hello world"
    assert res.usage.input_tokens == 2
    assert res.usage.output_tokens == 2
    assert res.finish_reason is FinishReason.STOP
    assert res.provider == "mock"
    assert res.request_id == "r1"
    assert res.latency_ms >= 0


async def test_uses_last_user_message() -> None:
    mock = MockAdapter()
    req = CompletionRequest(
        model="mock-small",
        messages=[
            Message(role=Role.USER, content="first"),
            Message(role=Role.ASSISTANT, content="ok"),
            Message(role=Role.USER, content="second"),
        ],
    )
    res = await mock.complete(req, request_id="r", timeout_s=5)
    assert res.output == "mock:second"


async def test_max_tokens_truncates_and_sets_length() -> None:
    res = await MockAdapter().complete(_req("a b c d", max_tokens=2), request_id="r", timeout_s=5)
    assert res.finish_reason is FinishReason.LENGTH
    assert res.usage.output_tokens == 2


async def test_scripted_failure_then_success() -> None:
    err = ProviderError(ErrorClass.UNAVAILABLE, "mock")
    mock = MockAdapter(script=[err, None])
    with pytest.raises(ProviderError) as exc:
        await mock.complete(_req(), request_id="a", timeout_s=5)
    assert exc.value is err
    res = await mock.complete(_req(), request_id="b", timeout_s=5)
    assert res.output.startswith("mock:")
    assert mock.calls == ["a", "b"]


async def test_enqueue_adds_outcomes() -> None:
    mock = MockAdapter()
    mock.enqueue(ProviderError(ErrorClass.RATE_LIMIT, "mock", retry_after_s=1.0))
    with pytest.raises(ProviderError) as exc:
        await mock.complete(_req(), request_id="a", timeout_s=5)
    assert exc.value.retry_after_s == 1.0


async def test_streaming_rejected_explicitly() -> None:
    mock = MockAdapter()
    with pytest.raises(ProviderError) as exc:
        await mock.complete(_req(stream=True), request_id="a", timeout_s=5)
    assert exc.value.error_class is ErrorClass.INVALID_REQUEST
    assert exc.value.provider_code == "unsupported_parameter"
    assert mock.calls == []


async def test_unknown_model_rejected_without_call() -> None:
    mock = MockAdapter()
    req = CompletionRequest.model_validate(
        {"model": "nope", "messages": [{"role": "user", "content": "x"}]}
    )
    with pytest.raises(ProviderError) as exc:
        await mock.complete(req, request_id="a", timeout_s=5)
    assert exc.value.provider_code == "model_not_enabled"
    assert mock.calls == []


@pytest.mark.parametrize("budget", [0, -1])
async def test_exhausted_deadline_is_timeout(budget: float) -> None:
    mock = MockAdapter()
    with pytest.raises(ProviderError) as exc:
        await mock.complete(_req(), request_id="a", timeout_s=budget)
    assert exc.value.error_class is ErrorClass.TIMEOUT
    assert mock.calls == []


async def test_health_reflects_flag() -> None:
    mock = MockAdapter()
    assert (await mock.health()).state is HealthState.HEALTHY
    mock.healthy = False
    assert (await mock.health()).state is HealthState.UNHEALTHY


def test_models_listing() -> None:
    assert [m.id for m in MockAdapter(models=["a"]).models()] == ["a"]
