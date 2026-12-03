"""FastAPI service + planner dashboard.  Run:  uvicorn supplysense.api:app --reload"""
from __future__ import annotations

import json
import pathlib

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .copilot import Copilot
from .data_gen import generate
from .erp import ErpConfig, import_extracts
from .erp.config import DEFAULT_FILES
from .pipeline import PlanRun
from .planning import trajectory
from .settings import load_env
from .state import PlanState

load_env()

ROOT = pathlib.Path(__file__).parent
SAMPLE_EXTRACT = ROOT.parent / "samples" / "sap_extract_messy"
app = FastAPI(title="SupplySense", version="0.1.0")
_runs: dict[str, PlanRun] = {}
_imports: dict[str, dict] = {}


def _run() -> PlanRun:
    if "current" not in _runs:
        _runs["current"] = PlanRun(generate(7)).run()
    return _runs["current"]


class Question(BaseModel):
    question: str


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


def _load_import(res, label: str) -> dict:
    report = res.report.to_dict()
    _imports["current"] = {"source": label, "report": report}
    if res.scenario is None:
        raise HTTPException(422, {"message": "extract not usable", "report": report})
    _runs["current"] = PlanRun(res.scenario).run()
    return {"source": label, "data_quality": {k: report[k] for k in ("rows_in", "rows_loaded", "by_severity", "by_check")},
            "plan": _runs["current"].summary()}


@app.post("/api/import/sample")
def import_sample():
    """Load the bundled messy SAP sample extract (synthetic) and plan on it."""
    cfg = ErpConfig.load(SAMPLE_EXTRACT / "onboarding.json")
    return _load_import(import_extracts(SAMPLE_EXTRACT, cfg), "sample SAP extract (synthetic)")


@app.post("/api/import")
async def import_upload(as_of: str = Form(...), files: list[UploadFile] = File(...)):
    """Upload SAP-style CSV extracts named like the defaults (material_master.csv, ...)."""
    by_name = {v: k for k, v in DEFAULT_FILES.items()}
    texts = {}
    for f in files:
        table = by_name.get(pathlib.Path(f.filename or "").name)
        if table is None:
            raise HTTPException(400, f"unexpected file {f.filename}; expected one of {sorted(by_name)}")
        texts[table] = (await f.read()).decode("utf-8-sig")
    return _load_import(import_extracts(texts, ErpConfig(as_of=as_of)), "uploaded extract")


@app.get("/api/import/report")
def import_report():
    if "current" not in _imports:
        raise HTTPException(404, "No extract imported yet")
    return _imports["current"]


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
    f = ROOT.parent / "eval" / "results" / "synthetic.json"
    if not f.exists():
        raise HTTPException(404, "Run `python -m supplysense.evaluate --sweep` first")
    return json.loads(f.read_text())


@app.post("/api/chat")
def chat(q: Question):
    """Planner copilot: answers from read-only tool calls; numbers are grounding-checked."""
    if not q.question.strip() or len(q.question) > 500:
        raise HTTPException(400, "question must be 1-500 characters")
    return Copilot(_run()).ask(q.question.strip())
