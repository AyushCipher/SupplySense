import copy
from supplysense.data_gen import generate
from supplysense.pipeline import PlanRun
from supplysense import llm


def test_end_to_end_is_audited_and_consistent():
    run = PlanRun(generate(11), use_llm=False).run()
    assert run.audit.verify()[0]
    for p in run.proposals:
        if p["needs_approval"]:
            assert p["status"] == "PENDING_APPROVAL"
        else:
            assert p["status"] == "EXECUTED"


def test_no_lookahead_agents_never_see_the_future():
    """Scrambling the hidden realized future must not change a single decision."""
    a = generate(21)
    b = copy.deepcopy(a)
    b.realized_demand = {k: [999] * len(v) for k, v in b.realized_demand.items()}
    b.realized_arrival = {k: 0 for k in b.realized_arrival}
    ra = [p["action"] for p in PlanRun(a, use_llm=False).run().proposals]
    rb = [p["action"] for p in PlanRun(b, use_llm=False).run().proposals]
    assert ra == rb


def test_human_approve_and_reject():
    run = PlanRun(generate(7), use_llm=False).run()
    pending = [p for p in run.proposals if p["status"] == "PENDING_APPROVAL"]
    assert len(pending) >= 2
    assert run.approve(pending[0]["prop_id"], "planner")["executed"]
    assert run.reject(pending[1]["prop_id"], "planner", "too expensive")["status"] == "REJECTED"
    events = [e["event"] for e in run.audit.entries]
    assert "approved" in events and "rejected" in events and run.audit.verify()[0]


def test_llm_with_invented_numbers_falls_back_to_template():
    run = PlanRun(generate(7), use_llm=False).run()
    p = run.proposals[0]
    exc = next(e for e in run.exceptions if e.exc_id == p["exc_id"]).to_dict()
    text, src = llm.explain(exc, p, llm=lambda _: "This saves INR 123,456,789 for sure.")
    assert src == "template"


def test_grounded_llm_text_is_accepted():
    run = PlanRun(generate(7), use_llm=False).run()
    p = run.proposals[0]
    exc = next(e for e in run.exceptions if e.exc_id == p["exc_id"]).to_dict()
    cost = round(p["what_if"]["action_cost"])
    text, src = llm.explain(exc, p, llm=lambda _: f"This action costs INR {cost:,}.")
    assert src == "llm"


def test_multistep_plan_and_cost_escalations_never_relaxed():
    run = PlanRun(generate(7), use_llm=False).run()
    by_exc = {}
    for p in run.proposals:
        by_exc.setdefault(p["exc_id"], []).append(p)
    assert any(len(v) > 1 for v in by_exc.values())          # stacking happens
    for p in run.proposals:
        if p["what_if"]["action_cost"] > run.policy.cost_threshold:
            assert p["needs_approval"]                        # never auto-approved


def test_mcp_server_exposes_read_only_tools():
    import asyncio
    from supplysense import mcp_server
    names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert {"list_exceptions", "what_if", "audit_status"} <= names
    assert not any("approve" in n or "execute" in n for n in names)
    assert mcp_server.what_if({"type": "NO_ACTION", "key": "SKU-06@HYD"})["action_cost"] == 0


def test_explanations_match_final_approval_status():
    run = PlanRun(generate(7), use_llm=False).run()
    for p in run.proposals:
        says_needs = "Needs approval" in p["explanation"]
        assert says_needs == p["needs_approval"], p["prop_id"]
