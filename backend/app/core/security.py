"""Cryptographic primitives: Argon2id password hashing and session token utilities."""

import hashlib
import hmac
import secrets
import unicodedata

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_password_hasher = PasswordHasher()
_DUMMY_PASSWORD_HASH = _password_hasher.hash("docucentral-constant-time-dummy-password")


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _password_hasher.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plaintext password against an Argon2id hash."""
    try:
        return _password_hasher.verify(hashed_password, plain_password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def verify_dummy_password(plain_password: str) -> None:
    """Run an equivalent Argon2id verification on missing accounts to blunt timing oracles."""
    verify_password(plain_password, _DUMMY_PASSWORD_HASH)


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


def reject_control_chars(value: str, *, field_name: str) -> str:
    """Reject ASCII/Unicode control characters in user-supplied text."""
    if any(unicodedata.category(ch) == "Cc" for ch in value):
        raise ValueError(f"{field_name} cannot contain control characters.")
    return value


def validate_clean_text(
    value: str,
    *,
    field_name: str,
    min_length: int,
    max_length: int,
    strip: bool = True,
) -> str:
    """Reject control characters and enforce trimmed non-whitespace length bounds."""
    reject_control_chars(value, field_name=field_name)
    cleaned = value.strip() if strip else value
    if not value.strip() or len(cleaned) < min_length:
        raise ValueError(
            f"{field_name} must contain at least {min_length} non-whitespace characters."
        )
    if len(cleaned) > max_length:
        raise ValueError(f"{field_name} must be at most {max_length} characters.")
    return cleaned
