"""Deterministic planning math. No LLM anywhere in this file -- these numbers
are what decisions are made on, so they must be reproducible and testable."""
from __future__ import annotations

import math
from dataclasses import dataclass

from .models import Node, Scenario

Z_95 = 1.65  # ~95% cycle service level


def safety_stock(demand_sd: float, lead_time: int, z: float = Z_95) -> float:
    return z * demand_sd * math.sqrt(max(lead_time, 0))


def expected_arrivals(scn: Scenario, key: str) -> dict[int, int]:
    """Arrivals a planner should expect today: revised ETA if the supplier sent one."""
    out: dict[int, int] = {}
    for po in scn.pos_for(key):
        out[po.expected_day] = out.get(po.expected_day, 0) + po.qty
    return out


@dataclass
class SimResult:
    lost_units: float
    end_inventory: float
    holding_cost: float
    first_short_day: int | None


def simulate(on_hand: float, demand: list[float], arrivals: dict[int, int],
             holding_per_day: float) -> SimResult:
    """Lost-sales inventory simulation (unmet demand is lost, not backordered)."""
    inv, lost, holding, first_short = float(on_hand), 0.0, 0.0, None
    for d, dem in enumerate(demand):
        inv += arrivals.get(d, 0)
        sold = min(inv, dem)
        if dem - sold > 1e-9:
            lost += dem - sold
            if first_short is None:
                first_short = d
        inv -= sold
        holding += inv * holding_per_day
    return SimResult(lost, inv, holding, first_short)


def stockout_probability(node: Node, arrivals: dict[int, int], horizon: int) -> float:
    """P(cumulative demand exceeds cumulative supply on any day), normal approx,
    taking the max over days. Captures forecast uncertainty, not just the mean."""
    supply, mean, worst = float(node.on_hand), 0.0, 0.0
    for d in range(horizon):
        supply += arrivals.get(d, 0)
        mean += node.forecast[d]
        sd = node.demand_sd * math.sqrt(d + 1)
        z = (supply - mean) / sd if sd > 0 else (math.inf if supply >= mean else -math.inf)
        p = 0.5 * math.erfc(z / math.sqrt(2))
        worst = max(worst, p)
    return worst


def days_of_cover(inventory: float, daily_rate: float) -> float:
    return math.inf if daily_rate <= 0 else inventory / daily_rate


def trajectory(on_hand: float, demand: list[float], arrivals: dict[int, float]) -> list[float]:
    """End-of-day inventory per day (lost-sales), for charts."""
    inv, out = float(on_hand), []
    for d, dem in enumerate(demand):
        inv += arrivals.get(d, 0)
        inv -= min(inv, dem)
        out.append(round(inv, 1))
    return out
