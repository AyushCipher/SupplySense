"""LLM layer: explanation and drafting ONLY. It never chooses an action or a number.

Every LLM text is checked: any number in it must already exist in the facts the
planner computed (the grounding guard). If the model invents or alters a figure,
its text is discarded and a deterministic template is used. Without an API key
the system runs fully on templates.

For evaluation, the model can also be asked for structured output: the text plus
a list of claims {field, value} naming which fact each number came from. That
allows a stricter, deterministic faithfulness check than the guard alone (the
guard accepts a number if it appears *anywhere* in the facts; the claim check
also requires it to be attributed to the right fact).
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

NUM_RE = re.compile(r"-?\d[\d,]*\.?\d*")
DEFAULT_MODEL = "gemini-3.5-flash-lite"


# ---------------------------------------------------------------- facts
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
        "stockout_probability_after_pct": round(100 * w["p_stockout_after"]),
        "needs_approval": prop["needs_approval"], "approval_reason": prop["approval_reason"],
    }


def email_facts(po: dict, sku: str, wh: str, ask: str) -> dict:
    slip = (po["revised_day"] - po["promised_day"]) if po.get("revised_day") is not None else None
    return {"po_id": po["po_id"], "qty": po["qty"], "sku": sku, "warehouse": wh,
            "promised_day": po["promised_day"], "revised_day": po.get("revised_day"),
            "slip_days": slip, "ask": ask}


def identifiers(facts: dict) -> list[str]:
    """Identifier strings (item keys, PO ids) whose digits are not quantities."""
    out = []
    for k in ("item", "po_id", "sku", "warehouse"):
        if isinstance(facts.get(k), str):
            out.append(facts[k])
    for k in ("po_id", "from_key", "to_key", "key"):
        v = facts.get("action_detail", {}).get(k)
        if isinstance(v, str):
            out.append(v)
    return sorted(set(out), key=len, reverse=True)


# ---------------------------------------------------------------- templates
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


def supplier_email(po: dict, sku: str, wh: str, ask: str) -> str:
    return (f"Subject: {po['po_id']} - delivery update needed\n\n"
            f"Hello,\n\nYour revised ETA for {po['po_id']} ({po['qty']} units of {sku} to {wh}) "
            f"is day {po.get('revised_day')}, against the promised day {po['promised_day']}. "
            f"{ask}\n\nPlease confirm by reply.\n\nThanks,\nPlanning team")


# ---------------------------------------------------------------- guard
def _allowed_numbers(obj) -> set[float]:
    out: set[float] = set()
    for m in NUM_RE.findall(json.dumps(obj)):
        try:
            out.add(round(float(m.replace(",", "")), 2))
        except ValueError:
            pass
    return out


def _numbers(text: str) -> list[float]:
    out = []
    for m in NUM_RE.findall(text):
        try:
            out.append(round(float(m.replace(",", "").rstrip(".")), 2))
        except ValueError:
            continue
    return out


def ungrounded_numbers(text: str, facts: dict) -> list[float]:
    """Numbers in `text` that do not appear in `facts`. Compared by absolute value:
    sign is usually carried by words ("saves INR 986" for a delta of -986), and the
    regex also reads hyphens in identifiers like SKU-06 as minus signs."""
    allowed = {abs(v) for v in _allowed_numbers(facts)}
    return [v for v in _numbers(text) if abs(v) not in allowed]


def numbers_grounded(text: str, facts: dict) -> bool:
    return not ungrounded_numbers(text, facts)


def _flat(facts: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in facts.items():
        if isinstance(v, dict):
            out.update(_flat(v, f"{prefix}{k}."))
        else:
            out[f"{prefix}{k}"] = v
    return out


def check_structured(raw: Optional[str], facts: dict, text_keys=("explanation",)) -> dict:
    """Score one structured model output. Returns the checks used in the live eval."""
    res = {"json_valid": False, "text": None, "guard_pass": False, "ungrounded": [],
           "claims": 0, "claims_correct": 0, "unattributed": [], "faithful": False}
    if not raw:
        return res
    try:
        s = raw.strip()
        if s.startswith("```"):
            s = s.strip("`").split("\n", 1)[1] if "\n" in s else s
            s = s.rsplit("```", 1)[0]
        obj = json.loads(s)
        text = "\n".join(str(obj[k]) for k in text_keys)
        claims = obj.get("claims", [])
        assert isinstance(claims, list) and all(isinstance(c, dict) for c in claims)
    except Exception:
        return res
    res.update(json_valid=True, text=text)
    res["ungrounded"] = ungrounded_numbers(text, facts)
    res["guard_pass"] = not res["ungrounded"]
    flat = _flat(facts)
    correct_values = set()
    for c in claims:
        res["claims"] += 1
        field, val = c.get("field"), c.get("value")
        try:
            v = round(float(str(val).replace(",", "")), 2)
            fv = round(float(flat[field]), 2)
        except (KeyError, TypeError, ValueError):
            continue
        if v == fv:
            res["claims_correct"] += 1
            correct_values.add(v)
    stripped = text
    for ident in identifiers(facts):
        stripped = stripped.replace(ident, " ")
    res["unattributed"] = [v for v in _numbers(stripped) if v not in correct_values]
    res["faithful"] = res["guard_pass"] and not res["unattributed"] and res["claims"] == res["claims_correct"]
    return res


# ---------------------------------------------------------------- Gemini
def gemini_generate(prompt: str, model: Optional[str] = None, temperature: Optional[float] = None,
                    seed: Optional[int] = None, json_mode: bool = False, timeout: int = 60,
                    retries: int = 3) -> dict:
    """One Gemini call. Returns text, latency, token usage and errors (never raises).
    The key goes in a header, never in the URL, so it cannot leak into logs."""
    key = os.environ.get("GEMINI_API_KEY")
    model = model or os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    out = {"model": model, "text": None, "latency_s": None, "prompt_tokens": None,
           "output_tokens": None, "thought_tokens": None, "error": None, "attempts": 0}
    if not key:
        out["error"] = "no GEMINI_API_KEY"
        return out
    cfg: dict = {}
    if temperature is not None:
        cfg["temperature"] = temperature
    if seed is not None:
        cfg["seed"] = seed
    if json_mode:
        cfg["responseMimeType"] = "application/json"
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg}).encode()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    for attempt in range(1, retries + 1):
        out["attempts"] = attempt
        req = urllib.request.Request(url, body, {"Content-Type": "application/json", "x-goog-api-key": key})
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
            out["latency_s"] = round(time.perf_counter() - t0, 3)
            u = data.get("usageMetadata", {})
            out["prompt_tokens"] = u.get("promptTokenCount")
            out["output_tokens"] = u.get("candidatesTokenCount")
            out["thought_tokens"] = u.get("thoughtsTokenCount")
            parts = data["candidates"][0]["content"]["parts"]
            out["text"] = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
            out["error"] = None
            return out
        except urllib.error.HTTPError as e:
            out["error"] = f"HTTP {e.code}: {e.read()[:300].decode(errors='replace')}"
            if e.code not in (429, 500, 503) or attempt == retries:
                return out
            time.sleep(min(60, 5 * 2 ** attempt))
        except Exception as e:  # network, malformed response
            out["error"] = f"{type(e).__name__}: {e}"[:300]
            if attempt == retries:
                return out
            time.sleep(3 * attempt)
    return out


def gemini_call(prompt: str) -> Optional[str]:
    """Plain-text call used by the pipeline; None means 'use the template'."""
    if not os.environ.get("GEMINI_API_KEY"):
        return None
    return gemini_generate(prompt, timeout=15, retries=1)["text"]


# ---------------------------------------------------------------- prompts
def explanation_prompt(facts: dict) -> str:
    return ("You are explaining a supply-chain planning recommendation to a planner. "
            "Use 2-3 plain sentences. Use ONLY numbers that appear in these facts; "
            "do not compute new numbers. Facts: " + json.dumps(facts))


def structured_explanation_prompt(facts: dict) -> str:
    return ("You explain a supply-chain planning recommendation to a busy planner.\n"
            "Return JSON only, with this shape:\n"
            '{"explanation": "<2-3 plain sentences>", '
            '"claims": [{"field": "<fact key>", "value": <number>}]}\n'
            "Rules:\n- Use ONLY numbers that appear in the facts, exactly as written there. "
            "Do not compute, round or convert numbers.\n"
            "- For every number in the explanation (except inside item or PO identifiers), add one claim "
            "naming the fact it came from. Use dotted keys for nested facts, e.g. action_detail.qty.\n"
            "- Say whether the action needs planner approval and why.\n"
            "Facts: " + json.dumps(facts))


def structured_email_prompt(facts: dict) -> str:
    return ("Draft a short, polite email from a supply planner to a supplier about a late purchase order.\n"
            "Return JSON only, with this shape:\n"
            '{"subject": "<subject line>", "body": "<email body, under 120 words>", '
            '"claims": [{"field": "<fact key>", "value": <number>}]}\n'
            "Rules:\n- Use ONLY numbers that appear in the facts, exactly as written. Do not compute new numbers "
            "or invent dates, prices or names.\n"
            "- For every number in subject or body (except inside the PO id or SKU), add one claim naming the fact.\n"
            "- Include the request in `ask`. Sign off as 'Planning team'.\n"
            "Facts: " + json.dumps(facts))


# ---------------------------------------------------------------- entry points
def explain(exc: dict, prop: dict, llm: Optional[Callable[[str], Optional[str]]] = None) -> tuple[str, str]:
    """Returns (text, source) where source is 'llm' or 'template'."""
    facts = _facts(exc, prop)
    llm = llm or gemini_call
    text = llm(explanation_prompt(facts))
    if text and numbers_grounded(text, facts):
        return text, "llm"
    return template_explanation(exc, prop), "template"


def draft_supplier_email(po: dict, sku: str, wh: str, ask: str,
                         llm: Optional[Callable[[str], Optional[str]]] = None) -> tuple[str, str]:
    """LLM email draft with the same guard; template fallback. Returns (text, source)."""
    facts = email_facts(po, sku, wh, ask)
    llm = llm or (lambda p: gemini_generate(p, json_mode=True, timeout=15, retries=1)["text"]
                  if os.environ.get("GEMINI_API_KEY") else None)
    chk = check_structured(llm(structured_email_prompt(facts)), facts, text_keys=("subject", "body"))
    if chk["json_valid"] and chk["guard_pass"]:
        subj, body = chk["text"].split("\n", 1)
        return f"Subject: {subj}\n\n{body}", "llm"
    return supplier_email(po, sku, wh, ask), "template"


def gemini_chat(contents: list[dict], tools: list[dict], system: str, model: Optional[str] = None,
                temperature: float = 0.0, timeout: int = 60, retries: int = 3) -> dict:
    """One function-calling turn. Returns the model's content (to append verbatim,
    which preserves thought signatures), its function calls and text, usage, latency."""
    key = os.environ.get("GEMINI_API_KEY")
    model = model or os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    out = {"model": model, "content": None, "calls": [], "text": None, "latency_s": None,
           "prompt_tokens": None, "output_tokens": None, "thought_tokens": None, "error": None}
    if not key:
        out["error"] = "no GEMINI_API_KEY"
        return out
    body = json.dumps({"contents": contents, "tools": [{"functionDeclarations": tools}],
                       "systemInstruction": {"parts": [{"text": system}]},
                       "generationConfig": {"temperature": temperature}}).encode()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, body, {"Content-Type": "application/json", "x-goog-api-key": key})
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
            out["latency_s"] = round(time.perf_counter() - t0, 3)
            u = data.get("usageMetadata", {})
            out.update(prompt_tokens=u.get("promptTokenCount"), output_tokens=u.get("candidatesTokenCount"),
                       thought_tokens=u.get("thoughtsTokenCount"))
            content = data["candidates"][0].get("content", {"role": "model", "parts": []})
            content.setdefault("role", "model")
            parts = content.get("parts", [])
            out["content"] = content
            out["calls"] = [p["functionCall"] for p in parts if "functionCall" in p]
            out["text"] = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip() or None
            out["error"] = None
            return out
        except urllib.error.HTTPError as e:
            out["error"] = f"HTTP {e.code}: {e.read()[:300].decode(errors='replace')}"
            if e.code not in (429, 500, 503) or attempt == retries:
                return out
            time.sleep(min(60, 5 * 2 ** attempt))
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"[:300]
            if attempt == retries:
                return out
            time.sleep(3 * attempt)
    return out
