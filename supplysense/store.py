"""Persistence. `MemoryStore` (default, single process) or `SqlStore` (Postgres in
production, SQLite in tests), chosen by DATABASE_URL.

What is stored: users, each planner's workspace (which scenario or import they
are working on), every human/system event (runs, imports, approvals, rejections,
copilot questions: the adoption metrics are computed from these), the full
hash-chained audit log per workspace, ERP imports (raw CSV text + config, so a
workspace can be rebuilt), and pilot feedback / survey answers.
"""
from __future__ import annotations

import json
import os
import ssl
import time
from typing import Optional

import sqlalchemy as sa
from sqlalchemy.engine import make_url


class MemoryStore:
    kind = "memory"

    def __init__(self):
        self.users: dict[str, dict] = {}
        self.workspaces: dict[str, dict] = {}
        self._events: list[dict] = []
        self._audit: dict[str, list[dict]] = {}
        self._imports: dict[int, dict] = {}
        self._feedback: list[dict] = []

    # users
    def create_user(self, username: str, password_hash: str, role: str = "planner") -> dict:
        if username in self.users:
            raise ValueError("username taken")
        u = {"username": username, "password_hash": password_hash, "role": role, "created_at": time.time()}
        self.users[username] = u
        return u

    def get_user(self, username: str) -> Optional[dict]:
        return self.users.get(username)

    def list_users(self) -> list[dict]:
        return list(self.users.values())

    # workspaces
    def set_workspace(self, username: str, source: dict) -> None:
        self.workspaces[username] = {"username": username, "source": source, "created_at": time.time()}
        self._audit[username] = []

    def get_workspace(self, username: str) -> Optional[dict]:
        return self.workspaces.get(username)

    # events
    def add_event(self, username: str, type_: str, payload: dict, ts: Optional[float] = None) -> None:
        self._events.append({"id": len(self._events) + 1, "username": username, "ts": ts or time.time(),
                             "type": type_, "payload": payload})

    def events(self, username: Optional[str] = None, since: float = 0.0) -> list[dict]:
        return [e for e in self._events if (username is None or e["username"] == username) and e["ts"] >= since]

    # audit
    def add_audit(self, username: str, entry: dict) -> None:
        self._audit.setdefault(username, []).append(dict(entry))

    def audit_entries(self, username: str) -> list[dict]:
        return [dict(e) for e in self._audit.get(username, [])]

    # imports
    def add_import(self, username: str, files: dict, config: dict, report: dict) -> int:
        iid = len(self._imports) + 1
        self._imports[iid] = {"id": iid, "username": username, "files": files, "config": config,
                              "report": report, "ts": time.time()}
        return iid

    def get_import(self, iid: int) -> Optional[dict]:
        return self._imports.get(iid)

    # feedback
    def add_feedback(self, username: str, kind: str, payload: dict) -> None:
        self._feedback.append({"id": len(self._feedback) + 1, "username": username, "kind": kind,
                               "payload": payload, "ts": time.time()})

    def feedback(self) -> list[dict]:
        return list(self._feedback)


meta = sa.MetaData()
users_t = sa.Table("users", meta,
                   sa.Column("username", sa.String(64), primary_key=True),
                   sa.Column("password_hash", sa.String(256), nullable=False),
                   sa.Column("role", sa.String(16), nullable=False),
                   sa.Column("created_at", sa.Float, nullable=False))
workspaces_t = sa.Table("workspaces", meta,
                        sa.Column("username", sa.String(64), primary_key=True),
                        sa.Column("source", sa.Text, nullable=False),
                        sa.Column("created_at", sa.Float, nullable=False))
events_t = sa.Table("events", meta,
                    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
                    sa.Column("username", sa.String(64), index=True),
                    sa.Column("ts", sa.Float, nullable=False, index=True),
                    sa.Column("type", sa.String(32), nullable=False),
                    sa.Column("payload", sa.Text, nullable=False))
audit_t = sa.Table("audit_entries", meta,
                   sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
                   sa.Column("username", sa.String(64), index=True),
                   sa.Column("seq", sa.Integer, nullable=False),
                   sa.Column("entry", sa.Text, nullable=False))
imports_t = sa.Table("imports", meta,
                     sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
                     sa.Column("username", sa.String(64)),
                     sa.Column("ts", sa.Float, nullable=False),
                     sa.Column("files", sa.Text, nullable=False),
                     sa.Column("config", sa.Text, nullable=False),
                     sa.Column("report", sa.Text, nullable=False))
