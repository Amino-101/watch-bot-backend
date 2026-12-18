"""Password hashing (Argon2id) and the password policy.

Hashes are self-describing strings ($argon2id$v=19$m=...), so parameters can be raised later:
`verify` reports when a stored hash should be upgraded and login re-hashes it transparently.
Hashing costs tens of milliseconds of CPU, so request handlers use the `_async` variants, which
run it in a thread instead of stalling every other request (and the run worker's lease).
"""

import asyncio
import base64
import hashlib
import hmac
import secrets
import string

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import get_settings

_hasher = PasswordHasher()  # Argon2id with the library's current recommended parameters
# Verified against when the email is unknown, so a wrong email takes as long as a wrong password.
_DUMMY_HASH = _hasher.hash("not-a-real-password")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def _verify_legacy_scrypt(password: str, stored: str) -> bool:
    """WatchBot hashes from before the shared auth package (scrypt$n$r$p$salt$digest)."""
    try:
        _, n, r, p, salt, digest = stored.split("$")
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), maxmem=64 * 1024 * 1024, dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def verify_password(password: str, password_hash: str | None) -> tuple[bool, bool]:
    """Returns (matches, needs_rehash)."""
    if password_hash and password_hash.startswith("scrypt$"):
        # A match is always re-hashed to Argon2id.
        return (True, True) if _verify_legacy_scrypt(password, password_hash) else (False, False)
    try:
        _hasher.verify(password_hash or _DUMMY_HASH, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False, False
    if password_hash is None:
        return False, False
    return True, _hasher.check_needs_rehash(password_hash)


async def hash_password_async(password: str) -> str:
    return await asyncio.to_thread(hash_password, password)


async def verify_password_async(password: str, password_hash: str | None) -> tuple[bool, bool]:
    return await asyncio.to_thread(verify_password, password, password_hash)


def password_problem(password: str, *, email: str | None = None) -> str | None:
    """Why a new password is not acceptable, or None."""
    min_length = get_settings().password_min_length
    if len(password) < min_length:
        return f"Use at least {min_length} characters."
    if len(password) > 256:
        return "Use at most 256 characters."
    if password.strip() != password:
        return "Don't start or end the password with a space."
    kinds = sum(
        any(c in group for c in password)
        for group in (string.ascii_lowercase, string.ascii_uppercase, string.digits, string.punctuation + " ")
    )
    if kinds < 3:
        return "Mix at least three of: lowercase, uppercase, digits, symbols."
    if email and email.split("@")[0].lower() in password.lower():
        return "Don't include your email name in the password."
    return None


def temporary_password() -> str:
    """A strong one-time password an admin hands over; the user must change it at first sign-in."""
    alphabet = string.ascii_letters + string.digits
    while True:
        candidate = "".join(secrets.choice(alphabet) for _ in range(14)) + secrets.choice("!#%+=?") + secrets.choice(string.digits)
        if password_problem(candidate) is None:
            return candidate
