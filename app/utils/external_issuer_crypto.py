"""HMAC key protection for external issuer policies.

Issue #3500: External issuer secrets must never be persisted in plaintext.
The HMAC verification path still needs the raw key bytes, so the database
stores a Fernet-encrypted value (using the deployment encryption key) and
this module handles encrypt/decrypt with a versioned prefix.

Legacy plaintext values (written by early builds of this feature) remain
readable during decryption so existing deployments are not broken.
"""

from __future__ import annotations

from app.utils.smtp_crypto import SMTPPasswordManager

_ENCRYPTED_PREFIX = "enc:v1:"

_encryptor: SMTPPasswordManager | None = None


def _get_encryptor() -> SMTPPasswordManager:
    global _encryptor
    if _encryptor is None:
        _encryptor = SMTPPasswordManager()
    return _encryptor


def encrypt_issuer_secret(secret: str) -> str:
    """Encrypt an issuer HMAC key for at-rest storage."""
    if not secret:
        return ""
    return _ENCRYPTED_PREFIX + _get_encryptor().encrypt(secret)


def decrypt_issuer_secret(stored: str) -> str:
    """Decrypt an issuer HMAC key, accepting legacy plaintext values."""
    if not stored:
        return ""
    if not stored.startswith(_ENCRYPTED_PREFIX):
        # Legacy plaintext written before encryption was introduced.
        return stored
    try:
        return _get_encryptor().decrypt(stored[len(_ENCRYPTED_PREFIX) :])
    except Exception:
        # Corrupted ciphertext or a rotated encryption key: skip this issuer
        # rather than using a wrong key (fail closed).
        return ""
