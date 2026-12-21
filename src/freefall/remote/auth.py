import hmac
import secrets
import threading
import time
from collections import deque


class AuthManager:
    def __init__(self, code_ttl_s: float = 120.0, max_failed_attempts: int = 5,
                 lockout_s: float = 60.0, max_sessions: int = 1):
        if min(code_ttl_s, max_failed_attempts, lockout_s, max_sessions) <= 0:
            raise ValueError("invalid auth limits")
        self._ttl = code_ttl_s
        self._limit = max_failed_attempts
        self._cooldown = lockout_s
        self._sessions = deque(maxlen=max_sessions)
        self._lock = threading.Lock()
        self._code = None
        self._expires = self._locked_until = 0.0
        self._failures = 0

    def _rotate(self, now):
        code = self._code
        while code == self._code:
            code = f"{secrets.randbelow(1_000_000):06d}"
        self._code = code
        self._expires = now + self._ttl
        return code, self._expires

    def issue_pairing_code(self) -> tuple[str, float]:
        with self._lock:
            now = time.monotonic()
            if now < self._locked_until:
                raise RuntimeError("pairing locked")
            return self._rotate(now)

    @property
    def locked(self) -> bool:
        with self._lock:
            return time.monotonic() < self._locked_until

    def exchange_code(self, code: str, client_key: str) -> tuple[str, str] | None:
        # Global budget prevents bypass by switching clients.
        with self._lock:
            now = time.monotonic()
            if now < self._locked_until or not self._code or now >= self._expires:
                return None
            if isinstance(code, str) and code.isascii() and hmac.compare_digest(code, self._code):
                self._code = None
                self._failures = 0
                session = secrets.token_urlsafe(32)
                stop = secrets.token_urlsafe(32)
                while stop == session:
                    stop = secrets.token_urlsafe(32)
                self._sessions.append((session, stop))
                return session, stop
            self._failures += 1
            if self._failures >= self._limit:
                self._locked_until = now + self._cooldown
                self._failures = 0
                self._rotate(now)
            return None

    def _verify(self, token, index):
        with self._lock:
            return isinstance(token, str) and token.isascii() and any(
                hmac.compare_digest(token, pair[index]) for pair in self._sessions
            )

    def verify_session_token(self, token: str) -> bool:
        return self._verify(token, 0)

    def verify_stop_token(self, token: str) -> bool:
        return self._verify(token, 1)

    def revoke_all(self) -> int:
        with self._lock:
            count = len(self._sessions)
            self._sessions.clear()
            self._code = None
            return count
