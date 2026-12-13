"""Gateway API keys: generation, HMAC hashing, verification, revocation.

Format: rl_<8 hex prefix>_<48 hex secret>. Only the prefix and an HMAC-SHA256
digest (keyed with a server-side pepper) are stored; the plaintext exists once,
in the creation response. Gateway keys are a separate credential system from
dashboard user sessions.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from pydantic import SecretStr

from relay.policy.models import BudgetPolicy, KeyPolicy, RateLimitPolicy, TokenLimits

SCOPE_CHAT = "chat:completions"
SCOPE_MODELS = "models:read"
ALL_SCOPES = frozenset({SCOPE_CHAT, SCOPE_MODELS})

_KEY_RE = re.compile(r"^rl_([0-9a-f]{8})_([0-9a-f]{48})$")
_MAX_PREFIX_RETRIES = 5


class KeyStatus(StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"


@dataclass(frozen=True, slots=True)
class ApiKeyRecord:
    id: str
    workspace_id: str
    prefix: str
    key_hash: str
    scopes: frozenset[str]
    status: KeyStatus
    created_at: datetime
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    allowed_aliases: frozenset[str] | None = None
    rate_limit: RateLimitPolicy | None = None
    token_limits: TokenLimits = field(default_factory=TokenLimits)
    budget: BudgetPolicy | None = None
    name: str | None = None
    max_concurrency: int | None = None

    def policy(self) -> KeyPolicy:
        return KeyPolicy(
            key_id=self.id,
            workspace_id=self.workspace_id,
            allowed_aliases=self.allowed_aliases,
            rate_limit=self.rate_limit,
            token_limits=self.token_limits,
            budget=self.budget,
        )


@dataclass(frozen=True, slots=True)
class CreatedKey:
    record: ApiKeyRecord
    plaintext: str  # shown exactly once


class AuthError(Exception):
    def __init__(self, code: str, http_status: int) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status


class DuplicatePrefixError(Exception):
    pass


class KeyRepository(Protocol):
    async def create(self, record: ApiKeyRecord) -> None: ...
    async def get_by_prefix(self, prefix: str) -> ApiKeyRecord | None: ...
    async def list_for_workspace(self, workspace_id: str) -> list[ApiKeyRecord]: ...
    async def revoke(self, key_id: str, workspace_id: str) -> bool: ...
    async def touch_last_used(self, key_id: str, workspace_id: str, at: datetime) -> None: ...


class InMemoryKeyRepository:
    def __init__(self) -> None:
        self._by_id: dict[str, ApiKeyRecord] = {}
        self._by_prefix: dict[str, str] = {}

    async def create(self, record: ApiKeyRecord) -> None:
        if record.prefix in self._by_prefix:
            raise DuplicatePrefixError
        self._by_id[record.id] = record
        self._by_prefix[record.prefix] = record.id

    async def get_by_prefix(self, prefix: str) -> ApiKeyRecord | None:
        key_id = self._by_prefix.get(prefix)
        return self._by_id.get(key_id) if key_id else None

    async def list_for_workspace(self, workspace_id: str) -> list[ApiKeyRecord]:
        return [r for r in self._by_id.values() if r.workspace_id == workspace_id]

    async def revoke(self, key_id: str, workspace_id: str) -> bool:
        record = self._by_id.get(key_id)
        if record is None or record.workspace_id != workspace_id:
            return False  # cross-tenant ids look identical to missing ones
        self._by_id[key_id] = _replace(record, status=KeyStatus.REVOKED)
        return True  # idempotent: revoking twice is still success

    async def touch_last_used(self, key_id: str, workspace_id: str, at: datetime) -> None:
        record = self._by_id.get(key_id)
        if record is not None:
            self._by_id[key_id] = _replace(record, last_used_at=at)


def _replace(record: ApiKeyRecord, **changes: object) -> ApiKeyRecord:
    from dataclasses import replace

    return replace(record, **changes)  # type: ignore[arg-type]


class ApiKeyService:
    def __init__(
        self,
        repo: KeyRepository,
        pepper: SecretStr,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._pepper = pepper.get_secret_value().encode()
        self._now = now

    def hash_key(self, plaintext: str) -> str:
        return hmac.new(self._pepper, plaintext.encode(), hashlib.sha256).hexdigest()

    async def create_key(
        self,
        *,
        workspace_id: str,
        scopes: frozenset[str],
        expires_at: datetime | None = None,
        allowed_aliases: frozenset[str] | None = None,
        rate_limit: RateLimitPolicy | None = None,
        token_limits: TokenLimits | None = None,
        budget: BudgetPolicy | None = None,
        name: str | None = None,
        max_concurrency: int | None = None,
    ) -> CreatedKey:
        if max_concurrency is not None and not 1 <= max_concurrency <= 1000:
            raise ValueError("max_concurrency must be between 1 and 1000")
        if not scopes or not scopes <= ALL_SCOPES:
            raise ValueError("scopes must be a non-empty subset of the supported scopes")
        now = self._now()
        if expires_at is not None and expires_at <= now:
            raise ValueError("expires_at must be in the future")

        for _ in range(_MAX_PREFIX_RETRIES):
            prefix = secrets.token_hex(4)
            plaintext = f"rl_{prefix}_{secrets.token_hex(24)}"
            record = ApiKeyRecord(
                id=f"key_{secrets.token_hex(8)}",
                workspace_id=workspace_id,
                prefix=prefix,
                key_hash=self.hash_key(plaintext),
                scopes=scopes,
                status=KeyStatus.ACTIVE,
                created_at=now,
                expires_at=expires_at,
                allowed_aliases=allowed_aliases,
                rate_limit=rate_limit,
                token_limits=token_limits or TokenLimits(),
                budget=budget,
                name=name,
                max_concurrency=max_concurrency,
            )
            try:
                await self._repo.create(record)
            except DuplicatePrefixError:
                continue
            return CreatedKey(record, plaintext)
        raise RuntimeError("could not allocate a unique key prefix")

    async def authenticate(self, authorization: str | None, *, required_scope: str) -> ApiKeyRecord:
        if not authorization:
            raise AuthError("missing_api_key", 401)
        scheme, _, token = authorization.partition(" ")
        match = _KEY_RE.match(token.strip()) if scheme.lower() == "bearer" else None
        if match is None:
            raise AuthError("invalid_api_key", 401)

        token = token.strip()
        record = await self._repo.get_by_prefix(match.group(1))
        computed = self.hash_key(token)  # always computed: equalizes unknown-prefix timing
        expected = record.key_hash if record else "0" * len(computed)
        if not hmac.compare_digest(computed, expected) or record is None:
            raise AuthError("invalid_api_key", 401)

        # From here the caller proved possession of a real key, so specific codes are safe.
        if record.status is KeyStatus.REVOKED:
            raise AuthError("api_key_revoked", 401)
        now = self._now()
        if record.expires_at is not None and record.expires_at <= now:
            raise AuthError("api_key_expired", 401)
        if required_scope not in record.scopes:
            raise AuthError("insufficient_scope", 403)
        await self._repo.touch_last_used(record.id, record.workspace_id, now)
        return record

    async def revoke(self, key_id: str, workspace_id: str) -> bool:
        return await self._repo.revoke(key_id, workspace_id)

    async def list_keys(self, workspace_id: str) -> list[ApiKeyRecord]:
        return await self._repo.list_for_workspace(workspace_id)
