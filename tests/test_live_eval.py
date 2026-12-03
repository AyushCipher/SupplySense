"""Live-eval harness, run against a fake Gemini (no network)."""
import json

import supplysense.live_eval as LE


def test_harness_caches_scores_and_rescores_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(LE, "OUT", tmp_path)
    monkeypatch.setattr(LE, "RAW", tmp_path / "raw")
    calls = []

    def fake(prompt, model=None, temperature=None, seed=None, json_mode=False, **kw):
        calls.append(prompt)
        facts = json.loads(prompt.split("Facts: ", 1)[1])
        if not json_mode:
            text = f"Costs INR {facts['action_cost_inr']}, plus 7777 invented."   # guard must reject
        elif "subject" in prompt:
            text = json.dumps({"subject": f"{facts['po_id']} delay", "body": f"Day {facts['revised_day']}.",
                               "claims": [{"field": "revised_day", "value": facts["revised_day"]}]})
        else:
            text = json.dumps({"explanation": f"Costs INR {facts['action_cost_inr']}.",
                               "claims": [{"field": "action_cost_inr", "value": facts["action_cost_inr"]}]})
        return {"model": model, "text": text, "latency_s": 0.5, "prompt_tokens": 100, "output_tokens": 20,
                "thought_tokens": 0, "error": None, "attempts": 1}

    monkeypatch.setattr(LE.L, "gemini_generate", fake)
    s = LE.run("gemini-3.5-flash-lite", n=4, pause=0)
    n_first = len(calls)
    assert s["arms"]["A"]["guard_rejection_rate"] == 1.0
    assert s["arms"]["B"]["faithful_rate"] == 1.0 and s["arms"]["B"]["json_valid_rate"] == 1.0
    assert s["arms"]["C"]["faithful_rate"] == 1.0
    assert s["arms"]["B"]["usd_per_call"] == round((100 * 0.30 + 20 * 2.50) / 1e6, 7)
    assert s["ablation"]["0.0"]["identical_text_across_seeds"] == 1.0
    LE.run("gemini-3.5-flash-lite", n=4, pause=0)
    assert len(calls) == n_first                      # second run fully served from cache
    assert LE.score("gemini-3.5-flash-lite", n=4) == s  # offline re-score reproduces the summary
    raw = next((tmp_path / "raw").iterdir()).read_text()
    assert "GEMINI_API_KEY" not in raw and "x-goog-api-key" not in raw
