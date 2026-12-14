"""Authenticated encryption for BYOK credentials using a deployment-managed key."""

from __future__ import annotations

import base64
import binascii

from cryptography.fernet import Fernet, InvalidToken


class CredentialEncryptionError(ValueError):
    """Raised when credential encryption is unavailable or ciphertext is invalid."""


def _fernet(key: str | None) -> Fernet:
    if not key:
        raise CredentialEncryptionError("Provider credential encryption is not configured")
    try:
        raw = key.encode("ascii")
        decoded = base64.urlsafe_b64decode(raw)
        if len(decoded) != 32:
            raise ValueError
        return Fernet(raw)
    except (UnicodeEncodeError, ValueError, binascii.Error) as exc:
        raise CredentialEncryptionError(
            "RELAY_ENCRYPTION_KEY must be a URL-safe base64 encoded 32-byte key"
        ) from exc


def encrypt_credential(value: str, key: str | None) -> bytes:
    if not value or len(value) > 4096:
        raise CredentialEncryptionError("Provider API key is invalid")
    return _fernet(key).encrypt(value.encode("utf-8"))


def decrypt_credential(value: bytes, key: str | None) -> str:
    try:
        return _fernet(key).decrypt(value).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError) as exc:
        raise CredentialEncryptionError("Provider credential cannot be decrypted") from exc
