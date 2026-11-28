"""Single-admin authentication helpers (standard library only)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Dict, Optional, Tuple

PBKDF2_ITERATIONS = 600_000
MIN_PASSWORD_LENGTH = 10
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "pbkdf2_sha256$%d$%s$%s" % (iterations, salt.hex(), digest.hex())


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt_hex, digest_hex = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


def credential_fingerprint(stored_hash: str) -> str:
    """Short value stored in the session; changes whenever the password changes."""
    return hashlib.sha256(stored_hash.encode("utf-8")).hexdigest()[:16]


def new_setup_code() -> str:
    raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
    return raw[:4] + "-" + raw[4:]


def setup_code_matches(entered: str, expected: str) -> bool:
    def norm(s: str) -> str:
        return "".join(ch for ch in s.upper() if ch.isalnum())

    return bool(expected) and hmac.compare_digest(norm(entered), norm(expected))


def validate_new_credentials(username: str, password: str, confirm: str) -> Optional[str]:
    """Return an error message, or None if acceptable."""
    if not username or len(username) > 64 or not username.isprintable() or username.strip() != username:
        return "Username must be 1–64 printable characters with no leading or trailing spaces."
    if len(password) < MIN_PASSWORD_LENGTH:
        return "Password must be at least %d characters." % MIN_PASSWORD_LENGTH
    if password != confirm:
        return "The two passwords do not match."
    return None


class LoginThrottle:
    """In-memory back-off per client address after repeated failures."""

    FREE_ATTEMPTS = 5
    MAX_DELAY = 300

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: Dict[str, Tuple[int, float]] = {}

    def wait_seconds(self, client: str) -> int:
        with self._lock:
            count, last = self._failures.get(client, (0, 0.0))
        if count < self.FREE_ATTEMPTS:
            return 0
        delay = min(self.MAX_DELAY, 2 ** (count - self.FREE_ATTEMPTS + 1))
        remaining = int(last + delay - time.monotonic()) + 1
        return max(0, remaining)

    def failed(self, client: str) -> None:
        with self._lock:
            count, _ = self._failures.get(client, (0, 0.0))
            self._failures[client] = (count + 1, time.monotonic())

    def succeeded(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)
