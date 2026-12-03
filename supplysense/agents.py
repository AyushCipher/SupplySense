"""Specialist agents and the supervisor.

Agents generate candidate actions through scoped tools; the supervisor scores
every candidate with the same deterministic what-if and picks the cheapest total
expected cost. Agents cannot execute anything and cannot see the future."""
from __future__ import annotations

import math

from .detect import EXCESS, LATE_PO, STOCKOUT, ExceptionItem
from .planning import safety_stock
from .tools import ToolRegistry


class ReplenishmentAgent:
    role = "replenishment"

    def candidates(self, exc: ExceptionItem, tools: ToolRegistry, tok: str) -> list[dict]:
        node = tools.read_node(tok, exc.key)
        sup = tools.read_supplier(tok, node["sku"])
        out = []
        for po in tools.read_pos(tok, exc.key):
            if po["planned_day"] > sup["expedite_lead_time"]:
                out.append({"type": "EXPEDITE_PO", "key": exc.key, "po_id": po["po_id"],
                            "new_day": sup["expedite_lead_time"]})
        lost = exc.detail.get("expected_lost_units", 0) or 0
        need = math.ceil(lost + safety_stock(node["demand_sd"], sup["expedite_lead_time"]))
        need = max(need, math.ceil(node["avg_daily_forecast"] * 3))
        out.append({"type": "NEW_ORDER", "key": exc.key, "qty": need,
                    "arrival_day": sup["expedite_lead_time"], "expedited": True})
        if sup["lead_time"] < tools.scn.horizon:
            out.append({"type": "NEW_ORDER", "key": exc.key, "qty": need,
                        "arrival_day": sup["lead_time"], "expedited": False})
        return out


class RebalanceAgent:
    role = "rebalance"

    def candidates(self, exc: ExceptionItem, tools: ToolRegistry, tok: str) -> list[dict]:
        node = tools.read_node(tok, exc.key)
        lost = exc.detail.get("expected_lost_units", 0) or 0
        lt = tools.scn.costs.transfer_lead_time
        need = math.ceil(lost + safety_stock(node["demand_sd"], lt))
        out = []
        for donor in tools.find_donors(tok, node["sku"], node["wh"])[:2]:
            qty = min(donor["surplus"], max(need, 1))
            if qty > 0:
                out.append({"type": "TRANSFER", "from_key": donor["key"], "to_key": exc.key,
                            "key": exc.key, "qty": int(qty), "arrival_day": lt})
        return out


class ExcessAgent:
    role = "excess"

    def candidates(self, exc: ExceptionItem, tools: ToolRegistry, tok: str) -> list[dict]:
        out = []
        h = tools.scn.horizon
        for po in tools.read_pos(tok, exc.key):
            new_day = min(po["planned_day"] + 14, h - 1)
            if new_day > po["planned_day"]:
                out.append({"type": "DEFER_PO", "key": exc.key, "po_id": po["po_id"], "new_day": new_day})
        return out


class SupplierAgent:
    """Late POs: if the slip already creates a stockout, the stockout exception owns
    the fix (it plans with the revised ETA). Otherwise acknowledge and chase."""
    role = "supplier"

    def candidates(self, exc: ExceptionItem, tools: ToolRegistry, tok: str) -> list[dict]:
        tools.read_pos(tok, exc.key)
        return [{"type": "NO_ACTION", "key": exc.key, "po_id": exc.detail["po_id"]}]


ROUTING = {STOCKOUT: [ReplenishmentAgent(), RebalanceAgent()],
           EXCESS: [ExcessAgent()],
           LATE_PO: [SupplierAgent()]}
