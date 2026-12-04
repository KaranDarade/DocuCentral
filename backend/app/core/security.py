"""Cryptographic primitives: Argon2id password hashing and session token utilities."""

import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

_password_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _password_hasher.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plaintext password against an Argon2id hash."""
    try:
        return _password_hasher.verify(hashed_password, plain_password)
    except VerifyMismatchError:
        return False


def needs_rehash(hashed_password: str) -> bool:
    """Return True if the stored Argon2id hash should be upgraded on login."""
    return _password_hasher.check_needs_rehash(hashed_password)


def generate_token(nbytes: int = 32) -> str:
    """Generate a URL-safe CSPRNG token (default 256 bits)."""
    return secrets.token_urlsafe(nbytes)


def hash_token(raw_token: str) -> str:
    """Return hex SHA-256 digest of a high-entropy token for database storage."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    """Compare two strings in constant time to prevent timing side-channels."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
