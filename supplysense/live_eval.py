"""Live LLM evaluation (real Gemini calls) of explanations and supplier emails.

    python -m supplysense.live_eval run   [--model gemini-3.5-flash-lite] [--n 50]
    python -m supplysense.live_eval score                  # offline: re-score saved raw outputs

Exceptions come from the SYNTHETIC scenarios (seeds 1000+), planned with templates;
the LLM is then asked to explain the already-decided proposals. Arms:
  A  production prompt (free text, as used by the pipeline) -> grounding-guard rejection rate
  B  structured prompt (text + claims)                       -> JSON validity, guard, faithfulness
  C  supplier email for late POs (structured)                -> same checks
  D  ablation: arm B prompt, temperature 0 vs 0.7 x seeds 1,2,3 on the first 20 items -> consistency

Every raw response is saved under eval/results/live/raw/ keyed by a hash of
(model, prompt, temperature, seed); re-running reuses saved responses, so the
summary is reproducible offline and no call is ever paid for twice.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import statistics
import time
from itertools import combinations

from . import llm as L
from .data_gen import generate
from .detect import EXCESS, LATE_PO, STOCKOUT
from .pipeline import PlanRun

OUT = pathlib.Path(__file__).resolve().parents[1] / "eval" / "results" / "live"
RAW = OUT / "raw"
QUOTA = {STOCKOUT: 25, LATE_PO: 10, EXCESS: 15}         # explanation items per exception kind

# USD per 1M tokens. Source and date recorded with every summary; update if pricing changes.
# Paid Standard tier, read 2026-12-04; output price includes thinking tokens.
PRICING = {
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50},
}
PRICING_SOURCE = "https://aistudio.google.com/docs/pricing (redirect from ai.google.dev/gemini-api/docs/pricing), read 2026-12-04"


def _load_env() -> None:
    env = pathlib.Path(__file__).resolve().parents[1] / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


# ---------------------------------------------------------------- item selection
def select_items(n_expl: int = 50, n_email: int = 50, start_seed: int = 1000) -> tuple[list, list]:
    quota = {k: round(v * n_expl / 50) for k, v in QUOTA.items()}
    expl, emails = [], []
    seed = start_seed
    while (sum(quota.values()) > 0 or len(emails) < n_email) and seed < start_seed + 500:
        run = PlanRun(generate(seed), use_llm=False, secret=b"live-eval").run()
        excs = {e.exc_id: e for e in run.exceptions}
        for p in run.proposals:
            exc = excs[p["exc_id"]]
            if quota.get(exc.kind, 0) > 0 and p["step"] == 1:
                quota[exc.kind] -= 1
                expl.append({"id": f"s{seed}-{p['prop_id']}", "kind": exc.kind,
                             "facts": L._facts(exc.to_dict(), p)})
        for e in run.exceptions:
            if e.kind == LATE_PO and len(emails) < n_email:
                po = next(x for x in run.scn.pos if x.po_id == e.detail["po_id"])
                node = run.scn.nodes[e.key]
                emails.append({"id": f"s{seed}-{po.po_id}", "kind": "EMAIL", "facts": L.email_facts(
                    {"po_id": po.po_id, "qty": po.qty, "promised_day": po.promised_day,
                     "revised_day": po.revised_day}, node.sku, node.wh,
                    "Please confirm the new date and tell us if a partial shipment is possible.")})
        seed += 1
    return expl, emails


# ---------------------------------------------------------------- calls with cache
def _key(model, prompt, temperature, seed, json_mode) -> str:
    return hashlib.sha256(json.dumps([model, prompt, temperature, seed, json_mode]).encode()).hexdigest()[:24]


def cached_call(model, prompt, temperature, seed, json_mode, pause: float) -> tuple[dict, bool]:
    RAW.mkdir(parents=True, exist_ok=True)
    f = RAW / f"{_key(model, prompt, temperature, seed, json_mode)}.json"
    if f.exists():
        rec = json.loads(f.read_text())
        if rec["response"]["text"] is not None:
            return rec, True
    resp = L.gemini_generate(prompt, model=model, temperature=temperature, seed=seed, json_mode=json_mode)
    rec = {"request": {"model": model, "temperature": temperature, "seed": seed, "json_mode": json_mode,
                       "prompt": prompt},
           "response": resp, "called_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    f.write_text(json.dumps(rec, indent=1))
    time.sleep(pause)
    return rec, False


def plan_calls(expl, emails, model, n_ablation=20):
    calls = []
    for it in expl:
        calls.append(("A", it, L.explanation_prompt(it["facts"]), 0.0, 1, False))
        calls.append(("B", it, L.structured_explanation_prompt(it["facts"]), 0.0, 1, True))
    for it in emails:
        calls.append(("C", it, L.structured_email_prompt(it["facts"]), 0.0, 1, True))
    for it in expl[:n_ablation]:
        for t in (0.0, 0.7):
            for s in (1, 2, 3):
                calls.append(("D", it, L.structured_explanation_prompt(it["facts"]), t, s, True))
    return calls


# ---------------------------------------------------------------- scoring
def _score_record(arm, it, rec) -> dict:
    r = rec["response"]
    row = {"arm": arm, "id": it["id"], "kind": it["kind"], "temperature": rec["request"]["temperature"],
           "seed": rec["request"]["seed"], "api_ok": r["text"] is not None, "error": r["error"],
           "latency_s": r["latency_s"], "prompt_tokens": r["prompt_tokens"],
           "output_tokens": r["output_tokens"], "thought_tokens": r["thought_tokens"]}
    if arm == "A":
        ung = L.ungrounded_numbers(r["text"], it["facts"]) if r["text"] else None
        row.update(guard_pass=bool(r["text"]) and not ung, ungrounded=ung, text=r["text"])
    else:
        keys = ("subject", "body") if arm == "C" else ("explanation",)
        chk = L.check_structured(r["text"], it["facts"], text_keys=keys)
        row.update(chk)
    return row


def _rate(rows, k):
    rows = [r for r in rows if r["api_ok"]]
    return round(sum(bool(r.get(k)) for r in rows) / len(rows), 3) if rows else None


def _pct(vals, q):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    i = min(len(vals) - 1, max(0, round(q * (len(vals) - 1))))
    return vals[i]


def summarize(rows: list[dict], model: str) -> dict:
    out = {"model": model, "data": "explanations of proposals on SYNTHETIC scenarios; LIVE model outputs",
           "arms": {}}
    price = PRICING.get(model, {})
    for arm in "ABC":
        rs = [r for r in rows if r["arm"] == arm]
        if not rs:
            continue
        ok = [r for r in rs if r["api_ok"]]
        lat = [r["latency_s"] for r in ok]
        a = {"items": len(rs), "api_errors": len(rs) - len(ok),
             "latency_p50_s": _pct(lat, 0.5), "latency_p95_s": _pct(lat, 0.95),
             "mean_prompt_tokens": round(statistics.mean(r["prompt_tokens"] or 0 for r in ok), 1) if ok else None,
             "mean_output_tokens": round(statistics.mean((r["output_tokens"] or 0) + (r["thought_tokens"] or 0)
                                                         for r in ok), 1) if ok else None}
        a["guard_rejection_rate"] = round(1 - _rate(rs, "guard_pass"), 3) if ok else None
        if arm != "A":
            a["json_valid_rate"] = _rate(rs, "json_valid")
            a["faithful_rate"] = _rate(rs, "faithful")
            claims = sum(r.get("claims", 0) for r in ok)
            a["claim_accuracy"] = round(sum(r.get("claims_correct", 0) for r in ok) / claims, 3) if claims else None
        if price.get("input") is not None and ok:
            a["usd_per_call"] = round((a["mean_prompt_tokens"] * price["input"] +
                                       a["mean_output_tokens"] * price["output"]) / 1e6, 7)
        out["arms"][arm] = a
    d = [r for r in rows if r["arm"] == "D"]
    if d:
        abl = {}
        for t in sorted({r["temperature"] for r in d}):
            rs = [r for r in d if r["temperature"] == t]
            by = {}
            for r in rs:
                by.setdefault(r["id"], []).append(r)
            ident = nums_same = 0
            jac = []
            for group in by.values():
                texts = [g.get("text") or "" for g in group]
                ident += len(set(texts)) == 1
                nums_same += len({tuple(sorted(L._numbers(x))) for x in texts}) == 1
                for x, y in combinations(texts, 2):
                    sx, sy = set(x.lower().split()), set(y.lower().split())
                    jac.append(len(sx & sy) / len(sx | sy) if sx | sy else 1.0)
            abl[str(t)] = {"items": len(by), "calls": len(rs), "seeds": sorted({r["seed"] for r in rs}),
                           "identical_text_across_seeds": round(ident / len(by), 3),
                           "same_numbers_across_seeds": round(nums_same / len(by), 3),
                           "mean_pairwise_word_jaccard": round(statistics.mean(jac), 3) if jac else None,
                           "guard_pass_rate": _rate(rs, "guard_pass"),
                           "faithful_rate": _rate(rs, "faithful"),
                           "json_valid_rate": _rate(rs, "json_valid")}
        out["ablation"] = abl
    out["pricing_usd_per_1m_tokens"] = price
    out["pricing_source"] = PRICING_SOURCE
    return out


def run(model: str, n: int, pause: float, dry: bool = False) -> dict:
    expl, emails = select_items(n, n)
    calls = plan_calls(expl, emails, model)
    print(f"{len(expl)} explanation items, {len(emails)} email items, {len(calls)} planned calls "
          f"({len({_key(model, p, t, s, j) for _, _, p, t, s, j in calls})} unique)")
    if dry:
        return {}
    rows, new = [], 0
    for i, (arm, it, prompt, t, s, j) in enumerate(calls, 1):
        rec, hit = cached_call(model, prompt, t, s, j, pause)
        new += not hit
        if rec["response"]["error"]:
            print(f"  [{i}/{len(calls)}] {arm} {it['id']}: {rec['response']['error'][:120]}")
        rows.append(_score_record(arm, it, rec))
    print(f"{new} new API calls, {len(calls) - new} from cache")
    return write(rows, model)


def write(rows, model) -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    tag = model.replace("/", "_")
    with open(OUT / f"scored_{tag}.jsonl", "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    summ = summarize(rows, model)
    (OUT / f"summary_{tag}.json").write_text(json.dumps(summ, indent=2))
    print(json.dumps(summ, indent=2))
    return summ


def score(model: str, n: int) -> dict:
    """Re-score from saved raw responses only. Fails loudly if any are missing."""
    expl, emails = select_items(n, n)
    rows = []
    for arm, it, prompt, t, s, j in plan_calls(expl, emails, model):
        f = RAW / f"{_key(model, prompt, t, s, j)}.json"
        rows.append(_score_record(arm, it, json.loads(f.read_text())))
    return write(rows, model)


def main():
    ap = argparse.ArgumentParser(description="Live LLM evaluation")
    ap.add_argument("cmd", choices=["run", "score", "plan"])
    ap.add_argument("--model", default=L.DEFAULT_MODEL)
    ap.add_argument("--n", type=int, default=50)
    ap.add_argument("--pause", type=float, default=4.5, help="seconds between new calls (rate limits)")
    args = ap.parse_args()
    _load_env()
    if args.cmd == "plan":
        run(args.model, args.n, 0, dry=True)
    elif args.cmd == "run":
        run(args.model, args.n, args.pause)
    else:
        score(args.model, args.n)


if __name__ == "__main__":
    main()
