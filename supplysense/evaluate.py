"""Evaluation harness. Everything here is scored against the HIDDEN realized
future (actual demand incl. unannounced shocks, actual PO arrival days), which
detection and agents never see. No circular ground truth.

Policies compared on identical scenarios (paired):
  do_nothing      - keep existing POs only
  baseline_rop    - textbook reorder-point policy: ignores supplier ETA revisions,
                    no expediting, no transfers, no deferrals
  agent_auto_only - only actions the approval policy lets run unattended
  agent_all       - every proposal executed (humans approve everything)
"""
from __future__ import annotations

import argparse
import json
import math
import random
from statistics import mean

from .data_gen import generate
from .detect import EXCESS, LATE_PO, STOCKOUT, DetectConfig
from .pipeline import PlanRun
from .planning import safety_stock, simulate
from .state import PlanState
from .tools import action_cost


def realized_cost(scn, actions: list[dict]) -> dict:
    st = PlanState(scn, realized=True)
    spend = 0.0
    for a in actions:
        st.apply(a)
        spend += action_cost(scn, a)
    lost_units = lost_margin = holding = demand = 0.0
    for key, node in scn.nodes.items():
        sim = simulate(st.on_hand[key], st.demand(key), st.arrivals(key), node.holding_per_day)
        lost_units += sim.lost_units
        lost_margin += sim.lost_units * node.lost_margin
        holding += sim.holding_cost + max(sim.end_inventory, 0) * node.holding_per_day * scn.costs.terminal_days
        demand += sum(st.demand(key))
    return {"total": spend + lost_margin + holding, "spend": spend, "lost_margin": lost_margin,
            "holding": holding, "lost_units": lost_units, "fill_rate": 1 - lost_units / demand}


def baseline_rop_actions(scn) -> list[dict]:
    acts = []
    for key, node in scn.nodes.items():
        sup = scn.suppliers[scn.sku_supplier[node.sku]]
        lt = sup.lead_time
        on_order = sum(p.qty for p in scn.pos_for(key) if p.promised_day < scn.horizon)  # trusts promises
        position = node.on_hand + on_order
        ss = safety_stock(node.demand_sd, lt)
        rop = sum(node.forecast[:lt]) + ss
        if position < rop and lt < scn.horizon:
            qty = math.ceil(sum(node.forecast[:min(lt + 14, scn.horizon)]) + ss - position)
            acts.append({"type": "NEW_ORDER", "key": key, "qty": qty, "arrival_day": lt, "expedited": False})
    return acts


def baseline_rop_expedite_actions(scn) -> list[dict]:
    """Stronger baseline: same reorder-point rule, but if the forecast shows a
    stockout before the standard lead time, it pays for a rush order instead."""
    acts = []
    for a in baseline_rop_actions(scn):
        node = scn.nodes[a["key"]]
        sup = scn.suppliers[scn.sku_supplier[node.sku]]
        arr = {}
        for p in scn.pos_for(a["key"]):
            arr[p.promised_day] = arr.get(p.promised_day, 0) + p.qty
        sim = simulate(node.on_hand, node.forecast, arr, node.holding_per_day)
        if sim.first_short_day is not None and sim.first_short_day < sup.lead_time:
            a = dict(a, arrival_day=sup.expedite_lead_time, expedited=True)
        acts.append(a)
    return acts


def truth_labels(scn) -> dict:
    stockout, excess = set(), set()
    st = PlanState(scn, realized=True)
    for key, node in scn.nodes.items():
        sim = simulate(st.on_hand[key], st.demand(key), st.arrivals(key), node.holding_per_day)
        if sim.lost_units > 0:
            stockout.add(key)
        avg = mean(st.demand(key)) or 1e-9
        if sim.end_inventory / avg > DetectConfig().excess_cover_days:
            excess.add(key)
    late = {p.po_id for p in scn.pos if scn.realized_arrival[p.po_id] - p.promised_day >= 3}
    return {STOCKOUT: stockout, EXCESS: excess, LATE_PO: late}


def _prf(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else float("nan")
    r = tp / (tp + fn) if tp + fn else float("nan")
    return round(p, 3), round(r, 3)


def bootstrap_ci(diffs: list[float], n: int = 2000, seed: int = 0) -> tuple[float, float]:
    rng = random.Random(seed)
    means = sorted(mean(rng.choices(diffs, k=len(diffs))) for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n)]


DATASETS = {
    "synthetic": "synthetic demand and supply (data_gen.py)",
    "m5": ("REAL demand (M5 Walmart daily unit sales, stores CA_1-3, 312 items selling >= 2/day) + "
           "synthetic supply side (stock, POs, suppliers). Unit cost = 60% of M5 sell price, "
           "converted at an assumed 83 INR/USD so both datasets share one INR cost model."),
}


def scenario_factory(dataset: str):
    if dataset == "synthetic":
        return generate
    if dataset == "m5":
        from .real_data import load_panel, m5_scenario
        panel = load_panel()
        return lambda seed: m5_scenario(seed, panel)
    raise ValueError(f"unknown dataset {dataset}")


