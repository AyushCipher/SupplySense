"""Copilot evaluation: 30 planner questions on SYNTHETIC scenarios, answered by a LIVE model.

    python -m supplysense.copilot_eval run [--model gemini-3.5-flash-lite]
    python -m supplysense.copilot_eval score         # offline re-score from saved raw turns

Each question has an expected tool (with the right argument) and an expected key
number computed deterministically from the tools; the answer is checked for:
  grounded       every number appears in the tool results or question (else refused)
  right_tool     the expected tool was called with the expected key / supplier
  key_number     the expected number appears in the final answer
Every model turn is cached under eval/results/copilot/raw/ by a hash of the request.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import statistics

from . import llm as L
from .copilot import Copilot
from .data_gen import generate
from .detect import STOCKOUT
from .pipeline import PlanRun
from .settings import load_env

OUT = pathlib.Path(__file__).resolve().parents[1] / "eval" / "results" / "copilot"
RAW = OUT / "raw"
SEEDS = (7, 11, 23, 42, 101)


def build_questions() -> list[dict]:
    qs = []
    for seed in SEEDS:
        run = PlanRun(generate(seed), use_llm=False, secret=b"copilot-eval").run()
        tok = run.issuer.issue("eval", ["inventory:read", "plan:simulate", "po:read", "supplier:read"])
        risks = [e for e in run.exceptions if e.kind == STOCKOUT][:2]
        for e in risks:
            sku, wh = e.key.split("@")
            rb = run.tools.risk_breakdown(tok, e.key)
            qs.append({"seed": seed, "type": "why_at_risk", "q": f"Why is {sku} at risk in {wh}?",
                       "tool": "risk_breakdown", "arg": e.key,
                       "number": rb["before_actions"]["expected_lost_units"]})
        sups = sorted({p.supplier_id for p in run.scn.pos})[:2]
        for i, s in enumerate(sups):
            days = (5, 3)[i]
            res = run.tools.supplier_slip(tok, s, days)
            short = "S" + s.split("-")[1]
            qs.append({"seed": seed, "type": "supplier_slip",
                       "q": f"What if supplier {short} slips {days} more days?",
                       "tool": "supplier_slip", "arg": s, "number": res["total_extra_expected_cost_inr"]})
        pend = [p for p in run.proposals if p["status"] == "PENDING_APPROVAL"]
        qs.append({"seed": seed, "type": "pending", "q": "How many proposals are waiting for my approval?",
                   "tool": "list_proposals", "arg": None, "number": len(pend)})
        t = next((p for p in run.proposals if p["action"]["type"] == "TRANSFER"), None)
        if t:
            a = t["action"]
            wi = run.tools.what_if(tok, a)
            qs.append({"seed": seed, "type": "what_if_transfer",
                       "q": f"What would it cost to move {a['qty']} units from {a['from_key']} to {a['to_key']}, "
                            f"arriving day {a['arrival_day']}?",
                       "tool": "what_if", "arg": a["to_key"], "number": round(wi["action_cost"])})
    return qs


def caching_chat(model: str):
    def chat(contents, tools, system, model=model):
        RAW.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256(json.dumps([model, contents, system], sort_keys=True).encode()).hexdigest()[:24]
        f = RAW / f"{h}.json"
        if f.exists():
            rec = json.loads(f.read_text())
            if not rec.get("error"):
                return rec
        rec = L.gemini_chat(contents, tools, system, model=model)
        f.write_text(json.dumps(rec, indent=1))
        return rec
    return chat


def _has_number(text: str, n) -> bool:
    return abs(round(float(n), 2)) in {abs(v) for v in L._numbers(text or "")}


def evaluate(model: str) -> dict:
    rows = []
    runs = {}
    for q in build_questions():
        if q["seed"] not in runs:
            runs[q["seed"]] = PlanRun(generate(q["seed"]), use_llm=False, secret=b"copilot-eval").run()
        out = Copilot(runs[q["seed"]], chat=caching_chat(model), model=model).ask(q["q"])
        called = [c for c in out["tool_calls"] if c["name"] == q["tool"]]
        right = bool(called) and (q["arg"] is None or any(q["arg"] in json.dumps(c["args"]) or
                                                          q["arg"].split("-")[-1] in json.dumps(c["args"])
                                                          for c in called))
        rows.append({**q, "source": out["source"], "grounded": out["grounded"], "right_tool": right,
                     "key_number": out["source"] == "llm" and _has_number(out["answer"], q["number"]),
                     "answer": out["answer"], "draft_rejected": out.get("draft_rejected"),
                     "tools_called": [c["name"] for c in out["tool_calls"]], "llm_calls": out["llm_calls"],
                     "latency_s": out["latency_s"], "prompt_tokens": out["prompt_tokens"],
                     "output_tokens": out["output_tokens"]})
    OUT.mkdir(parents=True, exist_ok=True)
    tag = model.replace("/", "_")
    with open(OUT / f"scored_{tag}.jsonl", "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    n = len(rows)
    rate = lambda k: round(sum(bool(r[k]) for r in rows) / n, 3)
    by_type = {}
    for t in sorted({r["type"] for r in rows}):
        rs = [r for r in rows if r["type"] == t]
        by_type[t] = {"n": len(rs), "right_tool": round(sum(r["right_tool"] for r in rs) / len(rs), 3),
                      "key_number": round(sum(r["key_number"] for r in rs) / len(rs), 3),
                      "refused": round(sum(r["source"] == "refused" for r in rs) / len(rs), 3)}
    lat = sorted(r["latency_s"] for r in rows if r["source"] != "error")
    summ = {"model": model, "data": "questions on SYNTHETIC scenarios (seeds %s); LIVE model" % list(SEEDS),
            "questions": n, "answered_grounded": round(sum(r["source"] == "llm" for r in rows) / n, 3),
            "refused_by_guard": round(sum(r["source"] == "refused" for r in rows) / n, 3),
            "errors": sum(r["source"] == "error" for r in rows),
            "right_tool": rate("right_tool"), "key_number_in_answer": rate("key_number"),
            "mean_llm_calls": round(statistics.mean(r["llm_calls"] for r in rows), 2),
            "latency_p50_s": lat[len(lat) // 2] if lat else None,
            "latency_p95_s": lat[min(len(lat) - 1, round(0.95 * (len(lat) - 1)))] if lat else None,
            "mean_prompt_tokens": round(statistics.mean(r["prompt_tokens"] for r in rows), 1),
            "mean_output_tokens": round(statistics.mean(r["output_tokens"] for r in rows), 1),
            "by_type": by_type}
    (OUT / f"summary_{tag}.json").write_text(json.dumps(summ, indent=2))
    print(json.dumps(summ, indent=2))
    return summ


def main():
    ap = argparse.ArgumentParser(description="Copilot evaluation")
    ap.add_argument("cmd", choices=["run", "score", "plan"])
    ap.add_argument("--model", default=L.DEFAULT_MODEL)
    args = ap.parse_args()
    if args.cmd == "plan":
        qs = build_questions()
        print(f"{len(qs)} questions"); [print(" ", q["type"], "|", q["q"], "->", q["tool"], q["number"]) for q in qs]
        return
    load_env()
    evaluate(args.model)      # score == run: cached turns are reused, missing ones are fetched


if __name__ == "__main__":
    main()
