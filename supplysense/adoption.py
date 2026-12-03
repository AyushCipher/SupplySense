"""Adoption metrics, computed only from logged events (runs, imports, decisions,
copilot questions, feedback). No seeded or demo numbers: an empty deployment shows
zeros. Guest accounts are reported separately from registered planners."""
from __future__ import annotations

import time
from collections import Counter, defaultdict
from statistics import median


def compute(store, days: int | None = None) -> dict:
    since = time.time() - days * 86400 if days else 0.0
    users = {u["username"]: u for u in store.list_users()}
    ev = store.events(since=since)

    def group(u):
        return "guest" if users.get(u, {}).get("role") == "guest" else "registered"

    out = {"window_days": days, "generated_at": time.time(), "groups": {}}
    for g in ("registered", "guest"):
        es = [e for e in ev if group(e["username"]) == g]
        runs = [e for e in es if e["type"] == "run"]
        decisions = [e for e in es if e["type"] in ("approve", "reject")]
        chats = [e for e in es if e["type"] == "chat"]
        handled = sum(e["payload"]["summary"]["exceptions"] for e in runs)
        auto = sum(e["payload"]["summary"]["auto_executed"] for e in runs)
        escalated = sum(e["payload"]["summary"]["pending_approval"] for e in runs)
        secs = [e["payload"]["seconds_to_decide"] for e in decisions
                if e["payload"].get("seconds_to_decide") is not None]
        approve_secs = [e["payload"]["seconds_to_decide"] for e in decisions
                        if e["type"] == "approve" and e["payload"].get("seconds_to_decide") is not None]
        per = defaultdict(lambda: Counter())
        for e in decisions:
            per[e["username"]][e["type"]] += 1
        for e in chats:
            per[e["username"]]["chat"] += 1
        week = defaultdict(set)
        for e in es:
            week[time.strftime("%G-W%V", time.gmtime(e["ts"]))].add(e["username"])
        out["groups"][g] = {
            "users": sum(group(u) == g for u in users),
            "active_users": len({e["username"] for e in es}),
            "planning_runs": len(runs),
            "imports": sum(e["type"] == "import" for e in es),
            "exceptions_handled": handled,
            "actions_auto_executed": auto,
            "actions_escalated": escalated,
            "auto_share": round(auto / (auto + escalated), 3) if auto + escalated else None,
            "decisions": len(decisions),
            "approvals": sum(e["type"] == "approve" for e in decisions),
            "rejections": sum(e["type"] == "reject" for e in decisions),
            "escalations_decided_share": round(len(decisions) / escalated, 3) if escalated else None,
            "median_minutes_to_decide": round(median(secs) / 60, 1) if secs else None,
            "median_minutes_to_approve": round(median(approve_secs) / 60, 1) if approve_secs else None,
            "copilot_questions": len(chats),
            "copilot_grounded_share": round(sum(bool(e["payload"].get("grounded")) for e in chats) / len(chats), 3)
            if chats else None,
            "feedback_items": sum(e["type"] == "feedback" for e in es),
            "weekly_active_users": {w: len(u) for w, u in sorted(week.items())},
            "per_planner": {u: {"approvals": c["approve"], "rejections": c["reject"], "copilot": c["chat"]}
                            for u, c in sorted(per.items())},
        }
    return out
