"""Onboard an SAP extract:  python -m supplysense.erp samples/sap_extract_messy

Writes the data-quality report (Markdown + JSON) and, if the data is usable,
runs one planning cycle on it and prints the planner digest."""
from __future__ import annotations

import argparse
import json
import pathlib

from ..pipeline import PlanRun
from .config import ErpConfig
from .importer import import_extracts


def main() -> None:
    ap = argparse.ArgumentParser(description="Import SAP-style CSV extracts and report data quality")
    ap.add_argument("folder", help="folder with the extract CSVs (and optionally onboarding.json)")
    ap.add_argument("--config", help="onboarding config JSON (default: <folder>/onboarding.json)")
    ap.add_argument("--out", default=None, help="where to write dq_report.md/.json (default: the folder)")
    ap.add_argument("--no-plan", action="store_true", help="only report data quality")
    args = ap.parse_args()

    folder = pathlib.Path(args.folder)
    cfg = ErpConfig.load(args.config or folder / "onboarding.json")
    res = import_extracts(folder, cfg)
    out = pathlib.Path(args.out or folder)
    out.mkdir(parents=True, exist_ok=True)
    (out / "dq_report.md").write_text(res.report.to_markdown(), encoding="utf-8")
    (out / "dq_report.json").write_text(json.dumps(res.report.to_dict(), indent=2), encoding="utf-8")
    sev = res.report.by_severity()
    print(f"Data quality: {sev['ERROR']} errors, {sev['WARNING']} warnings, {sev['INFO']} info "
          f"-> {out / 'dq_report.md'}")
    for t, n in res.report.rows_in.items():
        print(f"  {t:<17} {n:>5} rows in, {res.report.rows_loaded.get(t, 0):>5} loaded")
    if res.scenario is None:
        print("Import not usable (a required file is missing or no plannable nodes). Fix and re-run.")
        raise SystemExit(1)
    if args.no_plan:
        return
    run = PlanRun(res.scenario, use_llm=False).run()
    s = run.summary()
    print(f"\nPlanning on {len(res.scenario.nodes)} material x plant nodes as of {cfg.as_of}: "
          f"{s['exceptions']} exceptions {s['by_kind']}, {s['proposals']} proposals, "
          f"{s['auto_executed']} auto-executed, {s['pending_approval']} for a planner.")
    for p in run.proposals[:15]:
        print(f"  [{p['prop_id']}] {p['key']:<14} {p['kind']:<17} {p['status']:<16} {p['explanation'][:110]}")


if __name__ == "__main__":
    main()
