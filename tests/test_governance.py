import pytest
from supplysense.governance import ApprovalPolicy, AuditLog, AuthError, IdentityIssuer


def test_token_roundtrip_and_tamper():
    iss = IdentityIssuer(b"k" * 32)
    tok = iss.issue("rebalance", ["inventory:read"])
    assert iss.verify(tok)["agent"] == "rebalance"
    body, sig = tok.split(".")
    with pytest.raises(AuthError):
        iss.verify(body + "." + sig[:-4] + "AAAA")


def test_token_expiry():
    now = [1000.0]
    iss = IdentityIssuer(b"k" * 32, ttl_seconds=10, clock=lambda: now[0])
    tok = iss.issue("x", [])
    now[0] += 11
    with pytest.raises(AuthError):
        iss.verify(tok)


def test_audit_chain_detects_tampering():
    log = AuditLog()
    for i in range(5):
        log.append("a", "e", {"i": i})
    assert log.verify() == (True, None)
    log.entries[2]["payload"]["i"] = 99
    ok, bad = log.verify()
    assert not ok and bad == 2


def test_approval_policy():
    pol = ApprovalPolicy(cost_threshold=1000, max_residual_risk=0.4)
    assert pol.needs_human(5000, 0.0)[0]
    assert pol.needs_human(10, 0.9)[0]
    assert not pol.needs_human(10, 0.1)[0]
