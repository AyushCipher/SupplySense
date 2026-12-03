"""FastAPI service + planner dashboard.  Run:  uvicorn supplysense.api:app --reload"""
from __future__ import annotations

import json
import pathlib

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .data_gen import generate
from .pipeline import PlanRun
from .planning import trajectory
from .state import PlanState

ROOT = pathlib.Path(__file__).parent
app = FastAPI(title="SupplySense", version="0.1.0")
_runs: dict[str, PlanRun] = {}


def _run() -> PlanRun:
    if "current" not in _runs:
        _runs["current"] = PlanRun(generate(7)).run()
    return _runs["current"]


class Decision(BaseModel):
    user: str = "planner"
    reason: str = ""


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.post("/api/run")
def run(seed: int = 7):
    _runs["current"] = PlanRun(generate(seed)).run()
    return _runs["current"].summary() | {"seed": seed}


@app.get("/api/state")
def state():
    r = _run()
    return {"seed": r.scn.seed, "summary": r.summary(),
            "exceptions": [e.to_dict() for e in r.exceptions],
            "linked": r.linked, "proposals": r.proposals}


@app.get("/api/proposals/{prop_id}/projection")
def projection(prop_id: str):
    r = _run()
    p = r.tools.proposals.get(prop_id)
    if not p:
        raise HTTPException(404, f"No proposal {prop_id}")
    key = p["action"].get("to_key", p["key"])
    base = PlanState(r.scn)
    with_act = base.clone()
    with_act.apply(p["action"])
    node = r.scn.nodes[key]
    return {"key": key, "forecast": node.forecast,
            "without": trajectory(base.on_hand[key], node.forecast, base.arrivals(key)),
            "with": trajectory(with_act.on_hand[key], node.forecast, with_act.arrivals(key))}


@app.post("/api/proposals/{prop_id}/approve")
def approve(prop_id: str, d: Decision):
    r = _run()
    if prop_id not in r.tools.proposals:
        raise HTTPException(404, f"No proposal {prop_id}")
    return r.approve(prop_id, d.user)


@app.post("/api/proposals/{prop_id}/reject")
def reject(prop_id: str, d: Decision):
    r = _run()
    if prop_id not in r.tools.proposals:
        raise HTTPException(404, f"No proposal {prop_id}")
    return r.reject(prop_id, d.user, d.reason)


@app.get("/api/audit")
def audit(limit: int = 200):
    r = _run()
    ok, bad = r.audit.verify()
    return {"chain_ok": ok, "first_bad_seq": bad, "total": len(r.audit.entries),
            "entries": r.audit.entries[-limit:]}


@app.get("/api/eval")
def eval_results():
    f = ROOT.parent / "eval_results.json"
    if not f.exists():
        raise HTTPException(404, "Run `python -m supplysense.evaluate` first")
    return json.loads(f.read_text())
