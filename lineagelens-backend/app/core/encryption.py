from __future__ import annotations
import base64
import hashlib
import os
from functools import lru_cache
from cryptography.fernet import Fernet, InvalidToken
_DERIVE_SALT = b"lineagelens-field-encryption-v1"
_ENCRYPTED_PREFIX = "enc:"
@lru_cache(maxsize=1)
def _get_fernet() -> Fernet:
    """Build a Fernet instance from FIELD_ENCRYPTION_KEY or derive one from JWT_SECRET_KEY."""
    seed_str = os.environ.get("FIELD_ENCRYPTION_KEY", "").strip()
    if not seed_str:
        seed_str = os.environ.get("JWT_SECRET_KEY", "").strip()
    if not seed_str:
        raise RuntimeError("FIELD_ENCRYPTION_KEY (or JWT_SECRET_KEY as fallback) must be set " "to enable encrypted field storage.")
    seed = seed_str.encode("utf-8")
    dk = hashlib.pbkdf2_hmac("sha256", seed, _DERIVE_SALT, iterations=100_000, dklen=32)
    return Fernet(base64.urlsafe_b64encode(dk))
def encrypt_field(plaintext: str) -> str:
    """Encrypt *plaintext* and return a prefixed ciphertext string."""
    if not plaintext:
        return plaintext
    ciphertext = _get_fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")
    return _ENCRYPTED_PREFIX + ciphertext
def decrypt_field(value: str) -> str:
    """Decrypt a value produced by :func:`encrypt_field`."""
    if not value or not value.startswith(_ENCRYPTED_PREFIX):
        return value
    try:
        return _get_fernet().decrypt(value[len(_ENCRYPTED_PREFIX):].encode("ascii")).decode("utf-8")
    except (InvalidToken, Exception) as exc:
        raise ValueError("Failed to decrypt field — the FIELD_ENCRYPTION_KEY may have changed.") from exc
