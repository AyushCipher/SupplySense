"""Mutable planning state: inventory and arrival schedules after committed actions.
Both the forecast-based planner and the realized-outcome evaluator use this,
so an action means exactly the same thing in both."""
from __future__ import annotations

import copy

from .models import Scenario


class PlanState:
    def __init__(self, scn: Scenario, realized: bool = False):
        self.scn = scn
        self.realized = realized
        self.on_hand = {k: float(n.on_hand) for k, n in scn.nodes.items()}
        # per-PO arrival day (believed or realized)
        self.po_day = {p.po_id: (scn.realized_arrival[p.po_id] if realized else p.expected_day)
                       for p in scn.pos}
        self.extra: dict[str, dict[int, float]] = {k: {} for k in scn.nodes}  # new orders/transfers

    def clone(self) -> "PlanState":
        c = PlanState.__new__(PlanState)
        c.scn, c.realized = self.scn, self.realized
        c.on_hand = dict(self.on_hand)
        c.po_day = dict(self.po_day)
        c.extra = copy.deepcopy(self.extra)
        return c

    def arrivals(self, key: str) -> dict[int, float]:
        out: dict[int, float] = dict(self.extra[key])
        for po in self.scn.pos_for(key):
            d = self.po_day[po.po_id]
            out[d] = out.get(d, 0) + po.qty
        return out

    def demand(self, key: str) -> list[float]:
        return self.scn.realized_demand[key] if self.realized else self.scn.nodes[key].forecast

    # ---- apply an action dict (see agents.py for the action vocabulary) ----
    def apply(self, action: dict) -> None:
        t = action["type"]
        if t in ("EXPEDITE_PO", "DEFER_PO"):
            self.po_day[action["po_id"]] = action["new_day"]
        elif t == "NEW_ORDER":
            day = action["arrival_day"]
            self.extra[action["key"]][day] = self.extra[action["key"]].get(day, 0) + action["qty"]
        elif t == "TRANSFER":
            self.on_hand[action["from_key"]] -= action["qty"]
            day = action["arrival_day"]
            self.extra[action["to_key"]][day] = self.extra[action["to_key"]].get(day, 0) + action["qty"]
        elif t == "NO_ACTION":
            pass
        else:
            raise ValueError(f"unknown action {t}")
