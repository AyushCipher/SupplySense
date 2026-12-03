"""LLM layer: explanation and drafting ONLY. It never chooses an action or a number.

Every LLM explanation is checked: any number in the text must already exist in the
facts the planner computed. If the model invents or alters a figure, we discard
its text and fall back to a deterministic template. Without an API key the system
runs fully on templates."""
from __future__ import annotations

import json
import os
import re
import urllib.request
from typing import Callable, Optional

NUM_RE = re.compile(r"-?\d[\d,]*\.?\d*")


def _facts(exc: dict, prop: dict) -> dict:
    a, w = prop["action"], prop["what_if"]
    return {
        "exception": exc["kind"], "item": exc["key"], "action": a["type"],
        "action_detail": {k: v for k, v in a.items() if k != "type"},
        "action_cost_inr": round(w["action_cost"]),
        "expected_loss_without_action_inr": round(w["exposure_before"]),
        "expected_loss_with_action_inr": round(w["exposure_after"]),
        "net_benefit_inr": round(w["net_benefit"]),
        "stockout_probability_after": w["p_stockout_after"],
        "needs_approval": prop["needs_approval"], "approval_reason": prop["approval_reason"],
    }


def template_explanation(exc: dict, prop: dict) -> str:
    f = _facts(exc, prop)
    a = prop["action"]
    what = {
        "EXPEDITE_PO": f"Expedite {a.get('po_id')} to arrive on day {a.get('new_day')}",
        "NEW_ORDER": f"Place a {'rush' if a.get('expedited') else 'standard'} order of "
                     f"{a.get('qty')} units arriving day {a.get('arrival_day')}",
        "TRANSFER": f"Move {a.get('qty')} units from {a.get('from_key')} to {a.get('to_key')}, "
                    f"arriving day {a.get('arrival_day')}",
        "DEFER_PO": f"Push {a.get('po_id')} back to day {a.get('new_day')}",
        "NO_ACTION": "No change; monitor and confirm with the supplier",
    }[a["type"]]
    return (f"{what}. Costs INR {f['action_cost_inr']:,}; expected loss falls from "
            f"INR {f['expected_loss_without_action_inr']:,} to INR {f['expected_loss_with_action_inr']:,} "
            f"(net benefit INR {f['net_benefit_inr']:,}). "
            f"{'Needs approval: ' + f['approval_reason'] if f['needs_approval'] else 'Auto-approved under policy.'}")


def _allowed_numbers(obj) -> set[float]:
    out: set[float] = set()
    for m in NUM_RE.findall(json.dumps(obj)):
        try:
            out.add(round(float(m.replace(",", "")), 2))
        except ValueError:
            pass
    return out


def numbers_grounded(text: str, facts: dict) -> bool:
    allowed = _allowed_numbers(facts)
    for m in NUM_RE.findall(text):
        try:
            v = round(float(m.replace(",", "").rstrip(".")), 2)
        except ValueError:
            continue
        if v not in allowed:
            return False
    return True


def gemini_call(prompt: str) -> Optional[str]:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read())
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception:
        return None


def explain(exc: dict, prop: dict, llm: Optional[Callable[[str], Optional[str]]] = None) -> tuple[str, str]:
    """Returns (text, source) where source is 'llm' or 'template'."""
    facts = _facts(exc, prop)
    llm = llm or gemini_call
    prompt = ("You are explaining a supply-chain planning recommendation to a planner. "
              "Use 2-3 plain sentences. Use ONLY numbers that appear in these facts; "
              "do not compute new numbers. Facts: " + json.dumps(facts))
    text = llm(prompt)
    if text and numbers_grounded(text, facts):
        return text, "llm"
    return template_explanation(exc, prop), "template"


def supplier_email(po: dict, sku: str, wh: str, ask: str) -> str:
    return (f"Subject: {po['po_id']} - delivery update needed\n\n"
            f"Hello,\n\nYour revised ETA for {po['po_id']} ({po['qty']} units of {sku} to {wh}) "
            f"is day {po.get('revised_day')}, against the promised day {po['promised_day']}. "
            f"{ask}\n\nPlease confirm by reply.\n\nThanks,\nPlanning team")
