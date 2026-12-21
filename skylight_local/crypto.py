"""
Encryption at rest for provider credentials.

A refresh token is a long-lived, standing grant to somebody's entire calendar —
and now, with write-back, to changing it. This database is backed up
regularly, so a plaintext token is not stored
once; it is stored in every backup snapshot, indefinitely, including the ones
taken after the account was disconnected.

Fernet, from `cryptography`: AES-128-CBC with an HMAC-SHA256 tag and a
timestamp, in an authenticated envelope. A new dependency, and the justification
is simply that rolling AEAD by hand for credentials of this blast radius is not
a reasonable trade — the failure mode of getting it subtly wrong is silent.

**Refusing is a feature.** With no key configured, `encrypt` raises rather than
falling back to plaintext. That fails the connect flow loudly, which is
recoverable; a silent plaintext fallback is not, because nothing about the
running system would look different afterwards.
"""
from __future__ import annotations

import logging
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from .config import settings

log = logging.getLogger("skylight_local")


class SecretUnavailable(RuntimeError):
    """No usable `SKYLIGHT_SECRET_KEY`, so a credential cannot be stored."""


class SecretUndecryptable(RuntimeError):
    """
    Ciphertext that none of the configured keys can open.

    Distinct from `SecretUnavailable` on purpose: this one means the key was
    rotated without keeping the old one, so the stored credential is gone and
    the account has to be reconnected. Saying which of the two happened is the
    difference between "set the env var" and "click Reconnect".
    """


def _keys() -> list[str]:
    raw = (settings.secret_key or "").strip()
    return [part.strip() for part in raw.split(",") if part.strip()]


def configured() -> bool:
    """Whether credentials can be stored at all. Cheap; safe to call per request."""
    return bool(_keys())


def _cipher() -> MultiFernet:
    """
    All configured keys, newest first.

    `MultiFernet` decrypts with any of them and encrypts with the first, which
    is the whole of key rotation: prepend a new key, let existing rows keep
    opening under the old one, and re-encrypt lazily on next write.
    """
    keys = _keys()
    if not keys:
        raise SecretUnavailable(
            "SKYLIGHT_SECRET_KEY is not set, so provider credentials cannot be "
            "stored. Generate one with: python -c "
            "'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'")
    try:
        return MultiFernet([Fernet(k.encode()) for k in keys])
    except (ValueError, TypeError) as exc:
        raise SecretUnavailable(
            f"SKYLIGHT_SECRET_KEY is not a valid Fernet key: {exc}") from exc


def encrypt(value: Optional[str]) -> Optional[str]:
    """Ciphertext for `value`, or None for None. Raises if no key is configured."""
    if value is None:
        return None
    return _cipher().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt(value: Optional[str]) -> Optional[str]:
    """Plaintext for `value`, or None for None."""
    if value is None:
        return None
    try:
        return _cipher().decrypt(value.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise SecretUndecryptable(
            "A stored credential could not be decrypted with any configured "
            "SKYLIGHT_SECRET_KEY. If the key was rotated, the old key must stay "
            "in the list; otherwise the account has to be reconnected.") from exc


def rotate(value: Optional[str]) -> Optional[str]:
    """
    Re-encrypt under the newest key, having opened it with whichever still works.

    Called on every credential write, so rotation completes by itself as tokens
    refresh rather than needing a migration pass.
    """
    if value is None:
        return None
    return _cipher().rotate(value.encode("ascii")).decode("ascii")
