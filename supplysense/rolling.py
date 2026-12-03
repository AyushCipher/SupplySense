"""Rolling re-planning: re-run detection and planning at every review day instead
of once at day 0, inside a day-by-day simulation of the REALIZED future.

At each review the planner sees only what a real planner would see that morning:
  * actual on-hand stock (after real demand so far),
  * which purchase orders have actually arrived,
  * the supplier ETA signals it had at day 0, plus one new kind of signal:
    an open PO that is past its expected day and not received is visibly late,
    and is assumed to arrive OVERDUE_ASSUME_DAYS later (same rule as the ERP importer).
It never sees future demand or true arrival days. Actions are executed as planned
(same "reliable execution" assumption as the single-shot evaluation).

With reviews=[0] this reproduces evaluate.realized_cost exactly (tested).
"""
from __future__ import annotations

import argparse
import json
import os
from dataclasses import dataclass, replace
from statistics import mean
from typing import Callable

from .evaluate import baseline_rop_actions, bootstrap_ci, scenario_factory, DATASETS
from .governance import ApprovalPolicy
from .models import Node, PurchaseOrder, Scenario
from .pipeline import PlanRun
from .tools import action_cost

OVERDUE_ASSUME_DAYS = 3
WEEKLY = (0, 7, 14, 21)


@dataclass
class _WorldPO:
    po: PurchaseOrder          # original record (days absolute)
    actual_day: int            # when it really arrives (changed by expedite/defer)
    believed_day: int | None   # set once the planner has acted on it (expedite/defer)


def _view(scn: Scenario, r: int, on_hand: dict[str, float], wpos: dict[str, _WorldPO]) -> Scenario:
    """The scenario as a planner sees it on the morning of day r (days re-based to r)."""
    nodes = {k: Node(n.sku, n.wh, int(round(on_hand[k])), n.forecast[r:], n.demand_sd, n.unit_cost)
             for k, n in scn.nodes.items()}
    pos = []
    for w in wpos.values():
        if w.actual_day < r:
            continue                                   # received: no longer open
        believed = w.believed_day if w.believed_day is not None else w.po.expected_day
        if believed < r:                               # should have arrived, has not: visibly late
            believed = r + OVERDUE_ASSUME_DAYS
        promised = w.po.promised_day - r
        pos.append(PurchaseOrder(w.po.po_id, w.po.sku, w.po.wh, w.po.qty, w.po.supplier_id, promised,
                                 believed - r if believed - r != promised else None))
    return Scenario(seed=scn.seed, horizon=scn.horizon - r, nodes=nodes, suppliers=scn.suppliers,
                    sku_supplier=scn.sku_supplier, pos=pos, costs=scn.costs, meta=dict(scn.meta, review_day=r))


def rolling_cost(scn: Scenario, policy: Callable[[Scenario], list[dict]], reviews=WEEKLY) -> dict:
    H = scn.horizon
    on_hand = {k: float(n.on_hand) for k, n in scn.nodes.items()}
    wpos = {p.po_id: _WorldPO(p, scn.realized_arrival[p.po_id], None) for p in scn.pos}
    spend = lost_units = lost_margin = holding = demand = 0.0
    n_actions = 0
    log: list[tuple[int, dict]] = []
    review_set = set(reviews)
    for d in range(H):
        if d in review_set:
            view = _view(scn, d, on_hand, wpos)
            for a in policy(view):
                log.append((d, a))
                spend += action_cost(view, a)
                n_actions += a["type"] != "NO_ACTION"
                t = a["type"]
                if t in ("EXPEDITE_PO", "DEFER_PO"):
                    w = wpos[a["po_id"]]
                    w.actual_day = w.believed_day = d + a["new_day"]
                elif t in ("NEW_ORDER", "TRANSFER"):
                    key = a["to_key"] if t == "TRANSFER" else a["key"]
                    if t == "TRANSFER":
                        on_hand[a["from_key"]] -= a["qty"]
                    node = scn.nodes[key]
                    pid = f"ACT-{d}-{n_actions}-{key}"
                    wpos[pid] = _WorldPO(PurchaseOrder(pid, node.sku, node.wh, int(a["qty"]),
                                                       scn.sku_supplier[node.sku], d + a["arrival_day"]),
                                         d + a["arrival_day"], d + a["arrival_day"])
        arrivals: dict[str, float] = {}
        for w in wpos.values():
            if w.actual_day == d:
                arrivals[w.po.key] = arrivals.get(w.po.key, 0) + w.po.qty
        for k, node in scn.nodes.items():
            inv = on_hand[k] + arrivals.get(k, 0)
            dem = scn.realized_demand[k][d]
            sold = min(inv, dem)
            if dem - sold > 1e-9:
                lost_units += dem - sold
                lost_margin += (dem - sold) * node.lost_margin
            on_hand[k] = inv - sold
            holding += on_hand[k] * node.holding_per_day
            demand += dem
    for k, node in scn.nodes.items():
        holding += max(on_hand[k], 0) * node.holding_per_day * scn.costs.terminal_days
    return {"total": spend + lost_margin + holding, "spend": spend, "lost_margin": lost_margin,
            "holding": holding, "lost_units": lost_units, "fill_rate": 1 - lost_units / demand if demand else 1.0,
            "actions": n_actions, "log": log}


