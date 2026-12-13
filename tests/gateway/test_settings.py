import pytest
from pydantic import SecretStr, ValidationError

from relay.core.config import Settings


def test_valid_settings() -> None:
    s = Settings(key_pepper=SecretStr("x" * 32), cors_origins=["https://app.example.com"])
    assert s.docs_enabled is False
    assert "x" * 32 not in repr(s)


def test_short_pepper_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(key_pepper=SecretStr("short"))


@pytest.mark.parametrize("origin", ["*", "example.com", "ftp://x"])
def test_bad_cors_origins_rejected(origin: str) -> None:
    with pytest.raises(ValidationError):
        Settings(key_pepper=SecretStr("x" * 32), cors_origins=[origin])


def test_body_limit_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        Settings(key_pepper=SecretStr("x" * 32), max_body_bytes=0)
