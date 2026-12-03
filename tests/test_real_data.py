"""Real-data scenario builder, tested on a tiny fake panel with the M5 panel's shape
(CI does not download M5)."""
import copy
import datetime as dt
import random

import pytest

from supplysense.evaluate import run_eval, scenario_factory
from supplysense.pipeline import PlanRun
from supplysense.real_data import HISTORY, HORIZON, m5_scenario


def fake_panel(n_items=15, n_days=200):
    rng = random.Random(3)
    d0 = dt.date(2015, 1, 1)
    stores = {"CA_1": "STORE-1", "CA_2": "STORE-2", "CA_3": "STORE-3"}
    items = {}
    for i in range(n_items):
        items[f"FOODS_1_{i:03d}"] = {
            "sales": {s: [rng.randint(0, 12) for _ in range(n_days)] for s in stores},
            "price": {str(11500 + w): 3.0 + i * 0.1 for w in range(n_days // 7 + 2)},
        }
    return {"stores": stores, "items": items,
            "dates": [(d0 + dt.timedelta(days=k)).isoformat() for k in range(n_days)],
            "weeks": [str(11500 + k // 7) for k in range(n_days)]}


def test_realized_demand_is_the_actual_future_sales():
    p = fake_panel()
    scn = m5_scenario(7, p)
    origin = p["dates"].index(scn.meta["origin_date"])
    for key, node in scn.nodes.items():
        store = next(s for s, wh in p["stores"].items() if wh == node.wh)
        assert scn.realized_demand[key] == p["items"][node.sku]["sales"][store][origin:origin + HORIZON]
    assert len(scn.nodes) == 12 * 3 and scn.meta["dataset"] == "M5"


def test_forecast_and_plan_never_see_the_scored_period():
    p = fake_panel()
    scn = m5_scenario(11, p)
    origin = p["dates"].index(scn.meta["origin_date"])
    p2 = copy.deepcopy(p)
    for rec in p2["items"].values():           # scramble everything from the origin on
        for s in rec["sales"]:
            rec["sales"][s][origin:] = [99] * (len(rec["sales"][s]) - origin)
    scn2 = m5_scenario(11, p2)
    assert {k: n.forecast for k, n in scn.nodes.items()} == {k: n.forecast for k, n in scn2.nodes.items()}
    a = [pr["action"] for pr in PlanRun(scn, use_llm=False, secret=b"k").run().proposals]
    b = [pr["action"] for pr in PlanRun(scn2, use_llm=False, secret=b"k").run().proposals]
    assert a == b
    assert origin >= HISTORY


def test_deterministic_in_seed():
    p = fake_panel()
    assert m5_scenario(5, p).meta == m5_scenario(5, p).meta
    assert m5_scenario(5, p).meta != m5_scenario(6, p).meta


def test_eval_output_is_labelled_with_its_data_source():
    r = run_eval(3)
    assert r["dataset"] == "synthetic" and "synthetic" in r["data_description"]
    assert 0 <= r["forecast_accuracy"]["wape"] < 2
    with pytest.raises(ValueError):
        scenario_factory("nope")
