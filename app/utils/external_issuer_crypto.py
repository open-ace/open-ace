"""HMAC key protection for external issuer policies.

Issue #3500: External issuer secrets must never be persisted in plaintext.
The HMAC verification path still needs the raw key bytes, so the database
stores a Fernet-encrypted value (with a versioned prefix) and this module
handles encrypt/decrypt.

Encryption uses the platform encryption-key registry so issuer secrets follow
the same rotation / re-encrypt lifecycle as other encrypted credentials.
Legacy plaintext values (written by early builds of this feature) remain
readable during decryption so existing deployments are not broken.
"""

from __future__ import annotations

from app.utils.encryption_key_registry import get_registry

_ENCRYPTED_PREFIX = "enc:v1:"


def encrypt_issuer_secret(secret: str) -> str:
    """Encrypt an issuer HMAC key for at-rest storage."""
    if not secret:
        return ""
    return _ENCRYPTED_PREFIX + get_registry().encrypt(secret)


def decrypt_issuer_secret(stored: str) -> str:
    """Decrypt an issuer HMAC key, accepting legacy plaintext values."""
    if not stored:
        return ""
    if not stored.startswith(_ENCRYPTED_PREFIX):
        # Legacy plaintext written before encryption was introduced.
        return stored
    result = get_registry().decrypt(stored[len(_ENCRYPTED_PREFIX) :])
    if result is None:
        # Corrupted ciphertext, revoked key, or rotated-out key: fail closed.
        return ""
    return result[0]
