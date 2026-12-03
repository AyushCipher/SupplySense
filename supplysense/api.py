"""FastAPI service + planner dashboard.   uvicorn supplysense.api:app --reload

Environment (see .env.example):
  DATABASE_URL       Postgres URL; empty = in-memory store (single process, lost on restart)
  SESSION_SECRET     signs session cookies; if unset, a random one is used (sessions reset on restart)
  PILOT_INVITE_CODE  required to self-register; unset = registration closed
  ADMIN_USERS        comma-separated usernames that get the admin role on registration
  GUEST_ACCESS       "1" = allow one-click guest accounts (public demo)
  GEMINI_API_KEY     enables the LLM copilot (and LLM explanations if LLM_EXPLANATIONS=1)
  CHAT_LIMIT_PER_HOUR  copilot questions per user per hour (default 20; guests get half)
"""
from __future__ import annotations

import csv
import io
import json
import os
import pathlib
import secrets

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import __version__
from .adoption import compute as adoption_metrics
from .auth import USERNAME_RE, RateLimiter, SessionSigner, hash_password, verify_password
from .copilot import Copilot
from .erp import ErpConfig, import_extracts
from .erp.config import DEFAULT_FILES
from .planning import trajectory
from .settings import load_env
from .state import PlanState
from .store import make_store
from .workspace import Workspaces

load_env()

ROOT = pathlib.Path(__file__).parent
STATIC = ROOT / "static"
SAMPLE_EXTRACT = ROOT.parent / "samples" / "sap_extract_messy"
COOKIE = "ss_session"
MAX_UPLOAD = 5 * 1024 * 1024


class Credentials(BaseModel):
    username: str
    password: str = Field(min_length=8, max_length=128)
    invite_code: str = ""


class Question(BaseModel):
    question: str


class Decision(BaseModel):
    reason: str = Field("", max_length=500)


class Feedback(BaseModel):
    rating: int | None = Field(None, ge=1, le=5)
    text: str = Field("", max_length=2000)
    page: str = Field("", max_length=100)


class Survey(BaseModel):
    answers: dict[str, str | int] = Field(default_factory=dict)


SURVEY_QUESTIONS = {
    "role": "What is your role? (planner, buyer, analyst, student, engineer, other)",
    "clarity": "How clear were the recommendations and explanations? (1-5)",
    "trust": "Would you trust the auto-approved actions in your own job? (1-5)",
    "copilot": "How useful was the copilot? (1-5, or 0 if not used)",
    "missing": "What would stop you from using this at work?",
}


