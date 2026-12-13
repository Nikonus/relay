"""FastAPI gateway: OpenAI-compatible chat completions with auth, policy and routing."""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as StarletteHTTPException

from relay.auth.keys import SCOPE_CHAT, SCOPE_MODELS, ApiKeyRecord, ApiKeyService, AuthError
from relay.core.config import Settings
from relay.core.errors import ApiError, ErrorClass
from relay.db.engine import StorageError
from relay.gateway.chat import ChatService, ChatStream, StreamErrorEvent
from relay.observability.metrics import Metrics
from relay.policy.engine import PolicyEngine, PolicyViolation, Reservation
from relay.policy.pricing import PricingSource
from relay.providers.types import CompletionRequest
from relay.routing.engine import RoutingSource
from relay.routing.models import AliasNotFoundError, RoutingError
from relay.usage.events import UsageSink

logger = logging.getLogger("relay.gateway")

ReadinessCheck = Callable[[], Awaitable[bool]]

# Static, client-safe messages. Provider text and internals are never echoed.
_MESSAGES: dict[str, str] = {
    "missing_api_key": "Missing API key. Send 'Authorization: Bearer <key>'.",
    "invalid_api_key": "Invalid API key.",
    "api_key_revoked": "This API key has been revoked.",
    "api_key_expired": "This API key has expired.",
    "insufficient_scope": "This API key lacks the required scope.",
    "model_not_found": "The requested model alias does not exist.",
    "model_not_allowed": "This API key may not use the requested model.",
    "invalid_request": "The request is invalid.",
    "input_tokens_exceed_limit": "The input exceeds this key's token limit.",
    "max_tokens_exceeds_limit": "max_tokens exceeds this key's output token limit.",
    "rate_limit_exceeded": "Rate limit exceeded. Retry after the indicated delay.",
    "budget_exhausted": "The budget for this API key is exhausted.",
    "policy_unavailable": "Policy enforcement is temporarily unavailable.",
    "content_rejected": "The provider rejected the content.",
    "provider_rate_limited": "Upstream capacity is limited. Retry later.",
    "provider_timeout": "The upstream provider timed out.",
    "provider_unavailable": "No upstream provider is currently available.",
    "provider_error": "The upstream provider returned an error.",
    "request_too_large": "The request body is too large.",
    "not_found": "Not found.",
    "not_authenticated": "Authentication required.",
    "invalid_credentials": "Invalid email or password.",
    "login_rate_limited": "Too many login attempts. Try again later.",
    "forbidden": "You do not have permission to perform this action.",
    "csrf_failed": "CSRF validation failed.",
    "origin_not_allowed": "Request origin is not allowed.",
    "key_not_found": "API key not found.",
    "request_not_found": "Request not found.",
    "invalid_range": "The requested time range is invalid.",
    "invalid_cursor": "The pagination cursor is invalid.",
    "name_conflict": "A resource with that name already exists.",
    "provider_not_found": "Provider configuration not found.",
    "invalid_route": "The routing policy references an unavailable provider or model.",
    "concurrency_limit_exceeded": "Too many concurrent requests. Retry shortly.",
    "last_owner": "A workspace must keep at least one owner.",
    "member_not_found": "Member not found.",
    "stream_interrupted": "The upstream provider failed after the response started.",
    "dataset_not_found": "Benchmark dataset not found.",
    "benchmark_not_found": "Benchmark run not found.",
    "benchmark_too_large": "The benchmark would send too many requests.",
    "confirmation_required": "Confirm the exact number of requests this benchmark will send.",
    "benchmark_running": "A benchmark is already running in this workspace.",
    "dataset_in_use": "The dataset is used by a benchmark run. Delete the run first.",
    "result_not_found": "Result not found, or its output was not captured.",
    "not_running": "The benchmark is not running.",
    "service_unavailable": "The service is temporarily unavailable.",
    "internal_error": "Internal server error.",
}

_PROVIDER_STATUS: dict[ErrorClass, tuple[int, str]] = {
    ErrorClass.RATE_LIMIT: (429, "provider_rate_limited"),
    ErrorClass.TIMEOUT: (504, "provider_timeout"),
    ErrorClass.UNAVAILABLE: (503, "provider_unavailable"),
    ErrorClass.INVALID_REQUEST: (400, "invalid_request"),
    ErrorClass.POLICY_REJECTION: (422, "content_rejected"),
    ErrorClass.AUTHENTICATION: (502, "provider_error"),
    ErrorClass.PERMISSION: (502, "provider_error"),
    ErrorClass.UNKNOWN: (502, "provider_error"),
}


