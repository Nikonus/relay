"""Admin API: cookie-session auth, CSRF, role checks, audit logging, tenant-scoped data."""

from __future__ import annotations

import asyncio
import platform
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

import jwt
from fastapi import APIRouter, Depends, Query, Request
from jwt import PyJWKClient
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.exc import IntegrityError

from relay.admin.security import digest, digests_match, hash_password, new_token
from relay.admin.service import ROLE_RANK, AdminAuth, SessionPrincipal
from relay.admin.store import AdminStore, AuditEvent, decode_cursor, encode_cursor
from relay.auth.keys import ApiKeyRecord, ApiKeyService
from relay.benchmark.runner import BenchmarkRunner
from relay.benchmark.store import BenchmarkStore, DatasetInUseError, RunAlreadyActiveError
from relay.core.config import Settings
from relay.core.errors import ApiError
from relay.gateway.chat import ChatService
from relay.policy.models import (
    BudgetPeriod,
    BudgetPolicy,
    EnforcementMode,
    RateLimitPolicy,
    TokenLimits,
)
from relay.policy.pricing import PricingCache, PricingEntry, PricingStore
from relay.providers.catalog import provider_options
from relay.providers.credentials import CredentialEncryptionError, encrypt_credential
from relay.providers.types import CompletionRequest, Message, Role
from relay.routing.models import RoutingPolicy
from relay.routing.resolver import DbRoutingResolver
from relay.routing.store import (
    SECRET_REF_PATTERN,
    DuplicateNameError,
    PolicyRoute,
    ProviderConfig,
    RoutingStore,
    StoredPolicy,
)


def _short_email(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _relay_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("relay-gateway")
    except PackageNotFoundError:
        return "dev"


COOKIE = "relay_session"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
MAX_RANGE = timedelta(days=92)
PROVIDER_CACHE_S = 30.0


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginBody(_Body):
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=1, max_length=256)
    workspace_id: str | None = Field(default=None, max_length=128)


class GoogleLoginBody(_Body):
    credential: str = Field(min_length=100, max_length=8192)


class RegisterBody(_Body):
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=12, max_length=256)
    workspace_name: str = Field(min_length=2, max_length=80)


class RateLimitBody(_Body):
    requests: int = Field(ge=1, le=1_000_000)
    window_s: int = Field(ge=1, le=86_400)


class TokenLimitsBody(_Body):
    max_input_tokens: int | None = Field(default=None, ge=1, le=1_000_000)
    max_output_tokens: int | None = Field(default=None, ge=1, le=1_000_000)


class BudgetBody(_Body):
    ceiling_micros: int = Field(ge=0, le=10**12)
    period: Literal["daily", "monthly"] = "monthly"
    mode: Literal["hard", "soft"] = "hard"


Scope = Literal["chat:completions", "models:read"]
_DEFAULT_SCOPES: tuple[Scope, ...] = ("chat:completions", "models:read")


class CreateKeyBody(_Body):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[Scope] = Field(default_factory=lambda: list(_DEFAULT_SCOPES), min_length=1)
    expires_in_days: int | None = Field(default=None, ge=1, le=365)
    allowed_aliases: list[str] | None = Field(default=None, max_length=100)
    rate_limit: RateLimitBody | None = None
    token_limits: TokenLimitsBody | None = None
    budget: BudgetBody | None = None
    max_concurrency: int | None = Field(default=None, ge=1, le=1000)


ALIAS_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
MODEL_ID = r"^[A-Za-z0-9._:/-]{1,128}$"


class ProviderBody(_Body):
    name: str = Field(min_length=1, max_length=64)
    provider: Literal[
        "groq",
        "openrouter",
        "mock",
        "openai",
        "gemini",
        "deepseek",
        "xai",
        "mistral",
        "together",
        "fireworks",
        "cerebras",
    ]
    secret_ref: str | None = Field(default=None, pattern=SECRET_REF_PATTERN)
    api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    allowed_models: list[Annotated[str, Field(pattern=MODEL_ID)]] = Field(
        min_length=1, max_length=50
    )


class CredentialBody(_Body):
    api_key: SecretStr = Field(min_length=1, max_length=4096)


class RouteBody(_Body):
    provider_config_id: str = Field(min_length=1, max_length=64)
    model: str = Field(pattern=MODEL_ID)


class PolicyBody(_Body):
    routes: list[RouteBody] = Field(min_length=1, max_length=8)
    max_attempts: int = Field(default=3, ge=1, le=10)
    max_retries_per_target: int = Field(default=1, ge=0, le=5)
    total_deadline_s: float = Field(default=30.0, gt=0, le=120)
    per_attempt_timeout_s: float = Field(default=10.0, gt=0, le=60)
    fallback_on_auth_failure: bool = False


class PricingBody(_Body):
    provider: Literal[
        "groq",
        "openrouter",
        "mock",
        "openai",
        "gemini",
        "deepseek",
        "xai",
        "mistral",
        "together",
        "fireworks",
        "cerebras",
    ]
    model: str = Field(pattern=MODEL_ID)
    input_micros_per_mtok: int = Field(ge=0, le=10_000_000_000)
    output_micros_per_mtok: int = Field(ge=0, le=10_000_000_000)
    source_url: str | None = Field(default=None, max_length=500, pattern=r"^https://[^\s]+$")
    effective_from: date


class BenchPrompt(_Body):
    prompt: str = Field(min_length=1, max_length=4_000)
    system: str | None = Field(default=None, min_length=1, max_length=2_000)


class DatasetBody(_Body):
    name: str = Field(min_length=1, max_length=100)
    prompts: list[BenchPrompt] = Field(min_length=1, max_length=50)


class BenchRunBody(_Body):
    dataset_id: str = Field(min_length=1, max_length=64)
    aliases: list[str] = Field(min_length=2, max_length=6)
    repetitions: int = Field(default=1, ge=1, le=5)
    max_tokens: int = Field(default=128, ge=1, le=512)
    temperature: float | None = Field(default=None, ge=0, le=2)
    capture_outputs: bool = False
    cost_ceiling_micros: int = Field(ge=0, le=1_000_000_000)
    confirm_requests: int = Field(ge=1)


