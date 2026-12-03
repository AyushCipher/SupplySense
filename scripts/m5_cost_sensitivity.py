"""How much do the M5 results depend on the assumed unit-cost scale?
Re-runs the M5 evaluation with unit costs at 0.5x and 2x the default
(equivalently: a different INR/USD rate or gross margin).

    python scripts/m5_cost_sensitivity.py --n 200
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import supplysense.real_data as rd  # noqa: E402
from supplysense.evaluate import run_eval  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200)
    args = ap.parse_args()
    base = rd.USD_TO_INR
    out = []
    for mult in (0.5, 1.0, 2.0):
        rd.USD_TO_INR = base * mult
        r = run_eval(args.n, dataset="m5")
        out.append({"unit_cost_multiplier": mult, "usd_to_inr_equivalent": rd.USD_TO_INR,
                    "baseline_rop": r["policies"]["baseline_rop"], "agent_all": r["policies"]["agent_all"],
                    "agent_auto_only": r["policies"]["agent_auto_only"],
                    "agent_all_vs_baseline": r["agent_all_vs_baseline"],
                    "agent_auto_only_vs_baseline": r["agent_auto_only_vs_baseline"]})
        print(mult, out[-1]["agent_all_vs_baseline"], out[-1]["agent_auto_only_vs_baseline"])
    rd.USD_TO_INR = base
    p = pathlib.Path("eval/results/m5_cost_sensitivity.json")
    p.write_text(json.dumps({"dataset": "m5", "scenarios": args.n, "runs": out}, indent=2))
    print(f"-> {p}")


if __name__ == "__main__":
    main()
