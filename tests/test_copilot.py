import pytest

from supplysense.copilot import Copilot
from supplysense.data_gen import generate
from supplysense.detect import STOCKOUT
from supplysense.governance import AuthError
from supplysense.pipeline import PlanRun


@pytest.fixture(scope="module")
def run():
    return PlanRun(generate(7), use_llm=False, secret=b"t").run()


def scripted(steps):
    """Fake gemini_chat: returns the scripted turns in order; final turns can use tool results."""
    seen = {"results": None}

    def chat(contents, tools, system, model=None):
        last = contents[-1]["parts"][0]
        if "functionResponse" in last:
            seen["results"] = last["functionResponse"]["response"]["result"]
        step = steps.pop(0)
        if callable(step):
            step = step(seen["results"])
        if "call" in step:
            name, args = step["call"]
            return {"content": {"role": "model", "parts": [{"functionCall": {"name": name, "args": args}}]},
                    "calls": [{"name": name, "args": args}], "text": None, "error": None,
                    "prompt_tokens": 10, "output_tokens": 5}
        return {"content": {"role": "model", "parts": [{"text": step["text"]}]}, "calls": [],
                "text": step["text"], "error": None, "prompt_tokens": 10, "output_tokens": 5}
    return chat


def test_grounded_answer_uses_tool_numbers(run):
    key = next(e.key for e in run.exceptions if e.kind == STOCKOUT)
    chat = scripted([{"call": ("risk_breakdown", {"key": key})},
                     lambda res: {"text": f"{key} has {res['on_hand']:g} units on hand; stockout probability "
                                          f"{res['before_actions']['p_stockout']}."}])
    out = Copilot(run, chat=chat).ask(f"why is {key} at risk?")
    assert out["source"] == "llm" and out["grounded"]
    assert out["tool_calls"][0]["name"] == "risk_breakdown"


def test_invented_number_is_refused_and_tool_results_shown(run):
    key = next(e.key for e in run.exceptions if e.kind == STOCKOUT)
    chat = scripted([{"call": ("risk_breakdown", {"key": key})},
                     {"text": "Stockout probability is 0.987654 and you will lose 31337 units."}])
    out = Copilot(run, chat=chat).ask("why?")
    assert out["source"] == "refused" and not out["grounded"]
    assert 31337.0 in out["ungrounded_numbers"] and "on_hand" in out["answer"]


def test_answer_without_tools_cannot_contain_numbers(run):
    out = Copilot(run, chat=scripted([{"text": "About 42 units."}])).ask("how many?")
    assert out["source"] == "refused"


def test_supplier_slip_what_if_and_loose_names(run):
    sup = run.scn.pos[0].supplier_id
    num = sup.split("-")[1]
    chat = scripted([{"call": ("supplier_slip", {"supplier_id": f"S{num}", "extra_days": 5})},
                     lambda res: {"text": f"{res['affected_pos']} POs move; extra expected cost INR "
                                          f"{res['total_extra_expected_cost_inr']:,}."}])
    out = Copilot(run, chat=chat).ask(f"what if supplier S{num} slips 5 more days?")
    assert out["grounded"] and out["source"] == "llm"
    res = run.tools.supplier_slip(run.issuer.issue("x", ["plan:simulate"]), sup, 5)
    assert res["affected_pos"] >= 1
    assert all(r["lost_units_after"] >= r["lost_units_before"] for r in res["affected_nodes"])


def test_offline_router_answers_core_questions(run):
    cp = Copilot(run)
    key = next(e.key for e in run.exceptions if e.kind == STOCKOUT)
    sku, wh = key.split("@")
    a = cp.ask_rules(f"Why is {sku} at risk in {wh}?")
    assert a["grounded"] and a["tool_calls"][-1]["name"] == "risk_breakdown" and key in a["answer"]
    sup = run.scn.pos[0].supplier_id
    b = cp.ask_rules(f"What if supplier {sup} slips 5 more days?")
    assert b["grounded"] and b["tool_calls"][0]["name"] == "supplier_slip"
    assert cp.ask_rules("what is pending approval?")["grounded"]


def test_copilot_is_read_only(run):
    tok = Copilot(run)._tok()
    with pytest.raises(AuthError):
        run.tools.execute(tok, run.proposals[0]["prop_id"])
    with pytest.raises(AuthError):
        run.tools.submit_proposal(tok, {"prop_id": "X"})


def test_chat_endpoint_works_offline():
    from fastapi.testclient import TestClient
    from supplysense.api import app
    c = TestClient(app)
    c.post("/api/run?seed=7")
    r = c.post("/api/chat", json={"question": "what is pending approval?"})
    assert r.status_code == 200 and r.json()["source"] == "rules" and r.json()["grounded"]
    assert c.post("/api/chat", json={"question": " "}).status_code == 400


def test_guard_accepts_sign_in_words_but_not_new_numbers():
    from supplysense.llm import ungrounded_numbers
    facts = {"delta": -986}
    assert ungrounded_numbers("This saves INR 986.", facts) == []
    assert ungrounded_numbers("This saves INR 987.", facts) == [987.0]


def test_copilot_eval_question_set_is_well_formed():
    from supplysense.copilot import TOOLS
    from supplysense.copilot_eval import build_questions
    qs = build_questions()
    assert len(qs) == 30
    names = {t["name"] for t in TOOLS}
    assert all(q["tool"] in names and q["number"] is not None for q in qs)
