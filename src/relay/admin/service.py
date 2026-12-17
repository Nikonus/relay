"""Login, session resolution and logout."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from relay.admin.security import digest, digests_match, new_token, verify_password
from relay.admin.store import AdminStore, AuditEvent
from relay.core.errors import ApiError
from relay.policy.counters import CounterStore, CounterStoreError

ROLE_RANK = {"viewer": 1, "admin": 2, "owner": 3}
LOGIN_WINDOW_S = 300


@dataclass(frozen=True, slots=True)
class SessionPrincipal:
    user_id: str
    email: str
    workspace_id: str
    role: str
    csrf_hash: str
    session_hash: str


@dataclass(frozen=True, slots=True)
class LoginResult:
    session_token: str
    csrf_token: str
    principal: SessionPrincipal
    ttl_s: int


def _short(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


class AdminAuth:
    def __init__(
        self,
        store: AdminStore,
        counters: CounterStore,
        *,
        ttl_s: int,
        ip_limit: int,
        account_limit: int,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._counters = counters
        self._ttl_s = ttl_s
        self._ip_limit = ip_limit
        self._account_limit = account_limit
        self._now = now

    async def _limit(self, key: str, limit: int) -> None:
        try:
            result = await self._counters.incr(key, LOGIN_WINDOW_S)
        except CounterStoreError:
            raise ApiError("policy_unavailable", 503) from None  # fail closed on login
        if result.count > limit:
            raise ApiError("login_rate_limited", 429, retry_after_s=result.reset_in_s)

    async def login(
        self,
        email: str,
        password: str,
        requested_workspace: str | None,
        client_ip: str,
        correlation_id: str,
    ) -> LoginResult:
        email = email.strip().lower()
        await self._limit(f"login:ip:{client_ip}", self._ip_limit)
        await self._limit(f"login:acct:{_short(email)}", self._account_limit)

        user = await self._store.find_user_by_email(email)
        valid = verify_password(user.password_hash if user else None, password)
        memberships = await self._store.memberships(user.id) if user and valid else []
        workspace_id = role = None
        if user and valid and user.status == "active":
            chosen = [m for m in memberships if requested_workspace in (None, m[0])]
            if chosen:
                workspace_id, role = chosen[0]

        if not (user and workspace_id and role):
            await self._store.audit(
                AuditEvent(
                    "auth.login", "failure", target=_short(email), correlation_id=correlation_id
                )
            )
            raise ApiError("invalid_credentials", 401)

        token, csrf = new_token(), new_token()
        await self._store.create_session(
            digest(token),
            user.id,
            workspace_id,
            digest(csrf),
            self._now() + timedelta(seconds=self._ttl_s),
        )
        await self._store.audit(
            AuditEvent("auth.login", "success", workspace_id, user.id, user.id, correlation_id)
        )
        principal = SessionPrincipal(
            user.id, user.email, workspace_id, role, digest(csrf), digest(token)
        )
        return LoginResult(token, csrf, principal, self._ttl_s)

    async def login_google(
        self,
        user_id: str,
        client_ip: str,
        correlation_id: str,
    ) -> LoginResult:
        user = await self._store.get_user(user_id)
        if user is None or user.status != "active":
            raise ApiError("invalid_credentials", 401)
        await self._limit(f"login:ip:{client_ip}", self._ip_limit)
        await self._limit(f"login:acct:{_short(user.email)}", self._account_limit)
        memberships = await self._store.memberships(user.id)
        if not memberships:
            raise ApiError("invalid_credentials", 401)
        workspace_id, role = memberships[0]
        token, csrf = new_token(), new_token()
        await self._store.create_session(
            digest(token),
            user.id,
            workspace_id,
            digest(csrf),
            self._now() + timedelta(seconds=self._ttl_s),
        )
        await self._store.audit(
            AuditEvent("auth.google_login", "success", workspace_id, user.id, user.id, correlation_id)
        )
        principal = SessionPrincipal(
            user.id, user.email, workspace_id, role, digest(csrf), digest(token)
        )
        return LoginResult(token, csrf, principal, self._ttl_s)

    async def authenticate(self, token: str | None) -> SessionPrincipal:
        if not token:
            raise ApiError("not_authenticated", 401)
        token_hash = digest(token)
        session = await self._store.get_session(token_hash)
        if (
            session is None
            or not digests_match(token_hash, token_hash)
            or session.expires_at <= self._now()
        ):
            raise ApiError("not_authenticated", 401)
        # Identity and role are re-read on every request; the cookie proves nothing else.
        user = await self._store.get_user(session.user_id)
        role = await self._store.role_in_workspace(session.workspace_id, session.user_id)
        if user is None or user.status != "active" or role is None:
            await self._store.delete_session(token_hash)
            raise ApiError("not_authenticated", 401)
        return SessionPrincipal(
            user.id, user.email, session.workspace_id, role, session.csrf_hash, token_hash
        )

    async def logout(self, principal: SessionPrincipal, correlation_id: str) -> None:
        await self._store.delete_session(principal.session_hash)
        await self._store.audit(
            AuditEvent(
                "auth.logout",
                "success",
                principal.workspace_id,
                principal.user_id,
                principal.user_id,
                correlation_id,
            )
        )
