from supplysense.data_gen import generate
from supplysense.evaluate import realized_cost, run_eval, truth_labels


def test_truth_labels_ignore_the_forecast():
    a = generate(5)
    before = truth_labels(a)
    for n in a.nodes.values():
        n.forecast = [0.0] * len(n.forecast)
    assert truth_labels(a) == before


def test_eval_smoke():
    r = run_eval(5, start_seed=500)
    assert set(r["policies"]) >= {"do_nothing", "baseline_rop", "agent_all"}
    assert 0 <= r["policies"]["agent_all"]["fill_rate"] <= 1


def test_doing_nothing_costs_nothing_upfront():
    assert realized_cost(generate(3), [])["spend"] == 0
