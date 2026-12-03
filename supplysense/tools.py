"""Scoped tool layer. Agents never touch state directly: every read, what-if and
write goes through a tool that checks the caller's signed identity and scope,
and every call is written to the audit log. This mirrors an MCP server boundary;
the same functions can be exposed over MCP without changing the agents."""
from __future__ import annotations

from statistics import mean

from .governance import AuditLog, AuthError, IdentityIssuer
from .models import Scenario
from .planning import safety_stock, simulate, stockout_probability
from .state import PlanState

ROLE_SCOPES = {
    "replenishment": ["inventory:read", "po:read", "supplier:read", "plan:simulate", "proposal:write"],
    "rebalance":     ["inventory:read", "plan:simulate", "proposal:write"],
    "supplier":      ["po:read", "supplier:read", "plan:simulate", "proposal:write"],
    "excess":        ["inventory:read", "po:read", "plan:simulate", "proposal:write"],
    "executor":      ["action:execute"],
    # external MCP clients (e.g. another company's agent or an IDE) can look and
    # simulate, but can never write proposals or execute -- humans approve.
    "mcp_client":    ["inventory:read", "po:read", "supplier:read", "plan:simulate"],
}


def action_cost(scn: Scenario, action: dict) -> float:
    c = scn.costs
    t = action["type"]
    if t == "EXPEDITE_PO":
        po = next(p for p in scn.pos if p.po_id == action["po_id"])
        node = scn.nodes[po.key]
        return scn.suppliers[po.supplier_id].expedite_premium * po.qty * node.unit_cost
    if t == "NEW_ORDER":
        node = scn.nodes[action["key"]]
        sup = scn.suppliers[scn.sku_supplier[node.sku]]
        prem = sup.expedite_premium * action["qty"] * node.unit_cost if action.get("expedited") else 0.0
        return c.order_fixed + prem
    if t == "TRANSFER":
        return c.transfer_per_unit_frac * scn.nodes[action["from_key"]].unit_cost * action["qty"]
    if t == "DEFER_PO":
        po = next(p for p in scn.pos if p.po_id == action["po_id"])
        return c.defer_fee_frac * po.qty * scn.nodes[po.key].unit_cost
    return 0.0


def node_cost(state: PlanState, key: str) -> dict:
    """Expected (or realized) lost margin + carrying cost for one node."""
    scn, node = state.scn, state.scn.nodes[key]
    sim = simulate(state.on_hand[key], state.demand(key), state.arrivals(key), node.holding_per_day)
    terminal = max(sim.end_inventory, 0) * node.holding_per_day * scn.costs.terminal_days
    return {"lost_units": sim.lost_units, "lost_margin": sim.lost_units * node.lost_margin,
            "holding": sim.holding_cost + terminal, "end_inventory": sim.end_inventory,
            "first_short_day": sim.first_short_day}


def affected_keys(action: dict) -> list[str]:
    if action["type"] == "TRANSFER":
        return [action["from_key"], action["to_key"]]
    return [action["key"]]


