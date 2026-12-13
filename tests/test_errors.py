import pytest

from relay.core.errors import ErrorClass, ProviderError


@pytest.mark.parametrize(
    ("error_class", "expected"),
    [
        (ErrorClass.RATE_LIMIT, True),
        (ErrorClass.TIMEOUT, True),
        (ErrorClass.UNAVAILABLE, True),
        (ErrorClass.AUTHENTICATION, False),
        (ErrorClass.PERMISSION, False),
        (ErrorClass.INVALID_REQUEST, False),
        (ErrorClass.POLICY_REJECTION, False),
        (ErrorClass.UNKNOWN, False),
    ],
)
def test_retryable_only_for_transient_classes(error_class: ErrorClass, expected: bool) -> None:
    assert ProviderError(error_class, "x").retryable is expected


def test_message_contains_only_safe_fields() -> None:
    err = ProviderError(ErrorClass.TIMEOUT, "groq", detail="deadline exhausted")
    assert str(err) == "groq: timeout (deadline exhausted)"
