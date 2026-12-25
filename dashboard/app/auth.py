"""Login a password singola con cookie firmato."""

import hashlib
import hmac
import secrets
import time
from pathlib import Path

from .store import write_private

COOKIE = "c210_session"
MAX_AGE = 30 * 24 * 3600
MAX_FAILURES = 5
LOCK_SECONDS = 60


class Auth:
    def __init__(self, password: str, secret_file: Path):
        if not secret_file.exists():
            write_private(secret_file, secrets.token_hex(32))
        # La password entra nella chiave: cambiandola, le vecchie sessioni decadono.
        self._password = password.encode()
        self._key = hashlib.sha256(secret_file.read_bytes() + self._password).digest()
        self._failures = 0
        self._locked_until = 0.0

    def _sign(self, expires: str) -> str:
        return hmac.new(self._key, expires.encode(), hashlib.sha256).hexdigest()

    def locked(self) -> bool:
        return time.monotonic() < self._locked_until

    def login(self, password: str) -> str | None:
        if not hmac.compare_digest(password.encode(), self._password):
            self._failures += 1
            if self._failures >= MAX_FAILURES:
                self._failures = 0
                self._locked_until = time.monotonic() + LOCK_SECONDS
            return None
        self._failures = 0
        expires = str(int(time.time()) + MAX_AGE)
        return f"{expires}.{self._sign(expires)}"

    def valid(self, token: str | None) -> bool:
        expires, _, signature = (token or "").partition(".")
        if not (expires.isascii() and expires.isdigit() and signature.isascii()):
            return False
        return hmac.compare_digest(signature, self._sign(expires)) and int(expires) > time.time()
