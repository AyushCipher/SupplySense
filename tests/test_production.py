"""Auth, per-user workspaces, persistence/restart, rate limits, adoption, pilot feedback."""
import os

import pytest
from fastapi.testclient import TestClient

from helpers import authed_client
from supplysense.adoption import compute
from supplysense.api import create_app
from supplysense.auth import RateLimiter, SessionSigner, hash_password, verify_password
from supplysense.store import MemoryStore, SqlStore, engine_from_url


def _pending(c):
    return [p for p in c.get("/api/state").json()["proposals"] if p["status"] == "PENDING_APPROVAL"]


def test_password_hash_and_session_signing():
    h = hash_password("correct horse")
    assert verify_password("correct horse", h) and not verify_password("wrong", h)
    s = SessionSigner("k")
    tok = s.make("alice", "planner")
    assert s.read(tok)["u"] == "alice"
    assert s.read(tok[:-2] + "xx") is None                   # tampered
    assert SessionSigner("other").read(tok) is None          # different secret
    assert s.read(s.make("alice", "planner", ttl=-1)) is None  # expired


def test_api_requires_login_and_pages_redirect():
    c = TestClient(create_app(MemoryStore()))
    assert c.get("/api/state").status_code == 401
    assert c.post("/api/chat", json={"question": "hi"}).status_code == 401
    r = c.get("/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/login"
    assert c.get("/api/health").json()["ok"]


def test_registration_needs_invite_code(monkeypatch):
    c = TestClient(create_app(MemoryStore()))
    body = {"username": "bob", "password": "password123", "invite_code": "x"}
    monkeypatch.delenv("PILOT_INVITE_CODE", raising=False)
    assert c.post("/api/register", json=body).status_code == 403          # closed
    monkeypatch.setenv("PILOT_INVITE_CODE", "pilot-2026")
    assert c.post("/api/register", json=body).status_code == 403          # wrong code
    body["invite_code"] = "pilot-2026"
    assert c.post("/api/register", json=body).status_code == 200
    assert c.get("/api/me").json()["username"] == "bob"
    assert c.post("/api/register", json=body).status_code == 409          # taken
    assert c.post("/api/login", json={"username": "bob", "password": "nope-nope"}).status_code == 401


def test_each_user_has_an_isolated_workspace():
    app = create_app(MemoryStore())
    a, b = authed_client(app=app, username="alice"), authed_client(app=app, username="bob")
    pid = _pending(a)[0]["prop_id"]
    a.post(f"/api/proposals/{pid}/approve")
    assert next(p for p in a.get("/api/state").json()["proposals"] if p["prop_id"] == pid)["status"] == "EXECUTED"
    assert next(p for p in b.get("/api/state").json()["proposals"] if p["prop_id"] == pid)["status"] == "PENDING_APPROVAL"
    b.post("/api/run?seed=11")
    assert a.get("/api/state").json()["source"] == {"type": "seed", "seed": 7}


def _restart_roundtrip(make_store):
    app = create_app(make_store())
    c = authed_client(app=app)
    c.post("/api/import/sample")
    pend = _pending(c)
    c.post(f"/api/proposals/{pend[0]['prop_id']}/approve")
    c.post(f"/api/proposals/{pend[1]['prop_id']}/reject", json={"reason": "supplier unreliable"})
    before = c.get("/api/state").json()
    audit_before = c.get("/api/audit?limit=10000").json()
    # simulate a restart: a brand-new app on the same store (or same database)
    app2 = create_app(make_store() if make_store is not None else None)
    c2 = authed_client(app=app2)
    after = c2.get("/api/state").json()
    audit_after = c2.get("/api/audit?limit=10000").json()
    assert [(p["prop_id"], p["status"]) for p in after["proposals"]] == \
           [(p["prop_id"], p["status"]) for p in before["proposals"]]
    assert audit_after["chain_ok"] and audit_after["entries"] == audit_before["entries"]
    c2.post("/api/chat", json={"question": "what is pending approval?"})
    assert c2.get("/api/audit").json()["chain_ok"]           # chain continues after restore


def test_restart_rebuilds_workspace_from_sql_store(tmp_path):
    url = f"sqlite:///{tmp_path / 'ss.db'}"
    _restart_roundtrip(lambda: SqlStore(url))


def test_restart_rebuilds_workspace_from_memory_store():
    store = MemoryStore()
    _restart_roundtrip(lambda: store)


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="needs TEST_DATABASE_URL (Postgres)")
def test_restart_rebuilds_workspace_from_postgres():
    url = os.environ["TEST_DATABASE_URL"]
    from supplysense import store as st
    eng = engine_from_url(url)
    st.meta.drop_all(eng)
    _restart_roundtrip(lambda: SqlStore(url))