class ToolRegistry:
    def __init__(self, scn: Scenario, state: PlanState, audit: AuditLog, issuer: IdentityIssuer):
        self.scn, self.state, self.audit, self.issuer = scn, state, audit, issuer
        self.exec_state = state.clone()   # what has actually been executed
        self.proposals: dict[str, dict] = {}
        self.executed: set[str] = set()

    # ---------------------------------------------------------------- guard
    def _authorize(self, token: str, scope: str, tool: str, args: dict) -> str:
        try:
            claims = self.issuer.verify(token)
        except AuthError as e:
            self.audit.append("unknown", "tool_denied", {"tool": tool, "reason": str(e)})
            raise
        if scope not in claims["scopes"]:
            self.audit.append(claims["agent"], "tool_denied", {"tool": tool, "missing_scope": scope})
            raise AuthError(f"{claims['agent']} lacks scope {scope} for {tool}")
        self.audit.append(claims["agent"], "tool_call", {"tool": tool, "args": args})
        return claims["agent"]

    # ---------------------------------------------------------------- reads
    def read_node(self, token: str, key: str) -> dict:
        self._authorize(token, "inventory:read", "read_node", {"key": key})
        n = self.scn.nodes[key]
        return {"key": key, "sku": n.sku, "wh": n.wh, "on_hand": self.state.on_hand[key],
                "avg_daily_forecast": round(mean(n.forecast), 2), "demand_sd": n.demand_sd,
                "unit_cost": n.unit_cost}

    def read_pos(self, token: str, key: str) -> list[dict]:
        self._authorize(token, "po:read", "read_pos", {"key": key})
        return [{"po_id": p.po_id, "qty": p.qty, "supplier_id": p.supplier_id,
                 "promised_day": p.promised_day, "revised_day": p.revised_day,
                 "planned_day": self.state.po_day[p.po_id]} for p in self.scn.pos_for(key)]

    def read_supplier(self, token: str, sku: str) -> dict:
        self._authorize(token, "supplier:read", "read_supplier", {"sku": sku})
        s = self.scn.suppliers[self.scn.sku_supplier[sku]]
        return {"supplier_id": s.supplier_id, "lead_time": s.lead_time,
                "expedite_lead_time": s.expedite_lead_time, "expedite_premium": s.expedite_premium}

    def find_donors(self, token: str, sku: str, exclude_wh: str) -> list[dict]:
        """Sibling warehouses' surplus: stock they can give away without dropping
        below their own safety stock at any point in the horizon."""
        self._authorize(token, "inventory:read", "find_donors", {"sku": sku, "exclude": exclude_wh})
        out = []
        for key, n in self.scn.nodes.items():
            if n.sku != sku or n.wh == exclude_wh:
                continue
            sim_inv, inv, arr = [], self.state.on_hand[key], self.state.arrivals(key)
            for d, dem in enumerate(n.forecast):
                inv = inv + arr.get(d, 0) - dem
                sim_inv.append(inv)
            lt = self.scn.suppliers[self.scn.sku_supplier[sku]].lead_time
            surplus = min(min(sim_inv), self.state.on_hand[key]) - safety_stock(n.demand_sd, lt)
            if surplus > 0:
                out.append({"key": key, "surplus": int(surplus)})
        return sorted(out, key=lambda d: -d["surplus"])

    def _p_stockout(self, state: PlanState, key: str) -> float:
        n = self.scn.nodes[key]
        return stockout_probability(type(n)(n.sku, n.wh, int(state.on_hand[key]), n.forecast, n.demand_sd,
                                            n.unit_cost), state.arrivals(key), self.scn.horizon)

    def risk_breakdown(self, token: str, key: str) -> dict:
        """Why a node is (or is not) at risk: the inputs behind the stockout numbers,
        before any action and under the current plan of record."""
        self._authorize(token, "inventory:read", "risk_breakdown", {"key": key})
        n = self.scn.nodes[key]
        base = PlanState(self.scn)
        b, p = node_cost(base, key), node_cost(self.state, key)
        avg = mean(n.forecast)
        return {"key": key, "on_hand": base.on_hand[key], "avg_daily_forecast": round(avg, 2),
                "demand_sd": n.demand_sd, "days_of_cover": round(base.on_hand[key] / avg, 1) if avg else None,
                "horizon_days": self.scn.horizon,
                "open_pos": [{"po_id": po.po_id, "qty": po.qty, "supplier_id": po.supplier_id,
                              "promised_day": po.promised_day, "revised_day": po.revised_day}
                             for po in self.scn.pos_for(key)],
                "before_actions": {"p_stockout": round(self._p_stockout(base, key), 3),
                                   "first_short_day": b["first_short_day"],
                                   "expected_lost_units": round(b["lost_units"], 1)},
                "with_current_plan": {"p_stockout": round(self._p_stockout(self.state, key), 3),
                                      "first_short_day": p["first_short_day"],
                                      "expected_lost_units": round(p["lost_units"], 1)}}

    def supplier_slip(self, token: str, supplier_id: str, extra_days: int) -> dict:
        """What-if: every open PO from this supplier arrives `extra_days` later than
        currently planned. Nothing is committed."""
        self._authorize(token, "plan:simulate", "supplier_slip",
                        {"supplier_id": supplier_id, "extra_days": extra_days})
        if supplier_id not in self.scn.suppliers:
            return {"error": f"unknown supplier {supplier_id}", "suppliers": sorted(self.scn.suppliers)}
        trial = self.state.clone()
        keys = []
        for po in self.scn.pos:
            if po.supplier_id == supplier_id:
                trial.po_day[po.po_id] = self.state.po_day[po.po_id] + int(extra_days)
                if po.key not in keys:
                    keys.append(po.key)
        rows, total = [], 0.0
        for k in keys:
            b, a = node_cost(self.state, k), node_cost(trial, k)
            delta = (a["lost_margin"] + a["holding"]) - (b["lost_margin"] + b["holding"])
            total += delta
            rows.append({"key": k, "p_stockout_before": round(self._p_stockout(self.state, k), 3),
                         "p_stockout_after": round(self._p_stockout(trial, k), 3),
                         "lost_units_before": round(b["lost_units"], 1),
                         "lost_units_after": round(a["lost_units"], 1),
                         "extra_expected_cost_inr": round(delta)})
        rows.sort(key=lambda r: -r["extra_expected_cost_inr"])
        return {"supplier_id": supplier_id, "extra_days": int(extra_days), "affected_pos": sum(
            po.supplier_id == supplier_id for po in self.scn.pos), "affected_nodes": rows,
            "total_extra_expected_cost_inr": round(total)}

    # ---------------------------------------------------------------- what-if
    def what_if(self, token: str, action: dict) -> dict:
        self._authorize(token, "plan:simulate", "what_if", {"action": action})
        trial = self.state.clone()
        trial.apply(action)
        before = after = 0.0
        detail = {}
        for k in affected_keys(action):
            b, a = node_cost(self.state, k), node_cost(trial, k)
            before += b["lost_margin"] + b["holding"]
            after += a["lost_margin"] + a["holding"]
            detail[k] = {"lost_units_before": round(b["lost_units"], 1),
                         "lost_units_after": round(a["lost_units"], 1)}
        key = action.get("to_key", action.get("key"))
        node = self.scn.nodes[key]
        p_after = stockout_probability(
            type(node)(node.sku, node.wh, int(trial.on_hand[key]), node.forecast,
                       node.demand_sd, node.unit_cost), trial.arrivals(key), self.scn.horizon)
        cost = action_cost(self.scn, action)
        return {"action_cost": round(cost, 2), "exposure_before": round(before, 2),
                "exposure_after": round(after, 2),
                "net_benefit": round(before - after - cost, 2),
                "p_stockout_after": round(p_after, 3), "detail": detail}

    # ---------------------------------------------------------------- writes
    def submit_proposal(self, token: str, proposal: dict) -> str:
        agent = self._authorize(token, "proposal:write", "submit_proposal",
                                {"prop_id": proposal["prop_id"]})
        proposal["agent"] = agent
        self.proposals[proposal["prop_id"]] = proposal
        return proposal["prop_id"]

    def execute(self, token: str, prop_id: str) -> dict:
        self._authorize(token, "action:execute", "execute", {"prop_id": prop_id})
        prop = self.proposals[prop_id]
        if prop["status"] not in ("AUTO_APPROVED", "APPROVED", "EXECUTED"):
            raise AuthError(f"{prop_id} is {prop['status']}, not approved")
        if prop_id in self.executed:              # idempotent: re-running is a no-op
            return {"prop_id": prop_id, "executed": False, "reason": "already executed"}
        self.exec_state.apply(prop["action"])
        self.executed.add(prop_id)
        prop["status"] = "EXECUTED"
        self.audit.append("executor", "action_executed",
                          {"prop_id": prop_id, "action": prop["action"]})
        return {"prop_id": prop_id, "executed": True}