class RatingBody(_Body):
    rating: int = Field(ge=1, le=5)


MAX_BENCHMARK_REQUESTS = 200
BENCHMARK_NOTE = (
    "Latency, error rate and cost describe behaviour on this dataset only. They do not show that one model is "
    "better. Quality is measured only by the human ratings of outputs you chose to capture."
)


class PlaygroundBody(_Body):
    model: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
    prompt: str = Field(min_length=1, max_length=20_000)
    system: str | None = Field(default=None, min_length=1, max_length=4_000)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int = Field(default=256, ge=1, le=2048)


class MemberRoleBody(_Body):
    role: Literal["owner", "admin", "viewer"]


def key_json(k: ApiKeyRecord) -> dict[str, Any]:
    """Metadata only. The hash and plaintext are never serialized."""
    return {
        "id": k.id,
        "name": k.name,
        "max_concurrency": k.max_concurrency,
        "prefix": k.prefix,
        "scopes": sorted(k.scopes),
        "status": k.status.value,
        "created_at": k.created_at,
        "expires_at": k.expires_at,
        "last_used_at": k.last_used_at,
        "allowed_aliases": sorted(k.allowed_aliases) if k.allowed_aliases is not None else None,
        "rate_limit": {"requests": k.rate_limit.requests, "window_s": k.rate_limit.window_s}
        if k.rate_limit
        else None,
        "token_limits": {
            "max_input_tokens": k.token_limits.max_input_tokens,
            "max_output_tokens": k.token_limits.max_output_tokens,
        },
        "budget": {
            "ceiling_micros": k.budget.ceiling_micros,
            "period": k.budget.period.value,
            "mode": k.budget.mode.value,
        }
        if k.budget
        else None,
    }