def _rate_headers(reservation: Reservation) -> dict[str, str]:
    headers: dict[str, str] = {}
    if reservation.rate_limit is not None:
        headers["X-RateLimit-Limit"] = str(reservation.rate_limit)
        headers["X-RateLimit-Remaining"] = str(reservation.rate_remaining)
        headers["X-RateLimit-Reset"] = str(reservation.rate_reset_s)
    return headers


def _frame(obj: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(obj, separators=(",", ":")).encode() + b"\n\n"


async def _sse(
    stream: ChatStream, request_id: str, alias: str, include_usage: bool
) -> AsyncIterator[bytes]:
    """OpenAI-style server-sent events. A failure after output began is reported as an error
    event followed by [DONE]; it can never be retried or replayed on another route."""
    created = int(time.time())
    base = {
        "id": f"chatcmpl-{request_id}",
        "object": "chat.completion.chunk",
        "created": created,
        "model": alias,
    }
    sent_role = False
    try:
        async for event in stream:
            if isinstance(event, StreamErrorEvent):
                yield _frame(
                    {
                        "error": {"message": _MESSAGES["stream_interrupted"], "code": event.code},
                        "request_id": request_id,
                    }
                )
                break
            delta: dict[str, str] = {}
            if not sent_role:
                delta["role"] = "assistant"
                sent_role = True
            if event.delta:
                delta["content"] = event.delta
            finish = event.finish_reason.value if event.finish_reason else None
            if delta or finish:
                yield _frame(
                    {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                )
        else:
            if include_usage and stream.final_usage is not None:
                u = stream.final_usage
                yield _frame(
                    {
                        **base,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": u.input_tokens,
                            "completion_tokens": u.output_tokens,
                            "total_tokens": u.total_tokens,
                        },
                    }
                )
        yield b"data: [DONE]\n\n"
    finally:
        await stream.aclose()


def _harden(response: Response, *, hsts: bool, request_id: str | None) -> None:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    response.headers["Cache-Control"] = "no-store"
    if hsts:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request_id:
        response.headers["X-Request-ID"] = request_id


def _error(
    status: int,
    code: str,
    request_id: str | None,
    *,
    retry_after_s: int | None = None,
    extra_headers: dict[str, str] | None = None,
    details: list[dict[str, str]] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "error": {"message": _MESSAGES.get(code, _MESSAGES["internal_error"]), "code": code},
        "request_id": request_id,
    }
    if details:
        body["error"]["details"] = details
    headers = dict(extra_headers or {})
    if retry_after_s is not None:
        headers["Retry-After"] = str(retry_after_s)
    return JSONResponse(body, status_code=status, headers=headers)


def create_app(
    *,
    settings: Settings,
    keys: ApiKeyService,
    routing: RoutingSource,
    policy: PolicyEngine,
    usage: UsageSink,
    readiness: Sequence[ReadinessCheck] = (),
    on_shutdown: Sequence[Callable[[], Awaitable[None]]] = (),
    admin_router: APIRouter | None = None,
    pricing: PricingSource | None = None,
    chat: ChatService | None = None,
    metrics: Metrics | None = None,
) -> FastAPI:
    chat = chat or ChatService(
        routing=routing,
        policy=policy,
        usage=usage,
        pricing=pricing,
        workspace_max_concurrency=settings.workspace_max_concurrency,
        stream_max_s=settings.stream_max_s,
        metrics=metrics,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        for hook in on_shutdown:
            await hook()

    app = FastAPI(
        lifespan=lifespan,
        title="Relay",
        debug=False,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET", "POST"],
            allow_headers=["Authorization", "Content-Type"],
            allow_credentials=False,
        )

    def rid(request: Request) -> str | None:
        value = getattr(request.state, "request_id", None)
        return value if isinstance(value, str) else None

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request.state.started = time.perf_counter()
        request.state.request_id = f"req_{secrets.token_hex(12)}"  # never client-supplied
        length = request.headers.get("content-length")
        if length is not None and (not length.isdigit() or int(length) > settings.max_body_bytes):
            response: Response = _error(413, "request_too_large", rid(request))
        else:
            response = await call_next(request)
        _harden(response, hsts=settings.hsts, request_id=rid(request))
        return response

    # ---- exception handlers -------------------------------------------------

    @app.exception_handler(AuthError)
    async def on_auth_error(request: Request, exc: AuthError) -> JSONResponse:
        headers = {"WWW-Authenticate": "Bearer"} if exc.http_status == 401 else None
        return _error(exc.http_status, exc.code, rid(request), extra_headers=headers)

    @app.exception_handler(ApiError)
    async def on_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.http_status, exc.code, rid(request), retry_after_s=exc.retry_after_s)

    @app.exception_handler(PolicyViolation)
    async def on_policy(request: Request, exc: PolicyViolation) -> JSONResponse:
        return _error(exc.http_status, exc.code, rid(request), retry_after_s=exc.retry_after_s)

    @app.exception_handler(RequestValidationError)
    async def on_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Only field paths and error types: input values (prompts) are never echoed.
        details = [
            {"field": ".".join(str(p) for p in e["loc"][1:]), "type": str(e["type"])}
            for e in exc.errors()
        ]
        return _error(400, "invalid_request", rid(request), details=details)

    @app.exception_handler(StarletteHTTPException)
    async def on_http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "not_found" if exc.status_code == 404 else "invalid_request"
        return _error(exc.status_code, code, rid(request))

    @app.exception_handler(StorageError)
    async def on_storage(request: Request, exc: StorageError) -> JSONResponse:
        logger.error("storage_error request_id=%s", rid(request))
        return _error(503, "service_unavailable", rid(request), retry_after_s=5)

    @app.exception_handler(Exception)
    async def on_unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.error("unhandled_error request_id=%s type=%s", rid(request), type(exc).__name__)
        response = _error(500, "internal_error", rid(request))
        _harden(response, hsts=settings.hsts, request_id=rid(request))
        return response

    # ---- auth dependencies --------------------------------------------------

    async def chat_key(request: Request) -> ApiKeyRecord:
        return await keys.authenticate(
            request.headers.get("authorization"), required_scope=SCOPE_CHAT
        )

    async def models_key(request: Request) -> ApiKeyRecord:
        return await keys.authenticate(
            request.headers.get("authorization"), required_scope=SCOPE_MODELS
        )

    # ---- health -------------------------------------------------------------

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready() -> JSONResponse:
        for check in readiness:
            try:
                healthy = await check()
            except Exception:  # noqa: BLE001
                healthy = False
            if not healthy:
                return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"})

    # ---- API ----------------------------------------------------------------

    @app.get("/v1/models")
    async def list_models(key: ApiKeyRecord = Depends(models_key)) -> dict[str, Any]:  # noqa: B008
        allowed = key.allowed_aliases
        engine = await routing.for_workspace(key.workspace_id)
        names = [n for n in engine.alias_names() if allowed is None or n in allowed]
        return {
            "object": "list",
            "data": [{"id": n, "object": "model", "owned_by": "relay"} for n in names],
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(
        body: CompletionRequest,
        request: Request,
        key: ApiKeyRecord = Depends(chat_key),  # noqa: B008
    ) -> Response:
        request_id = rid(request) or "req_unknown"
        started = getattr(request.state, "started", None)
        if body.stream:
            stream, reservation = await chat.run_stream(key, body, request_id, started)
            headers = _rate_headers(reservation)
            headers["X-Accel-Buffering"] = "no"
            return StreamingResponse(
                _sse(
                    stream,
                    request_id,
                    body.model,
                    bool(body.stream_options and body.stream_options.include_usage),
                ),
                media_type="text/event-stream",
                headers=headers,
                background=BackgroundTask(stream.aclose),  # runs even if the body never started
            )
        outcome = await chat.run(key, body, request_id, started)
        resp, reservation = outcome.response, outcome.reservation
        headers = _rate_headers(reservation)
        return JSONResponse(
            {
                "id": f"chatcmpl-{request_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": body.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": resp.output},
                        "finish_reason": resp.finish_reason.value,
                    }
                ],
                "usage": {
                    "prompt_tokens": resp.usage.input_tokens,
                    "completion_tokens": resp.usage.output_tokens,
                    "total_tokens": resp.usage.total_tokens,
                },
            },
            headers=headers,
        )

    if metrics is not None and settings.metrics_token is not None:
        expected = settings.metrics_token.get_secret_value()

        @app.get("/metrics", include_in_schema=False)
        async def metrics_endpoint(request: Request) -> Response:
            supplied = request.headers.get("authorization", "").removeprefix("Bearer ")
            if not hmac.compare_digest(supplied.encode(), expected.encode()):
                return _error(
                    401,
                    "not_authenticated",
                    rid(request),
                    extra_headers={"WWW-Authenticate": "Bearer"},
                )
            return Response(metrics.render(), media_type="text/plain; version=0.0.4")

    @app.exception_handler(AliasNotFoundError)
    async def on_alias(request: Request, exc: AliasNotFoundError) -> JSONResponse:
        return _error(404, "model_not_found", rid(request))

    @app.exception_handler(RoutingError)
    async def on_routing(request: Request, exc: RoutingError) -> JSONResponse:
        status, code = _PROVIDER_STATUS[exc.error.error_class]
        retry = None
        if exc.error.error_class is ErrorClass.RATE_LIMIT:
            retry = int(exc.error.retry_after_s or 1) or 1
        return _error(status, code, rid(request), retry_after_s=retry)

    if admin_router is not None:
        app.include_router(admin_router)

    return app
