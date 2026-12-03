"""Governance: who may act (signed agent identities), what was done (tamper-evident
audit log), and what needs a human (approval policy)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass


class AuthError(Exception):
    pass


# ---------------------------------------------------------------- identity
class IdentityIssuer:
    """Short-lived, HMAC-signed agent credentials carrying an explicit scope list."""

    def __init__(self, secret: bytes, ttl_seconds: int = 300, clock=time.time):
        self._secret, self._ttl, self._clock = secret, ttl_seconds, clock

    def issue(self, agent: str, scopes: list[str]) -> str:
        body = json.dumps({"agent": agent, "scopes": sorted(scopes),
                           "exp": self._clock() + self._ttl}, sort_keys=True).encode()
        sig = hmac.new(self._secret, body, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(body).decode() + "." + base64.urlsafe_b64encode(sig).decode()

    def verify(self, token: str) -> dict:
        try:
            b64body, b64sig = token.split(".")
            body = base64.urlsafe_b64decode(b64body)
            sig = base64.urlsafe_b64decode(b64sig)
        except Exception as e:  # malformed
            raise AuthError("malformed token") from e
        if not hmac.compare_digest(sig, hmac.new(self._secret, body, hashlib.sha256).digest()):
            raise AuthError("bad signature")
        claims = json.loads(body)
        if claims["exp"] < self._clock():
            raise AuthError("token expired")
        return claims


# ---------------------------------------------------------------- audit log
class AuditLog:
    """Append-only log where every entry commits to the previous entry's hash,
    so editing or deleting any past entry breaks verification."""

    GENESIS = "0" * 64

    def __init__(self, clock=time.time, sink=None):
        self.entries: list[dict] = []
        self._clock = clock
        self.sink = sink          # optional callable(entry): persists each entry as it is written

    def append(self, actor: str, event: str, payload: dict) -> dict:
        prev = self.entries[-1]["hash"] if self.entries else self.GENESIS
        entry = {"seq": len(self.entries), "ts": round(self._clock(), 3), "actor": actor,
                 "event": event, "payload": payload, "prev_hash": prev}
        entry["hash"] = self._digest(entry)
        self.entries.append(entry)
        if self.sink:
            self.sink(entry)
        return entry

    @staticmethod
    def _digest(entry: dict) -> str:
        core = {k: entry[k] for k in ("seq", "ts", "actor", "event", "payload", "prev_hash")}
        return hashlib.sha256(json.dumps(core, sort_keys=True, default=str).encode()).hexdigest()

    def verify(self) -> tuple[bool, int | None]:
        """Returns (ok, first_bad_seq)."""
        prev = self.GENESIS
        for e in self.entries:
            if e["prev_hash"] != prev or e["hash"] != self._digest(e):
                return False, e["seq"]
            prev = e["hash"]
        return True, None


# ---------------------------------------------------------------- approvals
@dataclass
class ApprovalPolicy:
    cost_threshold: float = 50000.0   # INR of action spend
    max_residual_risk: float = 0.40   # if a stockout is still this likely AFTER the
                                      # action, a human should look for better options

    def needs_human(self, action_cost: float, residual_risk: float) -> tuple[bool, str]:
        if action_cost > self.cost_threshold:
            return True, f"action cost INR {action_cost:,.0f} exceeds INR {self.cost_threshold:,.0f}"
        if residual_risk > self.max_residual_risk:
            return True, (f"stockout still {residual_risk:.0%} likely after this action "
                          f"(limit {self.max_residual_risk:.0%})")
        return False, "within auto-approval policy"