# ---------------------------------------------------------------- policies
def agent_policy(auto_only: bool, threshold: float = 50_000.0, max_risk: float = 0.40):
    def pol(view: Scenario) -> list[dict]:
        run = PlanRun(view, use_llm=False, policy=ApprovalPolicy(threshold, max_risk)).run()
        return [p["action"] for p in run.proposals if not (auto_only and p["needs_approval"])]
    return pol


def rop_policy(view: Scenario) -> list[dict]:
    return baseline_rop_actions(view)


POLICIES = {"baseline_rop": rop_policy,
            "agent_auto_only": agent_policy(True),
            "agent_all": agent_policy(False)}


def run_rolling_eval(n: int = 200, start_seed: int = 1000, dataset: str = "synthetic") -> dict:
    make = scenario_factory(dataset)
    rows = []
    for seed in range(start_seed, start_seed + n):
        scn = make(seed)
        row = {}
        for name, pol in POLICIES.items():
            row[f"{name}@single"] = rolling_cost(scn, pol, reviews=(0,))
            row[f"{name}@weekly"] = rolling_cost(scn, pol, reviews=WEEKLY)
        rows.append(row)
    agg = {k: {m: round(mean(r[k][m] for r in rows), 3 if m == "fill_rate" else 1)
               for m in ("total", "spend", "lost_units", "fill_rate", "actions")} for k in rows[0]}
    comp = {}
    for name in POLICIES:
        diffs = [r[f"{name}@single"]["total"] - r[f"{name}@weekly"]["total"] for r in rows]
        fr = [r[f"{name}@weekly"]["fill_rate"] - r[f"{name}@single"]["fill_rate"] for r in rows]
        comp[name] = {"mean_saving_weekly_vs_single": round(mean(diffs)),
                      "ci95": [round(x) for x in bootstrap_ci(diffs)],
                      "saving_pct": round(100 * mean(diffs) / agg[f"{name}@single"]["total"], 1),
                      "fill_rate_change_pts": round(100 * mean(fr), 2),
                      "scenarios_weekly_cheaper": sum(x > 0 for x in diffs)}
    return {"dataset": dataset, "data_description": DATASETS[dataset], "scenarios": n,
            "seeds": [start_seed, start_seed + n - 1], "reviews_weekly": list(WEEKLY),
            "overdue_assume_days": OVERDUE_ASSUME_DAYS, "policies": agg, "weekly_vs_single": comp}


def main():
    ap = argparse.ArgumentParser(description="Single-shot vs weekly rolling re-planning")
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--dataset", choices=sorted(DATASETS), default="synthetic")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    res = run_rolling_eval(args.n, dataset=args.dataset)
    out = args.out or f"eval/results/rolling_{args.dataset}.json"
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w") as f:
        json.dump(res, f, indent=2)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
