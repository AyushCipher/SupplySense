import copy

import pytest

from supplysense.data_gen import generate
from supplysense.evaluate import baseline_rop_actions, realized_cost
from supplysense.pipeline import PlanRun
from supplysense.rolling import WEEKLY, _view, agent_policy, rolling_cost, rop_policy, run_rolling_eval


@pytest.mark.parametrize("seed", [1000, 1001, 1002])
def test_single_review_reproduces_single_shot_evaluation(seed):
    scn = generate(seed)
    agent = [p["action"] for p in PlanRun(scn, use_llm=False).run().proposals]
    for actions, pol in ((agent, agent_policy(False)), (baseline_rop_actions(scn), rop_policy)):
        a, b = realized_cost(scn, actions), rolling_cost(scn, pol, reviews=(0,))
        for m in ("total", "spend", "lost_units", "fill_rate"):
            assert a[m] == pytest.approx(b[m], rel=1e-9), m


def test_rolling_never_sees_the_future():
    """Scrambling realized demand and arrivals from day 14 on must not change any
    decision made at the day-0 and day-7 reviews."""
    scn = generate(1003)
    scn2 = copy.deepcopy(scn)
    for k in scn2.realized_demand:
        scn2.realized_demand[k][14:] = [3 * x + 5 for x in scn2.realized_demand[k][14:]]
    for pid, d in scn2.realized_arrival.items():
        if d >= 14:
            scn2.realized_arrival[pid] = d + 9
    pol = agent_policy(False)
    early = lambda r: [(d, a) for d, a in r["log"] if d < 14]
    assert early(rolling_cost(scn, pol)) == early(rolling_cost(scn2, pol))


def test_overdue_po_becomes_visibly_late():
    scn = generate(1004)
    po = scn.pos[0]
    from supplysense.rolling import _WorldPO
    wpos = {po.po_id: _WorldPO(po, actual_day=po.expected_day + 10, believed_day=None)}
    r = po.expected_day + 1
    view = _view(scn, r, {k: float(n.on_hand) for k, n in scn.nodes.items()}, wpos)
    (vp,) = view.pos
    assert vp.expected_day == 3 and view.horizon == scn.horizon - r


def test_rolling_eval_smoke():
    res = run_rolling_eval(2)
    assert set(res["weekly_vs_single"]) == {"baseline_rop", "agent_auto_only", "agent_all"}
    assert res["reviews_weekly"] == list(WEEKLY)
