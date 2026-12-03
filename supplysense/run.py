"""Planner digest on the command line:  python -m supplysense.run --seed 7"""
from __future__ import annotations

import argparse

from .data_gen import generate
from .pipeline import PlanRun


def main():
    ap = argparse.ArgumentParser(description="Run one SupplySense planning cycle")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    run = PlanRun(generate(args.seed)).run()
    s = run.summary()
    print(f"Scenario {args.seed}: {s['exceptions']} exceptions, {s['proposals']} proposals, "
          f"{s['auto_executed']} ran automatically, {s['pending_approval']} need a planner.")
    print(f"Planned spend INR {s['planned_spend_inr']:,}; expected net benefit INR "
          f"{s['expected_net_benefit_inr']:,}; audit chain {'intact' if s['audit_ok'] else 'BROKEN'}.\n")
    for p in run.proposals:
        flag = "NEEDS YOU" if p["status"] == "PENDING_APPROVAL" else p["status"].lower()
        print(f"[{p['prop_id']:>7}] {p['key']:<12} {p['kind']:<17} {flag:<10} {p['explanation']}")


if __name__ == "__main__":
    main()
