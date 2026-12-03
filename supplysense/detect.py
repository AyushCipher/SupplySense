"""Exception detection from what a planner can see today (forecast + supplier
signals). Thresholds are explicit parameters so they can be tuned and evaluated."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from statistics import mean

from .models import Scenario
from .planning import days_of_cover, expected_arrivals, simulate, stockout_probability

STOCKOUT, LATE_PO, EXCESS = "STOCKOUT_RISK", "LATE_PO", "EXCESS_INVENTORY"


@dataclass
class DetectConfig:
    p_stockout: float = 0.35     # flag when P(stockout in horizon) >= this
    late_days: int = 3           # revised ETA slip that counts as late
    excess_cover_days: float = 60.0


@dataclass
class ExceptionItem:
    exc_id: str
    kind: str
    key: str
    severity: float              # expected INR at risk (lost margin or carrying cost)
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def detect(scn: Scenario, cfg: DetectConfig | None = None) -> list[ExceptionItem]:
    cfg = cfg or DetectConfig()
    out: list[ExceptionItem] = []
    n = 0
    for key, node in sorted(scn.nodes.items()):
        arr = expected_arrivals(scn, key)
        sim = simulate(node.on_hand, node.forecast, arr, node.holding_per_day)
        p = stockout_probability(node, arr, scn.horizon)
        avg = mean(node.forecast)
        if p >= cfg.p_stockout:
            n += 1
            out.append(ExceptionItem(
                f"EX-{n:03d}", STOCKOUT, key,
                severity=round(max(sim.lost_units, avg) * node.lost_margin, 2),
                detail={"p_stockout": round(p, 3), "first_short_day": sim.first_short_day,
                        "expected_lost_units": round(sim.lost_units, 1)}))
        elif avg <= 0 and sim.end_inventory > 0:
            # stock with no forecast demand at all: dead stock. Cover is undefined, so the
            # severity is the carrying cost of the stock over the horizon.
            n += 1
            out.append(ExceptionItem(
                f"EX-{n:03d}", EXCESS, key,
                severity=round(sim.end_inventory * node.holding_per_day * scn.horizon, 2),
                detail={"end_cover_days": None, "end_inventory": round(sim.end_inventory),
                        "note": "no forecast demand"}))
        elif days_of_cover(sim.end_inventory, avg) > cfg.excess_cover_days:
            n += 1
            extra_days = days_of_cover(sim.end_inventory, avg) - cfg.excess_cover_days
            out.append(ExceptionItem(
                f"EX-{n:03d}", EXCESS, key,
                severity=round(extra_days * avg * node.holding_per_day * scn.horizon, 2),
                detail={"end_cover_days": round(days_of_cover(sim.end_inventory, avg), 1),
                        "end_inventory": round(sim.end_inventory)}))
        for po in scn.pos_for(key):
            if po.revised_day is not None and po.revised_day - po.promised_day >= cfg.late_days:
                n += 1
                out.append(ExceptionItem(
                    f"EX-{n:03d}", LATE_PO, key,
                    severity=round(po.qty * node.unit_cost * 0.01, 2),
                    detail={"po_id": po.po_id, "promised_day": po.promised_day,
                            "revised_day": po.revised_day,
                            "slip_days": po.revised_day - po.promised_day}))
    return out
