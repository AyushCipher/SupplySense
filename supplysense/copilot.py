"""Planner copilot: answers questions like "why is SKU-06 at risk in CHN?" or
"what if supplier SUP-2 slips 5 more days?" by calling the existing read-only
tools (same scoped, audited tool layer the agents and the MCP server use).

Rules:
  * The copilot has the read-only `mcp_client` scope: it can read and simulate,
    never propose, approve or execute.
  * Every number in an answer must appear in that answer's tool results (or in
    the question). Otherwise the draft is refused and the raw tool results are
    shown instead: the same grounding guard as the explanations.
  * Without an API key, a small rule-based router answers the two core
    question types deterministically, so the demo works offline.
"""
from __future__ import annotations

import json
import re
import time
from typing import Callable, Optional

from . import llm as L
from .detect import STOCKOUT
from .pipeline import PlanRun
from .tools import ROLE_SCOPES

SYSTEM = """You are the SupplySense planner copilot. You help supply chain planners understand exceptions,
proposals and what-if scenarios.
Rules:
- Answer ONLY from tool results. Call tools first; never guess.
- Every number you write must appear exactly as written in a tool result or in the question. Do not add,
  subtract, convert to percentages, or round. Probabilities stay as decimals (e.g. 0.42), as the tools give them.
- Item keys look like 'SKU-06@HYD' (SKU at warehouse); suppliers look like 'SUP-2'. Use find_nodes or
  list_suppliers to resolve loose names like 'SKU 6' or 'S2'.
- You cannot approve, reject or execute anything; say a planner must do that in the dashboard.
- Keep answers to at most 4 short sentences."""

TOOLS = [
    {"name": "list_exceptions", "description": "Detected exceptions (with count), optionally filtered.",
     "parameters": {"type": "object", "properties": {
         "kind": {"type": "string", "description": "STOCKOUT_RISK, LATE_PO or EXCESS_INVENTORY"},
         "warehouse": {"type": "string"}}}},
    {"name": "find_nodes", "description": "Resolve SKU and/or warehouse names to item keys with on-hand stock.",
     "parameters": {"type": "object", "properties": {"sku": {"type": "string"}, "warehouse": {"type": "string"}}}},
    {"name": "risk_breakdown", "description": "Why one item key is at risk: stock, forecast, cover, open POs, "
     "stockout probability and expected lost units before actions and with the current plan.",
     "parameters": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}},
    {"name": "list_proposals", "description": "Agent proposals (with count): status, cost, explanation.",
     "parameters": {"type": "object", "properties": {
         "status": {"type": "string", "description": "e.g. PENDING_APPROVAL, EXECUTED, REJECTED"},
         "key": {"type": "string"}}}},
    {"name": "list_suppliers", "description": "Suppliers with lead times and the SKUs they supply.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "read_pos", "description": "Open purchase orders for one item key.",
     "parameters": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}},
    {"name": "supplier_slip", "description": "What-if: all open POs of a supplier arrive extra_days later. "
     "Returns per-item stockout probability and lost units before/after, and extra expected cost.",
     "parameters": {"type": "object", "properties": {"supplier_id": {"type": "string"},
                                                     "extra_days": {"type": "integer"}},
                    "required": ["supplier_id", "extra_days"]}},
    {"name": "what_if", "description": "What-if for one action without committing it. type is one of "
     "EXPEDITE_PO (po_id, key, new_day), NEW_ORDER (key, qty, arrival_day, expedited), "
     "TRANSFER (from_key, to_key, key=to_key, qty, arrival_day), DEFER_PO (po_id, key, new_day).",
     "parameters": {"type": "object", "properties": {
         "type": {"type": "string"}, "key": {"type": "string"}, "po_id": {"type": "string"},
         "new_day": {"type": "integer"}, "qty": {"type": "integer"}, "arrival_day": {"type": "integer"},
         "expedited": {"type": "boolean"}, "from_key": {"type": "string"}, "to_key": {"type": "string"}},
         "required": ["type", "key"]}},
]


