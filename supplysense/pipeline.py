"""The supervisor loop: detect -> route to specialists -> score every candidate with
the same what-if -> apply approval policy -> execute what policy allows -> audit."""
from __future__ import annotations

import os

from . import llm as llm_mod
from .agents import ROUTING
from .detect import EXCESS, LATE_PO, STOCKOUT, DetectConfig, ExceptionItem, detect
from .governance import ApprovalPolicy, AuditLog, IdentityIssuer
from .models import Scenario
from .state import PlanState
from .tools import ROLE_SCOPES, ToolRegistry

PRIORITY = {STOCKOUT: 0, LATE_PO: 1, EXCESS: 2}


class PlanRun:
    def __init__(self, scn: Scenario, detect_cfg: DetectConfig | None = None,
                 policy: ApprovalPolicy | None = None, secret: bytes | None = None,
                 llm=None, use_llm: bool = True):
        self.scn = scn
        self.detect_cfg = detect_cfg or DetectConfig()
        self.policy = policy or ApprovalPolicy(cost_threshold=scn.costs.approval_threshold)
        self.issuer = IdentityIssuer(secret or os.urandom(32))
        self.audit = AuditLog()
        self.tools = ToolRegistry(scn, PlanState(scn), self.audit, self.issuer)
        self.llm = llm if use_llm else (lambda _p: None)
        self.exceptions: list[ExceptionItem] = []
        self.linked: dict[str, str] = {}   # late-PO exc_id -> stockout exc_id that owns the fix

    def _token(self, role: str) -> str:
        return self.issuer.issue(role, ROLE_SCOPES[role])

    # ---------------------------------------------------------------- main loop
    def run(self) -> "PlanRun":
        self.exceptions = sorted(detect(self.scn, self.detect_cfg),
                                 key=lambda e: (PRIORITY[e.kind], -e.severity))
        stockout_by_key = {e.key: e.exc_id for e in self.exceptions if e.kind == STOCKOUT}
        self.audit.append("supervisor", "detected", {"count": len(self.exceptions)})
        exec_tok = self._token("executor")

        for n, exc in enumerate(self.exceptions, 1):
            if exc.kind == LATE_PO and exc.key in stockout_by_key:
                self.linked[exc.exc_id] = stockout_by_key[exc.key]
                self.audit.append("supervisor", "linked", {"exc": exc.exc_id,
                                                           "owned_by": stockout_by_key[exc.key]})
                continue
            # Greedy multi-action planning: after committing the best action, ask the
            # specialists again against the updated plan; stack a second action only
            # if it still has positive net benefit (e.g. transfer now + reorder later).
            rounds = 2 if exc.kind == STOCKOUT else 1
            for rnd in range(rounds):
                scored = []
                for agent in ROUTING[exc.kind]:
                    tok = self._token(agent.role)
                    for cand in agent.candidates(exc, self.tools, tok):
                        scored.append((cand, self.tools.what_if(tok, cand), agent.role, tok))
                if not scored:
                    break
                best = max(scored, key=lambda s: s[1]["net_benefit"])
                if best[0]["type"] != "NO_ACTION" and best[1]["net_benefit"] <= 0:
                    if rnd > 0:
                        break                       # nothing more worth doing
                    noop = {"type": "NO_ACTION", "key": exc.key}
                    best = (noop, self.tools.what_if(best[3], noop), best[2], best[3])
                self._commit(exc, n, rnd, best, scored, exec_tok)
                if best[0]["type"] == "NO_ACTION" or best[1]["p_stockout_after"] < 0.05:
                    break
            self._review_plan(exc, exec_tok)
        return self

    def _commit(self, exc, n, rnd, best, scored, exec_tok) -> None:
        action, wi, role, tok = best
        residual = 0.0 if exc.kind == LATE_PO else wi["p_stockout_after"]
        needs, reason = self.policy.needs_human(wi["action_cost"], residual)
        if action["type"] == "NO_ACTION":
            needs, reason = False, "no spend; monitor only"
        prop = {
            "prop_id": f"PR-{n:03d}" + ("" if rnd == 0 else chr(ord("a") + rnd)),
            "exc_id": exc.exc_id, "kind": exc.kind, "key": exc.key, "step": rnd + 1,
            "action": action, "what_if": wi, "residual_risk": residual,
            "needs_approval": needs, "approval_reason": reason,
            "status": "PENDING_APPROVAL" if needs else "AUTO_APPROVED",
            "alternatives": [{"action": c["type"], "net_benefit": w["net_benefit"],
                              "action_cost": w["action_cost"], "agent": r}
                             for c, w, r, _ in sorted(scored, key=lambda s: -s[1]["net_benefit"])],
        }
        prop["explanation"], prop["explanation_source"] = llm_mod.explain(exc.to_dict(), prop, self.llm)
        if exc.kind == LATE_PO:
            po = next(p for p in self.tools.read_pos(self._token("supplier"), exc.key)
                      if p["po_id"] == exc.detail["po_id"])
            prop["email_draft"], prop["email_source"] = llm_mod.draft_supplier_email(
                po, self.scn.nodes[exc.key].sku, self.scn.nodes[exc.key].wh,
                "Please confirm the new date and tell us if a partial shipment is possible.",
                self.llm if self.llm is not None else None)
        self.tools.submit_proposal(tok, prop)
        self.tools.state.apply(action)          # plan of record reserves the resources
        if not needs:
            self.tools.execute(exec_tok, prop["prop_id"])

    def _review_plan(self, exc, exec_tok) -> None:
        """Approval judges the whole multi-step plan: a step escalated only because
        it alone left risk high is re-checked against the plan's final residual risk.
        Cost-based escalations are never relaxed."""
        steps = [p for p in self.tools.proposals.values() if p["exc_id"] == exc.exc_id]
        if len(steps) < 2:
            return
        plan_residual = steps[-1]["what_if"]["p_stockout_after"]
        for p in steps:
            p["plan_residual_risk"] = plan_residual
            if p["status"] != "PENDING_APPROVAL":
                continue
            needs, reason = self.policy.needs_human(p["what_if"]["action_cost"], plan_residual)
            if not needs:
                p["needs_approval"], p["status"] = False, "AUTO_APPROVED"
                p["approval_reason"] = (f"{len(steps)}-step plan leaves {plan_residual:.0%} stockout risk; "
                                        "within auto-approval policy")
                p["explanation"], p["explanation_source"] = llm_mod.explain(exc.to_dict(), p, self.llm)
                self.audit.append("supervisor", "plan_reapproved",
                                  {"prop_id": p["prop_id"], "plan_residual_risk": plan_residual})
                self.tools.execute(exec_tok, p["prop_id"])

    # ---------------------------------------------------------------- human decisions
    def approve(self, prop_id: str, user: str) -> dict:
        prop = self.tools.proposals[prop_id]
        if prop["status"] != "PENDING_APPROVAL":
            return {"prop_id": prop_id, "status": prop["status"]}
        prop["status"] = "APPROVED"
        self.audit.append(f"human:{user}", "approved", {"prop_id": prop_id})
        return self.tools.execute(self._token("executor"), prop_id)

    def reject(self, prop_id: str, user: str, reason: str = "") -> dict:
        prop = self.tools.proposals[prop_id]
        if prop["status"] != "PENDING_APPROVAL":
            return {"prop_id": prop_id, "status": prop["status"]}
        prop["status"] = "REJECTED"
        self.audit.append(f"human:{user}", "rejected", {"prop_id": prop_id, "reason": reason})
        # rebuild the plan of record without the rejected action
        state = PlanState(self.scn)
        for p in self.tools.proposals.values():
            if p["status"] != "REJECTED":
                state.apply(p["action"])
        self.tools.state = state
        return {"prop_id": prop_id, "status": "REJECTED"}

    # ---------------------------------------------------------------- views
    @property
    def proposals(self) -> list[dict]:
        return list(self.tools.proposals.values())

    def summary(self) -> dict:
        props = self.proposals
        return {
            "exceptions": len(self.exceptions),
            "by_kind": {k: sum(e.kind == k for e in self.exceptions) for k in PRIORITY},
            "proposals": len(props),
            "auto_executed": sum(p["status"] == "EXECUTED" and not p["needs_approval"] for p in props),
            "pending_approval": sum(p["status"] == "PENDING_APPROVAL" for p in props),
            "linked_late_pos": len(self.linked),
            "planned_spend_inr": round(sum(p["what_if"]["action_cost"] for p in props)),
            "expected_net_benefit_inr": round(sum(p["what_if"]["net_benefit"] for p in props)),
            "audit_ok": self.audit.verify()[0],
        }
