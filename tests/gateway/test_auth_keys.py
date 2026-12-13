from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr

from relay.auth.keys import (
    SCOPE_CHAT,
    SCOPE_MODELS,
    ApiKeyRecord,
    ApiKeyService,
    AuthError,
    DuplicatePrefixError,
    InMemoryKeyRepository,
    KeyStatus,
)

PEPPER = SecretStr("p" * 40)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 6, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def make() -> tuple[ApiKeyService, InMemoryKeyRepository, Clock]:
    repo, clock = InMemoryKeyRepository(), Clock()
    return ApiKeyService(repo, PEPPER, now=clock), repo, clock


async def test_create_returns_plaintext_once_and_stores_only_hash() -> None:
    svc, repo, _ = make()
    created = await svc.create_key(workspace_id="w1", scopes=frozenset({SCOPE_CHAT}))
    assert created.plaintext.startswith(f"rl_{created.record.prefix}_")
    stored = await repo.get_by_prefix(created.record.prefix)
    assert stored is not None
    assert created.plaintext not in repr(stored)
    assert stored.key_hash == svc.hash_key(created.plaintext)
    assert len(stored.key_hash) == 64


async def test_authenticate_success_updates_last_used() -> None:
    svc, repo, _ = make()
    created = await svc.create_key(workspace_id="w1", scopes=frozenset({SCOPE_CHAT}))
    record = await svc.authenticate(f"Bearer {created.plaintext}", required_scope=SCOPE_CHAT)
    assert record.id == created.record.id
    stored = await repo.get_by_prefix(created.record.prefix)
    assert stored is not None and stored.last_used_at is not None


@pytest.mark.parametrize(
    ("header", "code"),
    [
        (None, "missing_api_key"),
        ("", "missing_api_key"),
        ("Basic abc", "invalid_api_key"),
        ("Bearer", "invalid_api_key"),
        ("Bearer not-a-key", "invalid_api_key"),
        ("Bearer rl_zzzzzzzz_" + "a" * 48, "invalid_api_key"),
        ("Bearer rl_aaaaaaaa_" + "a" * 47, "invalid_api_key"),
        ("Bearer rl_aaaaaaaa_" + "a" * 48, "invalid_api_key"),  # well-formed, unknown
    ],
)
async def test_rejects_bad_credentials(header: str | None, code: str) -> None:
    svc, _, _ = make()
    with pytest.raises(AuthError) as exc:
        await svc.authenticate(header, required_scope=SCOPE_CHAT)
    assert (exc.value.code, exc.value.http_status) == (code, 401)


async def test_wrong_secret_with_valid_prefix_is_invalid() -> None:
    svc, _, _ = make()
    created = await svc.create_key(workspace_id="w", scopes=frozenset({SCOPE_CHAT}))
    forged = f"rl_{created.record.prefix}_" + "0" * 48
    with pytest.raises(AuthError) as exc:
        await svc.authenticate(f"Bearer {forged}", required_scope=SCOPE_CHAT)
    assert exc.value.code == "invalid_api_key"


async def test_bearer_scheme_is_case_insensitive() -> None:
    svc, _, _ = make()
    created = await svc.create_key(workspace_id="w", scopes=frozenset({SCOPE_CHAT}))
    await svc.authenticate(f"bearer {created.plaintext}", required_scope=SCOPE_CHAT)


async def test_revoked_key_is_rejected_and_revoke_is_idempotent() -> None:
    svc, _, _ = make()
    created = await svc.create_key(workspace_id="w1", scopes=frozenset({SCOPE_CHAT}))
    assert await svc.revoke(created.record.id, "w1") is True
    assert await svc.revoke(created.record.id, "w1") is True
    with pytest.raises(AuthError) as exc:
        await svc.authenticate(f"Bearer {created.plaintext}", required_scope=SCOPE_CHAT)
    assert exc.value.code == "api_key_revoked"


async def test_revoke_cannot_cross_workspaces() -> None:
    svc, repo, _ = make()
    created = await svc.create_key(workspace_id="w1", scopes=frozenset({SCOPE_CHAT}))
    assert await svc.revoke(created.record.id, "w2") is False
    stored = await repo.get_by_prefix(created.record.prefix)
    assert stored is not None and stored.status is KeyStatus.ACTIVE


async def test_expired_key_is_rejected() -> None:
    svc, _, clock = make()
    created = await svc.create_key(
        workspace_id="w", scopes=frozenset({SCOPE_CHAT}), expires_at=clock.now + timedelta(hours=1)
    )
    clock.now += timedelta(hours=1)
    with pytest.raises(AuthError) as exc:
        await svc.authenticate(f"Bearer {created.plaintext}", required_scope=SCOPE_CHAT)
    assert exc.value.code == "api_key_expired"


async def test_scope_is_enforced_with_403() -> None:
    svc, _, _ = make()
    created = await svc.create_key(workspace_id="w", scopes=frozenset({SCOPE_MODELS}))
    with pytest.raises(AuthError) as exc:
        await svc.authenticate(f"Bearer {created.plaintext}", required_scope=SCOPE_CHAT)
    assert (exc.value.code, exc.value.http_status) == ("insufficient_scope", 403)


@pytest.mark.parametrize("scopes", [frozenset(), frozenset({"admin:*"})])
async def test_create_validates_scopes(scopes: frozenset[str]) -> None:
    svc, _, _ = make()
    with pytest.raises(ValueError):
        await svc.create_key(workspace_id="w", scopes=scopes)


async def test_create_rejects_past_expiry() -> None:
    svc, _, clock = make()
    with pytest.raises(ValueError):
        await svc.create_key(workspace_id="w", scopes=frozenset({SCOPE_CHAT}), expires_at=clock.now)


async def test_prefix_collision_is_retried() -> None:
    class Flaky(InMemoryKeyRepository):
        calls = 0

        async def create(self, record: ApiKeyRecord) -> None:
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise DuplicatePrefixError
            await super().create(record)

    svc = ApiKeyService(Flaky(), PEPPER)
    await svc.create_key(workspace_id="w", scopes=frozenset({SCOPE_CHAT}))
    assert Flaky.calls == 2


async def test_different_pepper_cannot_verify() -> None:
    svc, repo, _ = make()
    created = await svc.create_key(workspace_id="w", scopes=frozenset({SCOPE_CHAT}))
    other = ApiKeyService(repo, SecretStr("q" * 40))
    with pytest.raises(AuthError):
        await other.authenticate(f"Bearer {created.plaintext}", required_scope=SCOPE_CHAT)


async def test_list_is_workspace_scoped() -> None:
    svc, repo, _ = make()
    await svc.create_key(workspace_id="w1", scopes=frozenset({SCOPE_CHAT}))
    await svc.create_key(workspace_id="w2", scopes=frozenset({SCOPE_CHAT}))
    assert len(await repo.list_for_workspace("w1")) == 1