class Copilot:
    def __init__(self, run: PlanRun, chat: Callable = None, max_steps: int = 6, model: Optional[str] = None):
        self.run, self.max_steps, self.model = run, max_steps, model
        self.chat = chat or L.gemini_chat

    # ------------------------------------------------------------ tools
    def _tok(self) -> str:
        return self.run.issuer.issue("copilot", ROLE_SCOPES["mcp_client"])

    def call_tool(self, name: str, args: dict):
        t, r = self.run.tools, self.run
        try:
            if name == "list_exceptions":
                wh = (args.get("warehouse") or "").upper()
                ex = [e.to_dict() for e in r.exceptions
                      if (not args.get("kind") or e.kind == args["kind"]) and (not wh or e.key.endswith("@" + wh))]
                return {"count": len(ex), "exceptions": ex}
            if name == "find_nodes":
                return self._find(args.get("sku"), args.get("warehouse"))
            if name == "risk_breakdown":
                return t.risk_breakdown(self._tok(), self._resolve(args["key"]))
            if name == "list_proposals":
                props = [{k: p[k] for k in ("prop_id", "key", "kind", "status", "needs_approval", "approval_reason",
                                           "explanation")} | {"action": p["action"],
                                                              "action_cost": p["what_if"]["action_cost"],
                                                              "net_benefit": p["what_if"]["net_benefit"]}
                        for p in r.proposals if (not args.get("status") or p["status"] == args["status"])
                        and (not args.get("key") or p["key"] == self._resolve(args["key"]))]
                return {"count": len(props), "proposals": props}
            if name == "list_suppliers":
                return [{"supplier_id": s.supplier_id, "lead_time": s.lead_time,
                         "expedite_lead_time": s.expedite_lead_time, "expedite_premium": s.expedite_premium,
                         "skus": sorted(k for k, v in r.scn.sku_supplier.items() if v == s.supplier_id)}
                        for s in r.scn.suppliers.values()]
            if name == "read_pos":
                return t.read_pos(self._tok(), self._resolve(args["key"]))
            if name == "supplier_slip":
                return t.supplier_slip(self._tok(), self._supplier(args["supplier_id"]), int(args["extra_days"]))
            if name == "what_if":
                a = {k: v for k, v in args.items() if v is not None}
                for k in ("key", "from_key", "to_key"):
                    if k in a:
                        a[k] = self._resolve(a[k])
                return t.what_if(self._tok(), a)
            return {"error": f"unknown tool {name}"}
        except Exception as e:     # tool errors go back to the model, not to the user as a crash
            return {"error": f"{type(e).__name__}: {e}"}

    def _find(self, sku: Optional[str], wh: Optional[str]) -> list[dict]:
        out = []
        for k, n in self.run.scn.nodes.items():
            if sku and not _sku_match(sku, n.sku):
                continue
            if wh and n.wh.upper() != wh.upper():
                continue
            out.append({"key": k, "sku": n.sku, "warehouse": n.wh,
                        "on_hand": self.run.tools.state.on_hand[k]})
        return out

    def _resolve(self, key: str) -> str:
        if key in self.run.scn.nodes:
            return key
        if "@" in key:
            sku, wh = key.split("@", 1)
            hits = self._find(sku, wh)
            if len(hits) == 1:
                return hits[0]["key"]
        raise KeyError(f"unknown item key {key!r}; use find_nodes")

    def _supplier(self, s: str) -> str:
        if s in self.run.scn.suppliers:
            return s
        m = re.search(r"(\d+)$", s.strip())
        if m:
            for sid in self.run.scn.suppliers:
                if re.search(r"(\d+)$", sid) and int(re.search(r"(\d+)$", sid).group(1)) == int(m.group(1)):
                    return sid
        return s

    # ------------------------------------------------------------ ask
    def ask(self, question: str) -> dict:
        t0 = time.perf_counter()
        contents = [{"role": "user", "parts": [{"text": question}]}]
        trace, results = [], []
        usage = {"prompt_tokens": 0, "output_tokens": 0, "llm_calls": 0}
        for step in range(self.max_steps):
            r = self.chat(contents, TOOLS, SYSTEM, model=self.model)
            if r.get("error"):
                if r["error"] == "no GEMINI_API_KEY":
                    return self.ask_rules(question)
                return self._finish("error", f"Model call failed ({r['error'][:80]}). Try again.", trace,
                                    results, question, t0, usage)
            usage["llm_calls"] += 1
            usage["prompt_tokens"] += r.get("prompt_tokens") or 0
            usage["output_tokens"] += (r.get("output_tokens") or 0) + (r.get("thought_tokens") or 0)
            if r["calls"]:
                contents.append(r["content"])
                parts = []
                for c in r["calls"]:
                    res = self.call_tool(c["name"], c.get("args") or {})
                    trace.append({"name": c["name"], "args": c.get("args") or {}})
                    results.append(res)
                    parts.append({"functionResponse": {"name": c["name"], "response": {"result": res}}})
                contents.append({"role": "user", "parts": parts})
                continue
            return self._finish("llm", r.get("text") or "", trace, results, question, t0, usage)
        return self._finish("llm", "I could not finish within the tool-call budget.", trace, results,
                            question, t0, usage)

    def _finish(self, source, text, trace, results, question, t0, usage) -> dict:
        allowed = {"tool_results": results, "question": question}
        ung = L.ungrounded_numbers(text, allowed)
        out = {"question": question, "source": source, "tool_calls": trace, "grounded": not ung,
               "ungrounded_numbers": ung, "latency_s": round(time.perf_counter() - t0, 3), **usage}
        if ung:
            out["source"] = "refused"
            out["draft_rejected"] = text
            out["answer"] = ("I couldn't verify every number in my draft against the tool results, so here "
                             "is what the tools returned: " + _compact(results))
        else:
            out["answer"] = text
        self.run.audit.append("copilot", "copilot_answer", {"question": question, "source": out["source"],
                                                            "tools": [c["name"] for c in trace],
                                                            "grounded": out["grounded"]})
        return out

    # ------------------------------------------------------------ offline router
    def ask_rules(self, question: str) -> dict:
        t0 = time.perf_counter()
        q = question.strip()
        trace, results = [], []

        def call(name, **args):
            trace.append({"name": name, "args": args})
            res = self.call_tool(name, args)
            results.append(res)
            return res

        m_sup = re.search(r"\b(?:SUP-?|S)(\d+)\b", q, re.I)
        m_days = re.search(r"(\d+)\s*(?:more\s+)?days?", q, re.I)
        m_sku = re.search(r"\bSKU[\s-]?(\d+)\b", q, re.I)
        m_wh = re.search(r"\b(BLR|CHN|HYD|STORE-\d+)\b", q, re.I)
        if m_sup and m_days and re.search(r"slip|late|delay", q, re.I):
            res = call("supplier_slip", supplier_id=f"SUP-{m_sup.group(1)}", extra_days=int(m_days.group(1)))
            if "error" in res:
                text = f"I don't know that supplier. Known suppliers: {', '.join(res.get('suppliers', []))}."
            elif not res["affected_nodes"]:
                text = f"{res['supplier_id']} has no open purchase orders, so a slip changes nothing."
            elif all(r["p_stockout_after"] <= r["p_stockout_before"] and r["lost_units_after"] <= r["lost_units_before"]
                     for r in res["affected_nodes"]):
                tot = res["total_extra_expected_cost_inr"]
                text = (f"A {res['extra_days']}-day slip from {res['supplier_id']} moves {res['affected_pos']} open POs "
                        f"but does not raise stockout risk or lost units for any item. Expected cost "
                        f"{'falls' if tot < 0 else 'rises'} by INR {abs(tot):,}"
                        f"{' because the stock arrives later and costs less to carry' if tot < 0 else ''}.")
            else:
                top = res["affected_nodes"][0]
                text = (f"If {res['supplier_id']} slips {res['extra_days']} more days, {res['affected_pos']} open POs "
                        f"move. The worst hit is {top['key']}: stockout probability goes from "
                        f"{top['p_stockout_before']} to {top['p_stockout_after']} and expected lost units from "
                        f"{top['lost_units_before']} to {top['lost_units_after']}. Total extra expected cost: "
                        f"INR {res['total_extra_expected_cost_inr']:,}.")
        elif m_sku and m_wh:
            nodes = call("find_nodes", sku=f"SKU-{m_sku.group(1)}", warehouse=m_wh.group(1).upper())
            if not nodes:
                text = "I can't find that SKU at that warehouse."
            else:
                rb = call("risk_breakdown", key=nodes[0]["key"])
                b, p = rb["before_actions"], rb["with_current_plan"]
                pos = ", ".join(f"{po['po_id']} ({po['qty']} units, day "
                                f"{po['revised_day'] if po['revised_day'] is not None else po['promised_day']})"
                                for po in rb["open_pos"]) or "none"
                short = (f"first shortage on day {b['first_short_day']}" if b["first_short_day"] is not None
                         else "no shortage at forecast demand")
                text = (f"{rb['key']} has {rb['on_hand']:g} units on hand against {rb['avg_daily_forecast']} a day "
                        f"forecast ({rb['days_of_cover']} days of cover). Open POs: {pos}. Before any action the "
                        f"stockout probability is {b['p_stockout']} ({short}, {b['expected_lost_units']} expected "
                        f"lost units); with the current plan it is {p['p_stockout']}.")
        elif re.search(r"pending|approv", q, re.I):
            res = call("list_proposals", status="PENDING_APPROVAL")
            props = res["proposals"]
            text = ("Nothing is waiting for approval." if not props else
                    f"{res['count']} proposals wait for a planner: " +
                    "; ".join(f"{p['prop_id']} {p['key']} ({p['approval_reason']})" for p in props[:5]) + ".")
        else:
            excs = [e for e in self.run.exceptions if e.kind == STOCKOUT][:3]
            text = ("Without an LLM key I can answer: 'why is SKU-06 at risk in CHN?', 'what if supplier "
                    "SUP-2 slips 5 more days?' and 'what is pending approval?'. Top stockout risks now: "
                    + ", ".join(e.key for e in excs) + ".")
        return self._finish("rules", text, trace, results, question, t0,
                            {"prompt_tokens": 0, "output_tokens": 0, "llm_calls": 0})


def _sku_match(query: str, sku: str) -> bool:
    if query.strip().upper() == sku.upper():
        return True
    a, b = re.findall(r"\d+", query), re.findall(r"\d+", sku)
    prefix_q = re.sub(r"[^A-Z]", "", query.upper())
    prefix_s = re.sub(r"[^A-Z]", "", sku.upper())
    return bool(a and b and int(a[-1]) == int(b[-1]) and (not prefix_q or prefix_q == prefix_s))


def _compact(results: list) -> str:
    s = json.dumps(results, default=str)
    return s if len(s) < 1500 else s[:1500] + " ..."