def run_eval(n_scenarios: int = 200, start_seed: int = 1000, approval_threshold: float | None = None,
             max_residual_risk: float = 0.40, dataset: str = "synthetic") -> dict:
    conf = {k: {"tp": 0, "fp": 0, "fn": 0} for k in (STOCKOUT, LATE_PO, EXCESS)}
    shock_hits = shock_total = 0
    rows = []
    approvals = spend_props = 0
    abs_err = bias = actual_total = 0.0
    make = scenario_factory(dataset)
    for seed in range(start_seed, start_seed + n_scenarios):
        scn = make(seed)
        for key, node in scn.nodes.items():
            act = scn.realized_demand[key]
            abs_err += sum(abs(f - a) for f, a in zip(node.forecast, act))
            bias += sum(f - a for f, a in zip(node.forecast, act))
            actual_total += sum(act)
        if approval_threshold is not None:
            scn.costs.approval_threshold = approval_threshold
        from .governance import ApprovalPolicy
        run = PlanRun(scn, use_llm=False, policy=ApprovalPolicy(scn.costs.approval_threshold, max_residual_risk)).run()
        truth = truth_labels(scn)
        pred = {STOCKOUT: {e.key for e in run.exceptions if e.kind == STOCKOUT},
                EXCESS: {e.key for e in run.exceptions if e.kind == EXCESS},
                LATE_PO: {e.detail["po_id"] for e in run.exceptions if e.kind == LATE_PO}}
        for k in conf:
            conf[k]["tp"] += len(pred[k] & truth[k])
            conf[k]["fp"] += len(pred[k] - truth[k])
            conf[k]["fn"] += len(truth[k] - pred[k])
        shocked_short = scn.shocked_nodes & truth[STOCKOUT]
        shock_total += len(shocked_short)
        shock_hits += len(shocked_short & pred[STOCKOUT])

        props = run.proposals
        spend = [p for p in props if p["action"]["type"] != "NO_ACTION"]
        spend_props += len(spend)
        approvals += sum(p["needs_approval"] for p in spend)
        rows.append({
            "do_nothing": realized_cost(scn, []),
            "baseline_rop": realized_cost(scn, baseline_rop_actions(scn)),
            "baseline_rop_expedite": realized_cost(scn, baseline_rop_expedite_actions(scn)),
            "agent_auto_only": realized_cost(scn, [p["action"] for p in props if not p["needs_approval"]]),
            "agent_all": realized_cost(scn, [p["action"] for p in props]),
        })

    pols = ["do_nothing", "baseline_rop", "baseline_rop_expedite", "agent_auto_only", "agent_all"]
    agg = {p: {m: round(mean(r[p][m] for r in rows), 3 if m == "fill_rate" else 0)
               for m in ("total", "spend", "lost_margin", "holding", "lost_units", "fill_rate")}
           for p in pols}
    diffs = [r["baseline_rop"]["total"] - r["agent_all"]["total"] for r in rows]
    diffs_auto = [r["baseline_rop"]["total"] - r["agent_auto_only"]["total"] for r in rows]
    out = {
        "dataset": dataset,
        "data_description": DATASETS[dataset],
        "scenarios": n_scenarios,
        "seeds": [start_seed, start_seed + n_scenarios - 1],
        "forecast_accuracy": {"wape": round(abs_err / actual_total, 3),
                              "bias_pct": round(100 * bias / actual_total, 1)},
        "detection": {k: dict(zip(("precision", "recall"), _prf(**v)), **v) for k, v in conf.items()},
        "stockout_recall_on_unannounced_shocks": round(shock_hits / shock_total, 3) if shock_total else None,
        "policies": agg,
        "agent_all_vs_baseline": {
            "mean_saving_inr": round(mean(diffs)),
            "ci95_inr": [round(x) for x in bootstrap_ci(diffs)],
            "saving_pct": round(100 * mean(diffs) / agg["baseline_rop"]["total"], 1),
            "scenarios_agent_cheaper": sum(d > 0 for d in diffs),
        },
        "agent_all_vs_strong_baseline": {
            "mean_saving_inr": round(mean(d2 := [r["baseline_rop_expedite"]["total"] - r["agent_all"]["total"] for r in rows])),
            "ci95_inr": [round(x) for x in bootstrap_ci(d2)],
            "saving_pct": round(100 * mean(d2) / agg["baseline_rop_expedite"]["total"], 1),
            "scenarios_agent_cheaper": sum(d > 0 for d in d2),
        },
        "agent_auto_only_vs_baseline": {
            "mean_saving_inr": round(mean(diffs_auto)),
            "ci95_inr": [round(x) for x in bootstrap_ci(diffs_auto)],
        },
        "human_approval_rate_on_spend_actions": round(approvals / spend_props, 3) if spend_props else None,
    }
    return out


def sweep(n: int = 40, dataset: str = "synthetic") -> list[dict]:
    """Governance trade-off: how much value runs unattended vs how much waits for a human."""
    out = []
    for thr in (10_000, 50_000, 200_000):
        for risk in (0.40, 0.70, 1.01):
            r = run_eval(n, approval_threshold=thr, max_residual_risk=risk, dataset=dataset)
            out.append({"cost_threshold_inr": thr, "max_residual_risk": risk,
                        "approval_rate": r["human_approval_rate_on_spend_actions"],
                        "auto_only_saving_vs_rop_inr": r["agent_auto_only_vs_baseline"]["mean_saving_inr"],
                        "auto_only_ci95": r["agent_auto_only_vs_baseline"]["ci95_inr"]})
    return out


def main():
    ap = argparse.ArgumentParser(description="Evaluate SupplySense against hidden realized outcomes")
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--dataset", choices=sorted(DATASETS), default="synthetic")
    ap.add_argument("--out", default=None, help="default: eval/results/<dataset>.json")
    ap.add_argument("--sweep", action="store_true", help="approval-policy trade-off sweep")
    args = ap.parse_args()
    res = run_eval(args.n, dataset=args.dataset)
    if args.sweep:
        res["approval_sweep"] = sweep(min(args.n, 40), dataset=args.dataset)
    out = args.out or f"eval/results/{args.dataset}.json"
    import os
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w") as f:
        json.dump(res, f, indent=2)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