def test_postgres_url_maps_to_pure_python_driver():
    e = engine_from_url("postgresql://u:p@db.example.com/x?sslmode=require&channel_binding=require")
    assert e.url.drivername == "postgresql+pg8000" and "sslmode" not in e.url.query


def test_chat_rate_limit(monkeypatch):
    monkeypatch.setenv("CHAT_LIMIT_PER_HOUR", "2")
    c = authed_client()
    codes = [c.post("/api/chat", json={"question": "what is pending approval?"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    rl = RateLimiter(1, window_s=10)
    assert rl.allow("k", now=0) and not rl.allow("k", now=5) and rl.allow("k", now=11)


def test_guest_access_toggle(monkeypatch):
    c = TestClient(create_app(MemoryStore()))
    monkeypatch.delenv("GUEST_ACCESS", raising=False)
    assert c.post("/api/guest").status_code == 403
    monkeypatch.setenv("GUEST_ACCESS", "1")
    r = c.post("/api/guest")
    assert r.status_code == 200 and r.json()["role"] == "guest"
    assert c.get("/api/state").status_code == 200


def test_adoption_metrics_come_only_from_logged_events():
    store = MemoryStore()
    assert compute(store)["groups"]["registered"]["planning_runs"] == 0       # nothing seeded
    app = create_app(store)
    c = authed_client(app=app, username="alice")
    pend = _pending(c)
    c.post(f"/api/proposals/{pend[0]['prop_id']}/approve")
    c.post(f"/api/proposals/{pend[1]['prop_id']}/reject", json={"reason": "no"})
    c.post(f"/api/proposals/{pend[0]['prop_id']}/approve")            # already decided: not double-counted
    c.post("/api/chat", json={"question": "what is pending approval?"})
    g = c.get("/api/adoption").json()["groups"]["registered"]
    assert g["approvals"] == 1 and g["rejections"] == 1 and g["decisions"] == 2
    assert g["planning_runs"] == 1 and g["copilot_questions"] == 1 and g["copilot_grounded_share"] == 1.0
    assert g["median_minutes_to_approve"] is not None
    assert g["actions_escalated"] == len(pend)
    assert "per_planner" not in g                                      # planners don't see others
    admin = authed_client(app=app, username="boss", role="admin")
    assert admin.get("/api/adoption").json()["groups"]["registered"]["per_planner"]["alice"]["approvals"] == 1


def test_feedback_survey_and_admin_export():
    app = create_app(MemoryStore())
    c = authed_client(app=app)
    assert c.post("/api/feedback", json={}).status_code == 400
    assert c.post("/api/feedback", json={"rating": 4, "text": "clear", "page": "desk"}).status_code == 200
    assert c.post("/api/feedback", json={"rating": 9}).status_code == 422
    assert c.post("/api/survey", json={"answers": {"trust": 3, "bogus": "x"}}).status_code == 200
    assert c.get("/api/feedback/export").status_code == 403
    csv_text = authed_client(app=app, username="boss", role="admin").get("/api/feedback/export").text
    assert "clear" in csv_text and "bogus" not in csv_text
    assert c.get("/api/adoption").json()["groups"]["registered"]["feedback_items"] == 2


def test_approval_threshold_is_configurable_for_rollback(monkeypatch):
    monkeypatch.setenv("APPROVAL_COST_THRESHOLD", "0")
    c = authed_client()
    props = c.get("/api/state").json()["proposals"]
    spend = [p for p in props if p["action"]["type"] != "NO_ACTION" and p["what_if"]["action_cost"] > 0]
    assert spend and all(p["needs_approval"] for p in spend)
