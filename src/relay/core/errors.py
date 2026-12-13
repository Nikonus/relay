"""Provider-agnostic error taxonomy shared by adapters, routing and fallback."""

from __future__ import annotations

from enum import StrEnum


class ErrorClass(StrEnum):
    AUTHENTICATION = "authentication"
    PERMISSION = "permission"
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    INVALID_REQUEST = "invalid_request"
    POLICY_REJECTION = "policy_rejection"
    UNKNOWN = "unknown"


# Only these classes may ever trigger retry or fallback. Everything else is
# returned to the caller (auth/permission fallback needs an explicit policy flag
# decided by the fallback engine, never by this set).
RETRYABLE_CLASSES: frozenset[ErrorClass] = frozenset(
    {ErrorClass.RATE_LIMIT, ErrorClass.TIMEOUT, ErrorClass.UNAVAILABLE}
)


class ProviderError(Exception):
    """Normalized provider failure.

    Carries only safe, bounded diagnostics. Raw provider bodies, prompts and
    credentials must never be attached to this exception.
    """

    def __init__(
        self,
        error_class: ErrorClass,
        provider: str,
        *,
        status_code: int | None = None,
        retry_after_s: float | None = None,
        provider_code: str | None = None,
        detail: str | None = None,
    ) -> None:
        self.error_class = error_class
        self.provider = provider
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        self.provider_code = provider_code
        self.detail = detail
        message = f"{provider}: {error_class.value}"
        if detail:
            message += f" ({detail})"
        super().__init__(message)

    @property
    def retryable(self) -> bool:
        return self.error_class in RETRYABLE_CLASSES


class ApiError(Exception):
    """A client-visible error with a stable code (see gateway message table)."""

    def __init__(self, code: str, http_status: int, *, retry_after_s: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.retry_after_s = retry_after_s
