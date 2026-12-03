"""Planner authentication: scrypt password hashes and HMAC-signed session cookies.
Standard library only, so there is nothing extra to audit or patch."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections import defaultdict, deque

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,32}$")
SESSION_TTL = 7 * 24 * 3600


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, salt, h = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=2 ** 14, r=8, p=1)
        return hmac.compare_digest(got, base64.b64decode(h))
    except Exception:
        return False


class SessionSigner:
    def __init__(self, secret: str | None):
        self.ephemeral = not secret
        self._key = (secret or secrets.token_hex(32)).encode()

    def make(self, username: str, role: str, ttl: int = SESSION_TTL) -> str:
        body = base64.urlsafe_b64encode(json.dumps({"u": username, "r": role, "exp": time.time() + ttl}).encode())
        sig = base64.urlsafe_b64encode(hmac.new(self._key, body, hashlib.sha256).digest())
        return (body + b"." + sig).decode()

    def read(self, cookie: str | None) -> dict | None:
        if not cookie or "." not in cookie:
            return None
        body, sig = cookie.encode().split(b".", 1)
        want = base64.urlsafe_b64encode(hmac.new(self._key, body, hashlib.sha256).digest())
        if not hmac.compare_digest(sig, want):
            return None
        try:
            claims = json.loads(base64.urlsafe_b64decode(body))
        except Exception:
            return None
        return claims if claims.get("exp", 0) > time.time() else None


class RateLimiter:
    """Sliding-window limit per key (single process; fine for one demo instance)."""

    def __init__(self, limit: int, window_s: int = 3600):
        self.limit, self.window = limit, window_s
        self._hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        q = self._hits[key]
        while q and q[0] <= now - self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True