def create_app(store=None) -> FastAPI:
    store = store or make_store()
    ws = Workspaces(store)
    signer = SessionSigner(os.environ.get("SESSION_SECRET"))
    limit = int(os.environ.get("CHAT_LIMIT_PER_HOUR", "20"))
    chat_limit, guest_chat_limit = RateLimiter(limit), RateLimiter(max(1, limit // 2))
    admins = {u.strip() for u in os.environ.get("ADMIN_USERS", "").split(",") if u.strip()}
    app = FastAPI(title="SupplySense", version=__version__)
    app.state.store, app.state.workspaces = store, ws

    # ------------------------------------------------------------ auth helpers
    def user(request: Request) -> dict:
        claims = signer.read(request.cookies.get(COOKIE))
        if not claims or not store.get_user(claims["u"]):
            raise HTTPException(401, "not logged in")
        return {"username": claims["u"], "role": claims["r"]}

    def admin(u: dict = Depends(user)) -> dict:
        if u["role"] != "admin":
            raise HTTPException(403, "admin only")
        return u

    def login_response(resp: Response, request: Request, username: str, role: str) -> dict:
        secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        resp.set_cookie(COOKIE, signer.make(username, role), httponly=True, samesite="lax", secure=secure,
                        max_age=7 * 24 * 3600)
        store.add_event(username, "login", {"role": role})
        return {"username": username, "role": role}

    # ------------------------------------------------------------ pages
    @app.get("/")
    def index(request: Request):
        if not signer.read(request.cookies.get(COOKIE)):
            return RedirectResponse("/login")
        return FileResponse(STATIC / "index.html")

    @app.get("/login")
    def login_page():
        return FileResponse(STATIC / "login.html")

    @app.get("/adoption")
    def adoption_page(request: Request):
        if not signer.read(request.cookies.get(COOKIE)):
            return RedirectResponse("/login")
        return FileResponse(STATIC / "adoption.html")

    # ------------------------------------------------------------ public api
    @app.get("/api/health")
    def health():
        return {"ok": True, "version": __version__, "store": store.kind,
                "llm_copilot": bool(os.environ.get("GEMINI_API_KEY")),
                "sessions_persist": not signer.ephemeral}

    @app.get("/api/config")
    def config():
        return {"registration_open": bool(os.environ.get("PILOT_INVITE_CODE")),
                "guest_access": os.environ.get("GUEST_ACCESS") == "1", "survey": SURVEY_QUESTIONS}

    @app.post("/api/register")
    def register(c: Credentials, request: Request, response: Response):
        code = os.environ.get("PILOT_INVITE_CODE")
        if not code:
            raise HTTPException(403, "registration is closed")
        if not secrets.compare_digest(c.invite_code, code):
            raise HTTPException(403, "invalid invite code")
        if not USERNAME_RE.match(c.username):
            raise HTTPException(400, "username: 3-32 letters, digits, . _ -")
        role = "admin" if c.username in admins else "planner"
        try:
            store.create_user(c.username, hash_password(c.password), role)
        except ValueError:
            raise HTTPException(409, "username taken")
        return login_response(response, request, c.username, role)

    @app.post("/api/login")
    def login(c: Credentials, request: Request, response: Response):
        u = store.get_user(c.username)
        if not u or not verify_password(c.password, u["password_hash"]):
            raise HTTPException(401, "wrong username or password")
        return login_response(response, request, u["username"], u["role"])

    @app.post("/api/guest")
    def guest(request: Request, response: Response):
        if os.environ.get("GUEST_ACCESS") != "1":
            raise HTTPException(403, "guest access is off")
        name = "guest-" + secrets.token_hex(3)
        store.create_user(name, hash_password(secrets.token_urlsafe(24)), "guest")
        return login_response(response, request, name, "guest")

    @app.post("/api/logout")
    def logout(response: Response):
        response.delete_cookie(COOKIE)
        return {"ok": True}

    # ------------------------------------------------------------ workspace
    @app.get("/api/me")
    def me(u: dict = Depends(user)):
        w = store.get_workspace(u["username"])
        return u | {"workspace": w["source"] if w else None}

    @app.post("/api/run")
    def run(seed: int = 7, u: dict = Depends(user)):
        r = ws.start(u["username"], {"type": "seed", "seed": seed})
        return r.summary() | {"seed": seed}

    def _import(u, files: dict[str, str], cfg: ErpConfig, label: str) -> dict:
        res = import_extracts(files, cfg)
        report = res.report.to_dict()
        iid = store.add_import(u["username"], files, cfg.to_dict(), report)
        store.add_event(u["username"], "import", {"import_id": iid, "label": label,
                                                  "by_severity": report["by_severity"]})
        if res.scenario is None:
            raise HTTPException(422, {"message": "extract not usable", "report": report})
        r = ws.start(u["username"], {"type": "import", "import_id": iid, "label": label})
        return {"source": label, "import_id": iid,
                "data_quality": {k: report[k] for k in ("rows_in", "rows_loaded", "by_severity", "by_check")},
                "plan": r.summary()}

    @app.post("/api/import/sample")
    def import_sample(u: dict = Depends(user)):
        """Load the bundled messy SAP sample extract (synthetic) and plan on it."""
        cfg = ErpConfig.load(SAMPLE_EXTRACT / "onboarding.json")
        files = {t: (SAMPLE_EXTRACT / f).read_text(encoding="utf-8-sig")
                 for t, f in cfg.files.items() if (SAMPLE_EXTRACT / f).exists()}
        return _import(u, files, cfg, "sample SAP extract (synthetic)")

    @app.post("/api/import")
    async def import_upload(as_of: str = Form(...), files: list[UploadFile] = File(...), u: dict = Depends(user)):
        """Upload SAP-style CSV extracts named like the defaults (material_master.csv, ...)."""
        by_name = {v: k for k, v in DEFAULT_FILES.items()}
        texts = {}
        for f in files:
            table = by_name.get(pathlib.Path(f.filename or "").name)
            if table is None:
                raise HTTPException(400, f"unexpected file {f.filename}; expected one of {sorted(by_name)}")
            data = await f.read(MAX_UPLOAD + 1)
            if len(data) > MAX_UPLOAD:
                raise HTTPException(413, f"{f.filename} is larger than 5 MB")
            texts[table] = data.decode("utf-8-sig")
        try:
            cfg = ErpConfig(as_of=as_of)
            import datetime as _dt
            _dt.date.fromisoformat(as_of)
        except ValueError:
            raise HTTPException(400, "as_of must be YYYY-MM-DD")
        return _import(u, texts, cfg, "uploaded extract")

    @app.get("/api/import/report")
    def import_report(u: dict = Depends(user)):
        w = store.get_workspace(u["username"])
        if not w or w["source"]["type"] != "import":
            raise HTTPException(404, "current workspace is not an import")
        imp = store.get_import(w["source"]["import_id"])
        return {"source": w["source"].get("label"), "report": imp["report"]}

    @app.get("/api/state")
    def state(u: dict = Depends(user)):
        r = ws.get(u["username"])
        w = store.get_workspace(u["username"])
        return {"seed": r.scn.seed, "source": w["source"] if w else None, "summary": r.summary(),
                "exceptions": [e.to_dict() for e in r.exceptions], "linked": r.linked, "proposals": r.proposals}

    @app.get("/api/proposals/{prop_id}/projection")
    def projection(prop_id: str, u: dict = Depends(user)):
        r = ws.get(u["username"])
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

    def _decide(prop_id, u, approve, reason=""):
        r = ws.get(u["username"])
        if prop_id not in r.tools.proposals:
            raise HTTPException(404, f"No proposal {prop_id}")
        return ws.decide(u["username"], prop_id, approve, reason)

    @app.post("/api/proposals/{prop_id}/approve")
    def approve(prop_id: str, d: Decision | None = None, u: dict = Depends(user)):
        return _decide(prop_id, u, True)

    @app.post("/api/proposals/{prop_id}/reject")
    def reject(prop_id: str, d: Decision, u: dict = Depends(user)):
        return _decide(prop_id, u, False, d.reason)

    @app.get("/api/audit")
    def audit(limit: int = 200, u: dict = Depends(user)):
        r = ws.get(u["username"])
        ok, bad = r.audit.verify()
        return {"chain_ok": ok, "first_bad_seq": bad, "total": len(r.audit.entries),
                "entries": r.audit.entries[-limit:]}

    @app.get("/api/eval")
    def eval_results(dataset: str = "synthetic", u: dict = Depends(user)):
        if dataset not in ("synthetic", "m5", "rolling_synthetic", "rolling_m5"):
            raise HTTPException(400, "unknown dataset")
        f = ROOT.parent / "eval" / "results" / f"{dataset}.json"
        if not f.exists():
            raise HTTPException(404, f"no results for {dataset}")
        return json.loads(f.read_text())

    @app.post("/api/chat")
    def chat(q: Question, u: dict = Depends(user)):
        """Planner copilot: answers from read-only tool calls; numbers are grounding-checked."""
        text = q.question.strip()
        if not text or len(text) > 500:
            raise HTTPException(400, "question must be 1-500 characters")
        lim = guest_chat_limit if u["role"] == "guest" else chat_limit
        if not lim.allow(u["username"]):
            raise HTTPException(429, "copilot limit reached for this hour")
        out = Copilot(ws.get(u["username"])).ask(text)
        store.add_event(u["username"], "chat", {"source": out["source"], "grounded": out["grounded"],
                                                "tools": [c["name"] for c in out["tool_calls"]],
                                                "latency_s": out["latency_s"]})
        return out

    # ------------------------------------------------------------ adoption + pilot
    @app.get("/api/adoption")
    def adoption(days: int | None = None, u: dict = Depends(user)):
        m = adoption_metrics(store, days)
        if u["role"] != "admin":
            for g in m["groups"].values():
                g.pop("per_planner", None)
        return m

    @app.post("/api/feedback")
    def feedback(f: Feedback, u: dict = Depends(user)):
        if f.rating is None and not f.text.strip():
            raise HTTPException(400, "give a rating or a comment")
        store.add_feedback(u["username"], "feedback", f.model_dump())
        store.add_event(u["username"], "feedback", {"rating": f.rating, "page": f.page})
        return {"ok": True}

    @app.post("/api/survey")
    def survey(s: Survey, u: dict = Depends(user)):
        answers = {k: str(v)[:1000] for k, v in s.answers.items() if k in SURVEY_QUESTIONS}
        if not answers:
            raise HTTPException(400, "no recognised answers")
        store.add_feedback(u["username"], "survey", answers)
        store.add_event(u["username"], "feedback", {"survey": True})
        return {"ok": True}

    @app.get("/api/feedback/export")
    def feedback_export(u: dict = Depends(admin)):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["id", "ts", "username", "kind", "rating", "text", "page"] + list(SURVEY_QUESTIONS))
        for f in store.feedback():
            p = f["payload"]
            w.writerow([f["id"], f["ts"], f["username"], f["kind"], p.get("rating", ""), p.get("text", ""),
                        p.get("page", "")] + [p.get(k, "") for k in SURVEY_QUESTIONS])
        return PlainTextResponse(buf.getvalue(), media_type="text/csv")

    return app


app = create_app()