feedback_t = sa.Table("feedback", meta,
                      sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
                      sa.Column("username", sa.String(64)),
                      sa.Column("ts", sa.Float, nullable=False),
                      sa.Column("kind", sa.String(16), nullable=False),
                      sa.Column("payload", sa.Text, nullable=False))


def engine_from_url(url: str) -> sa.Engine:
    """postgresql://... (Neon/Render style, incl. sslmode) -> pure-Python pg8000 driver."""
    u = make_url(url)
    if u.drivername in ("postgres", "postgresql", "postgresql+pg8000"):
        q = dict(u.query)
        need_ssl = q.pop("sslmode", "prefer") in ("require", "verify-ca", "verify-full")
        q.pop("channel_binding", None)
        u = u.set(drivername="postgresql+pg8000", query=q)
        args = {"ssl_context": ssl.create_default_context()} if need_ssl else {}
        return sa.create_engine(u, connect_args=args, pool_pre_ping=True, pool_recycle=300)
    return sa.create_engine(u)


class SqlStore:
    kind = "sql"

    def __init__(self, url: str):
        self.engine = engine_from_url(url)
        meta.create_all(self.engine)

    def _x(self, stmt):
        with self.engine.begin() as c:
            return c.execute(stmt)

    def create_user(self, username, password_hash, role="planner"):
        if self.get_user(username):
            raise ValueError("username taken")
        u = {"username": username, "password_hash": password_hash, "role": role, "created_at": time.time()}
        self._x(users_t.insert().values(**u))
        return u

    def get_user(self, username):
        with self.engine.connect() as c:
            r = c.execute(users_t.select().where(users_t.c.username == username)).mappings().first()
        return dict(r) if r else None

    def list_users(self):
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(users_t.select()).mappings()]

    def set_workspace(self, username, source):
        with self.engine.begin() as c:
            c.execute(workspaces_t.delete().where(workspaces_t.c.username == username))
            c.execute(audit_t.delete().where(audit_t.c.username == username))
            c.execute(workspaces_t.insert().values(username=username, source=json.dumps(source),
                                                   created_at=time.time()))

    def get_workspace(self, username):
        with self.engine.connect() as c:
            r = c.execute(workspaces_t.select().where(workspaces_t.c.username == username)).mappings().first()
        return {"username": r["username"], "source": json.loads(r["source"]), "created_at": r["created_at"]} if r else None

    def add_event(self, username, type_, payload, ts=None):
        self._x(events_t.insert().values(username=username, ts=ts or time.time(), type=type_,
                                         payload=json.dumps(payload, default=str)))

    def events(self, username=None, since=0.0):
        q = events_t.select().where(events_t.c.ts >= since).order_by(events_t.c.id)
        if username is not None:
            q = q.where(events_t.c.username == username)
        with self.engine.connect() as c:
            return [{**dict(r), "payload": json.loads(r["payload"])} for r in c.execute(q).mappings()]

    def add_audit(self, username, entry):
        self._x(audit_t.insert().values(username=username, seq=entry["seq"],
                                        entry=json.dumps(entry, default=str)))

    def audit_entries(self, username):
        with self.engine.connect() as c:
            rows = c.execute(audit_t.select().where(audit_t.c.username == username)
                             .order_by(audit_t.c.seq)).mappings()
            return [json.loads(r["entry"]) for r in rows]

    def add_import(self, username, files, config, report):
        r = self._x(imports_t.insert().values(username=username, ts=time.time(), files=json.dumps(files),
                                              config=json.dumps(config), report=json.dumps(report)))
        return r.inserted_primary_key[0]

    def get_import(self, iid):
        with self.engine.connect() as c:
            r = c.execute(imports_t.select().where(imports_t.c.id == iid)).mappings().first()
        if not r:
            return None
        return {"id": r["id"], "username": r["username"], "ts": r["ts"], "files": json.loads(r["files"]),
                "config": json.loads(r["config"]), "report": json.loads(r["report"])}

    def add_feedback(self, username, kind, payload):
        self._x(feedback_t.insert().values(username=username, ts=time.time(), kind=kind,
                                           payload=json.dumps(payload)))

    def feedback(self):
        with self.engine.connect() as c:
            return [{**dict(r), "payload": json.loads(r["payload"])}
                    for r in c.execute(feedback_t.select().order_by(feedback_t.c.id)).mappings()]


def make_store(url: Optional[str] = None):
    url = url if url is not None else os.environ.get("DATABASE_URL", "")
    return SqlStore(url) if url else MemoryStore()
