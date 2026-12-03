import math
from supplysense.planning import safety_stock, simulate, stockout_probability
from supplysense.models import Node


def test_safety_stock_formula():
    assert math.isclose(safety_stock(10, 4), 1.65 * 10 * 2)


def test_lost_sales_simulation():
    r = simulate(5, [3, 3, 3], {2: 10}, holding_per_day=1.0)
    # day0: 5-3=2, day1: 2 -> sell 2, lose 1, day2: +10 -> 10-3=7
    assert r.lost_units == 1 and r.first_short_day == 1 and r.end_inventory == 7


def test_stockout_probability_monotonic_in_stock():
    f = [10.0] * 10
    low = stockout_probability(Node("A", "W", 20, f, 3.0, 100), {}, 10)
    high = stockout_probability(Node("A", "W", 500, f, 3.0, 100), {}, 10)
    assert low > 0.9 and high < 0.01
