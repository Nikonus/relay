import pytest
from pydantic import ValidationError

from relay.providers.types import CompletionRequest, Message, Role, Usage


def _msg() -> Message:
    return Message(role=Role.USER, content="hi")


def test_valid_request() -> None:
    req = CompletionRequest(model="llama-3.3-70b-versatile", messages=[_msg()])
    assert req.stream is False


def test_rejects_unknown_parameter() -> None:
    with pytest.raises(ValidationError):
        CompletionRequest.model_validate(
            {"model": "m", "messages": [{"role": "user", "content": "x"}], "top_k": 5}
        )


def test_rejects_empty_messages() -> None:
    with pytest.raises(ValidationError):
        CompletionRequest(model="m", messages=[])


def test_rejects_empty_content() -> None:
    with pytest.raises(ValidationError):
        Message(role=Role.USER, content="")


@pytest.mark.parametrize("temp", [-0.1, 2.1])
def test_rejects_out_of_range_temperature(temp: float) -> None:
    with pytest.raises(ValidationError):
        CompletionRequest(model="m", messages=[_msg()], temperature=temp)


@pytest.mark.parametrize("model", ["", "bad model", "m;drop", "a" * 129])
def test_rejects_bad_model_names(model: str) -> None:
    with pytest.raises(ValidationError):
        CompletionRequest(model=model, messages=[_msg()])


def test_rejects_invalid_role() -> None:
    with pytest.raises(ValidationError):
        Message.model_validate({"role": "admin", "content": "x"})


def test_request_is_immutable() -> None:
    req = CompletionRequest(model="m", messages=[_msg()])
    with pytest.raises(ValidationError):
        req.model = "other"  # type: ignore[misc]


def test_usage_total() -> None:
    assert Usage(input_tokens=3, output_tokens=4).total_tokens == 7


def test_usage_rejects_negative() -> None:
    with pytest.raises(ValidationError):
        Usage(input_tokens=-1, output_tokens=0)