def _json(data: Any, status: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
    from fastapi.encoders import jsonable_encoder

    return JSONResponse(jsonable_encoder(data), status_code=status, headers=headers)


def build_admin_router(
    *,
    settings: Settings,
    store: AdminStore,
    auth: AdminAuth,
    keys: ApiKeyService,
    routing_store: RoutingStore,
    resolver: DbRoutingResolver,
    pricing_store: PricingStore,
    pricing_cache: PricingCache,
    chat: ChatService,
    bench_store: BenchmarkStore | None = None,
    bench_runner: BenchmarkRunner | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> APIRouter:
    router = APIRouter(prefix="/admin")
    provider_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}

    def rid(request: Request) -> str:
        return str(getattr(request.state, "request_id", "req_unknown"))

    def check_origin(request: Request) -> None:
        origin = request.headers.get("origin")
        own = f"{request.url.scheme}://{request.url.netloc}"
        if origin is not None and origin != own and origin not in settings.cors_origins:
            raise ApiError("origin_not_allowed", 403)

    async def audit(
        request: Request, principal: SessionPrincipal, action: str, target: str | None, outcome: str
    ) -> None:
        await store.audit(
            AuditEvent(
                action, outcome, principal.workspace_id, principal.user_id, target, rid(request)
            )
        )

    async def session_principal(request: Request) -> SessionPrincipal:
        principal = await auth.authenticate(request.cookies.get(COOKIE))
        if request.method not in SAFE_METHODS:
            check_origin(request)
            token = request.headers.get("x-csrf-token")
            if not token or not digests_match(digest(token), principal.csrf_hash):
                raise ApiError("csrf_failed", 403)
        return principal

    def require(minimum: str) -> Callable[..., Awaitable[SessionPrincipal]]:
        async def dependency(
            request: Request,
            principal: SessionPrincipal = Depends(session_principal),  # noqa: B008
        ) -> SessionPrincipal:
            if ROLE_RANK[principal.role] < ROLE_RANK[minimum]:
                await audit(
                    request,
                    principal,
                    "admin.denied",
                    f"{request.method} {request.url.path}",
                    "denied",
                )
                raise ApiError("forbidden", 403)
            return principal

        return dependency

    viewer, admin = require("viewer"), require("admin")

    # ---- session --------------------------------------------------------------

    @router.post("/auth/register")
    async def register(body: RegisterBody, request: Request) -> JSONResponse:
        """Public signup: every registrant receives a new isolated workspace."""
        check_origin(request)
        email = body.email.strip().lower()
        ip = request.client.host if request.client else "unknown"
        await auth._limit(f"signup:ip:{ip}", 5)
        await auth._limit(f"signup:acct:{_short_email(email)}", 3)
        user_id = f"usr_{secrets.token_hex(8)}"
        workspace_id = f"ws_{secrets.token_hex(10)}"
        try:
            await store.register_workspace_user(
                user_id,
                email,
                hash_password(body.password),
                workspace_id,
                body.workspace_name.strip(),
            )
        except IntegrityError:
            raise ApiError("email_already_registered", 409) from None

        result = await auth.login(email, body.password, workspace_id, ip, rid(request))
        response = _json(
            {
                "csrf_token": result.csrf_token,
                "user": {"id": result.principal.user_id, "email": result.principal.email},
                "workspace_id": result.principal.workspace_id,
                "role": result.principal.role,
            },
            201,
        )
        response.set_cookie(
            COOKIE,
            result.session_token,
            max_age=result.ttl_s,
            httponly=True,
            secure=settings.cookie_secure,
            samesite="strict",
            path="/admin",
        )
        await store.audit(
            AuditEvent("auth.register", "success", workspace_id, user_id, user_id, rid(request))
        )
        return response

    @router.post("/auth/login")
    async def login(body: LoginBody, request: Request) -> JSONResponse:
        check_origin(request)
        ip = request.client.host if request.client else "unknown"
        result = await auth.login(body.email, body.password, body.workspace_id, ip, rid(request))
        response = _json(
            {
                "csrf_token": result.csrf_token,
                "user": {"id": result.principal.user_id, "email": result.principal.email},
                "workspace_id": result.principal.workspace_id,
                "role": result.principal.role,
            }
        )
        response.set_cookie(
            COOKIE,
            result.session_token,
            max_age=result.ttl_s,
            httponly=True,
            secure=settings.cookie_secure,
            samesite="strict",
            path="/admin",
        )
        return response

    @router.get("/auth/google/nonce")
    async def google_nonce(request: Request) -> JSONResponse:
        check_origin(request)
        if not settings.google_client_id:
            raise ApiError("google_sign_in_not_configured", 503)
        nonce = new_token()
        response = _json({"nonce": nonce})
        response.set_cookie(
            "relay_google_nonce",
            nonce,
            max_age=300,
            httponly=True,
            secure=settings.cookie_secure,
            samesite="strict",
            path="/admin/auth/google",
        )
        return response

    @router.post("/auth/google")
    async def google_login(body: GoogleLoginBody, request: Request) -> JSONResponse:
        check_origin(request)
        client_id = settings.google_client_id
        if not client_id:
            raise ApiError("google_sign_in_not_configured", 503)

        def verify_credential() -> dict[str, Any]:
            jwks = PyJWKClient("https://www.googleapis.com/oauth2/v3/certs")
            signing_key = jwks.get_signing_key_from_jwt(body.credential)
            return jwt.decode(
                body.credential,
                signing_key.key,
                algorithms=["RS256"],
                audience=client_id,
                issuer=["accounts.google.com", "https://accounts.google.com"],
                options={"require": ["exp", "iat", "sub", "email", "email_verified"]},
            )

        try:
            claims = await asyncio.to_thread(verify_credential)
        except Exception:
            raise ApiError("invalid_google_credential", 401) from None

        if (
            not request.cookies.get("relay_google_nonce")
            or not secrets.compare_digest(
                str(claims.get("nonce", "")), request.cookies["relay_google_nonce"]
            )
        ):
            raise ApiError("invalid_google_nonce", 401)

        email = str(claims.get("email", "")).strip().lower()
        subject = str(claims.get("sub", "")).strip()
        verified = claims.get("email_verified") is True
        hosted_domain = claims.get("hd")
        # Google is authoritative for Gmail addresses and verified Workspace identities.
        if (
            not subject
            or not email
            or not verified
            or not (
                email.endswith("@gmail.com")
                or (
                    isinstance(hosted_domain, str)
                    and hosted_domain.lower() == email.rsplit("@", 1)[-1]
                )
            )
        ):
            raise ApiError("google_email_not_verified", 403)

        ip = request.client.host if request.client else "unknown"
        await auth._limit(f"login:ip:{ip}", settings.login_ip_limit)
        await auth._limit(f"login:acct:{_short_email(email)}", settings.login_account_limit)

        user = await store.find_user_by_google_subject(subject)
        if user is None:
            user = await store.find_user_by_email(email)
            if user is None:
                user_id = f"usr_{secrets.token_hex(8)}"
                workspace_id = f"ws_{secrets.token_hex(10)}"
                display_name = str(claims.get("name") or email.split("@", 1)[0]).strip()
                workspace_name = f"{display_name[:60] or 'My'} Workspace"
                try:
                    await store.register_workspace_user(
                        user_id,
                        email,
                        hash_password(new_token()),
                        workspace_id,
                        workspace_name,
                    )
                except IntegrityError:
                    # Another first-login request may have created the same email.
                    user = await store.find_user_by_email(email)
                    if user is None:
                        raise ApiError("google_account_conflict", 409) from None
                else:
                    user = await store.find_user_by_email(email)
            if user is None or user.status != "active":
                raise ApiError("invalid_credentials", 401)
            try:
                await store.link_google_identity(user.id, subject)
            except IntegrityError:
                linked = await store.find_user_by_google_subject(subject)
                if linked is None or linked.id != user.id:
                    raise ApiError("google_account_conflict", 409) from None
        if user is None:
            raise ApiError("invalid_credentials", 401)

        result = await auth.login_google(user.id, ip, rid(request))
        response = _json(
            {
                "csrf_token": result.csrf_token,
                "user": {"id": result.principal.user_id, "email": result.principal.email},
                "workspace_id": result.principal.workspace_id,
                "role": result.principal.role,
            }
        )
        response.delete_cookie("relay_google_nonce", path="/admin/auth/google")
        response.set_cookie(
            COOKIE,
            result.session_token,
            max_age=result.ttl_s,
            httponly=True,
            secure=settings.cookie_secure,
            samesite="strict",
            path="/admin",
        )
        return response

    @router.post("/auth/logout")
    async def logout(
        request: Request, principal: SessionPrincipal = Depends(session_principal)
    ) -> JSONResponse:  # noqa: B008
        await auth.logout(principal, rid(request))
        response = _json({"status": "logged_out"})
        response.delete_cookie(COOKIE, path="/admin")
        return response

    @router.get("/me")
    async def me(principal: SessionPrincipal = Depends(viewer)) -> JSONResponse:  # noqa: B008
        return _json(
            {
                "user": {"id": principal.user_id, "email": principal.email},
                "workspace_id": principal.workspace_id,
                "workspace": await store.workspace_info(principal.workspace_id),
                "role": principal.role,
            }
        )

    async def session_only(request: Request) -> SessionPrincipal:
        check_origin(request)
        return await auth.authenticate(request.cookies.get(COOKIE))

    @router.post("/auth/csrf")
    async def refresh_csrf(principal: SessionPrincipal = Depends(session_only)) -> JSONResponse:
        """Issue a fresh CSRF token for this session; the previous one stops working.

        Safe without a token: the cookie is SameSite=Strict, the Origin must match, and a
        cross-site page cannot read the response."""
        token = new_token()
        await store.rotate_csrf(principal.session_hash, digest(token))
        return _json({"csrf_token": token})

    # ---- API keys -------------------------------------------------------------

    @router.get("/api-keys")
    async def list_keys(principal: SessionPrincipal = Depends(viewer)) -> JSONResponse:  # noqa: B008
        records = await keys.list_keys(principal.workspace_id)
        return _json({"data": [key_json(k) for k in records]})

    @router.post("/api-keys")
    async def create_key(
        body: CreateKeyBody,
        request: Request,
        principal: SessionPrincipal = Depends(admin),  # noqa: B008
    ) -> JSONResponse:
        ws = principal.workspace_id
        idem = request.headers.get("idempotency-key")
        if idem is not None and not 8 <= len(idem) <= 128:
            raise ApiError("invalid_request", 400)
        if idem:
            existing = await store.get_idempotent_key(ws, idem)
            if existing:
                return await _replay(existing, principal)

        current = now()
        created = await keys.create_key(
            workspace_id=ws,
            name=body.name,
            max_concurrency=body.max_concurrency,
            scopes=frozenset(body.scopes),
            expires_at=current + timedelta(days=body.expires_in_days)
            if body.expires_in_days
            else None,
            allowed_aliases=frozenset(body.allowed_aliases)
            if body.allowed_aliases is not None
            else None,
            rate_limit=RateLimitPolicy(body.rate_limit.requests, body.rate_limit.window_s)
            if body.rate_limit
            else None,
            token_limits=TokenLimits(
                body.token_limits.max_input_tokens, body.token_limits.max_output_tokens
            )
            if body.token_limits
            else None,
            budget=BudgetPolicy(
                body.budget.ceiling_micros,
                BudgetPeriod(body.budget.period),
                EnforcementMode(body.budget.mode),
            )
            if body.budget
            else None,
        )
        if idem and not await store.put_idempotent_key(ws, idem, created.record.id):
            # A concurrent request with the same Idempotency-Key won; discard ours.
            await keys.revoke(created.record.id, ws)
            winner = await store.get_idempotent_key(ws, idem)
            if winner:
                return await _replay(winner, principal)
        await audit(request, principal, "api_key.create", created.record.id, "success")
        return _json({**key_json(created.record), "plaintext": created.plaintext}, 201)

    async def _replay(key_id: str, principal: SessionPrincipal) -> JSONResponse:
        record = next(
            (k for k in await keys.list_keys(principal.workspace_id) if k.id == key_id), None
        )
        if record is None:
            raise ApiError("key_not_found", 404)
        return _json({**key_json(record), "plaintext": None}, 200, {"Idempotent-Replay": "true"})

    @router.post("/api-keys/{key_id}/revoke")
    async def revoke_key(
        key_id: str, request: Request, principal: SessionPrincipal = Depends(admin)
    ) -> JSONResponse:  # noqa: B008
        if not await keys.revoke(key_id, principal.workspace_id):
            await audit(request, principal, "api_key.revoke", key_id, "not_found")
            raise ApiError("key_not_found", 404)
        await audit(request, principal, "api_key.revoke", key_id, "success")
        return _json({"id": key_id, "status": "revoked"})

    # ---- providers ------------------------------------------------------------

    def provider_json(c: ProviderConfig, status: dict[str, Any] | None) -> dict[str, Any]:
        if c.status != "active":
            runtime = {"health": "unavailable", "reason": "disabled"}
        elif status is None:
            runtime = {"health": "unavailable", "reason": "secret_not_provisioned"}
        else:
            runtime = {
                "health": status["health"],
                "health_error_class": status["health_error_class"],
                "circuit": status["circuit"],
            }
        return {
            "id": c.id,
            "name": c.name,
            "provider": c.provider,
            "status": c.status,
            "secret_ref": c.secret_ref,  # the variable NAME; its value is never exposed
            "secret_configured": (
                resolver.secret_present(c.secret_ref)
                if c.secret_ref
                else c.encrypted_api_key is not None
            ),
            "allowed_models": list(c.allowed_models),
            "created_at": c.created_at,
            **runtime,
        }

    async def runtime_status(workspace_id: str) -> dict[str, dict[str, Any]]:
        cached = provider_cache.get(workspace_id)
        if cached and time.monotonic() - cached[0] <= PROVIDER_CACHE_S:
            return cached[1]
        data = await resolver.provider_status(workspace_id)
        provider_cache[workspace_id] = (time.monotonic(), data)
        return data

    def changed(workspace_id: str) -> None:
        resolver.invalidate(workspace_id)
        provider_cache.pop(workspace_id, None)

    @router.get("/providers/catalog")
    async def provider_catalog(principal: SessionPrincipal = Depends(viewer)) -> JSONResponse:
        return _json({"data": provider_options()})

    @router.get("/providers")
    async def providers(principal: SessionPrincipal = Depends(viewer)) -> JSONResponse:
        configs = await routing_store.list_providers(principal.workspace_id)
        status = await runtime_status(principal.workspace_id)
        return _json({"data": [provider_json(c, status.get(c.id)) for c in configs]})

    @router.post("/providers")
    async def create_provider(
        body: ProviderBody, request: Request, principal: SessionPrincipal = Depends(admin)
    ) -> JSONResponse:
        is_mock = body.provider == "mock"
        has_legacy_ref = body.secret_ref is not None
        has_api_key = body.api_key is not None
        if (
            (is_mock and (has_legacy_ref or has_api_key))
            or (not is_mock and has_legacy_ref == has_api_key)
            or (has_legacy_ref and body.provider not in {"groq", "openrouter"})
        ):
            raise ApiError("invalid_request", 400)
        encrypted_key = None
        if has_api_key:
            try:
                encryption_key = (
                    settings.encryption_key.get_secret_value() if settings.encryption_key else None
                )
                encrypted_key = encrypt_credential(
                    body.api_key.get_secret_value() if body.api_key else "", encryption_key
                )
            except CredentialEncryptionError:
                raise ApiError("service_unavailable", 503) from None
        try:
            config = await routing_store.create_provider(
                principal.workspace_id,
                body.name,
                body.provider,
                body.secret_ref,
                body.allowed_models,
                encrypted_api_key=encrypted_key,
            )
        except DuplicateNameError:
            raise ApiError("name_conflict", 409) from None
        changed(principal.workspace_id)
        await audit(request, principal, "provider.create", config.id, "success")
        return _json(provider_json(config, None), 201)

    async def set_status(
        request: Request, principal: SessionPrincipal, config_id: str, status: str
    ) -> JSONResponse:
        config = await routing_store.set_provider_status(principal.workspace_id, config_id, status)
        if config is None:
            await audit(request, principal, f"provider.{status}", config_id, "not_found")
            raise ApiError("provider_not_found", 404)
        changed(principal.workspace_id)
        await audit(request, principal, f"provider.{status}", config_id, "success")
        return _json(provider_json(config, None))

    @router.post("/providers/{config_id}/test")
    async def test_provider(
        config_id: str, request: Request, principal: SessionPrincipal = Depends(admin)
    ) -> JSONResponse:
        configs = {c.id: c for c in await routing_store.list_providers(principal.workspace_id)}
        config = configs.get(config_id)
        if config is None:
            raise ApiError("provider_not_found", 404)
        if config.status != "active":
            return _json({"id": config_id, "health": "unavailable", "reason": "disabled"}, 409)
        changed(principal.workspace_id)
        status = (await runtime_status(principal.workspace_id)).get(config_id)
        if status is None:
            result = {"id": config_id, "health": "unavailable", "reason": "credential_unavailable"}
        else:
            result = {"id": config_id, **status}
        await audit(
            request,
            principal,
            "provider.test",
            config_id,
            "success" if result["health"] == "healthy" else "failed",
        )
        return _json(result)

    @router.put("/providers/{config_id}/credential")
    async def replace_provider_credential(
        config_id: str,
        body: CredentialBody,
        request: Request,
        principal: SessionPrincipal = Depends(admin),
    ) -> JSONResponse:
        configs = {c.id: c for c in await routing_store.list_providers(principal.workspace_id)}
        config = configs.get(config_id)
        if config is None:
            raise ApiError("provider_not_found", 404)
        if config.provider == "mock":
            raise ApiError("invalid_request", 400)
        try:
            encryption_key = (
                settings.encryption_key.get_secret_value() if settings.encryption_key else None
            )
            encrypted_key = encrypt_credential(body.api_key.get_secret_value(), encryption_key)
        except CredentialEncryptionError:
            raise ApiError("service_unavailable", 503) from None
        updated = await routing_store.update_provider_credential(
            principal.workspace_id, config_id, encrypted_key
        )
        if updated is None:
            raise ApiError("provider_not_found", 404)
        changed(principal.workspace_id)
        await audit(request, principal, "provider.credential.replace", config_id, "success")
        return _json(provider_json(updated, None))

    @router.delete("/providers/{config_id}")
    async def delete_provider(
        config_id: str, request: Request, principal: SessionPrincipal = Depends(admin)
    ) -> JSONResponse:
        if await routing_store.provider_in_use(principal.workspace_id, config_id):
            raise ApiError("provider_in_use", 409)
        if not await routing_store.delete_provider(principal.workspace_id, config_id):
            raise ApiError("provider_not_found", 404)
        changed(principal.workspace_id)
        await audit(request, principal, "provider.delete", config_id, "success")
        return _json({"id": config_id, "status": "deleted"})

    @router.post("/providers/{config_id}/disable")
    async def disable_provider(
        config_id: str, request: Request, principal: SessionPrincipal = Depends(admin)
    ) -> JSONResponse:
        return await set_status(request, principal, config_id, "disabled")

    @router.post("/providers/{config_id}/enable")
    async def enable_provider(
        config_id: str, request: Request, principal: SessionPrincipal = Depends(admin)
    ) -> JSONResponse:
        return await set_status(request, principal, config_id, "active")

    # ---- routing policies -------------------------------------------------------

    def policy_json(p: StoredPolicy) -> dict[str, Any]:
        return {
            "id": p.id,
            "alias": p.alias,
            "version": p.version,
            "is_active": p.is_active,
            "routes": [
                {"provider_config_id": r.provider_config_id, "model": r.model} for r in p.routes
            ],
            "max_attempts": p.policy.max_attempts,
            "max_retries_per_target": p.policy.max_retries_per_target,
            "total_deadline_s": p.policy.total_deadline_s,
            "per_attempt_timeout_s": p.policy.per_attempt_timeout_s,
            "fallback_on_auth_failure": p.policy.fallback_on_auth_failure,
            "created_by": p.created_by,
            "created_at": p.created_at,
        }

    @router.get("/routing-policies")
    async def list_policies(principal: SessionPrincipal = Depends(viewer)) -> JSONResponse:
        return _json(
            {
                "data": [
                    policy_json(p)
                    for p in await routing_store.active_policies(principal.workspace_id)
                ]
            }
        )

    @router.get("/routing-policies/{alias}/versions")
    async def policy_versions(
        alias: str, principal: SessionPrincipal = Depends(viewer)
    ) -> JSONResponse:
        return _json(
            {
                "data": [
                    policy_json(p)
                    for p in await routing_store.policy_versions(principal.workspace_id, alias)
                ]
            }
        )

    @router.put("/routing-policies/{alias}")
    async def put_policy(
        alias: str, body: PolicyBody, request: Request, principal: SessionPrincipal = Depends(admin)
    ) -> JSONResponse:
        if not ALIAS_RE.match(alias):
            raise ApiError("invalid_request", 400)
        ws = principal.workspace_id
        configs = {c.id: c for c in await routing_store.list_providers(ws) if c.status == "active"}
        seen: set[tuple[str, str]] = set()
        for route in body.routes:
            config = configs.get(route.provider_config_id)
            key = (route.provider_config_id, route.model)
            if config is None or route.model not in config.allowed_models or key in seen:
                raise ApiError("invalid_route", 400)
            seen.add(key)
        try:
            policy = RoutingPolicy(
                max_attempts=body.max_attempts,
                max_retries_per_target=body.max_retries_per_target,
                total_deadline_s=body.total_deadline_s,
                per_attempt_timeout_s=body.per_attempt_timeout_s,
                fallback_on_auth_failure=body.fallback_on_auth_failure,
            )
        except ValueError:
            raise ApiError("invalid_request", 400) from None
        stored = await routing_store.put_policy(
            ws,
            alias,
            [PolicyRoute(r.provider_config_id, r.model) for r in body.routes],
            policy,
            principal.user_id,
        )
        changed(ws)
        await audit(
            request, principal, "routing_policy.put", f"{alias}@v{stored.version}", "success"
        )
        return _json(policy_json(stored))

    # ---- pricing catalog --------------------------------------------------------

    def price_json(e: PricingEntry) -> dict[str, Any]:
        return {
            "id": e.id,
            "provider": e.provider,
            "model": e.model,
            "version": e.version,
            "input_micros_per_mtok": e.input_micros_per_mtok,
            "output_micros_per_mtok": e.output_micros_per_mtok,
            "currency": e.currency,
            "source_url": e.source_url,
            "effective_from": e.effective_from,
            "created_by": e.created_by,
            "created_at": e.created_at,
        }

    @router.get("/pricing")
    async def pricing_current(principal: SessionPrincipal = Depends(viewer)) -> JSONResponse:
        entries = await pricing_store.current(principal.workspace_id, now().date())
        return _json(
            {
                "currency": "USD",
                "unit": "micro-USD per million tokens",
                "data": [price_json(e) for e in entries],
            }
        )

    @router.get("/pricing/history")
    async def pricing_history(
        provider: Literal["groq", "openrouter", "mock"],
        model: str = Query(pattern=MODEL_ID),
        principal: SessionPrincipal = Depends(viewer),
    ) -> JSONResponse:
        rows = await pricing_store.history(principal.workspace_id, provider, model)
        return _json({"data": [price_json(e) for e in rows]})

    @router.post("/pricing")
    async def add_pricing(
        body: PricingBody, request: Request, principal: SessionPrincipal = Depends(admin)
    ) -> JSONResponse:
        today = now().date()
        if body.provider != "mock" and body.source_url is None:
            raise ApiError("invalid_request", 400)  # real providers need a documented source
        if not date(2020, 1, 1) <= body.effective_from <= today + timedelta(days=365):
            raise ApiError("invalid_request", 400)
        entry = await pricing_store.add(
            principal.workspace_id,
            body.provider,
            body.model,
            body.input_micros_per_mtok,
            body.output_micros_per_mtok,
            body.source_url,
            body.effective_from,
            principal.user_id,
        )
        pricing_cache.invalidate(principal.workspace_id)
        await audit(
            request,
            principal,
            "pricing.add",
            f"{entry.provider}/{entry.model}@v{entry.version}",
            "success",
        )
        return _json(price_json(entry), 201)

    # ---- usage & requests -----------------------------------------------------

    def window(start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
        end = end or now()
        start = start or end - timedelta(days=7)
        if start >= end or end - start > MAX_RANGE:
            raise ApiError("invalid_range", 400)
        return start, end

    @router.get("/usage")
    async def usage(
        start: datetime | None = Query(default=None, alias="from"),
        end: datetime | None = Query(default=None, alias="to"),
        bucket: Literal["hour", "day"] = "day",
        group_by: Literal["none", "provider", "model", "key"] = "none",
        principal: SessionPrincipal = Depends(viewer),  # noqa: B008
    ) -> JSONResponse:
        s, e = window(start, end)
        rows = await store.usage_summary(principal.workspace_id, s, e, bucket, group_by)
        return _json(
            {
                "from": s,
                "to": e,
                "bucket": bucket,
                "group_by": group_by,
                "cost_is_estimate": True,
                "data": rows,
            }
        )

    @router.get("/requests")
    async def requests_list(
        limit: int = Query(default=50, ge=1, le=100),
        cursor: str | None = None,
        status: Literal["success", "error", "rejected"] | None = None,
        provider: str | None = Query(default=None, max_length=64),
        alias: str | None = Query(default=None, max_length=128),
        key_id: str | None = Query(default=None, max_length=64),
        start: datetime | None = Query(default=None, alias="from"),
        end: datetime | None = Query(default=None, alias="to"),
        principal: SessionPrincipal = Depends(viewer),  # noqa: B008
    ) -> JSONResponse:
        decoded = None
        if cursor is not None:
            decoded = decode_cursor(cursor)
            if decoded is None:
                raise ApiError("invalid_cursor", 400)
        if start and end and start >= end:
            raise ApiError("invalid_range", 400)
        rows, nxt = await store.list_requests(
            principal.workspace_id,
            limit=limit,
            cursor=decoded,
            status=status,
            provider=provider,
            alias=alias,
            key_id=key_id,
            start=start,
            end=end,
        )
        return _json({"data": rows, "next_cursor": encode_cursor(*nxt) if nxt else None})

    @router.get("/requests/{request_id}")
    async def request_detail(
        request_id: str, principal: SessionPrincipal = Depends(viewer)
    ) -> JSONResponse:  # noqa: B008
        row = await store.get_request(principal.workspace_id, request_id)
        if row is None:
            raise ApiError("request_not_found", 404)
        return _json(row)

    @router.get("/models")
    async def models(principal: SessionPrincipal = Depends(viewer)) -> JSONResponse:
        engine = await resolver.for_workspace(principal.workspace_id)
        return _json(
            {
                "data": [
                    {"alias": a, "policy_version": engine.alias_version(a)}
                    for a in engine.alias_names()
                ]
            }
        )

    # ---- overview ---------------------------------------------------------------

    DEFINITIONS = {
        "requests": "Gateway requests recorded in the range, including rejected ones.",
        "success_rate": "Successful requests divided by all requests.",
        "error_rate": "Requests that reached routing and failed, divided by all requests.",
        "rejected": "Requests stopped before any provider call (policy, rate limit, budget, concurrency).",
        "fallback_rate": "Requests served by a route other than the first one tried.",
        "latency_ms": "Total request duration measured by the gateway, including provider time.",
        "gateway_overhead_ms": "Total duration minus the sum of provider attempt durations.",
        "cost_micros": "Estimated cost in micro-USD from the pricing catalog. Not an invoice.",
        "unpriced_requests": "Successful requests with no matching catalog price; counted as zero cost.",
    }

    @router.get("/overview")
    async def overview(
        start: datetime | None = Query(default=None, alias="from"),
        end: datetime | None = Query(default=None, alias="to"),
        principal: SessionPrincipal = Depends(viewer),
    ) -> JSONResponse:
        s, e = window(start, end)
        data = await store.overview(principal.workspace_id, s, e)
        configs = await routing_store.list_providers(principal.workspace_id)
        status = await runtime_status(principal.workspace_id)
        return _json(
            {
                "from": s,
                "to": e,
                "cost_is_estimate": True,
                **data,
                "providers": [provider_json(c, status.get(c.id)) for c in configs],
                "definitions": DEFINITIONS,
            }
        )

    # ---- playground -------------------------------------------------------------

    async def playground_key(workspace_id: str) -> ApiKeyRecord:
        for k in await keys.list_keys(workspace_id):
            if k.name == "playground" and k.status.value == "active":
                return k
        created = await keys.create_key(
            workspace_id=workspace_id,
            name="playground",
            scopes=frozenset({"chat:completions"}),
            rate_limit=RateLimitPolicy(30, 60),
            max_concurrency=4,
        )  # the plaintext is discarded; this key is only used in-process
        return created.record

    @router.post("/playground/run")
    async def playground_run(
        body: PlaygroundBody, request: Request, principal: SessionPrincipal = Depends(admin)
    ) -> JSONResponse:
        key = await playground_key(principal.workspace_id)
        messages = ([Message(role=Role.SYSTEM, content=body.system)] if body.system else []) + [
            Message(role=Role.USER, content=body.prompt)
        ]
        completion = CompletionRequest(
            model=body.model,
            messages=messages,
            temperature=body.temperature,
            max_tokens=body.max_tokens,
        )
        try:
            outcome = await chat.run(
                key, completion, rid(request), getattr(request.state, "started", None)
            )
        except Exception:
            await audit(request, principal, "playground.run", body.model, "failure")
            raise
        await audit(request, principal, "playground.run", body.model, "success")
        resp = outcome.response
        return _json(
            {
                "request_id": outcome.request_id,
                "output": resp.output,
                "finish_reason": resp.finish_reason.value,
                "provider": resp.provider,
                "provider_model": outcome.result.attempts[-1].model,
                "usage": {
                    "input_tokens": resp.usage.input_tokens,
                    "output_tokens": resp.usage.output_tokens,
                    "total_tokens": resp.usage.total_tokens,
                },
                "duration_ms": round(outcome.total_ms, 3),
                "gateway_overhead_ms": round(outcome.overhead_ms, 3),
                "estimated_cost_micros": outcome.cost_micros,
                "cost_source": outcome.cost_source,
                "routing_policy_version": outcome.policy_version,
                "fallback_used": outcome.result.fallback_used,
                "trace": list(outcome.trace),
            }
        )

    # ---- members ----------------------------------------------------------------

    owner = require("owner")

    @router.get("/members")
    async def members(principal: SessionPrincipal = Depends(admin)) -> JSONResponse:
        return _json({"data": await store.list_members(principal.workspace_id)})

    async def change(
        request: Request, principal: SessionPrincipal, user_id: str, role: str | None
    ) -> JSONResponse:
        outcome = await store.change_member(principal.workspace_id, user_id, role)
        action = "member.remove" if role is None else "member.role"
        await audit(request, principal, action, f"{user_id}:{role or 'removed'}", outcome)
        if outcome == "not_found":
            raise ApiError("member_not_found", 404)
        if outcome == "last_owner":
            raise ApiError("last_owner", 409)
        return _json(
            {"user_id": user_id, "role": role, "status": "removed" if role is None else "updated"}
        )

    @router.put("/members/{user_id}/role")
    async def set_role(
        user_id: str,
        body: MemberRoleBody,
        request: Request,
        principal: SessionPrincipal = Depends(owner),
    ) -> JSONResponse:
        return await change(request, principal, user_id, body.role)

    @router.delete("/members/{user_id}")
    async def remove_member(
        user_id: str, request: Request, principal: SessionPrincipal = Depends(owner)
    ) -> JSONResponse:
        return await change(request, principal, user_id, None)

    # ---- benchmark lab -----------------------------------------------------------

    if bench_store is not None and bench_runner is not None:
        bstore, runner = bench_store, bench_runner

        async def reconcile(ws: str, run: dict[str, Any]) -> dict[str, Any]:
            """A run marked running with no live task was cut off by a restart."""
            if run["status"] == "running" and not runner.is_active(run["id"]):
                await bstore.finish_run(ws, run["id"], "interrupted")
                return {**run, "status": "interrupted"}
            return run

        @router.post("/benchmarks/datasets")
        async def create_dataset(
            body: DatasetBody, request: Request, principal: SessionPrincipal = Depends(admin)
        ) -> JSONResponse:
            prompts = [
                {"id": f"p{i + 1}", **p.model_dump(exclude_none=True)}
                for i, p in enumerate(body.prompts)
            ]
            ds = await bstore.create_dataset(
                principal.workspace_id, body.name, prompts, principal.user_id
            )
            await audit(
                request,
                principal,
                "benchmark.dataset.create",
                f"{ds['name']}@v{ds['version']}",
                "success",
            )
            return _json(ds, 201)

        @router.get("/benchmarks/datasets")
        async def list_datasets(principal: SessionPrincipal = Depends(viewer)) -> JSONResponse:
            return _json({"data": await bstore.list_datasets(principal.workspace_id)})

        @router.get("/benchmarks/datasets/{dataset_id}")
        async def get_dataset(
            dataset_id: str, principal: SessionPrincipal = Depends(viewer)
        ) -> JSONResponse:
            ds = await bstore.get_dataset(principal.workspace_id, dataset_id)
            if ds is None:
                raise ApiError("dataset_not_found", 404)
            return _json(ds)

        @router.delete("/benchmarks/datasets/{dataset_id}")
        async def delete_dataset(
            dataset_id: str, request: Request, principal: SessionPrincipal = Depends(admin)
        ) -> JSONResponse:
            try:
                deleted = await bstore.delete_dataset(principal.workspace_id, dataset_id)
            except DatasetInUseError:
                raise ApiError("dataset_in_use", 409) from None
            if not deleted:
                raise ApiError("dataset_not_found", 404)
            await audit(request, principal, "benchmark.dataset.delete", dataset_id, "success")
            return _json({"id": dataset_id, "status": "deleted"})

        @router.post("/benchmarks")
        async def start_benchmark(
            body: BenchRunBody, request: Request, principal: SessionPrincipal = Depends(admin)
        ) -> JSONResponse:
            ws = principal.workspace_id
            dataset = await bstore.get_dataset(ws, body.dataset_id)
            if dataset is None:
                raise ApiError("dataset_not_found", 404)
            if len(set(body.aliases)) != len(body.aliases):
                raise ApiError("invalid_request", 400)
            engine = await resolver.for_workspace(ws)
            if any(engine.get_alias(a) is None for a in body.aliases):
                raise ApiError("model_not_found", 404)
            planned = len(dataset["prompts"]) * len(body.aliases) * body.repetitions
            if planned > MAX_BENCHMARK_REQUESTS:
                raise ApiError("benchmark_too_large", 400)
            if body.confirm_requests != planned:
                raise ApiError("confirmation_required", 400)
            environment = {
                "relay_version": _relay_version(),
                "python": platform.python_version(),
                "platform": f"{platform.system()} {platform.machine()}",
                "started_at": now().isoformat(),
                "aliases": [
                    {
                        "alias": a,
                        "policy_version": engine.alias_version(a),
                        "routes": [
                            {"provider": engine.adapter_name(t.provider), "model": t.model}
                            for t in (engine.get_alias(a).targets if engine.get_alias(a) else ())  # type: ignore[union-attr]
                        ],
                    }
                    for a in body.aliases
                ],
            }
            try:
                run = await bstore.create_run(
                    ws,
                    dataset,
                    {
                        "aliases": body.aliases,
                        "repetitions": body.repetitions,
                        "max_tokens": body.max_tokens,
                        "temperature": body.temperature,
                        "capture_outputs": body.capture_outputs,
                        "cost_ceiling_micros": body.cost_ceiling_micros,
                        "planned_requests": planned,
                        "environment": environment,
                    },
                    principal.user_id,
                )
            except RunAlreadyActiveError:
                raise ApiError("benchmark_running", 409) from None
            runner.launch(run, dataset["prompts"], ws)
            await audit(request, principal, "benchmark.run.start", run["id"], "success")
            return _json(run, 201)

        @router.get("/benchmarks")
        async def list_benchmarks(principal: SessionPrincipal = Depends(viewer)) -> JSONResponse:
            runs = [
                await reconcile(principal.workspace_id, r)
                for r in await bstore.list_runs(principal.workspace_id)
            ]
            return _json({"data": runs})

        @router.get("/benchmarks/{run_id}")
        async def get_benchmark(
            run_id: str, principal: SessionPrincipal = Depends(viewer)
        ) -> JSONResponse:
            run = await bstore.get_run(principal.workspace_id, run_id)
            if run is None:
                raise ApiError("benchmark_not_found", 404)
            run = await reconcile(principal.workspace_id, run)
            aggregates = await bstore.aggregates(principal.workspace_id, run_id)
            return _json({"run": run, "aggregates": aggregates, "note": BENCHMARK_NOTE})

        @router.get("/benchmarks/{run_id}/results")
        async def benchmark_results(
            run_id: str,
            alias: str | None = Query(default=None, max_length=64),
            prompt_id: str | None = Query(default=None, max_length=16),
            principal: SessionPrincipal = Depends(viewer),
        ) -> JSONResponse:
            if await bstore.get_run(principal.workspace_id, run_id) is None:
                raise ApiError("benchmark_not_found", 404)
            return _json(
                {"data": await bstore.results(principal.workspace_id, run_id, alias, prompt_id)}
            )

        @router.post("/benchmarks/{run_id}/cancel")
        async def cancel_benchmark(
            run_id: str, request: Request, principal: SessionPrincipal = Depends(admin)
        ) -> JSONResponse:
            ws = principal.workspace_id
            if await bstore.get_run(ws, run_id) is None:
                raise ApiError("benchmark_not_found", 404)
            if not await bstore.request_cancel(ws, run_id):
                raise ApiError("not_running", 409)
            await audit(request, principal, "benchmark.run.cancel", run_id, "success")
            return _json({"id": run_id, "status": "cancelled"})

        @router.put("/benchmarks/{run_id}/results/{result_id}/rating")
        async def rate_result(
            run_id: str,
            result_id: str,
            body: RatingBody,
            request: Request,
            principal: SessionPrincipal = Depends(admin),
        ) -> JSONResponse:
            if not await bstore.rate(
                principal.workspace_id, run_id, result_id, body.rating, principal.user_id
            ):
                raise ApiError("result_not_found", 404)
            await audit(
                request, principal, "benchmark.result.rate", f"{run_id}/{result_id}", "success"
            )
            return _json({"id": result_id, "rating": body.rating})

        @router.delete("/benchmarks/{run_id}")
        async def delete_benchmark(
            run_id: str, request: Request, principal: SessionPrincipal = Depends(admin)
        ) -> JSONResponse:
            ws = principal.workspace_id
            if await bstore.get_run(ws, run_id) is None:
                raise ApiError("benchmark_not_found", 404)
            if not await bstore.delete_run(ws, run_id):
                raise ApiError("benchmark_running", 409)
            await audit(request, principal, "benchmark.run.delete", run_id, "success")
            return _json({"id": run_id, "status": "deleted"})

    # ---- audit ----------------------------------------------------------------

    @router.get("/audit")
    async def audit_log(
        limit: int = Query(default=100, ge=1, le=500), principal: SessionPrincipal = Depends(admin)
    ) -> JSONResponse:  # noqa: B008
        return _json({"data": await store.audit_events(principal.workspace_id, limit)})

    return router
