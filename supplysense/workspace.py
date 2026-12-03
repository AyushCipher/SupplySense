"""One planning workspace per user, backed by a Store.

A workspace is defined by its *source* (a synthetic scenario seed, or a stored ERP
import) plus the human decisions made on it. Planning is deterministic, so after
a restart the workspace is rebuilt by re-planning the source and replaying the
decisions; the persisted audit chain is then restored as-is (it is the record,
not something to regenerate)."""
from __future__ import annotations

import os
import threading
import time

from .data_gen import generate
from .erp import ErpConfig, import_extracts
from .governance import ApprovalPolicy
from .pipeline import PlanRun

DECISIONS = ("approve", "reject")


class Workspaces:
    def __init__(self, store, use_llm: bool | None = None):
        self.store = store
        if use_llm is None:
            use_llm = os.environ.get("LLM_EXPLANATIONS", "0") == "1"
        self.use_llm = use_llm
        self._cache: dict[str, PlanRun] = {}
        self._lock = threading.Lock()

    def _build(self, source: dict) -> PlanRun:
        if source["type"] == "seed":
            scn = generate(int(source["seed"]))
        elif source["type"] == "import":
            imp = self.store.get_import(source["import_id"])
            res = import_extracts(imp["files"], ErpConfig(**imp["config"]))
            scn = res.scenario
        else:
            raise ValueError(f"unknown source {source}")
        policy = ApprovalPolicy(float(os.environ.get("APPROVAL_COST_THRESHOLD", "50000")),
                                float(os.environ.get("APPROVAL_MAX_RISK", "0.40")))
        return PlanRun(scn, use_llm=self.use_llm, policy=policy).run()

    def _attach(self, user: str, run: PlanRun) -> None:
        run.audit.sink = lambda e: self.store.add_audit(user, e)

    def start(self, user: str, source: dict) -> PlanRun:
        """New planning run for this user (replaces their current workspace)."""
        with self._lock:
            run = self._build(source)
            self.store.set_workspace(user, source)
            for e in run.audit.entries:
                self.store.add_audit(user, e)
            self._attach(user, run)
            self._cache[user] = run
            s = run.summary()
            self.store.add_event(user, "run", {"source": source, "summary": s,
                                               "escalated": s["pending_approval"]})
            return run

    def get(self, user: str) -> PlanRun:
        with self._lock:
            if user in self._cache:
                return self._cache[user]
            ws = self.store.get_workspace(user)
        if ws is None:
            return self.start(user, {"type": "seed", "seed": 7})
        with self._lock:
            run = self._build(ws["source"])
            for ev in self.store.events(user, since=ws["created_at"]):
                if ev["type"] == "approve":
                    run.approve(ev["payload"]["prop_id"], user)
                elif ev["type"] == "reject":
                    run.reject(ev["payload"]["prop_id"], user, ev["payload"].get("reason", ""))
            stored = self.store.audit_entries(user)
            if stored:
                run.audit.entries = stored
            self._attach(user, run)
            self._cache[user] = run
            return run

    def decide(self, user: str, prop_id: str, approve: bool, reason: str = "") -> dict:
        run = self.get(user)
        prop = run.tools.proposals[prop_id]
        was_pending = prop["status"] == "PENDING_APPROVAL"
        res = run.approve(prop_id, user) if approve else run.reject(prop_id, user, reason)
        if was_pending:
            ws = self.store.get_workspace(user)
            self.store.add_event(user, "approve" if approve else "reject",
                                 {"prop_id": prop_id, "reason": reason, "kind": prop["kind"],
                                  "action_cost": prop["what_if"]["action_cost"],
                                  "pending_since": ws["created_at"] if ws else None,
                                  "seconds_to_decide": round(time.time() - ws["created_at"], 1) if ws else None})
        return res

    def forget(self, user: str) -> None:
        """Drop the in-memory copy (used by tests to simulate a restart)."""
        self._cache.pop(user, None)
